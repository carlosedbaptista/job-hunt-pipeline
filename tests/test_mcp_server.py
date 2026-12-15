"""Read-only MCP server: protocol, closed tool set, validation, refusal.

All data is fictional. The subprocess test drives the real stdio
transport end to end; the rest call the session handler directly.
"""
import json
import os
import subprocess
import sys

import pytest

import mcp_server

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _session():
    server = mcp_server.McpServer()
    response = server.handle({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                   "clientInfo": {"name": "fictional-client",
                                  "version": "0"}}})
    assert response["result"]["protocolVersion"] == "2025-03-26"
    return server


def _call(server, name, arguments, request_id=2):
    return server.handle({
        "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
        "params": {"name": name, "arguments": arguments}})


def _payload(response):
    assert response["result"]["isError"] is False, response
    return response["result"]["structuredContent"]


def _write_history(tmp_path):
    history = tmp_path / "history"
    history.mkdir()
    records = [{
        "job": {"title": "AI Engineer", "company": "Fictional Robotics",
                "location": "Zurich", "url": "https://example.invalid/1"},
        "decision": "REVIEW", "score": 64,
        "agent_rationale": "Python LLM agents with tool calling and "
                           "retrieval; German requirement unclear.",
        "red_flags": ["language requirement unclear"],
        "evaluated_at": "2026-01-05T10:00:00Z",
    }, {
        "job": {"title": "Backend Engineer", "company": "Invented Bank",
                "location": "Bern", "url": "https://example.invalid/2"},
        "decision": "SKIP", "score": 31,
        "agent_rationale": "Mandatory fluent German and a central Rust "
                           "stack the profile does not declare.",
        "red_flags": ["fluent German", "Rust"],
        "evaluated_at": "2026-01-06T10:00:00Z",
    }]
    (history / "evaluations_2026-01.json").write_text(
        json.dumps(records), encoding="utf-8")
    return history


# -- protocol ---------------------------------------------------------------

def test_initialize_echoes_supported_and_negotiates_unknown_version():
    server = mcp_server.McpServer()
    response = server.handle({"jsonrpc": "2.0", "id": "a",
                              "method": "initialize",
                              "params": {"protocolVersion": "1999-01-01"}})
    assert response["id"] == "a"
    assert response["result"]["protocolVersion"] == "2025-03-26"
    assert response["result"]["capabilities"] == {
        "tools": {"listChanged": False}}
    assert response["result"]["serverInfo"]["name"] == "job-hunt-pipeline"


def test_tools_call_before_initialize_is_refused():
    server = mcp_server.McpServer()
    response = _call(server, "claims_matrix", {})
    assert response["error"]["code"] == mcp_server.NOT_INITIALIZED


def test_notification_is_never_answered_and_ping_works():
    server = _session()
    assert server.handle({"jsonrpc": "2.0",
                          "method": "notifications/initialized"}) is None
    assert server.handle({"jsonrpc": "2.0", "id": 9,
                          "method": "ping"})["result"] == {}


def test_unknown_method_and_malformed_message_are_structured_errors():
    server = _session()
    response = server.handle({"jsonrpc": "2.0", "id": 3,
                              "method": "resources/list"})
    assert response["error"]["code"] == mcp_server.METHOD_NOT_FOUND
    response = server.handle({"id": 4, "method": "tools/list"})
    assert response["error"]["code"] == mcp_server.INVALID_REQUEST


def test_tools_list_is_closed_read_only_and_schema_bound():
    server = _session()
    response = server.handle({"jsonrpc": "2.0", "id": 5,
                              "method": "tools/list"})
    tools = response["result"]["tools"]
    assert [t["name"] for t in tools] == [
        "search_past_evaluations", "calibration_caps", "shadow_report",
        "claims_matrix"]
    for tool in tools:
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["annotations"]["destructiveHint"] is False
        assert tool["inputSchema"]["additionalProperties"] is False
        assert "handler" not in tool


def test_unknown_tool_is_invalid_params_with_available_list():
    response = _call(_session(), "apply_to_job", {})
    assert response["error"]["code"] == mcp_server.INVALID_PARAMS
    assert "claims_matrix" in response["error"]["data"]["available"]


# -- tools ------------------------------------------------------------------

def test_search_refuses_weak_evidence(tmp_path, monkeypatch):
    monkeypatch.setenv("JOB_HUNT_HISTORY_DIR", str(_write_history(tmp_path)))
    payload = _payload(_call(_session(), "search_past_evaluations",
                             {"query": "underwater basket weaving"}))
    assert payload == {"refused": True, "reason": "insufficient evidence",
                       "hits": []}


def test_search_returns_grounded_hits_without_urls(tmp_path, monkeypatch):
    monkeypatch.setenv("JOB_HUNT_HISTORY_DIR", str(_write_history(tmp_path)))
    monkeypatch.setattr("history_rag.MIN_RETRIEVAL_SCORE", 0.1)
    payload = _payload(_call(_session(), "search_past_evaluations",
                             {"query": "Python LLM agents retrieval",
                              "k": 2}))
    assert payload["refused"] is False
    assert payload["hits"][0]["company"] == "Fictional Robotics"
    assert payload["hits"][0]["decision"] == "REVIEW"
    assert "url" not in payload["hits"][0]


def test_search_without_history_dir_refuses_instead_of_inventing(
        tmp_path, monkeypatch):
    monkeypatch.setenv("JOB_HUNT_HISTORY_DIR", str(tmp_path / "missing"))
    payload = _payload(_call(_session(), "search_past_evaluations",
                             {"query": "AI engineer"}))
    assert payload["refused"] is True and payload["hits"] == []


def test_calibration_caps_fluent_german_caps_below_review():
    payload = _payload(_call(_session(), "calibration_caps", {
        "score": 96,
        "description": "AI Engineer\nRequirements: fluent German is "
                       "mandatory. Python and LLM APIs.",
        "skills": ["Python"]}))
    assert payload["input_score"] == 96
    assert payload["capped_score"] < 70
    assert any("hard language" in cap for cap in payload["caps"])


def test_calibration_caps_clean_posting_keeps_score():
    payload = _payload(_call(_session(), "calibration_caps", {
        "score": 82,
        "description": "AI Engineer\nPython, LLM APIs, GitHub Actions. "
                       "English working language.",
        "skills": ["Python", "LLM APIs"]}))
    assert payload["capped_score"] == 82
    assert payload["caps"] == []


def test_shadow_report_is_metadata_only(tmp_path, monkeypatch):
    monkeypatch.setenv("PRIVATE_STORAGE_DIR", str(tmp_path / "storage"))
    payload = _payload(_call(_session(), "shadow_report", {}))
    assert payload["predictions"] == 0
    assert payload["labelled"] == 0
    assert payload["ready_for_review"] is False
    assert payload["min_labelled"] == 30


def test_claims_matrix_rows_have_evidence_and_limits():
    payload = _payload(_call(_session(), "claims_matrix", {}))
    assert payload["count"] == len(payload["claims"]) >= 15
    for row in payload["claims"]:
        assert row["claim"] and row["evidence"] and row["limit"]
    assert any("MCP" in row["claim"] for row in payload["claims"])


# -- validation -------------------------------------------------------------

@pytest.mark.parametrize("name,arguments", [
    ("search_past_evaluations", {}),
    ("search_past_evaluations", {"query": ""}),
    ("search_past_evaluations", {"query": "x", "k": 0}),
    ("search_past_evaluations", {"query": "x", "k": True}),
    ("search_past_evaluations", {"query": "x", "path": "/etc/passwd"}),
    ("calibration_caps", {"description": "role"}),
    ("calibration_caps", {"score": 101, "description": "role"}),
    ("calibration_caps", {"score": "90", "description": "role"}),
    ("calibration_caps", {"score": 90, "description": "role",
                          "skills": "Python"}),
    ("calibration_caps", {"score": 90, "description": "role",
                          "max_seniority": "wizard"}),
    ("shadow_report", {"namespace": "approvals"}),
    ("claims_matrix", {"path": "../../etc/passwd"}),
])
def test_invalid_arguments_are_rejected_not_coerced(name, arguments):
    response = _call(_session(), name, arguments)
    assert response["error"]["code"] == mcp_server.INVALID_PARAMS
    assert response["error"]["data"]["tool"] == name


def test_tool_failure_is_structured_is_error_not_traceback(monkeypatch):
    monkeypatch.setenv("PRIVATE_STORAGE_DIR", ROOT)  # inside git: refused
    response = _call(_session(), "shadow_report", {})
    assert response["result"]["isError"] is True
    error = response["result"]["structuredContent"]["error"]
    assert error["code"] == "tool_error"
    assert "Traceback" not in json.dumps(response)


# -- end to end over stdio ----------------------------------------------------

def test_stdio_subprocess_end_to_end(tmp_path):
    history = _write_history(tmp_path)
    env = dict(os.environ, JOB_HUNT_HISTORY_DIR=str(history),
               PRIVATE_STORAGE_DIR=str(tmp_path / "storage"))
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                    "clientInfo": {"name": "fictional", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "search_past_evaluations",
                    "arguments": {"query": "zzzqqq nonsense"}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
         "params": {"name": "calibration_caps",
                    "arguments": {"score": 96,
                                  "description": "AI Engineer\nFluent "
                                                 "German required.",
                                  "skills": ["Python"]}}},
    ]
    stdin = "\n".join(json.dumps(m) for m in messages) + "\nnot json\n"
    proc = subprocess.run(
        [sys.executable, os.path.join(ROOT, "src", "mcp_server.py")],
        input=stdin, capture_output=True, text=True, cwd=tmp_path,
        env=env, timeout=60)
    assert proc.returncode == 0, proc.stderr
    responses = [json.loads(line) for line in proc.stdout.splitlines()]
    assert [r["id"] for r in responses] == [1, 2, 3, 4, None]
    assert responses[0]["result"]["protocolVersion"] == "2024-11-05"
    assert len(responses[1]["result"]["tools"]) == 4
    search = responses[2]["result"]["structuredContent"]
    assert search["refused"] is True and search["hits"] == []
    caps = responses[3]["result"]["structuredContent"]
    assert caps["capped_score"] < 70 and caps["caps"]
    assert responses[4]["error"]["code"] == mcp_server.PARSE_ERROR
