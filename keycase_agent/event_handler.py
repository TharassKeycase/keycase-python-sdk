import json
import logging

from .models.websocket_event_types import WebSocketEventType
from .utils.event_sender import accepted_execution, busy_message, send_event

logger = logging.getLogger(__name__)


class EventHandler:
    def __init__(
        self,
        execution_manager,
        state_tracker,
        get_execution_plan,
        live_view=None,
        discovery_runner=None,
    ):
        self.execution_manager = execution_manager
        self.state_tracker = state_tracker
        self.get_execution_plan = get_execution_plan
        # LiveViewStreamer, or None when this agent has no screen to share
        self.live_view = live_view
        # DiscoveryRunner, or None when this agent cannot run AI discoveries
        self.discovery_runner = discovery_runner

    def handle(self, message):
        try:
            data = json.loads(message)
            event_type = data.get("event")
            payload = data.get("payload", {})

            logger.info(f"Received event: {event_type}")

            if event_type == WebSocketEventType.AGENT_EXECUTE_PLAN_COMMAND.value:
                self._handle_execute_plan(payload)

            elif event_type == WebSocketEventType.AGENT_STOP_EXECUTION_COMMAND.value:
                self._handle_stop_execution(payload)

            elif event_type == WebSocketEventType.AGENT_EXECUTION_STATUS_REQUEST.value:
                self._handle_status_request(payload)

            elif event_type == WebSocketEventType.AGENT_LIVE_VIEW_START.value:
                if self.live_view is None:
                    logger.warning(
                        "Live view requested but not available on this agent"
                    )
                else:
                    self.live_view.start(payload.get("sessionId"))

            elif event_type == WebSocketEventType.AGENT_LIVE_VIEW_STOP.value:
                if self.live_view is not None:
                    self.live_view.stop(payload.get("sessionId"))

            elif event_type == WebSocketEventType.AGENT_DISCOVERY_START.value:
                # never log the payload: it holds a token and the app's login
                if self.discovery_runner is None:
                    logger.warning(
                        "AI discovery requested but not available on this agent"
                    )
                else:
                    self.discovery_runner.start(payload)

            elif event_type == WebSocketEventType.AGENT_DISCOVERY_STOP.value:
                if self.discovery_runner is not None:
                    self.discovery_runner.stop(payload)

            elif event_type == WebSocketEventType.AUTH_SUCCESS_RESPONSE.value:
                logger.info("Authentication successful.")

            elif event_type == WebSocketEventType.AUTH_FAILURE_RESPONSE.value:
                logger.error("Authentication failed. Exiting." + str(payload))
                raise SystemExit(1)

            else:
                logger.warning(f"Unhandled event type: {event_type}")

        except Exception as e:
            logger.error(f"Error handling message: {e}")
            self.state_tracker.set_busy(False)

    def _handle_execute_plan(self, payload):
        run_id = payload.get("runId")
        project_id = payload.get("projectId")

        if not self.state_tracker.try_set_busy():
            logger.info("Agent is busy. Rejecting execute request.")
            busy_message(
                WebSocketEventType.AGENT_EXECUTION_DENIED_NOTIFY,
                run_id,
                "Agent is busy",
            )
            return

        # A stopped run may still be finishing its current step
        if self.execution_manager.is_running():
            # (stays busy: the finishing run marks the agent available when it ends)
            logger.info("Previous run still finishing. Rejecting execute request.")
            busy_message(
                WebSocketEventType.AGENT_EXECUTION_DENIED_NOTIFY,
                run_id,
                "Agent is busy",
            )
            return

        logger.info("Execution request accepted")
        accepted_execution(WebSocketEventType.AGENT_EXECUTION_ACCEPTED_NOTIFY, run_id)
        execution_plan_json = self.get_execution_plan(project_id, run_id)
        self.execution_manager.start_execution(project_id, run_id, execution_plan_json)

    def _handle_stop_execution(self, payload):
        run_id = payload.get("runId")
        logger.info(f"Stop requested for run_id {run_id}")
        # Only the run in progress, and without waiting: this thread must keep
        # receiving messages. The run stops after its current step, sends its result,
        # and marks the agent available itself.
        if not self.execution_manager.stop(run_id, wait=False):
            return
        send_event(
            WebSocketEventType.AGENT_EXECUTION_ABORTED_NOTIFY, {"runId": run_id}, True
        )

    def _handle_status_request(self, payload):
        run_id = payload.get("runId")
        recipient_id = payload.get("recipientId")
        tracker = self.execution_manager.execution_tracker
        # Runs are tracked under the id as text; the server may send a number or text
        key = str(run_id)

        with self.execution_manager.execution_tracker_lock:
            if key in tracker:
                status = {
                    "runId": run_id,
                    "recipientId": recipient_id,
                    "startDateTime": tracker[key]["startDateTime"],
                    "endDateTime": tracker[key]["endDateTime"],
                    "flowResults": tracker[key]["flowResults"],
                }
                logger.info(f"Sending execution status for run_id {run_id}")
                send_event(
                    WebSocketEventType.AGENT_EXECUTION_STATUS_RESPONSE, status, True
                )
            else:
                logger.warning(f"No active execution found for run_id {run_id}")
