"""Main Keycase Agent orchestrator module."""

import json
import logging
import os
import signal
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from .attachments import AttachmentUploader
from .auth import AuthService
from .decorators import AfterRun
from .discovery import agent_folders
from .discovery import session as discovery_session
from .discovery.agent_runner import (
    DiscoveryRunner,
    generated_code_allowed,
    playwright_available,
)
from .discovery.verify import generated_values
from .event_handler import EventHandler
from .execution_manager import ExecutionManager
from .live_view import (
    LIVE_VIEW_CAPABILITY,
    LiveViewStreamer,
    is_enabled,
    is_expected,
    vnc_reachable,
)
from .models.websocket_event_types import WebSocketEventType
from .state_tracker import AgentStateTracker
from .step_values import ValueResolver
from .utils.auth_helper import auth_request, auth_request_with_details
from .utils.event_sender import configure_batching, send_event, status_update
from .websocket_client import WebSocketClient

logger = logging.getLogger(__name__)

# Constants
MAX_RESULT_RETRIES = 3
INITIAL_RETRY_INTERVAL_SECONDS = 2
MAX_FAILED_RESULTS_ENTRIES = 100
FAILED_RESULTS_DIR = "failed_results"

# Error codes that indicate the result was already processed (treat as success)
ALREADY_COMPLETED_CODES = {5002}  # "Execution run is already completed"


class KeycaseAgent:
    """Main Keycase Agent orchestrator.

    Manages WebSocket connections, authentication, execution management,
    and event handling for the Keycase automation platform.

    Uses AgentToken-based authentication where:
    - Agent authenticates with AgentToken to get access credentials
    - Server assigns agentId and returns wsUrl dynamically
    - WebSocket URL comes from authentication response

    Args:
        config: Configuration dictionary containing:
            - HTTP_URL: Base HTTP API URL
            - AGENT_TOKEN: AgentToken (must start with 'agt_')
            - AGENT_NAME: Unique agent name within organization
            - AGENT_VERSION: Agent version (optional)
            - AGENT_CAPABILITIES: List of capabilities (optional)
            - AGENT_TAGS: List of tags (optional)
    """

    def __init__(self, config: Dict[str, Any]) -> None:
        self.http_url = config["HTTP_URL"]
        self.agent_token = config["AGENT_TOKEN"]
        self.agent_name = config["AGENT_NAME"]
        self.agent_version = config.get("AGENT_VERSION", "1.0.0")
        self.capabilities: List[str] = list(config.get("AGENT_CAPABILITIES", []))
        self.tags: List[str] = config.get("AGENT_TAGS", [])

        # Live view: offered only when a local VNC server is reachable (e.g. the
        # quickstart's docker/live-view image). Waits for it only when switched on
        # explicitly, so agents without a screen start without delay.
        self.live_view: Optional[LiveViewStreamer] = None
        if is_enabled() and vnc_reachable(wait_seconds=5.0 if is_expected() else 0.0):
            self.live_view = LiveViewStreamer(
                token_provider=lambda: self.auth_service.get_token(),
                ws_url_provider=lambda: self.ws_url,
            )
            if LIVE_VIEW_CAPABILITY not in self.capabilities:
                self.capabilities.append(LIVE_VIEW_CAPABILITY)
            logger.info("Live view available (VNC at %s:%s)", *self.live_view.address)
        elif LIVE_VIEW_CAPABILITY in self.capabilities:
            # Never claim live view without a screen to share
            self.capabilities.remove(LIVE_VIEW_CAPABILITY)

        # AI discovery (docs: AI-APP-DISCOVERY.md, phase 2a): "discovery" when Playwright is
        # installed, "write-generated" only when the owner allows code from Keycase
        # (KEYCASE_ALLOW_GENERATED_CODE=1). Discovered keywords of earlier runs are loaded.
        self.discovery_runner = None
        for cap in ("discovery", "write-generated"):
            if cap in self.capabilities:
                self.capabilities.remove(cap)
        if playwright_available():
            self.capabilities.append("discovery")
            if generated_code_allowed():
                self.capabilities.append("write-generated")
                self.discovery_runner = DiscoveryRunner(
                    http_url=self.http_url,
                    try_set_busy=lambda: self.state_tracker.try_set_busy(),
                    set_busy=lambda busy: self._update_status(busy),
                )
                loaded = agent_folders.load_all()
                if loaded:
                    logger.info(
                        "Discovered keywords loaded for project(s): %s",
                        ", ".join(map(str, loaded)),
                    )

                # their example data holds {{$uniqueId}} etc.: fresh values on every run
                ValueResolver(generated_values)

                @AfterRun
                def _close_discovered_browser() -> None:
                    # each run of discovered keywords starts with a fresh browser
                    discovery_session.close_session()

        # These will be set after authentication
        self.agent_id: Optional[int] = None
        self.ws_url: Optional[str] = None

        # Initialize components
        self.state_tracker = AgentStateTracker()
        self.auth_service = AuthService(
            http_url=self.http_url,
            agent_token=self.agent_token,
            agent_name=self.agent_name,
            version=self.agent_version,
            capabilities=self.capabilities,
            tags=self.tags,
        )
        self.attachment_uploader = AttachmentUploader(
            http_url=self.http_url,
            token_provider=self.auth_service.get_token,
        )
        self.execution_manager = ExecutionManager(
            send_result_callback=self._send_result,
            update_status_callback=self._update_status,
            attachment_uploader=self.attachment_uploader,
        )

        self.event_handler = EventHandler(
            execution_manager=self.execution_manager,
            state_tracker=self.state_tracker,
            get_execution_plan=self._get_execution_plan,
            live_view=self.live_view,
            discovery_runner=self.discovery_runner,
        )

        # WebSocket client will be initialized after authentication
        self.ws_client: Optional[WebSocketClient] = None

        # Handle shutdown gracefully
        signal.signal(signal.SIGINT, self._on_shutdown_signal)
        signal.signal(signal.SIGTERM, self._on_shutdown_signal)

    def start(self) -> None:
        """Start the agent by authenticating and establishing WebSocket connection."""
        logger.info("Starting Keycase Agent")
        logger.info(f"Agent name: {self.agent_name}")
        logger.info(f"Agent version: {self.agent_version}")

        # Authenticate and get credentials (including dynamic wsUrl and agentId)
        credentials = self.auth_service.authenticate()

        # Store the dynamic agent ID and WebSocket URL from server
        self.agent_id = credentials.agent_id
        self.ws_url = credentials.ws_url

        logger.info(f"Assigned agent ID: {self.agent_id}")
        logger.info(f"WebSocket URL: {self.ws_url}")

        # Initialize WebSocket client with dynamic URL
        self.ws_client = WebSocketClient(
            url=self.ws_url,
            on_open=self._on_open,
            on_message=self._on_message,
            on_error=self._on_error,
            on_close=self._on_close,
        )

        self.ws_client.run_forever()

    def _on_open(self, ws) -> None:
        """Handle WebSocket connection opened event."""
        logger.info("WebSocket connection opened")
        configure_batching(ws, flush_interval=10.0)
        self._send_auth()

    def _on_message(self, ws, message: str) -> None:
        """Handle incoming WebSocket messages."""
        self.event_handler.handle(message)

    def _on_error(self, ws, error: Exception) -> None:
        """Handle WebSocket errors."""
        logger.error(f"WebSocket error: {error}")
        self.execution_manager.stop()

    def _on_close(self, ws, code: Optional[int], msg: Optional[str]) -> None:
        """Handle WebSocket connection closed event."""
        logger.info(f"WebSocket closed with code={code}, msg={msg}")
        self.execution_manager.stop()

    def _send_auth(self) -> None:
        """Send authentication event to WebSocket server."""
        token = self.auth_service.get_token()
        payload = {
            "accessToken": token,
            "agentId": self.agent_id,
        }
        logger.info(f"Sending auth event for agent ID: {self.agent_id}")
        send_event(WebSocketEventType.AGENT_AUTH_REQUEST, payload, immediate=True)

    def _send_result(
        self, project_id: int, run_id: int, result: Dict[str, Any]
    ) -> Optional[Any]:
        """Send execution result to server with retry mechanism and local fallback.

        Args:
            project_id: Project identifier
            run_id: Run identifier
            result: Execution result data

        Returns:
            Server response or None if failed and saved locally
        """
        url = f"{self.http_url}/projects/{project_id}/runs/{run_id}/results"
        token = self.auth_service.get_token()

        if not token:
            logger.error("No authentication token available")
            self._save_result_locally(
                project_id, run_id, result, "No authentication token"
            )
            return None

        retry_interval = INITIAL_RETRY_INTERVAL_SECONDS

        for attempt in range(1, MAX_RESULT_RETRIES + 1):
            try:
                logger.info(
                    f"Sending run result to {url} "
                    f"(attempt {attempt}/{MAX_RESULT_RETRIES})"
                )
                response = auth_request_with_details("POST", url, token, data=result)

                if response.success:
                    logger.info(f"Successfully sent result on attempt {attempt}")
                    return response.data

                # Older servers reject optional fields they do not know: first drop
                # the step values (keeping durations), then the step results entirely
                for downgrade, what in (
                    (_without_step_values, "step values"),
                    (_without_step_results, "per-step results"),
                ):
                    if response.error_code != SCHEMA_MISMATCH_CODE:
                        break
                    smaller = downgrade(result)
                    if smaller == result:
                        continue
                    logger.warning(
                        f"The server does not accept {what} (upgrade the server to "
                        "see them); sending the result without them"
                    )
                    result = smaller
                    response = auth_request_with_details(
                        "POST", url, token, data=result
                    )
                    if response.success:
                        logger.info(f"Successfully sent result on attempt {attempt}")
                        return response.data

                # Check if this is an "already completed" error - treat as success
                if response.error_code in ALREADY_COMPLETED_CODES:
                    logger.info(
                        f"Run {run_id} already completed (server confirmed). "
                        "Treating as success."
                    )
                    return response.data

                # Log the error for other failures
                logger.warning(
                    f"Attempt {attempt} failed: {response.error_message} "
                    f"(code: {response.error_code})"
                )

            except Exception as e:
                logger.error(f"Attempt {attempt} failed to send result: {str(e)}")

            # If not the last attempt, wait before retrying
            if attempt < MAX_RESULT_RETRIES:
                logger.info(f"Retrying in {retry_interval} seconds...")
                time.sleep(retry_interval)
                retry_interval *= 1.5  # Exponential backoff

        # All attempts failed, save locally
        logger.error(
            f"All {MAX_RESULT_RETRIES} attempts to send result failed. Saving locally."
        )
        self._save_result_locally(
            project_id, run_id, result, "All retry attempts failed"
        )
        return None

    def _save_result_locally(
        self, project_id: int, run_id: int, result: Dict[str, Any], reason: str
    ) -> None:
        """Save execution result to local directory when remote sending fails.

        Args:
            project_id: Project identifier
            run_id: Run identifier
            result: Execution result data
            reason: Reason for local saving
        """
        try:
            # Create results directory if it doesn't exist
            results_dir = os.path.join(os.getcwd(), FAILED_RESULTS_DIR)
            os.makedirs(results_dir, exist_ok=True)

            # Create filename with timestamp
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            filename = f"result_p{project_id}_r{run_id}_{timestamp}.json"
            filepath = os.path.join(results_dir, filename)

            # Prepare result data with metadata
            result_data = {
                "metadata": {
                    "project_id": project_id,
                    "run_id": run_id,
                    "timestamp": datetime.now().isoformat(),
                    "reason": reason,
                    "agent_id": self.agent_id,
                    "agent_name": self.agent_name,
                },
                "result": result,
            }

            # Save to file
            with open(filepath, "w", encoding="utf-8") as f:
                json.dump(result_data, f, indent=2, default=str)

            logger.info(f"Execution result saved locally to: {filepath}")

            # Update summary file tracking all failed results
            self._update_failed_results_summary(filepath, project_id, run_id, reason)

        except Exception as e:
            logger.error(f"Failed to save result locally: {str(e)}")

    def _update_failed_results_summary(
        self, filepath: str, project_id: int, run_id: int, reason: str
    ) -> None:
        """Update summary file of all failed result submissions.

        Args:
            filepath: Path where result was saved
            project_id: Project identifier
            run_id: Run identifier
            reason: Reason for failure
        """
        try:
            results_dir = os.path.join(os.getcwd(), FAILED_RESULTS_DIR)
            summary_file = os.path.join(results_dir, "failed_results_summary.json")

            # Load existing summary or create new
            summary_data: Dict[str, Any] = {"failed_results": []}
            if os.path.exists(summary_file):
                try:
                    with open(summary_file, "r", encoding="utf-8") as f:
                        summary_data = json.load(f)
                except (json.JSONDecodeError, IOError):
                    pass  # Use default structure if file is corrupted

            # Add new entry
            entry = {
                "timestamp": datetime.now().isoformat(),
                "project_id": project_id,
                "run_id": run_id,
                "reason": reason,
                "filepath": filepath,
                "agent_id": self.agent_id,
                "agent_name": self.agent_name,
            }

            summary_data["failed_results"].append(entry)

            # Keep only last N entries to avoid file growing too large
            if len(summary_data["failed_results"]) > MAX_FAILED_RESULTS_ENTRIES:
                summary_data["failed_results"] = summary_data["failed_results"][
                    -MAX_FAILED_RESULTS_ENTRIES:
                ]

            # Save summary
            with open(summary_file, "w", encoding="utf-8") as f:
                json.dump(summary_data, f, indent=2, default=str)

        except Exception as e:
            logger.error(f"Failed to update failed results summary: {str(e)}")

    def _update_status(self, busy: bool) -> None:
        """Update agent status (busy/idle)."""
        status = self.state_tracker.set_busy(busy)
        status_update(WebSocketEventType.AGENT_STATUS_NOTIFY, status)

    def _get_execution_plan(self, project_id: int, run_id: int) -> str:
        """Fetch execution plan from server.

        Args:
            project_id: Project identifier
            run_id: Run identifier

        Returns:
            JSON string of execution plan

        Raises:
            Exception: If plan fetch fails
        """
        url = f"{self.http_url}/projects/{project_id}/runs/{run_id}?includePlan=true"
        token = self.auth_service.get_token()

        if not token:
            raise Exception("No authentication token available")

        logger.info(f"Fetching execution plan from {url}")
        response = auth_request("GET", url, token)

        if not response:
            raise Exception("Failed to fetch execution plan")

        if isinstance(response, str):
            response = json.loads(response)

        plan = response.get("plan") or {}
        logger.debug(
            f"Received execution plan: {len(plan.get('flows', []))} flow(s), "
            f"{len(plan.get('keywordInstances', []))} keyword instance(s)"
        )
        return json.dumps(response.get("plan", {}))

    def _on_shutdown_signal(self, signum: int, frame) -> None:
        """Handle shutdown signals for graceful cleanup."""
        logger.info(f"Received shutdown signal ({signum}); cleaning up")
        self.state_tracker.request_shutdown()
        if self.live_view:
            self.live_view.stop_all()
        self.execution_manager.stop()
        self.auth_service.stop()
        if self.ws_client:
            self.ws_client.stop()


# Server error code for a request body that does not match its JSON schema
SCHEMA_MISMATCH_CODE = 4002


def _without_step_values(result: Dict[str, Any]) -> Dict[str, Any]:
    """A copy without the inputs/outputs of steps (for servers that only know durations)."""
    flows = []
    for f in result.get("flowResults", []):
        if "stepResults" in f:
            steps = [
                {k: v for k, v in s.items() if k not in ("inputs", "outputs")}
                for s in f["stepResults"]
            ]
            f = {**f, "stepResults": steps}
        flows.append(f)
    return {**result, "flowResults": flows}


def _without_step_results(result: Dict[str, Any]) -> Dict[str, Any]:
    """A copy of the result in the shape older servers accept."""
    return {
        **result,
        "flowResults": [
            {k: v for k, v in f.items() if k != "stepResults"}
            for f in result.get("flowResults", [])
        ],
    }
