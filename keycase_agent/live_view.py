"""Live view: let Keycase users watch the agent's screen while a run executes.

The agent's machine runs a VNC server on its own localhost (for example the
quickstart's ``docker/live-view`` image: a virtual screen shared by x11vnc).
Nothing is exposed: when someone clicks "Watch live" in Keycase, the server asks
the agent (``agent_live_view_start``) to open a second websocket to ``/live``
and the agent pipes it to the local VNC server. Keycase relays it to the viewer.

The agent reports the ``live-view`` capability only when a VNC server is
reachable, so agents without a screen to share never offer it.

Environment:
    KEYCASE_LIVE_VIEW       unset: offered if VNC is reachable at start-up (one quick check)
                            "1" / "true" / "on": expected, waits a few seconds for VNC to start
                            "0" / "false" / "off": switched off
    KEYCASE_LIVE_VIEW_VNC   VNC server address, default "127.0.0.1:5900"
"""

import logging
import os
import socket
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import urlencode, urlparse, urlunparse

import websocket

logger = logging.getLogger(__name__)

LIVE_VIEW_CAPABILITY = "live-view"
DEFAULT_VNC_ADDRESS = "127.0.0.1:5900"
#: Concurrent viewers served by one agent (the server allows 3 per run)
MAX_SESSIONS = 3
_CHUNK = 64 * 1024

WsFactory = Callable[[str, Dict[str, str]], Any]


def _setting() -> str:
    return os.getenv("KEYCASE_LIVE_VIEW", "").strip().lower()


def is_enabled() -> bool:
    """False when switched off with KEYCASE_LIVE_VIEW=0/false/off."""
    return _setting() not in ("0", "false", "off", "no")


def is_expected() -> bool:
    """True when switched on explicitly (KEYCASE_LIVE_VIEW=1/true/on): worth waiting for VNC."""
    return _setting() in ("1", "true", "on", "yes")


def vnc_address() -> Tuple[str, int]:
    """(host, port) of the local VNC server."""
    raw = os.getenv("KEYCASE_LIVE_VIEW_VNC", "").strip() or DEFAULT_VNC_ADDRESS
    host, _, port = raw.rpartition(":")
    try:
        return (host or "127.0.0.1", int(port))
    except ValueError:
        logger.warning(
            "KEYCASE_LIVE_VIEW_VNC=%r is not host:port; using %s",
            raw,
            DEFAULT_VNC_ADDRESS,
        )
        return ("127.0.0.1", 5900)


def vnc_reachable(
    address: Optional[Tuple[str, int]] = None, wait_seconds: float = 0.0
) -> bool:
    """True if something accepts connections at the VNC address (retries for wait_seconds)."""
    address = address or vnc_address()
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            with socket.create_connection(address, timeout=0.5):
                return True
        except OSError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)


def live_view_url(ws_url: str, session_id: str) -> str:
    """The server's /live address for a session, derived from the agent's websocket URL."""
    parts = urlparse(ws_url)
    return urlunparse(
        (
            parts.scheme,
            parts.netloc,
            "/live",
            "",
            urlencode({"session": session_id}),
            "",
        )
    )


def _default_ws_factory(url: str, headers: Dict[str, str]) -> Any:
    return websocket.create_connection(
        url,
        header=[f"{k}: {v}" for k, v in headers.items()],
        timeout=10,
        enable_multithread=True,
    )


class _Session:
    def __init__(self, session_id: str) -> None:
        self.id = session_id
        self.stopped = threading.Event()
        self.ws: Any = None
        self.tcp: Optional[socket.socket] = None
        self._lock = threading.Lock()

    def close(self) -> None:
        with self._lock:
            if self.stopped.is_set():
                return
            self.stopped.set()
        if self.tcp is not None:
            try:
                self.tcp.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.tcp.close()
        if self.ws is not None:
            try:
                self.ws.close()
            except Exception:
                pass


class LiveViewStreamer:
    """Streams the local VNC server to Keycase, one connection per viewing session."""

    def __init__(
        self,
        token_provider: Callable[[], Optional[str]],
        ws_url_provider: Callable[[], Optional[str]],
        address: Optional[Tuple[str, int]] = None,
        max_sessions: int = MAX_SESSIONS,
        ws_factory: WsFactory = _default_ws_factory,
    ) -> None:
        self.token_provider = token_provider
        self.ws_url_provider = ws_url_provider
        self.address = address or vnc_address()
        self.max_sessions = max_sessions
        self.ws_factory = ws_factory
        self._sessions: Dict[str, _Session] = {}
        self._lock = threading.Lock()

    @property
    def active_sessions(self) -> int:
        with self._lock:
            return len(self._sessions)

    def start(self, session_id: Optional[str]) -> None:
        """Begin streaming for a session (non-blocking). Problems are logged, never raised."""
        if not session_id:
            logger.warning("Live view start without a session id; ignored")
            return
        with self._lock:
            if session_id in self._sessions:
                return
            if len(self._sessions) >= self.max_sessions:
                logger.warning(
                    "Live view: already %d viewers; session ignored", self.max_sessions
                )
                return
            session = _Session(session_id)
            self._sessions[session_id] = session
        threading.Thread(
            target=self._run,
            args=(session,),
            name=f"LiveView-{session_id[:8]}",
            daemon=True,
        ).start()

    def stop(self, session_id: Optional[str]) -> None:
        with self._lock:
            session = self._sessions.pop(session_id or "", None)
        if session:
            session.close()
            logger.info("Live view session %s stopped", session_id)

    def stop_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            session.close()

    # ─── streaming ───────────────────────────────────────────────────────────

    def _run(self, session: _Session) -> None:
        try:
            ws_url = self.ws_url_provider()
            token = self.token_provider()
            if not ws_url or not token:
                raise RuntimeError("not connected to Keycase")
            session.tcp = socket.create_connection(self.address, timeout=5)
            session.tcp.settimeout(None)
            session.ws = self.ws_factory(
                live_view_url(ws_url, session.id), {"Authorization": f"Bearer {token}"}
            )
            logger.info("Live view session %s streaming", session.id)

            upstream = threading.Thread(
                target=self._vnc_to_keycase, args=(session,), daemon=True
            )
            upstream.start()
            self._keycase_to_vnc(session)
            upstream.join(timeout=2)
        except Exception as e:
            if not session.stopped.is_set():
                logger.error("Live view session %s failed: %s", session.id, e)
        finally:
            session.close()
            with self._lock:
                if self._sessions.get(session.id) is session:
                    del self._sessions[session.id]

    def _vnc_to_keycase(self, session: _Session) -> None:
        try:
            while not session.stopped.is_set():
                data = session.tcp.recv(_CHUNK)  # type: ignore[union-attr]
                if not data:
                    break  # VNC server closed the connection
                session.ws.send_binary(data)
        except Exception:
            pass
        finally:
            session.close()

    def _keycase_to_vnc(self, session: _Session) -> None:
        session.ws.settimeout(None)
        try:
            while not session.stopped.is_set():
                opcode, data = session.ws.recv_data()
                if opcode == websocket.ABNF.OPCODE_CLOSE:
                    break
                if (
                    opcode in (websocket.ABNF.OPCODE_BINARY, websocket.ABNF.OPCODE_TEXT)
                    and data
                ):
                    session.tcp.sendall(data)  # type: ignore[union-attr]
        except Exception:
            pass
        finally:
            session.close()
