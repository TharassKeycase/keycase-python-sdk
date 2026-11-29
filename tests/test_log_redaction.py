"""Secrets must never appear in log output."""

import json
import logging
from unittest.mock import MagicMock

import pytest

from keycase_agent.decorators import (
    input_param,
    keyword,
    keyword_registry,
    output_param,
)
from keycase_agent.execution_manager import ExecutionManager
from keycase_agent.utils import event_sender
from keycase_agent.utils.redact import REDACTED, redact, redact_text, redact_values

SECRETS = ("Welcome1", "tok_live_123", "4321", "s3ss10n", "agent-access-token")


def test_redact_hides_sensitive_keys_and_parameter_values():
    packet = {
        "event": "AGENT_AUTH_REQUEST",
        "payload": {"accessToken": "agent-access-token", "agentId": 7},
    }
    assert redact(packet) == {
        "event": "AGENT_AUTH_REQUEST",
        "payload": {"accessToken": REDACTED, "agentId": 7},
    }

    params = [
        {"id": 1, "name": "username", "value": "dev_user"},
        {"id": 2, "name": "password", "value": "Welcome1"},
        {"id": 3, "name": "code", "value": "4321", "sensitive": True},
        {"id": 4, "name": "empty_password", "value": ""},
    ]
    assert [p["value"] for p in redact(params)] == ["dev_user", REDACTED, REDACTED, ""]
    assert params[1]["value"] == "Welcome1"  # input untouched


def test_redact_text_and_values():
    assert "agent-access-token" not in redact_text(
        json.dumps({"payload": {"accessToken": "agent-access-token"}})
    )
    assert redact_text("not json at all") == "<15 characters, not JSON>"
    assert redact_values({"email": "a@b.c", "password": "x", "pin": "1"}, {"pin"}) == {
        "email": "a@b.c",
        "password": REDACTED,
        "pin": REDACTED,
    }


def test_immediate_events_do_not_log_the_access_token(caplog, monkeypatch):
    monkeypatch.setattr(event_sender, "_ws", MagicMock())
    with caplog.at_level(logging.DEBUG, logger="keycase_agent"):
        event_sender.send_event(
            "AGENT_AUTH_REQUEST",
            {"accessToken": "agent-access-token", "agentId": 7},
            immediate=True,
        )
    assert "agent-access-token" not in caplog.text
    assert "AGENT_AUTH_REQUEST" in caplog.text


@pytest.fixture
def registry():
    names = []
    yield names
    for name in names:
        keyword_registry.keywords.pop(name, None)


def test_execution_logs_and_reports_hide_secrets(registry, caplog):
    registry.extend(["LR Get Token", "LR Call Api"])

    @keyword("LR Get Token")
    @input_param("username")
    @input_param("password")
    @input_param("code")
    @output_param("token")
    def get_token(username, password, code):
        return {"token": "tok_live_123"}

    @keyword("LR Call Api")
    @input_param("header")  # harmless name, but fed by the sensitive "token" output
    @output_param("session", sensitive=True)
    def call_api(header):
        return {"session": "s3ss10n"}

    def param(pid, name, value=None, direction="input", **extra):
        return {
            "id": pid,
            "name": name,
            "direction": direction,
            "type": "string",
            "isMandatory": False,
            "value": value,
            **extra,
        }

    plan = {
        "keywordInstances": [
            {
                "id": 1,
                "name": "login",
                "keywordId": 1,
                "keywordName": "LR Get Token",
                "params": [
                    param(11, "username", "dev_user"),
                    param(12, "password", "Welcome1"),
                    param(13, "code", "4321", sensitive=True),
                    param(14, "token", direction="output"),
                ],
            },
            {
                "id": 2,
                "name": "api",
                "keywordId": 2,
                "keywordName": "LR Call Api",
                "params": [
                    param(21, "header"),
                    param(22, "session", direction="output"),
                ],
            },
        ],
        "flows": [
            {
                "id": 7,
                "flowId": 7,
                "name": "f",
                "runMode": "CONTINUE_ON_FAILURE",
                "steps": [
                    {"id": 1, "instanceId": 1, "sequenceOrder": 0},
                    {"id": 2, "instanceId": 2, "sequenceOrder": 1},
                ],
                "connections": [
                    {
                        "id": 1,
                        "fromStepId": 1,
                        "toStepId": 2,
                        "fromParamId": 14,
                        "toParamId": 21,
                    }
                ],
            }
        ],
    }
    with caplog.at_level(logging.DEBUG, logger="keycase_agent"):
        out = ExecutionManager(mode="local", attachments_dir=None).execute_local(
            plan, run_id="r"
        )

    flow = out["result"]["flowResults"][0]
    assert flow["status"] == "PASSED"
    for secret in SECRETS:
        assert secret not in caplog.text, f"{secret!r} appeared in the logs"
        assert secret not in json.dumps(
            flow
        ), f"{secret!r} appeared in the reported result"
    assert "dev_user" in caplog.text  # ordinary values are still logged
    # the connected token arrives in "header", which is therefore hidden as well
    assert flow["stepResults"][1]["inputs"] == [{"name": "header", "masked": True}]
