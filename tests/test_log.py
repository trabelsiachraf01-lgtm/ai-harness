import json
import logging

import httpx
import pytest

from harness import log
from harness.permissions import Decision, Permissions, Request
from harness.runner import LLMError
from harness.tools import ToolRegistry
from tests.test_runner import Echo, call, completed, message, reply, runner, sse


@pytest.fixture
def logs(tmp_path):
    """Logs go to a temp dir for the test; returns a function that reads them back."""
    handler = log.setup(tmp_path / "logs")
    token = log._context.set({})
    yield lambda: [json.loads(line) for line in (tmp_path / "logs" / "harness.log").read_text().splitlines()]
    log._context.reset(token)
    logging.getLogger("harness").removeHandler(handler)
    handler.close()


def test_events_are_json_lines_with_context_and_no_secrets(logs):
    log.bind(session_id="s1", turn_id="t1")
    log.event("x", level=logging.WARNING, name="read", error="key sk-or-v1-abcdef1234567890 leaked",
              nested={"output": "y" * 2000})
    log.bind(turn_id=None)
    log.event("y")

    x, y = logs()
    assert x["event"] == "x" and x["level"] == "warning" and x["name"] == "read"
    assert x["session_id"] == "s1" and x["turn_id"] == "t1"
    assert "abcdef1234567890" not in x["error"] and "sk-or-v***" in x["error"]
    assert x["nested"]["output"].endswith("... [2000 chars]") and len(x["nested"]["output"]) < 600
    assert y["session_id"] == "s1" and "turn_id" not in y


def test_a_turn_logs_requests_responses_and_tools_under_one_turn_id(tmp_path, logs):
    done = completed([call()])
    done["response"]["id"] = "gen-123"
    r = runner(tmp_path, [sse(done), reply("ok"), reply("ok2")], tools=ToolRegistry([Echo()]))
    list(r.chat("hi"))
    list(r.chat("again"))

    entries = logs()
    first = [e for e in entries if e["turn_id"] == entries[0]["turn_id"]]
    assert [e["event"] for e in first] == ["turn_start", "request", "response", "tool_end", "request", "response", "turn_end"]
    assert first[2]["response_id"] == "gen-123" and first[2]["usage"]["input_tokens"] == 7
    assert first[3]["name"] == "echo" and first[3]["ok"] is True
    assert {e["session_id"] for e in entries} == {r.session.id}
    assert len({e["turn_id"] for e in entries}) == 2


def test_a_failed_turn_is_logged_as_an_error(tmp_path, logs):
    r = runner(tmp_path, [httpx.Response(400, text="bad request")])
    with pytest.raises(LLMError):
        list(r.chat("hi"))

    failed = logs()[-1]
    assert failed["event"] == "turn_failed" and failed["level"] == "error"
    assert failed["reason"] == "LLMError" and "HTTP 400" in failed["error"]


def test_permission_decisions_are_logged_with_the_rule_that_decided(logs):
    answers = [Decision(True, remember="session"), Decision(False, reason="no")]
    p = Permissions(lambda request: answers.pop(0))
    p.check(Request("edit", "sed", "sed -i ..."))
    p.check(Request("edit", "sed", "sed -i ..."))  # remembered: the approver is not asked
    p.check(Request("write", "tee", "tee x"))

    asked, remembered, denied = logs()
    assert asked["allow"] is True and asked["source"] == "session"
    assert remembered["source"] == "session" and remembered["rule"] == "edit:sed"
    assert denied["allow"] is False and denied["reason"] == "no"
