"""The per-call audit log, observed at the MCP protocol boundary."""

from __future__ import annotations

import json
import threading

from bec_mcp_server.app import build_app
from bec_mcp_server.audit import MAX_ARGUMENT_CHARS, AuditLog
from bec_mcp_server.settings import Settings
from bec_mcp_server.tools import READ_ONLY_TOOL


def _lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _audited_app(tmp_path, **settings):
    path = tmp_path / "audit.jsonl"
    app = build_app(Settings(audit_log=path, **settings))

    @app.server.tool(description="Echo probe.", annotations=READ_ONLY_TOOL)
    async def echo(text: str = "", count: int = 1) -> dict:
        return {"text": text, "count": count}

    @app.server.tool(description="Unknown name probe.", annotations=READ_ONLY_TOOL)
    async def unknown() -> dict:
        def fail():
            raise LookupError("no device 'samz'")

        return await app.context.bec_call(fail)

    @app.server.tool(description="Bug probe.", annotations=READ_ONLY_TOOL)
    async def bug() -> dict:
        def fail():
            raise ZeroDivisionError("division by zero")

        return await app.context.bec_call(fail)

    return app, path


def test_every_tool_call_gets_one_line(tmp_path, call_tool):
    app, path = _audited_app(tmp_path)

    call_tool(app.server, "echo", {"text": "samx", "count": 2})
    call_tool(app.server, "mcp_status")
    app.audit_log.flush()

    first, second = _lines(path)
    assert first["tool"] == "echo"
    assert first["arguments"] == {"text": "samx", "count": 2}
    assert first["outcome"] == "ok"
    assert first["transport"] == "stdio"
    assert first["client"] == "mcp"
    assert first["duration_ms"] >= 0
    assert "error" not in first
    assert second["tool"] == "mcp_status"


def test_mistakes_a_model_makes_are_recorded(tmp_path, call_tool):
    # these never reach a tool function, which is why the log sits at the protocol boundary
    app, path = _audited_app(tmp_path)

    call_tool(app.server, "bec_devicez")
    call_tool(app.server, "echo", {"count": "many"})
    app.audit_log.flush()

    unknown, invalid = _lines(path)
    assert unknown["outcome"] == "error"
    assert "Unknown tool" in unknown["error"]
    assert invalid["outcome"] == "error"
    assert invalid["arguments"] == {"count": "many"}
    assert "count" in invalid["error"]


def test_anticipated_errors_and_crashes_are_told_apart(tmp_path, call_tool):
    app, path = _audited_app(tmp_path)

    call_tool(app.server, "unknown")
    call_tool(app.server, "bug")
    app.audit_log.flush()

    anticipated, crashed = _lines(path)
    assert "no device 'samz'" in anticipated["error"]
    assert "cause" not in anticipated
    # the agent saw only the generic text; the operator's log keeps the real cause
    assert "division by zero" not in crashed["error"]
    assert crashed["cause"] == "ZeroDivisionError: division by zero"
    assert app.context.runtime.calls_failed == 2


def test_oversized_arguments_are_cut(tmp_path, call_tool):
    app, path = _audited_app(tmp_path)

    call_tool(app.server, "echo", {"text": "x" * (MAX_ARGUMENT_CHARS * 2)})
    app.audit_log.flush()

    (line,) = _lines(path)
    assert set(line["arguments"]) == {"_truncated"}
    assert len(line["arguments"]["_truncated"]) <= MAX_ARGUMENT_CHARS + 3


def test_an_unwritable_log_disables_itself_without_failing_calls(tmp_path, call_tool):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("", encoding="utf-8")
    app = build_app(Settings(audit_log=blocker / "audit.jsonl"))

    first = call_tool(app.server, "mcp_status")
    app.audit_log.flush()
    second = call_tool(app.server, "mcp_status")

    assert not first.is_error and not second.is_error
    status = json.loads(second.content[0].text)
    assert status["data"]["audit_log"] == "failed"
    assert status["findings"] == [
        "Warning: The audit log could not be written, so tool calls are not recorded until the "
        "server restarts."
    ]


def test_log_rotates_at_its_size_limit(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path, max_bytes=200, backups=2)
    for index in range(12):
        log.record({"tool": "echo", "index": index, "pad": "x" * 40})
    log.close()

    assert path.exists()
    assert path.with_name("audit.jsonl.1").exists()
    assert path.with_name("audit.jsonl.2").exists()
    assert not path.with_name("audit.jsonl.3").exists()
    indices = [entry["index"] for entry in _lines(path)]
    assert indices[-1] == 11
    assert path.stat().st_size <= 200


def _numbers(path):
    return [line["n"] for line in _lines(path)]


def test_servers_that_share_a_log_rotate_it_once(tmp_path):
    # every stdio session runs a server of its own, all with the same default log
    path = tmp_path / "audit.jsonl"
    logs = [AuditLog(path, max_bytes=100) for _ in range(3)]
    for number in range(9):
        log = logs[number % 3]
        log.record({"n": number, "text": "x" * 10})  # three lines fit into 100 bytes
        log.flush()
    for log in logs:
        log.close()

    assert _numbers(path) == [6, 7, 8]
    assert _numbers(tmp_path / "audit.jsonl.1") == [3, 4, 5]
    assert _numbers(tmp_path / "audit.jsonl.2") == [0, 1, 2]


def test_the_log_goes_on_when_another_server_moves_the_file_first(tmp_path, monkeypatch):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path, max_bytes=100)
    rotate = log._rotate  # pylint: disable=protected-access

    def rotate_too_late():
        path.replace(tmp_path / "moved.jsonl")
        rotate()

    monkeypatch.setattr(log, "_rotate", rotate_too_late)
    for number in range(4):
        log.record({"n": number, "text": "x" * 10})  # three lines fit into 100 bytes
    log.close()

    assert log.enabled
    assert _numbers(tmp_path / "moved.jsonl") == [0, 1, 2]
    assert _numbers(path) == [3]


def test_a_full_log_is_rotated_by_the_first_line_of_the_next_server(tmp_path):
    path = tmp_path / "audit.jsonl"
    path.write_text('{"n": 0}\n' * 20, encoding="utf-8")

    log = AuditLog(path, max_bytes=100)
    log.record({"n": 1})
    log.close()

    assert _numbers(path) == [1]
    assert _numbers(tmp_path / "audit.jsonl.1") == [0] * 20


def test_record_never_blocks_on_the_writer(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    done = threading.Event()

    def burst():
        for index in range(1000):
            log.record({"index": index})
        done.set()

    thread = threading.Thread(target=burst)
    thread.start()
    assert done.wait(30)
    thread.join()
    log.close()
    assert len(_lines(tmp_path / "audit.jsonl")) == 1000
