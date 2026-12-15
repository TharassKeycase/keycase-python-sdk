"""Status requests: runs are tracked under the id as text, whatever type the server sends."""
import json
import threading
from types import SimpleNamespace
from unittest.mock import patch

from keycase_agent.event_handler import EventHandler
from keycase_agent.models.websocket_event_types import WebSocketEventType
from keycase_agent.utils.event_sender import completed_execution


def _handler_with_run(run_id_key="42"):
    manager = SimpleNamespace(
        execution_tracker={
            run_id_key: {
                "startDateTime": "2026-01-01T10:00:00+00:00",
                "endDateTime": None,
                "flowResults": [{"id": 7, "status": "PASSED"}],
            }
        },
        execution_tracker_lock=threading.Lock(),
    )
    return EventHandler(manager, state_tracker=None, get_execution_plan=None)


def _request(handler, run_id):
    message = json.dumps(
        {
            "event": WebSocketEventType.AGENT_EXECUTION_STATUS_REQUEST.value,
            "payload": {"runId": run_id, "recipientId": "tab-1"},
        }
    )
    with patch("keycase_agent.event_handler.send_event") as send:
        handler.handle(message)
    return send


def test_answers_when_asked_with_a_number():
    send = _request(_handler_with_run(), 42)
    send.assert_called_once()
    event, payload, immediate = send.call_args[0]
    assert event == WebSocketEventType.AGENT_EXECUTION_STATUS_RESPONSE
    assert payload["runId"] == 42
    assert payload["recipientId"] == "tab-1"
    assert payload["flowResults"] == [{"id": 7, "status": "PASSED"}]
    assert immediate is True


def test_answers_when_asked_with_text():
    send = _request(_handler_with_run(), "42")
    send.assert_called_once()
    assert send.call_args[0][1]["runId"] == "42"


def test_stays_silent_for_an_unknown_run():
    send = _request(_handler_with_run(), 99)
    send.assert_not_called()


def test_completed_execution_forgets_the_run_by_its_text_id():
    tracker = {"42": {"flowResults": []}}
    with patch("keycase_agent.utils.event_sender.send_event"):
        completed_execution(WebSocketEventType.AGENT_EXECUTION_COMPLETED_NOTIFY, 42, tracker)
    assert tracker == {}
