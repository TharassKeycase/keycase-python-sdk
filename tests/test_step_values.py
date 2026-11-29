"""Tests for step values: inputs/outputs reporting, value resolvers, report_value, masking."""

import json
from unittest.mock import patch

import pytest

from keycase_agent import ValueResolver, report_value
from keycase_agent.agent import _without_step_values
from keycase_agent.decorators import (
    OnStepFailure,
    input_param,
    keyword,
    keyword_registry,
    on_step_failure_hooks,
    output_param,
)
from keycase_agent.execution_manager import ExecutionManager
from keycase_agent.step_values import (
    MAX_VALUE_CHARS,
    looks_sensitive,
    to_step_value,
    value_resolvers,
)
from keycase_agent.utils.auth_helper import ApiResponse


@pytest.fixture
def registry():
    """Register keywords, resolvers and hooks for one test and remove them afterwards."""
    names = []
    resolvers_before = list(value_resolvers)
    hooks_before = list(on_step_failure_hooks)
    yield names
    for name in names:
        keyword_registry.keywords.pop(name, None)
    value_resolvers[:] = resolvers_before
    on_step_failure_hooks[:] = hooks_before


def _param(pid, name, value=None, direction="input", sensitive=None):
    p = {
        "id": pid,
        "name": name,
        "direction": direction,
        "type": "string",
        "isMandatory": False,
        "value": value,
    }
    if sensitive is not None:
        p["sensitive"] = sensitive
    return p


def _run(keyword_name, params):
    plan = {
        "keywordInstances": [
            {
                "id": 1,
                "name": "inst",
                "keywordId": 1,
                "keywordName": keyword_name,
                "params": params,
            }
        ],
        "flows": [
            {
                "id": 7,
                "flowId": 7,
                "name": "f",
                "runMode": "CONTINUE_ON_FAILURE",
                "steps": [{"id": 1, "instanceId": 1, "sequenceOrder": 0}],
                "connections": [],
            }
        ],
    }
    out = ExecutionManager(mode="local", attachments_dir=None).execute_local(
        plan, run_id="r"
    )
    return out["result"]["flowResults"][0]


def test_reports_inputs_and_outputs(registry):
    registry.append("SV Add Customer")

    @keyword("SV Add Customer")
    @input_param("email")
    @input_param("age")
    @output_param("customerId")
    def add_customer(email, age):
        return {"customerId": "C-10442"}

    flow = _run(
        "SV Add Customer",
        [
            _param(1, "email", "emma@example.com"),
            _param(2, "age", "34"),
            _param(3, "customerId", direction="output"),
        ],
    )
    step = flow["stepResults"][0]
    assert step["inputs"] == [
        {"name": "email", "value": "emma@example.com"},
        {"name": "age", "value": "34"},
    ]
    assert step["outputs"] == [{"name": "customerId", "value": "C-10442"}]


def test_value_resolvers_change_what_the_keyword_gets_and_what_is_reported(registry):
    registry.append("SV Resolve")
    received = {}

    @keyword("SV Resolve")
    @input_param("email")
    def resolve_kw(email):
        received["email"] = email
        return {}

    @ValueResolver
    def generated(inputs, step):
        assert step.keyword_name == "SV Resolve" and step.step_order == 0
        return {
            k: v.replace("{{$randomEmail}}", "emma.k3f9@example.com")
            for k, v in inputs.items()
        }

    @ValueResolver
    def upper(inputs):  # one-argument form, runs after the first
        return {k: v.upper() for k, v in inputs.items()}

    flow = _run("SV Resolve", [_param(1, "email", "{{$randomEmail}}")])
    assert received["email"] == "EMMA.K3F9@EXAMPLE.COM"
    assert flow["stepResults"][0]["inputs"] == [
        {"name": "email", "value": "EMMA.K3F9@EXAMPLE.COM"}
    ]


def test_resolver_error_fails_the_step_with_its_message(registry):
    registry.append("SV Bad Resolve")

    @keyword("SV Bad Resolve")
    @input_param("email")
    def bad(email):  # pragma: no cover - must not run
        return {}

    ValueResolver(
        lambda inputs: (_ for _ in ()).throw(
            ValueError("Unknown generated value {{$nope}}")
        )
    )
    flow = _run("SV Bad Resolve", [_param(1, "email", "{{$nope}}")])
    assert flow["status"] == "FAILED"
    assert "Unknown generated value" in flow["message"]


def test_sensitive_values_are_never_sent(registry):
    registry.append("SV Login")

    @keyword("SV Login")
    @input_param("username")
    @input_param("secretAnswer", sensitive=True)  # declared in the SDK
    @input_param("pin_code")
    @input_param("password")  # name looks sensitive
    def login(username, secretAnswer, pin_code, password):
        report_value("sessionCookie", "abc123")  # name looks sensitive
        report_value("otpUsed", "934211", sensitive=True)
        report_value("landingPage", "/dashboard")
        return {}

    flow = _run(
        "SV Login",
        [
            _param(1, "username", "dev_user"),
            _param(2, "secretAnswer", "blue"),
            _param(3, "pin_code", "4321", sensitive=True),  # marked by the server
            _param(4, "password", "Welcome1"),
        ],
    )
    step = flow["stepResults"][0]
    raw = json.dumps(step)
    for secret in ("blue", "4321", "Welcome1", "abc123", "934211"):
        assert secret not in raw
    assert step["inputs"] == [
        {"name": "username", "value": "dev_user"},
        {"name": "secretAnswer", "masked": True},
        {"name": "pin_code", "masked": True},
        {"name": "password", "masked": True},
    ]
    assert step["outputs"] == [
        {"name": "sessionCookie", "masked": True},
        {"name": "otpUsed", "masked": True},
        {"name": "landingPage", "value": "/dashboard"},
    ]


def test_failed_step_keeps_inputs_and_values_reported_by_hooks(registry):
    registry.append("SV Fails")

    @keyword("SV Fails")
    @input_param("name")
    def fails(name):
        report_value("orderNumber", "ORD-77")
        raise AssertionError("Save button not found")

    OnStepFailure(lambda failure: report_value("pageUrl", "https://app/customers/new"))

    flow = _run("SV Fails", [_param(1, "name", "Emma")])
    step = flow["stepResults"][0]
    assert step["status"] == "FAILED"
    assert step["inputs"] == [{"name": "name", "value": "Emma"}]
    assert step["outputs"] == [
        {"name": "orderNumber", "value": "ORD-77"},
        {"name": "pageUrl", "value": "https://app/customers/new"},
    ]


def test_non_json_and_long_values():
    class Page:
        def __str__(self):
            return "<Page url='https://app'>"

    assert to_step_value("page", Page()) == {
        "name": "page",
        "value": "<Page url='https://app'>",
    }
    assert to_step_value("data", {"a": [1, 2]}) == {
        "name": "data",
        "value": {"a": [1, 2]},
    }
    long = to_step_value("html", "x" * (MAX_VALUE_CHARS + 10))
    assert long["truncated"] is True and len(long["value"]) == MAX_VALUE_CHARS


@pytest.mark.parametrize(
    "name,expected",
    [
        ("password", True),
        ("userPassword", True),
        ("api_key", True),
        ("apiKey", True),
        ("authorization", True),
        ("pin", True),
        ("sessionId", True),
        ("accessToken", True),
        ("author", False),
        ("spin", False),
        ("email", False),
        ("username", False),
        ("city", False),
    ],
)
def test_looks_sensitive(name, expected):
    assert looks_sensitive(name) is expected


def test_report_value_outside_a_keyword_is_ignored():
    report_value("x", 1)  # no exception, nothing to report to


# ─── Older servers ───────────────────────────────────────────────────────────


RESULT = {
    "runId": 1,
    "startDateTime": "a",
    "endDateTime": "b",
    "flowResults": [
        {
            "id": 7,
            "name": "f",
            "status": "PASSED",
            "stepResults": [
                {
                    "stepOrder": 0,
                    "status": "PASSED",
                    "durationMs": 5.0,
                    "inputs": [{"name": "email", "value": "a@b.c"}],
                }
            ],
        }
    ],
}
SCHEMA_MISMATCH = ApiResponse(
    success=False, status_code=400, error_code=4002, error_message="schema"
)


def test_without_step_values_keeps_durations():
    smaller = _without_step_values(RESULT)
    assert smaller["flowResults"][0]["stepResults"] == [
        {"stepOrder": 0, "status": "PASSED", "durationMs": 5.0}
    ]
    assert "inputs" in RESULT["flowResults"][0]["stepResults"][0]  # original untouched


@patch("keycase_agent.agent.auth_request_with_details")
def test_server_with_durations_only_gets_durations(send):
    from tests.test_step_results import _agent

    send.side_effect = [SCHEMA_MISMATCH, ApiResponse(success=True, status_code=201)]
    _agent()._send_result(1, 1, json.loads(json.dumps(RESULT)))
    second = send.call_args_list[1].kwargs["data"]
    assert second["flowResults"][0]["stepResults"] == [
        {"stepOrder": 0, "status": "PASSED", "durationMs": 5.0}
    ]
    assert send.call_count == 2


@patch("keycase_agent.agent.auth_request_with_details")
def test_oldest_server_gets_no_step_results(send):
    from tests.test_step_results import _agent

    send.side_effect = [
        SCHEMA_MISMATCH,
        SCHEMA_MISMATCH,
        ApiResponse(success=True, status_code=201),
    ]
    _agent()._send_result(1, 1, json.loads(json.dumps(RESULT)))
    third = send.call_args_list[2].kwargs["data"]
    assert "stepResults" not in third["flowResults"][0]
    assert send.call_count == 3
