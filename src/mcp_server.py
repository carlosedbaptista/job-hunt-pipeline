"""Read-only MCP server over the pipeline, stdio transport, no dependencies.

Exposes a closed set of four read-only tools to any Model Context Protocol
client (Claude Code, Claude Desktop, an IDE) so the pipeline's own evidence
can be queried from an agent session without giving that session write,
send, apply or approval power:

* ``search_past_evaluations`` -- BM25 RAG over past evaluations with the
  same weak-evidence refusal as the decision agent (``agents/history_rag``).
* ``calibration_caps`` -- the deterministic score ceilings
  (``agents/job_evaluator.apply_calibration_caps``) for a posting text.
* ``shadow_report`` -- shadow-mode prediction-versus-human metadata
  (``src/shadow_mode``); counts and labels only, never posting text.
* ``claims_matrix`` -- the claim/evidence/test/limit rows of
  ``docs/CLAIMS.md``, parsed, so a client can check what may be claimed.

Least privilege by construction: there is no tool that writes, sends,
approves, applies or reads the candidate profile/facts. Arguments are
validated strictly (unknown keys, wrong types and out-of-range values are
rejected, never coerced), and every failure is a structured JSON-RPC or
tool error, never a traceback on stdout. Stdout carries protocol messages
only; diagnostics go to stderr.

Transport is newline-delimited JSON-RPC 2.0 on stdio, per the MCP stdio
specification. Protocol versions 2025-03-26 and 2024-11-05 are supported;
the client's version is echoed when supported. Run it with:

    python3 src/mcp_server.py

History location: ``JOB_HUNT_HISTORY_DIR`` (default ``data/history``
relative to the working directory, matching ``agents/history_rag``). In
the public release that directory does not exist, so search refuses with
insufficient evidence instead of inventing. Point it at a private copy's
history only from a local, trusted client: results contain company,
title, score and decision metadata from that history. Shadow records are
read from private storage (``PRIVATE_STORAGE_DIR``), which refuses roots
inside a git worktree.
"""
import json
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _d in (os.path.join(_ROOT, "src"), os.path.join(_ROOT, "agents")):
    if _d not in sys.path:
        sys.path.insert(0, _d)

SERVER_NAME = "job-hunt-pipeline"
SERVER_VERSION = "1.0.0"
SUPPORTED_PROTOCOLS = ("2025-03-26", "2024-11-05")
LATEST_PROTOCOL = SUPPORTED_PROTOCOLS[0]

# JSON-RPC error codes (plus MCP's server-not-initialized).
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
NOT_INITIALIZED = -32002


class ToolInputError(ValueError):
    """Caller supplied invalid tool arguments; maps to INVALID_PARAMS."""


def _reject_unknown(args, allowed):
    unknown = sorted(set(args) - set(allowed))
    if unknown:
        raise ToolInputError(f"unknown argument(s): {', '.join(unknown)}")


def _string(args, key, *, required=False, max_len=500, default=None):
    value = args.get(key, default)
    if value is None:
        if required:
            raise ToolInputError(f"{key} is required")
        return None
    if not isinstance(value, str) or not value.strip():
        raise ToolInputError(f"{key} must be a non-empty string")
    if len(value) > max_len:
        raise ToolInputError(f"{key} exceeds {max_len} characters")
    return value


def _integer(args, key, *, minimum, maximum, default):
    value = args.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolInputError(f"{key} must be an integer")
    if not minimum <= value <= maximum:
        raise ToolInputError(f"{key} must be between {minimum} and {maximum}")
    return value


def _string_list(args, key, *, max_items=50, max_len=80):
    value = args.get(key, [])
    if not isinstance(value, list) or len(value) > max_items:
        raise ToolInputError(f"{key} must be a list of at most {max_items} strings")
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item) > max_len:
            raise ToolInputError(f"{key} entries must be non-empty strings "
                                 f"of at most {max_len} characters")
    return value


def tool_search_past_evaluations(args):
    _reject_unknown(args, ("query", "k"))
    query = _string(args, "query", required=True, max_len=500)
    k = _integer(args, "k", minimum=1, maximum=10, default=5)
    import history_rag
    history_dir = os.environ.get("JOB_HUNT_HISTORY_DIR") or history_rag.HISTORY_DIR
    result = history_rag.retrieve_grounded(query, k=k, history_dir=history_dir)
    if result["refused"]:
        return {"refused": True, "reason": result["reason"], "hits": []}
    hits = []
    for score, doc in result["hits"]:
        meta = doc.get("meta", {})
        hits.append({
            "retrieval_score": round(score, 3),
            "company": meta.get("company", ""),
            "title": meta.get("title", ""),
            "score": meta.get("score"),
            "decision": meta.get("decision", ""),
            "evaluated_at": str(meta.get("evaluated_at", ""))[:10],
            "snippet": doc.get("text", "")[:600],
        })
    return {"refused": False, "hits": hits}


def tool_calibration_caps(args):
    _reject_unknown(args, ("score", "description", "skills",
                           "years_experience", "max_seniority"))
    if "score" not in args:
        raise ToolInputError("score is required")
    score = _integer(args, "score", minimum=0, maximum=100, default=0)
    description = _string(args, "description", required=True, max_len=20000)
    skills = _string_list(args, "skills")
    profile = {"skills": {"technical": skills}}
    if "years_experience" in args:
        profile["years_experience"] = _integer(
            args, "years_experience", minimum=0, maximum=60, default=0)
    if "max_seniority" in args:
        level = _string(args, "max_seniority", max_len=20).lower()
        if level not in ("intern", "junior", "mid", "associate", "senior",
                         "lead", "staff", "principal", "head", "director"):
            raise ToolInputError("max_seniority is not a known level")
        profile["max_seniority"] = level
    import job_evaluator
    capped, caps = job_evaluator.apply_calibration_caps(
        score, description, profile=profile)
    return {"input_score": score, "capped_score": capped, "caps": caps}


def tool_shadow_report(args):
    _reject_unknown(args, ())
    import shadow_mode
    from private_storage import PrivateStorage
    return shadow_mode.report(PrivateStorage())


def tool_claims_matrix(args):
    _reject_unknown(args, ())
    path = os.path.join(_ROOT, "docs", "CLAIMS.md")
    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line.startswith("|") or line.startswith("|---"):
                continue
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) != 4 or cells[0] == "Claim":
                continue
            rows.append({"claim": cells[0], "evidence": cells[1],
                         "test_or_eval": cells[2], "limit": cells[3]})
    return {"claims": rows, "count": len(rows)}


TOOLS = [
    {
        "name": "search_past_evaluations",
        "description": "BM25 search over past job evaluations. Refuses "
                       "(refused=true, no hits) when evidence is weak "
                       "instead of returning invented matches.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": 500},
                "k": {"type": "integer", "minimum": 1, "maximum": 10,
                      "default": 5},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": tool_search_past_evaluations,
    },
    {
        "name": "calibration_caps",
        "description": "Apply the pipeline's deterministic score ceilings "
                       "(hard language, mandatory degree, missing central "
                       "stack, years, seniority) to a model score for a "
                       "posting text. Pure function; reads no profile.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "score": {"type": "integer", "minimum": 0, "maximum": 100},
                "description": {"type": "string", "minLength": 1,
                                "maxLength": 20000},
                "skills": {"type": "array", "items": {"type": "string"},
                           "maxItems": 50},
                "years_experience": {"type": "integer", "minimum": 0,
                                     "maximum": 60},
                "max_seniority": {"type": "string"},
            },
            "required": ["score", "description"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": tool_calibration_caps,
    },
    {
        "name": "shadow_report",
        "description": "Shadow-mode precision metadata: prediction versus "
                       "human decision counts, accuracy, false/missed "
                       "APPLY and readiness. Metadata only; no posting "
                       "text, titles or companies exist in these records.",
        "inputSchema": {"type": "object", "properties": {},
                        "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": tool_shadow_report,
    },
    {
        "name": "claims_matrix",
        "description": "The public claims matrix (docs/CLAIMS.md) as rows "
                       "of claim, evidence, test/eval and limit.",
        "inputSchema": {"type": "object", "properties": {},
                        "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
        "handler": tool_claims_matrix,
    },
]
_TOOLS_BY_NAME = {t["name"]: t for t in TOOLS}


def _result(request_id, result):
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id, code, message, data=None):
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


class McpServer:
    """One stdio session. ``handle`` takes one parsed message and returns
    one response dict, or None for notifications."""

    def __init__(self):
        self.initialized = False

    def handle(self, message):
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" \
                or not isinstance(message.get("method"), str):
            request_id = message.get("id") if isinstance(message, dict) else None
            return _error(request_id, INVALID_REQUEST, "Invalid Request")
        method = message["method"]
        request_id = message.get("id")
        params = message.get("params") or {}
        if not isinstance(params, dict):
            return _error(request_id, INVALID_PARAMS, "params must be an object")
        if request_id is None:  # notification: never answered
            return None
        if method == "initialize":
            return self._initialize(request_id, params)
        if method == "ping":
            return _result(request_id, {})
        if not self.initialized:
            return _error(request_id, NOT_INITIALIZED,
                          "Server not initialized; send initialize first")
        if method == "tools/list":
            tools = [{k: v for k, v in t.items() if k != "handler"}
                     for t in TOOLS]
            return _result(request_id, {"tools": tools})
        if method == "tools/call":
            return self._call_tool(request_id, params)
        return _error(request_id, METHOD_NOT_FOUND,
                      f"Method not found: {method}")

    def _initialize(self, request_id, params):
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOLS \
            else LATEST_PROTOCOL
        self.initialized = True
        return _result(request_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": "Read-only evidence tools over the job-hunt "
                            "pipeline. Nothing here writes, sends, "
                            "approves or applies.",
        })

    def _call_tool(self, request_id, params):
        name = params.get("name")
        tool = _TOOLS_BY_NAME.get(name) if isinstance(name, str) else None
        if tool is None:
            return _error(request_id, INVALID_PARAMS,
                          f"Unknown tool: {name!r}",
                          data={"available": sorted(_TOOLS_BY_NAME)})
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return _error(request_id, INVALID_PARAMS,
                          "arguments must be an object")
        try:
            payload = tool["handler"](args)
        except ToolInputError as e:
            return _error(request_id, INVALID_PARAMS, str(e),
                          data={"tool": name})
        except Exception as e:  # tool failure: structured, never a traceback
            payload = {"error": {"code": "tool_error",
                                 "message": f"{type(e).__name__}: {e}"}}
            return _result(request_id, {
                "content": [{"type": "text",
                             "text": json.dumps(payload, ensure_ascii=False)}],
                "structuredContent": payload,
                "isError": True,
            })
        return _result(request_id, {
            "content": [{"type": "text",
                         "text": json.dumps(payload, ensure_ascii=False)}],
            "structuredContent": payload,
            "isError": False,
        })


def serve(stdin=None, stdout=None):
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    server = McpServer()
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            response = _error(None, PARSE_ERROR, "Parse error")
        else:
            try:
                response = server.handle(message)
            except Exception as e:  # last-resort guard: stdout stays protocol
                print(f"mcp_server: {type(e).__name__}: {e}", file=sys.stderr)
                request_id = message.get("id") if isinstance(message, dict) \
                    else None
                response = _error(request_id, INTERNAL_ERROR, "Internal error")
        if response is not None:
            stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            stdout.flush()


if __name__ == "__main__":
    serve()
