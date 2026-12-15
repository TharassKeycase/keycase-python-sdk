"""Stopping a run: after the current step, one result per flow, only the run in progress."""

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from keycase_agent import should_stop, stoppable_sleep
from keycase_agent.decorators import keyword, keyword_registry
from keycase_agent.event_handler import EventHandler
from keycase_agent.execution_manager import ExecutionManager
from keycase_agent.models.websocket_event_types import WebSocketEventType


@pytest.fixture
def registry():
    names = []
    yield names
    for name in names:
        keyword_registry.keywords.pop(name, None)


def _plan(flows):
    """flows: list of lists of keyword names, one list per flow."""
    names = sorted({n for flow in flows for n in flow})
    instances = [
        {"id": i + 1, "name": f"inst-{n}", "keywordId": i + 1, "keywordName": n, "params": []}
        for i, n in enumerate(names)
    ]
    ids = {n: i + 1 for i, n in enumerate(names)}
    plan_flows = []
    step_id = 0
    for f, flow in enumerate(flows):
        steps = []
        for order, name in enumerate(flow):
            step_id += 1
            steps.append({"id": step_id, "instanceId": ids[name], "sequenceOrder": order})
        plan_flows.append(
            {
                "id": f + 1,
                "flowId": f + 1,
                "name": f"flow {f + 1}",
                "runMode": "CONTINUE_ON_FAILURE",
                "steps": steps,
                "connections": [],
            }
        )
    return {"keywordInstances": instances, "flows": plan_flows}


def test_stop_finishes_the_step_and_reports_one_result_per_flow(registry):
    registry.extend(["ST Stop Here", "ST Next", "ST Other"])
    manager = ExecutionManager(mode="local", attachments_dir=None)
    seen = {}

    @keyword("ST Stop Here")
    def stop_here():
        manager.stop(wait=False)  # someone pressed Stop during this step
        seen["should_stop"] = should_stop()
        return {}

    @keyword("ST Next")
    def next_step():
        return {}

    @keyword("ST Other")
    def other():
        return {}

    plan = _plan([["ST Stop Here", "ST Next"], ["ST Other", "ST Other", "ST Other"]])
    flows = manager.execute_local(plan, run_id="r")["result"]["flowResults"]

    assert seen["should_stop"] is True
    assert len(flows) == 2  # not one per step
    first, second = flows
    assert first["status"] == "ABORTED"
    assert first["message"] == "Stopped after step 0"
    assert [(s["stepOrder"], s["status"]) for s in first["stepResults"]] == [
        (0, "PASSED"),
        (1, "NOT_RUN"),
    ]
    assert second["status"] == "ABORTED"
    assert second["message"] == "Not run: the run was stopped"
    assert {s["status"] for s in second["stepResults"]} == {"NOT_RUN"}
    # after the run, nothing is stopping anymore
    assert should_stop() is False
    assert manager.current_run_id is None


def test_stoppable_sleep_wakes_on_stop(registry):
    registry.append("ST Wait")
    manager = ExecutionManager(mode="local", attachments_dir=None)
    seen = {}

    @keyword("ST Wait")
    def wait():
        threading.Timer(0.05, lambda: manager.stop(wait=False)).start()
        started = time.monotonic()
        seen["woken"] = stoppable_sleep(5)
        seen["slept"] = time.monotonic() - started
        return {}

    manager.execute_local(_plan([["ST Wait"]]), run_id="r")
    assert seen["woken"] is True
    assert seen["slept"] < 2


def test_stoppable_sleep_outside_a_run_just_sleeps():
    assert stoppable_sleep(0.01) is False


def _handler(current_run_id="42", running=True):
    manager = Mock()
    manager.current_run_id = current_run_id
    manager.is_running.return_value = running
    manager.stop.side_effect = lambda run_id, wait=True: str(run_id) == current_run_id
    tracker = Mock()
    return EventHandler(manager, tracker, get_execution_plan=Mock()), manager, tracker


def _send(handler, event, payload):
    with patch("keycase_agent.event_handler.send_event") as send, patch(
        "keycase_agent.event_handler.busy_message"
    ) as busy, patch("keycase_agent.event_handler.accepted_execution") as accepted:
        handler.handle(json.dumps({"event": event, "payload": payload}))
    return send, busy, accepted


def test_stop_does_not_free_the_agent_or_wait():
    handler, manager, tracker = _handler()
    send, _, _ = _send(handler, WebSocketEventType.AGENT_STOP_EXECUTION_COMMAND.value, {"runId": 42})
    manager.stop.assert_called_once_with(42, wait=False)
    tracker.set_busy.assert_not_called()  # the run frees the agent when it really ends
    send.assert_called_once()


def test_stop_for_another_run_is_ignored():
    handler, manager, tracker = _handler(current_run_id="42")
    send, _, _ = _send(handler, WebSocketEventType.AGENT_STOP_EXECUTION_COMMAND.value, {"runId": 41})
    send.assert_not_called()
    tracker.set_busy.assert_not_called()


def test_new_run_refused_while_the_stopped_one_finishes():
    handler, manager, tracker = _handler(running=True)
    tracker.try_set_busy.return_value = True
    _, busy, accepted = _send(
        handler, WebSocketEventType.AGENT_EXECUTE_PLAN_COMMAND.value, {"runId": 43, "projectId": 1}
    )
    busy.assert_called_once()
    accepted.assert_not_called()
    manager.start_execution.assert_not_called()
