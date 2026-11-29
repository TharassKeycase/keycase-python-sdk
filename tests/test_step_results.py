"""Tests for per-step results (status + duration) and old-server compatibility."""

import json
import time
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

import pytest

from keycase_agent.agent import KeycaseAgent
from keycase_agent.auth import AuthCredentials, AuthService
from keycase_agent.decorators import (
    OnStepFailure,
    keyword,
    keyword_registry,
    on_step_failure_hooks,
)
from keycase_agent.execution_manager import ExecutionManager
from keycase_agent.models.execution_result import FlowResult, StepStatus
from keycase_agent.utils.auth_helper import ApiResponse


@pytest.fixture
def registry():
    """Register keywords / hooks for one test and remove them afterwards."""
    names = []
    hooks_before = list(on_step_failure_hooks)
    yield names
    for name in names:
        keyword_registry.keywords.pop(name, None)
    on_step_failure_hooks[:] = hooks_before


def _run(keyword_names, run_mode="CONTINUE_ON_FAILURE"):
    """Run one flow whose steps call the given keywords; returns its flow result."""
    instances = [
        {
            "id": i + 1,
            "name": f"inst-{i}",
            "keywordId": i + 1,
            "keywordName": name,
            "params": [],
        }
        for i, name in enumerate(keyword_names)
    ]
    steps = [
        {
            "id": i + 1,
            "instanceId": i + 1,
            "sequenceOrder": i * 10,
        }  # orders need not be 0..n
        for i in range(len(keyword_names))
    ]
    plan = {
        "keywordInstances": instances,
        "flows": [
            {
                "id": 7,
                "flowId": 7,
                "name": "f",
                "runMode": run_mode,
                "steps": steps,
                "connections": [],
            }
        ],
    }
    manager = ExecutionManager(mode="local", attachments_dir=None)
    out = manager.execute_local(plan, run_id="r")
    return out["result"]["flowResults"][0]


def test_passing_flow_reports_each_step(registry):
    registry.extend(["SR Fast", "SR Slow"])

    @keyword("SR Fast")
    def fast():
        return {}

    @keyword("SR Slow")
    def slow():
        time.sleep(0.05)
        return {}

    flow = _run(["SR Fast", "SR Slow"])
    steps = flow["stepResults"]
    assert [(s["stepOrder"], s["status"]) for s in steps] == [
        (0, "PASSED"),
        (10, "PASSED"),
    ]
    assert steps[0]["durationMs"] >= 0
    assert steps[1]["durationMs"] >= 50


def test_failure_marks_later_steps_not_run(registry):
    registry.extend(["SR Ok", "SR Boom", "SR Never"])

    @keyword("SR Ok")
    def ok():
        return {}

    @keyword("SR Boom")
    def boom():
        raise AssertionError("nope")

    @keyword("SR Never")
    def never():  # pragma: no cover - must not run
        raise RuntimeError("should not run")

    # A slow failure hook must not be counted in the failed step's duration
    OnStepFailure(lambda failure: time.sleep(0.2))

    flow = _run(["SR Ok", "SR Boom", "SR Never"])
    steps = flow["stepResults"]
    assert [s["status"] for s in steps] == ["PASSED", "FAILED", "NOT_RUN"]
    assert steps[1]["durationMs"] < 150
    assert steps[2]["durationMs"] is None
    assert flow["failedOnStepId"] == 10


def test_missing_keyword_is_a_failed_step(registry):
    registry.append("SR First")

    @keyword("SR First")
    def first():
        return {}

    flow = _run(["SR First", "SR Not Registered", "SR First"])
    assert [s["status"] for s in flow["stepResults"]] == ["PASSED", "FAILED", "NOT_RUN"]


def test_skipped_flow_reports_skipped_steps(registry):
    registry.append("SR Any")

    @keyword("SR Any")
    def any_step():  # pragma: no cover - flow is skipped
        return {}

    flow = _run(["SR Any", "SR Any"], run_mode="skip")
    assert flow["status"] == "SKIPPED"
    assert [s["status"] for s in flow["stepResults"]] == ["SKIPPED", "SKIPPED"]
    assert all(s["durationMs"] is None for s in flow["stepResults"])


def test_flow_without_step_results_keeps_original_shape():
    result = FlowResult(1, "f").to_dict()
    assert "stepResults" not in result

    flow = FlowResult(1, "f")
    flow.add_step_result(0, StepStatus.PASSED, 12.345)
    assert flow.to_dict()["stepResults"] == [
        {"stepOrder": 0, "status": "PASSED", "durationMs": 12.3}
    ]


# ─── Sending results to older servers ────────────────────────────────────────


def _agent():
    config = {
        "HTTP_URL": "http://localhost:8080/api",
        "AGENT_TOKEN": "agt_test_token_123456789",
        "AGENT_NAME": "test-agent-01",
        "AGENT_VERSION": "1.0.0",
        "AGENT_CAPABILITIES": [],
        "AGENT_TAGS": [],
    }
    with patch.object(AuthService, "__init__", lambda self, **kwargs: None):
        agent = KeycaseAgent(config)
    agent.auth_service = Mock(spec=AuthService)
    agent.auth_service.get_token.return_value = "tok"
    agent.auth_service.authenticate.return_value = AuthCredentials(
        agent_id=1,
        organization_id=1,
        access_token="tok",
        refresh_token="r",
        session_id="s",
        ws_url="ws://x",
        token_expires_at=datetime.now() + timedelta(hours=1),
    )
    return agent


RESULT = {
    "runId": 1,
    "startDateTime": "a",
    "endDateTime": "b",
    "flowResults": [
        {
            "id": 7,
            "name": "f",
            "status": "PASSED",
            "stepResults": [{"stepOrder": 0, "status": "PASSED"}],
        }
    ],
}
SCHEMA_MISMATCH = ApiResponse(
    success=False,
    status_code=400,
    error_code=4002,
    error_message="Request body does not match the schema must NOT have additional properties",
)


@patch("keycase_agent.agent.auth_request_with_details")
def test_old_server_gets_result_without_step_results(send):
    send.side_effect = [SCHEMA_MISMATCH, ApiResponse(success=True, status_code=201)]

    _agent()._send_result(1, 1, json.loads(json.dumps(RESULT)))

    first, second = (c.kwargs["data"] for c in send.call_args_list)
    assert "stepResults" in first["flowResults"][0]
    assert "stepResults" not in second["flowResults"][0]
    assert second["flowResults"][0]["status"] == "PASSED"  # everything else kept
    assert send.call_count == 2


@patch("keycase_agent.agent.time.sleep")
@patch("keycase_agent.agent.auth_request_with_details")
def test_schema_error_without_step_results_is_not_retried_specially(
    send, _sleep, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)  # failed results are saved locally
    send.return_value = SCHEMA_MISMATCH
    plain = {**RESULT, "flowResults": [{"id": 7, "name": "f", "status": "PASSED"}]}

    _agent()._send_result(1, 1, plain)

    # only the normal retry loop: every attempt sends the same body
    bodies = [c.kwargs["data"] for c in send.call_args_list]
    assert all(b == plain for b in bodies)
