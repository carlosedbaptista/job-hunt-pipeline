"""
model_resilience.py -- resilience policy for Kimi model calls.

Kimi (Moonshot) is the model provider for this pipeline. This module does
not add another provider; it makes the Kimi calls fail honestly and recover
where recovery is safe:

  * the configured Kimi models are tried in order (primary, then the
    optional fallback model on the same Kimi account);
  * errors are classified once, here: transient errors (rate limit, 5xx,
    network) retry the same model with bounded backoff, permanent errors
    (auth, quota/billing, unknown model, bad request) are never retried
    and move straight to the fallback model when one is configured;
  * a run budget caps model calls and, when prices are configured, spend.
    A cost cap with an unpriced model fails closed instead of pretending
    the cap can be enforced;
  * every attempt leaves a trace row with model, latency, token counts
    and cost. The trace never contains prompts, profile data, message
    content or keys;
  * when Kimi does not answer, the call raises with Kimi's own
    explanation. It never fabricates an answer or a score.
"""
import os
import time

# Error text that no retry on the same account can fix. Moonshot reports an
# empty balance as a quota-style error, sometimes under HTTP 429, so the
# status alone cannot classify it.
PERMANENT_MARKERS = ("quota", "insufficient", "balance", "billing",
                     "suspended", "not active", "payment", "invalid api key",
                     "authentication", "unauthorized")
TRANSIENT_STATUSES = {408, 409, 425, 429, 500, 502, 503, 504}
MAX_RETRY_AFTER_SEC = 30


class ModelCallError(RuntimeError):
    """One Kimi model attempt failed, classified for the resilience layer.

    `kind` is "transient" (retry this model, bounded) or "permanent"
    (do not retry this model; the fallback Kimi model may still succeed).
    """

    def __init__(self, source, message, status=None, kind="permanent",
                 retry_after=None):
        self.source = source
        self.status = status
        self.kind = kind
        self.retry_after = retry_after
        # Backwards-compatible flag: older code asked `error.fatal`.
        self.fatal = kind == "permanent"
        super().__init__(message)


class BudgetExceeded(RuntimeError):
    """The run budget refuses another model call. Fail closed, loudly."""


def classify(status, text=""):
    """transient vs permanent for an HTTP status plus Kimi error text."""
    lowered = str(text or "").lower()
    if any(marker in lowered for marker in PERMANENT_MARKERS):
        return "permanent"
    if status in TRANSIENT_STATUSES:
        return "transient"
    # 400/401/403/404 and anything unrecognised: retrying the identical
    # request cannot help, so do not burn attempts on it.
    return "permanent"


def _env_number(name, cast):
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        value = cast(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number, got {raw!r}")
    return value if value > 0 else None


class RunBudget:
    """Per-process (per run) ceiling on Kimi calls and known spend.

    Both caps are optional; unset means uncapped here, because other layers
    already cap evaluations per run. A cost cap is only enforceable when the
    model has a configured price in config/model_pricing.json, so an
    unpriced model under a cost cap is refused before the call.
    """

    def __init__(self, max_calls=None, max_cost_usd=None):
        self.max_calls = max_calls
        self.max_cost_usd = max_cost_usd
        self.calls = 0
        self.known_cost_usd = 0.0

    @classmethod
    def from_env(cls):
        return cls(max_calls=_env_number("MODEL_RUN_MAX_CALLS", int),
                   max_cost_usd=_env_number("MODEL_RUN_MAX_COST_USD", float))

    def check_before_call(self, model):
        if self.max_calls is not None and self.calls >= self.max_calls:
            raise BudgetExceeded(
                f"model run budget exhausted: {self.calls} calls "
                f"(cap {self.max_calls})")
        if self.max_cost_usd is not None:
            if self.known_cost_usd >= self.max_cost_usd:
                raise BudgetExceeded(
                    f"model run budget exhausted: USD {self.known_cost_usd:.4f} "
                    f"known spend (cap USD {self.max_cost_usd:.4f})")
            import pricing
            # One token each way is enough to ask "is this model priced at
            # all"; pricing returns None rather than guessing.
            if pricing.cost_usd(model, 1, 1) is None:
                raise BudgetExceeded(
                    f"model {model!r} has no configured price, so the "
                    f"MODEL_RUN_MAX_COST_USD cap cannot be enforced; "
                    f"refusing the call")

    def record_attempt(self):
        self.calls += 1

    def record_cost(self, cost_usd):
        if cost_usd is not None:
            self.known_cost_usd += float(cost_usd)


# Attempt trace for this process. Rows carry operational metadata only:
# source, model, outcome, latency, tokens, cost, error class. Never
# prompts, completions, profile fields or credentials.
SESSION_TRACE = []


def trace_snapshot():
    return [dict(row) for row in SESSION_TRACE]


def _record_trace(row):
    SESSION_TRACE.append(row)


def build_payload(model, messages, max_tokens, response_format=None,
                  temperature=None, tools=None, tool_choice=None,
                  extra_payload=None):
    payload = {"model": model, "messages": messages, "max_tokens": max_tokens}
    if response_format:
        payload["response_format"] = response_format
    if temperature is not None:
        payload["temperature"] = temperature
    if tools is not None:
        payload["tools"] = tools
    if tool_choice is not None:
        payload["tool_choice"] = tool_choice
    if extra_payload:
        payload.update(extra_payload(model))
    return payload


def parse_completion(data, requested_model):
    message = data["choices"][0]["message"]
    return {
        "content": message.get("content"),
        "tool_calls": message.get("tool_calls") or [],
        "usage": data.get("usage") or {},
        "model": data.get("model", requested_model),
    }


class ModelAttempt:
    """One configured Kimi model, attempted through the transport in
    kimi_client.py (the multi-endpoint _post)."""

    def __init__(self, name, model, complete_once):
        self.name = name
        self.model = model
        self._complete_once = complete_once

    def complete_once(self, messages, model=None, **kwargs):
        return self._complete_once(messages, model=model or self.model,
                                   **kwargs)


class KimiResilience:
    """Retry, fallback-model, budget and trace policy around Kimi calls."""

    def __init__(self, attempts, budget=None, max_attempts=3, sleep=None,
                 clock=None, on_success=None):
        self.attempts = list(attempts or [])
        self.budget = budget if budget is not None else RunBudget()
        self.max_attempts = max(1, int(max_attempts))
        self.sleep = sleep or time.sleep
        self.clock = clock or time.monotonic
        self.on_success = on_success

    def _candidates(self, model):
        if not model:
            return [(a, None) for a in self.attempts]
        matching = [a for a in self.attempts if a.model == model]
        if matching:
            return [(a, None) for a in matching]
        if len(self.attempts) == 1:
            # Single configured model: an explicit model id is an override
            # on it (used by the API-key check).
            return [(self.attempts[0], model)]
        return []

    def chat_completion(self, messages, model=None, max_tokens=1000,
                        response_format=None, temperature=None, tools=None,
                        tool_choice=None):
        if not self.attempts:
            raise ModelCallError(
                "kimi", "no Kimi model is configured; refusing to "
                "fabricate an answer", kind="permanent")
        candidates = self._candidates(model)
        if not candidates:
            configured = ", ".join(
                f"{a.name}:{a.model}" for a in self.attempts)
            raise ModelCallError(
                "kimi",
                f"requested model {model!r} is not configured "
                f"(configured: {configured})", kind="permanent")

        failures = []
        for source, override in candidates:
            use_model = override or source.model
            for attempt in range(self.max_attempts):
                self.budget.check_before_call(use_model)
                self.budget.record_attempt()
                started = self.clock()
                try:
                    result = source.complete_once(
                        messages, model=override, max_tokens=max_tokens,
                        response_format=response_format,
                        temperature=temperature, tools=tools,
                        tool_choice=tool_choice)
                except ModelCallError as e:
                    _record_trace({
                        "source": source.name, "model": use_model,
                        "outcome": "error", "error_kind": e.kind,
                        "status": e.status,
                        "latency_ms": round((self.clock() - started) * 1000),
                        "prompt_tokens": 0, "completion_tokens": 0,
                        "cost_usd": None})
                    failures.append(f"{source.name}: {e}")
                    if e.kind == "transient" and attempt < self.max_attempts - 1:
                        backoff = 2 ** (attempt + 1)
                        self.sleep(max(backoff, e.retry_after or 0))
                        continue
                    break
                except Exception as e:  # transport bug: classify, do not hide
                    _record_trace({
                        "source": source.name, "model": use_model,
                        "outcome": "error", "error_kind": "permanent",
                        "status": None,
                        "latency_ms": round((self.clock() - started) * 1000),
                        "prompt_tokens": 0, "completion_tokens": 0,
                        "cost_usd": None})
                    failures.append(f"{source.name}: {type(e).__name__}: {e}")
                    break

                usage = result.get("usage") or {}
                served_model = result.get("model") or use_model
                import pricing
                cost = pricing.cost_usd(
                    served_model, usage.get("prompt_tokens") or 0,
                    usage.get("completion_tokens") or 0)
                self.budget.record_cost(cost)
                _record_trace({
                    "source": source.name, "model": served_model,
                    "outcome": "ok", "error_kind": None, "status": 200,
                    "latency_ms": round((self.clock() - started) * 1000),
                    "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                    "completion_tokens": int(
                        usage.get("completion_tokens") or 0),
                    "cost_usd": cost})
                result["provider"] = "kimi"
                if self.on_success:
                    self.on_success(usage, served_model)
                return result

        raise RuntimeError("Kimi did not answer: " + "; ".join(failures))
