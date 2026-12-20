"""Regression tests for the Intelligence layer fixes (issues #1, #2, #3, #7, #8, #12).

Covers: memory.py importing through the shared loader; the chat stream's
tool-call loop (results persisted and fed back to the model); the tool bridge
matching the Kernel /api/do contract; the build-error regex ignoring
timestamps; activity_log persistence creating its own table; and fetch_health
never raising on a non-dict JSON body.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server import app  # noqa: E402
from modules.intelligence import routes as intel_routes  # noqa: E402
from modules.intelligence import tool_bridge as tb  # noqa: E402
from modules.intelligence import workflow as wf  # noqa: E402
from modules.intelligence.conversation import Message  # noqa: E402
from output_analyzer import analyze_structured  # noqa: E402


# ── #1: memory.py must use the shared loader (single class identities) ──────

def test_memory_module_shares_the_loader_schema_identity():
    pkg = ROOT / "modules" / "buddy-telemetry"
    added = str(pkg) not in sys.path
    if added:
        sys.path.insert(0, str(pkg))
    try:
        import _loader  # sibling loader

        spec = importlib.util.spec_from_file_location("memory_under_test", pkg / "memory.py")
        memory = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(memory)

        # Same class objects as the canonical schema module → isinstance works
        # across siblings and no duplicate class hierarchy is created.
        assert memory.MemoryCandidate is _loader.schema.MemoryCandidate
        assert memory.SourceRef is _loader.schema.SourceRef
        assert memory.MonitorEvent is _loader.MonitorEvent
    finally:
        if added:
            sys.path.remove(str(pkg))


# ── #2: tool results are persisted and fed back to the model ────────────────

TOOL_CALL_SSE = (
    'data: {"id":"c1","choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_abc",'
    '"function":{"name":"terminal_run","arguments":"{\\"command\\":\\"ls\\"}"}}]},"finish_reason":null}]}\n\n'
    'data: {"id":"c1","choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n\n'
    "data: [DONE]\n\n"
)
FINAL_SSE = (
    'data: {"id":"c2","choices":[{"delta":{"content":"The file exists."},"finish_reason":null}]}\n\n'
    'data: {"id":"c2","choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
    "data: [DONE]\n\n"
)


class _FakeBridge:
    def __init__(self) -> None:
        self.executed: list[dict] = []

    def get_tool_definitions(self, model: str = "") -> list[dict]:
        return [{"type": "function", "function": {"name": "terminal_run"}}]

    async def execute(self, session_id, tool_name, arguments, model=""):
        self.executed.append({"tool": tool_name, "args": arguments})
        return tb.BridgeResult(
            success=True, action="run", tool_name=tool_name,
            result="a.txt\nb.txt", distillation="a.txt\nb.txt", timing_ms=1.0,
        )


def test_chat_stream_runs_tools_then_feeds_results_back(monkeypatch):
    from fastapi.testclient import TestClient

    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.read()))
        body = TOOL_CALL_SSE if len(requests) == 1 else FINAL_SSE
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        intel_routes.httpx, "AsyncClient",
        lambda **kw: real_async_client(transport=httpx.MockTransport(handler), **kw),
    )
    monkeypatch.setattr(intel_routes, "_resolve_credentials", lambda provider=None: ("test-key", "http://llm.test"))
    fake = _FakeBridge()
    monkeypatch.setattr(intel_routes, "_bridge", fake)

    client = TestClient(app)
    sid = client.post("/api/intel/session", json={"title": "tool loop", "model": "glm-test"}).json()["session_id"]
    resp = client.post("/api/intel/chat/stream", json={"session_id": sid, "message": "list the files"})
    assert resp.status_code == 200
    text = resp.text
    for kind in ("tool_call", "tool_result", '"type": "token"', '"type": "complete"'):
        assert kind in text, text

    # The tool actually ran exactly once
    assert fake.executed == [{"tool": "terminal_run", "args": {"command": "ls"}}]

    # A follow-up completion was issued carrying the tool turn
    assert len(requests) == 2
    follow_up = requests[1]["messages"]
    assistant_tc = [m for m in follow_up if m["role"] == "assistant" and m.get("tool_calls")]
    tool_msgs = [m for m in follow_up if m["role"] == "tool"]
    assert assistant_tc and assistant_tc[0]["tool_calls"][0]["id"] == "call_abc"
    assert tool_msgs and tool_msgs[0]["tool_call_id"] == "call_abc"
    assert tool_msgs[0]["content"] == "a.txt\nb.txt"
    # And it is the last thing before the model's final answer
    assert follow_up[-1] == tool_msgs[0]

    # History on disk keeps the tool context for the next user turn
    replay = intel_routes._store.get_api_messages(sid)
    roles = [m["role"] for m in replay]
    assert roles == ["user", "assistant", "tool", "assistant"]
    assert replay[1]["tool_calls"][0]["function"]["name"] == "terminal_run"
    assert replay[2]["tool_call_id"] == "call_abc" and replay[2]["name"] == "terminal_run"
    assert replay[3]["content"] == "The file exists."


def test_api_message_replays_tool_turn_fields():
    m = Message(role="assistant", content="", metadata={"tool_calls": [{"id": "x", "type": "function", "function": {"name": "t", "arguments": "{}"}}]})
    assert m.to_api_message()["tool_calls"][0]["id"] == "x"
    t = Message(role="tool", content="out", metadata={"tool_call_id": "x", "name": "t"})
    api = t.to_api_message()
    assert api["tool_call_id"] == "x" and api["name"] == "t"
    plain = Message(role="user", content="hi").to_api_message()
    assert plain == {"role": "user", "content": "hi"}


# ── #7: bridge args/URL match the Kernel /api/do contract ───────────────────

@pytest.fixture
def bridge():
    from modules.intelligence.hook_engine import HookEngine

    return tb.ToolBridge(HookEngine())


def test_bridge_defaults_to_kernel_port():
    assert tb.ATERM_BASE == "http://localhost:11527"
    assert "9600" not in tb.ATERM_BASE


def test_bridge_run_sends_session_and_input(bridge):
    args = bridge._translate_args("run", {"id": "build", "command": "make"})
    assert args == {"action": "run", "session": "build", "input": "make"}


def test_bridge_read_sends_limit_not_lines(bridge):
    args = bridge._translate_args("read", {"id": "build", "lines": 50})
    assert args == {"action": "read", "session": "build", "limit": 50}


def test_bridge_create_keeps_command_and_directory(bridge):
    args = bridge._translate_args("create", {"command": "bash", "name": "build", "cwd": "/tmp"})
    assert args == {"action": "create", "command": "bash", "session": "build", "directory": "/tmp"}


def test_bridge_record_action_cannot_override_the_do_action(bridge):
    args = bridge._translate_args("record", {"id": "build", "action": "start"})
    assert args["action"] == "record"
    assert args["input"] == "start"


def test_bridge_batch_serialises_actions_as_json_input(bridge):
    args = bridge._translate_args("batch", {"id": "build", "actions": [{"action": "read"}]})
    assert args["action"] == "batch"
    assert json.loads(args["input"]) == [{"action": "read"}]


def test_bridge_list_has_no_session(bridge):
    assert bridge._translate_args("list", {}) == {"action": "list"}


def test_bridge_uses_name_when_id_missing(bridge):
    args = bridge._translate_args("stop", {"name": "build"})
    assert args == {"action": "stop", "session": "build"}


# ── #8: build-error regex must not parse timestamps ─────────────────────────

def test_timestamped_log_line_is_not_a_build_error():
    result = analyze_structured("12:34:56 worker started\n$ ", True, 0, 10)
    assert result["errors"] == []
    assert result["state"] == "ready"


def test_real_compiler_errors_are_still_detected():
    result = analyze_structured("main.c:12: fatal error: foo.h: No such file\n", True, 0, 10)
    assert result["errors"] == [{"file": "main.c", "line": 12, "message": "fatal error: foo.h: No such file"}]
    assert result["state"] == "error"
    lint = analyze_structured("src/app.py:42:5: error: Undefined name 'x'\n", True, 0, 10)
    assert lint["errors"][0]["file"] == "src/app.py" and lint["errors"][0]["line"] == 42
    make = analyze_structured("Makefile:4: *** missing separator.  Stop.\n", True, 0, 10)
    assert make["errors"][0]["file"] == "Makefile" and make["errors"][0]["line"] == 4


def test_old_error_no_longer_pins_a_recovered_session():
    scrollback = 'Traceback (most recent call last):\n  File "auth.py", line 42, in login\nTypeError: bad\n' + ("ok\n" * 100) + "$ "
    result = analyze_structured(scrollback, True, 0, 10)
    assert result["errors"], "old error stays reported"
    assert result["state"] == "ready"


# ── #12: activity_log table is created before use ───────────────────────────

def test_activity_roundtrip_creates_its_table(tmp_path, monkeypatch):
    monkeypatch.setattr(wf, "_ACT_DB_DIR", tmp_path)
    monkeypatch.setattr(wf, "_ACT_DB_PATH", tmp_path / "intelligence.db")
    assert not (tmp_path / "intelligence.db").exists()
    wf._persist_activity("task-1", "sess-1", "entry-1", "t", "hello", wf.ActivityType.INFO.value, {"k": 1})
    rows = wf.load_activities("task-1")
    assert len(rows) == 1
    assert rows[0]["message"] == "hello" and rows[0]["meta"] == {"k": 1}
    assert wf.load_activities("task-other") == []


# ── #3: fetch_health never raises on a non-dict JSON body ───────────────────

@pytest.mark.parametrize("body,expected", [(["ok"], False), ("ok", False), (None, False), ({"status": "ok"}, True), ({"status": "down"}, False)])
def test_fetch_health_tolerates_any_json_shape(monkeypatch, body, expected):
    pkg = ROOT / "modules" / "buddy-telemetry"
    if str(pkg) not in sys.path:
        sys.path.insert(0, str(pkg))
    import adapter

    monkeypatch.setattr(adapter, "_http_get", lambda url, timeout: (body, 0.01))
    assert adapter.fetch_health() is expected
