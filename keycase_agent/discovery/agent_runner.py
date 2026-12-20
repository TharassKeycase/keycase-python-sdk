"""Runs an AI discovery on the agent for the web app (agent_discovery_start).

The same client loop as the CLI (explore → propose → generate → verify and fix), with:
- the token of this one discovery, and the app's login from the start command (never logged);
- a pause after the proposal until the user approves keywords in Keycase (the agent is free
  for runs meanwhile);
- the code written to the project's discovered folder and loaded into its keyword scope.
The server adds the working keywords to the project when the results come in.
"""

import logging
import os
import threading
import time
from typing import Any, Callable, Dict, Optional

from ..execution_context import set_context
from . import agent_folders, session
from .browser import ExplorerBrowser
from .client import DiscoveryClient, DiscoveryError
from .writer import GeneratedFolder

logger = logging.getLogger(__name__)

ALLOW_ENV = "KEYCASE_ALLOW_GENERATED_CODE"
POLL_SECONDS = 3.0
# how long the agent waits for the user to review the proposal
REVIEW_TIMEOUT_SECONDS = 7 * 24 * 3600


def generated_code_allowed() -> bool:
    return os.getenv(ALLOW_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def playwright_available() -> bool:
    try:
        import playwright.sync_api  # noqa: F401
    except Exception:
        return False
    return True


def _headless() -> bool:
    value = os.getenv("HEADLESS")
    return True if value is None else value.strip().lower() in ("1", "true", "yes")


class DiscoveryRunner:
    def __init__(
        self,
        http_url: str,
        try_set_busy: Callable[[], bool],
        set_busy: Callable[[bool], None],
        client_factory: Callable[..., DiscoveryClient] = DiscoveryClient,
    ):
        self.http_url = http_url
        self.try_set_busy = try_set_busy
        self.set_busy = set_busy
        self.client_factory = client_factory
        self._thread: Optional[threading.Thread] = None
        self._current: Optional[int] = None
        self._stop = threading.Event()

    # ------------------------------------------------------------------ events

    def start(self, payload: Dict[str, Any]) -> None:
        discovery_id = int(payload.get("discoveryId"))
        client = self.client_factory(
            self.http_url, int(payload.get("projectId")), str(payload.get("token", ""))
        )
        refusal = None
        if not generated_code_allowed():
            refusal = f"this agent does not accept generated code (start it with {ALLOW_ENV}=1)"
        elif not playwright_available():
            refusal = "Playwright is not installed on this agent (pip install 'keycase-agent-sdk[discovery]')"
        elif self._thread is not None and self._thread.is_alive():
            refusal = f"this agent is already running discovery {self._current}"
        elif not self.try_set_busy():
            refusal = "this agent is busy with a run"
        if refusal:
            logger.warning("Discovery %s refused: %s", discovery_id, refusal)
            self._report_failure(client, discovery_id, refusal)
            return
        self.set_busy(True)  # tell Keycase (try_set_busy only marked it locally)
        self._stop.clear()
        self._current = discovery_id
        self._thread = threading.Thread(
            target=self._run,
            args=(client, payload),
            name=f"discovery-{discovery_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, payload: Dict[str, Any]) -> None:
        if (
            self._current is not None
            and int(payload.get("discoveryId", -1)) == self._current
        ):
            logger.info("Discovery %s: stop requested", self._current)
            self._stop.set()

    # ------------------------------------------------------------------ the run

    def _run(self, client: DiscoveryClient, payload: Dict[str, Any]) -> None:
        discovery_id = int(payload["discoveryId"])
        project_id = int(payload["projectId"])
        settings = payload.get("settings") or {}
        secrets = {k: str(v) for k, v in (payload.get("secrets") or {}).items() if v}
        start_url = str(payload["startUrl"])
        busy = True
        set_context(None, project_id)
        try:
            from .cli import explore, verify_and_fix

            logger.info(
                "Discovery %s: exploring %s for project %s",
                discovery_id,
                start_url,
                project_id,
            )
            browser = ExplorerBrowser(
                start_url,
                secrets,
                headless=_headless(),
                allow_delete=bool(settings.get("allowDelete")),
            )
            try:
                browser.start()
                explore(client, discovery_id, browser, secrets)
            finally:
                browser.close()
            self._check_stop()

            view = client.propose(discovery_id)
            logger.info(
                "Discovery %s: %d keyword(s) proposed; waiting for approval in Keycase",
                discovery_id,
                len((view.get("proposal") or {}).get("keywords", [])),
            )
            # free for runs while the user reviews
            self.set_busy(False)
            busy = False
            if not self._wait_for_approval(client, discovery_id):
                return
            self._wait_until_free()
            busy = True
            set_context(None, project_id)

            view = client.generate(discovery_id)
            generated = view.get("generated") or {}
            session.install()  # the keywords use the agent's multi-project session
            folder = GeneratedFolder(str(agent_folders.project_folder(project_id)))
            folder.prepare(start_url, headless=_headless())
            for line in folder.write(generated.get("files", [])):
                logger.info("Discovery %s: %s", discovery_id, line)
            keywords = (view.get("settings") or {}).get("approved") or [
                k["name"] for k in (view.get("proposal") or {}).get("keywords", [])
            ]
            results = verify_and_fix(
                client,
                discovery_id,
                folder,
                generated,
                keywords,
                secrets,
                loader=lambda: agent_folders.load_project(project_id, folder.root),
            )
            self._check_stop()
            client.results(discovery_id, results)
            agent_folders.load_project(project_id, folder.root)
            logger.info("Discovery %s: done", discovery_id)
        except _Stopped:
            logger.info("Discovery %s: stopped", discovery_id)
        except DiscoveryError as e:
            # stopped in Keycase (wrong state) or a server error: nothing more to do here
            logger.warning("Discovery %s ended: %s", discovery_id, e)
            if e.status != 409:
                self._report_failure(client, discovery_id, f"the agent stopped: {e}")
        except Exception as e:  # never take the agent down
            logger.exception("Discovery %s failed on the agent", discovery_id)
            self._report_failure(
                client,
                discovery_id,
                f"the agent failed: {type(e).__name__}: {str(e)[:300]}",
            )
        finally:
            self._current = None
            set_context(None, None)
            if busy:
                self.set_busy(False)

    def _check_stop(self) -> None:
        if self._stop.is_set():
            raise _Stopped()

    def _wait_for_approval(self, client: DiscoveryClient, discovery_id: int) -> bool:
        deadline = time.time() + REVIEW_TIMEOUT_SECONDS
        while time.time() < deadline:
            if self._stop.wait(POLL_SECONDS):
                return False
            try:
                status = client.get(discovery_id).get("status")
            except DiscoveryError as e:
                logger.warning(
                    "Discovery %s: could not read its status: %s", discovery_id, e
                )
                continue
            if status == "approved":
                return True
            if status != "proposed":
                logger.info("Discovery %s is %s: not generating", discovery_id, status)
                return False
        return False

    def _wait_until_free(self) -> None:
        """A run may be going on (the agent was free during the review): wait for it"""
        while not self.try_set_busy():
            if self._stop.wait(POLL_SECONDS):
                raise _Stopped()
        self.set_busy(True)

    @staticmethod
    def _report_failure(
        client: DiscoveryClient, discovery_id: int, reason: str
    ) -> None:
        try:
            client.stop(discovery_id, reason)
        except DiscoveryError as e:
            logger.warning(
                "Discovery %s: could not report the failure: %s", discovery_id, e
            )


class _Stopped(Exception):
    pass
