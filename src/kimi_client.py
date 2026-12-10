"""
kimi_client.py -- Kimi (Moonshot) client with a resilience layer.

Kimi is the model provider for this pipeline; no other provider is
integrated. Calls go through src/model_resilience.py: the primary Kimi
model (kimi-k2.6 by default) and, when KIMI_MODEL_FALLBACK names a
different model, that fallback model on the same Kimi account. Transient
errors (rate limit, 5xx, network) retry with bounded backoff, permanent
errors (auth, quota/billing, unknown model) are never retried and move to
the fallback model, an optional run budget caps calls and priced spend,
and every attempt leaves a metadata-only trace. When Kimi does not
answer, the call raises with Kimi's own explanation. Nothing is
fabricated, and with no KIMI_API_KEY construction fails closed.

NOTE: moonshot-v1-* and kimi-k2.5 sunset on 2026-08-31 -- do not use them as fallback.
"""
import os
import time
import requests
from dotenv import load_dotenv

from model_resilience import (KimiResilience, ModelAttempt, ModelCallError,
                              RunBudget, build_payload, classify,
                              parse_completion, trace_snapshot)

load_dotenv()

KIMI_API_KEY = os.environ.get("KIMI_API_KEY", "")
# Try international endpoint first, then China.
# Set KIMI_BASE_URL to force the platform where YOUR key was created
# (a .cn key returns 401 on .ai and vice versa).
KIMI_BASE_URLS = [
    os.environ.get("KIMI_BASE_URL") or "https://api.moonshot.ai/v1",
    "https://api.moonshot.cn/v1",
]
DEFAULT_MODEL = "kimi-k2.6"


def _model_from_env(name, default):
    """Model id from the environment, treating EMPTY as unset.

    A GitHub Actions `vars.X` that was never defined arrives as an empty
    string, not as an absent variable, so os.environ.get would hand back ""
    and every call would ask for a model called "". Same trap that once made
    a blank workflow input crash the cost guard on int("").
    """
    return (os.environ.get(name) or "").strip() or default


KIMI_MODEL_PRIMARY = _model_from_env("KIMI_MODEL", DEFAULT_MODEL)
# Fallback defaults to the primary family; override via env if Moonshot
# publishes a newer model. moonshot-v1-8k was removed: it sunsets 2026-08-31
# and a dead fallback silently kills the pipeline's resilience.
KIMI_MODEL_FALLBACK = _model_from_env("KIMI_MODEL_FALLBACK", DEFAULT_MODEL)

# Deprecated models (for reference/debug)
DEPRECATED_MODELS = ["kimi-k2-6", "kimi-k2", "kimi-k2-0905-preview", "kimi-k2-0711-preview",
                     "kimi-k2-turbo-preview", "kimi-k2-thinking", "kimi-k2-thinking-turbo", "kimi-latest",
                     "moonshot-v1-8k", "moonshot-v1-32k", "moonshot-v1-128k", "kimi-k2.5"]

# Statuses worth retrying with backoff (rate limit / transient server errors)
RETRYABLE_STATUSES = {429, 500, 502, 503, 504}

# Moonshot answers an empty or suspended account with HTTP 429, the same
# status as a genuine rate limit -- only the body tells them apart
# (`exceeded_current_quota_error`). From 2026-09-25 to 2026-12-06 every
# evaluation failed this way, and the log showed only "429 Too Many Requests"
# because raise_for_status() threw the body away. Billing errors never fix
# themselves mid-run on the same account, so they are not retried there;
# the resilience layer moves to the fallback Kimi model instead.
FATAL_ERROR_MARKERS = ("quota", "insufficient", "balance", "billing",
                       "suspended", "not active", "payment")

# Upper bound for a server-sent Retry-After, so one header cannot stall a run.
MAX_RETRY_AFTER_SEC = 30


class KimiAPIError(RuntimeError):
    """An HTTP error from the Kimi API, with the provider's own explanation.

    `fatal` marks errors no retry on this account can fix
    (billing/quota/suspension); `kind` is the router classification;
    `retry_after` carries the server's Retry-After hint in seconds, if any."""

    def __init__(self, status, err_type, message, retry_after=None):
        self.status = status
        self.err_type = err_type or ""
        self.message = message or ""
        self.retry_after = retry_after
        text = f"{self.err_type} {self.message}".lower()
        self.fatal = any(marker in text for marker in FATAL_ERROR_MARKERS)
        self.kind = "permanent" if self.fatal else classify(status, text)
        label = f"{err_type}: " if err_type else ""
        super().__init__(f"HTTP {status} {label}{message}".strip())


def _error_from_response(r):
    """Builds a KimiAPIError from a non-2xx response, keeping the body."""
    err_type, message = "", ""
    try:
        err = r.json().get("error") or {}
        if isinstance(err, dict):
            err_type = str(err.get("type") or "")
            message = str(err.get("message") or "")
        else:
            message = str(err)
    except (ValueError, AttributeError):
        message = (getattr(r, "text", "") or "")[:200]
    if not message:
        message = getattr(r, "reason", "") or "no error body"
    retry_after = None
    raw = (getattr(r, "headers", None) or {}).get("Retry-After")
    if raw:
        try:
            retry_after = min(float(raw), MAX_RETRY_AFTER_SEC)
        except ValueError:
            retry_after = None
    return KimiAPIError(r.status_code, err_type, message, retry_after)


# One budget per process: agents construct a fresh client per job, so a
# per-client budget would reset the run cap on every job. The stored caps
# are compared with the environment so a changed cap starts a fresh budget.
_SESSION_BUDGET = None
_SESSION_BUDGET_CAPS = None


def _shared_budget():
    global _SESSION_BUDGET, _SESSION_BUDGET_CAPS
    budget = RunBudget.from_env()
    caps = (budget.max_calls, budget.max_cost_usd)
    if _SESSION_BUDGET is None or caps != _SESSION_BUDGET_CAPS:
        _SESSION_BUDGET, _SESSION_BUDGET_CAPS = budget, caps
    return _SESSION_BUDGET


class KimiClient:
    """Kimi client kept for every existing caller.

    Explicit api_key/base_url means "this Kimi account and endpoint only"
    (tests and manual checks). Without them, the key and models come from
    the environment: KIMI_API_KEY, KIMI_MODEL, KIMI_MODEL_FALLBACK.
    """

    def __init__(self, api_key=None, base_url=None):
        self.session = requests.Session()
        if api_key or base_url:
            self.api_key = api_key or os.environ.get("KIMI_API_KEY") or KIMI_API_KEY
            self.base_urls = [base_url] if base_url else list(KIMI_BASE_URLS)
            if not self.api_key:
                raise ValueError("KIMI_API_KEY not configured. Check https://platform.moonshot.ai or https://platform.kimi.com")
            attempts = self._kimi_attempts()
        else:
            self.api_key = os.environ.get("KIMI_API_KEY") or KIMI_API_KEY
            self.base_urls = [
                os.environ.get("KIMI_BASE_URL") or KIMI_BASE_URLS[0],
                "https://api.moonshot.cn/v1",
            ]
            if not self.api_key:
                raise ValueError(
                    "KIMI_API_KEY not configured. Check "
                    "https://platform.moonshot.ai or "
                    "https://platform.kimi.com. Refusing to run without "
                    "the Kimi model.")
            attempts = self._kimi_attempts()
        self.attempts = attempts
        self.resilience = KimiResilience(
            attempts, budget=_shared_budget(),
            sleep=lambda seconds: time.sleep(seconds),
            on_success=lambda usage, model: _record_usage(usage, model))

    def _kimi_attempts(self):
        primary = _model_from_env("KIMI_MODEL", DEFAULT_MODEL)
        fallback = _model_from_env("KIMI_MODEL_FALLBACK", DEFAULT_MODEL)
        attempts = [ModelAttempt("kimi", primary, self._kimi_once)]
        if fallback and fallback != primary:
            attempts.append(
                ModelAttempt("kimi-fallback", fallback, self._kimi_once))
        return attempts

    def _post(self, endpoint, payload, timeout_sec=60):
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}

        last_error = None
        for base_url in self.base_urls:
            url = f"{base_url}/{endpoint.lstrip('/')}"
            try:
                r = self.session.post(url, headers=headers, json=payload, timeout=timeout_sec)
            except requests.RequestException as e:
                # Keep the real cause (DNS, TLS, timeout...) instead of swallowing it
                last_error = e
                print(f"  [Kimi] Network error at {base_url}: {type(e).__name__}: {str(e)[:120]}")
                continue

            if r.status_code == 401:
                try:
                    err = r.json().get("error", {}).get("message", "Invalid Authentication")
                except ValueError:
                    err = "Invalid Authentication"
                print(f"  [Kimi] 401 at URL {base_url}: {err}")
                if "exceeded current quota" in err.lower():
                    print("  [Kimi] -> Account has no balance/credits. Check billing at platform.moonshot.ai")
                elif "not active" in err.lower():
                    print("  [Kimi] -> Account suspended. Check platform.moonshot.ai")
                else:
                    print("  [Kimi] -> Incorrect API key or wrong platform (try the other URL)")
                last_error = KimiAPIError(401, "", err)
                continue  # Try next URL

            if r.status_code == 404:
                model_in_payload = payload.get("model", "")
                if model_in_payload in DEPRECATED_MODELS:
                    print(f"  [Kimi] 404: model '{model_in_payload}' was discontinued. Use kimi-k2.6 or newer.")
                else:
                    print(f"  [Kimi] 404 at URL {base_url}: {r.text[:200]}")
                raise _error_from_response(r)

            if r.status_code >= 400:
                # Keep Kimi's explanation: the resilience layer decides
                # from it whether a retry can help (rate limit) or the
                # fallback model should take over (quota).
                error = _error_from_response(r)
                print(f"  [Kimi] {error}"[:300])
                if error.fatal:
                    print("  [Kimi] -> Billing/quota problem, not a rate limit. "
                          "Check the balance at platform.moonshot.ai")
                raise error

            return r.json()
        raise last_error or RuntimeError("Kimi API: all URLs failed")

    def _kimi_once(self, messages, model=None, max_tokens=1000,
                   response_format=None, temperature=None,
                   tools=None, tool_choice=None):
        """One Kimi attempt. Retry/fallback policy is in model_resilience."""
        def extra(use_model):
            # Kimi models think by default, and reasoning tokens are spent
            # from the same max_tokens budget as the answer -- so the content
            # comes back empty or cut mid-string, surfacing as a
            # JSONDecodeError. This pipeline wants short structured output,
            # never a visible chain of thought, so thinking is disabled for
            # the whole family. The check used to read startswith("kimi-k2"),
            # which silently excluded every newer model. Measured
            # 2026-08-23: on kimi-k3, 8 of 9 scoring calls failed with empty
            # or truncated content for exactly this reason.
            if str(use_model).startswith("kimi-"):
                return {"thinking": {"type": "disabled"}}
            return {}

        payload = build_payload(model, messages, max_tokens, response_format,
                                temperature, tools, tool_choice, extra)
        try:
            data = self._post("/chat/completions", payload, timeout_sec=60)
        except KimiAPIError as e:
            raise ModelCallError("kimi", str(e), status=e.status,
                                kind=e.kind,
                                retry_after=e.retry_after) from e
        except requests.RequestException as e:
            raise ModelCallError(
                "kimi", f"network error: {type(e).__name__}",
                kind="transient") from e
        return parse_completion(data, model)

    def _try_model(self, model, messages, max_tokens, response_format,
                   temperature=None, tools=None, tool_choice=None):
        """Legacy single-attempt entry point, kept for existing callers and
        tests. New code goes through chat_completion and the resilience
        layer."""
        return self._kimi_once(messages, model=model, max_tokens=max_tokens,
                               response_format=response_format,
                               temperature=temperature, tools=tools,
                               tool_choice=tool_choice)

    def chat_completion(self, messages, model=None, max_tokens=1000,
                        response_format=None, temperature=None,
                        tools=None, tool_choice=None):
        """Full chat completion through the Kimi resilience layer.
        Returns {'content', 'tool_calls', 'usage', 'model', 'provider'}."""
        return self.resilience.chat_completion(
            messages, model=model, max_tokens=max_tokens,
            response_format=response_format, temperature=temperature,
            tools=tools, tool_choice=tool_choice)

    def chat(self, messages, model=None, max_tokens=1000, response_format=None, temperature=None):
        # Thin wrapper kept for call_kimi()/call_kimi_json(): same signature,
        # same retry/backoff behavior, still returns just the content string.
        return self.chat_completion(messages, model=model, max_tokens=max_tokens,
                                    response_format=response_format,
                                    temperature=temperature)["content"]


def test_api_key():
    """Tests whether Kimi answers a simple call."""
    try:
        client = KimiClient()
        result = client.chat_completion(
            messages=[{"role": "user", "content": "Hi"}], max_tokens=10)
        print(f"[Kimi] API key OK ({result['model']}): "
              f"{(result['content'] or '')[:50]}...")
        return True
    except Exception as e:
        print(f"[Kimi] API key FAILED: {e}")
        return False


# Every call -- the single-shot json path AND the agent tool loop -- reaches
# Kimi through the resilience layer, whose on_success hook records it, so
# instrumenting it once covers both. Callers snapshot this rather than having
# their signature changed: the suite monkeypatches call_kimi_json with plain
# fakes, and a fake simply leaves the counters where they were, which reads
# as "nothing was spent". Single-threaded by assumption, like the rest of
# the pipeline.
SESSION_USAGE = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "model": ""}


def _record_usage(usage, model):
    SESSION_USAGE["calls"] += 1
    SESSION_USAGE["prompt_tokens"] += int(usage.get("prompt_tokens") or 0)
    SESSION_USAGE["completion_tokens"] += int(usage.get("completion_tokens") or 0)
    if model:
        SESSION_USAGE["model"] = str(model)


def usage_snapshot():
    """A copy of the counters as they stand now."""
    return dict(SESSION_USAGE)


def usage_since(before):
    """What was spent between `before` (an earlier snapshot) and now, priced
    if the model has a configured price. Returns None when nothing was spent,
    so a mocked or short-circuited evaluation records no usage block at all
    rather than a misleading row of zeros."""
    import pricing
    now = SESSION_USAGE
    calls = now["calls"] - (before or {}).get("calls", 0)
    if calls <= 0:
        return None
    pt = now["prompt_tokens"] - (before or {}).get("prompt_tokens", 0)
    ct = now["completion_tokens"] - (before or {}).get("completion_tokens", 0)
    model = now.get("model") or ""
    return {"model": model, "calls": calls,
            "prompt_tokens": pt, "completion_tokens": ct,
            "cost_usd": pricing.cost_usd(model, pt, ct)}


def call_kimi(prompt, system=None, max_tokens=4096, response_format=None, temperature=None):
    client = KimiClient()
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    return client.chat(messages, max_tokens=max_tokens, response_format=response_format, temperature=temperature)


def call_kimi_json(prompt, system=None, max_tokens=4096, temperature=None):
    import json as _json
    raw = call_kimi(prompt, system=system, max_tokens=max_tokens, response_format={"type": "json_object"}, temperature=temperature)
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) > 2:
            text = "\n".join(lines[1:-1]).strip()
        else:
            text = text.replace("```json", "").replace("```", "").strip()
    return _json.loads(text)
