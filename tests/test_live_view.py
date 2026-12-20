"""Tests for live view: streaming the local VNC server to Keycase."""

import json
import queue
import socket
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
import websocket

from keycase_agent.event_handler import EventHandler
from keycase_agent.live_view import (
    LIVE_VIEW_CAPABILITY,
    LiveViewStreamer,
    is_enabled,
    is_expected,
    live_view_url,
    vnc_address,
    vnc_reachable,
)


def wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def fake_vnc():
    """A TCP server that greets like VNC and echoes everything back."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen()
    clients = []

    def serve():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            clients.append(conn)

            def echo(c=conn):
                try:
                    c.sendall(b"RFB 003.008\n")
                    while True:
                        data = c.recv(65536)
                        if not data:
                            return
                        c.sendall(data)
                except OSError:
                    return

            threading.Thread(target=echo, daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    yield server.getsockname(), clients
    server.close()
    for c in clients:
        c.close()


class FakeWs:
    """Stands in for the /live websocket: records what is sent, feeds what is queued."""

    def __init__(self, url, headers):
        self.url = url
        self.headers = headers
        self.sent = []
        self.incoming: "queue.Queue" = queue.Queue()
        self.closed = False

    def send_binary(self, data):
        self.sent.append(bytes(data))

    def settimeout(self, _):
        pass

    def recv_data(self):
        item = self.incoming.get()
        if item is None:
            return websocket.ABNF.OPCODE_CLOSE, b""
        return websocket.ABNF.OPCODE_BINARY, item

    def close(self):
        self.closed = True
        self.incoming.put(None)


def make_streamer(address, token="tok", ws_url="wss://ws.example.com/ws", **kw):
    created = []

    def factory(url, headers):
        ws = FakeWs(url, headers)
        created.append(ws)
        return ws

    streamer = LiveViewStreamer(
        lambda: token, lambda: ws_url, address=address, ws_factory=factory, **kw
    )
    return streamer, created


# ─── helpers ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "ws_url,expected",
    [
        ("wss://ws.keycase.app", "wss://ws.keycase.app/live?session=abc"),
        ("ws://localhost:3001/ws", "ws://localhost:3001/live?session=abc"),
        ("wss://ws.keycase.app/ws?x=1", "wss://ws.keycase.app/live?session=abc"),
    ],
)
def test_live_view_url(ws_url, expected):
    assert live_view_url(ws_url, "abc") == expected


def test_settings(monkeypatch):
    monkeypatch.delenv("KEYCASE_LIVE_VIEW", raising=False)
    assert is_enabled() and not is_expected()
    monkeypatch.setenv("KEYCASE_LIVE_VIEW", "1")
    assert is_enabled() and is_expected()
    monkeypatch.setenv("KEYCASE_LIVE_VIEW", "off")
    assert not is_enabled()

    monkeypatch.delenv("KEYCASE_LIVE_VIEW_VNC", raising=False)
    assert vnc_address() == ("127.0.0.1", 5900)
    monkeypatch.setenv("KEYCASE_LIVE_VIEW_VNC", "vnc-host:5901")
    assert vnc_address() == ("vnc-host", 5901)
    monkeypatch.setenv("KEYCASE_LIVE_VIEW_VNC", "garbage")
    assert vnc_address() == ("127.0.0.1", 5900)


def test_vnc_reachable(fake_vnc):
    address, _ = fake_vnc
    assert vnc_reachable(address)
    free = socket.socket()
    free.bind(("127.0.0.1", 0))
    port = free.getsockname()[1]
    free.close()
    assert not vnc_reachable(("127.0.0.1", port))


# ─── streamer ────────────────────────────────────────────────────────────────


def test_streams_both_ways_with_the_agent_token(fake_vnc):
    address, _ = fake_vnc
    streamer, created = make_streamer(address)
    streamer.start("session-1")
    assert wait_until(lambda: created and created[0].sent)

    ws = created[0]
    assert ws.url == "wss://ws.example.com/live?session=session-1"
    assert ws.headers == {"Authorization": "Bearer tok"}
    assert ws.sent[0] == b"RFB 003.008\n"  # VNC greeting reached Keycase

    ws.incoming.put(b"hello from the viewer")
    assert wait_until(
        lambda: b"hello from the viewer" in b"".join(ws.sent[1:])
    )  # echoed by VNC

    streamer.stop("session-1")
    assert ws.closed
    assert streamer.active_sessions == 0


def test_viewer_leaving_cleans_up(fake_vnc):
    address, _ = fake_vnc
    streamer, created = make_streamer(address)
    streamer.start("s")
    assert wait_until(lambda: created and created[0].sent)
    created[0].incoming.put(None)  # Keycase closed the stream
    assert wait_until(lambda: streamer.active_sessions == 0)


def test_limits_and_duplicates(fake_vnc):
    address, _ = fake_vnc
    streamer, created = make_streamer(address, max_sessions=2)
    for sid in ("a", "a", "b", "c"):
        streamer.start(sid)
    assert wait_until(lambda: len(created) == 2)
    time.sleep(0.2)
    assert len(created) == 2  # duplicate "a" and over-limit "c" ignored
    streamer.stop_all()
    assert wait_until(lambda: streamer.active_sessions == 0)


def test_failures_are_logged_not_raised(fake_vnc):
    address, _ = fake_vnc
    no_token, created = make_streamer(address, token=None)
    no_token.start("x")
    assert wait_until(lambda: no_token.active_sessions == 0)
    assert created == []  # never connected without a token

    free = socket.socket()
    free.bind(("127.0.0.1", 0))
    port = free.getsockname()[1]
    free.close()
    no_vnc, created2 = make_streamer(("127.0.0.1", port))
    no_vnc.start("y")
    assert wait_until(lambda: no_vnc.active_sessions == 0)
    assert created2 == []

    no_vnc.start(None)  # missing session id: ignored
    assert no_vnc.active_sessions == 0


# ─── event routing ───────────────────────────────────────────────────────────


def _event(name, **payload):
    return json.dumps({"event": name, "payload": payload})


def test_event_handler_routes_live_view_events():
    live = MagicMock()
    handler = EventHandler(MagicMock(), MagicMock(), MagicMock(), live_view=live)
    handler.handle(_event("agent_live_view_start", sessionId="s1", runId=5))
    handler.handle(_event("agent_live_view_stop", sessionId="s1"))
    live.start.assert_called_once_with("s1")
    live.stop.assert_called_once_with("s1")


def test_event_handler_without_live_view_ignores_requests():
    state = MagicMock()
    handler = EventHandler(MagicMock(), state, MagicMock(), live_view=None)
    handler.handle(_event("agent_live_view_start", sessionId="s1"))
    handler.handle(_event("agent_live_view_stop", sessionId="s1"))
    state.set_busy.assert_not_called()  # no error path taken


# ─── capability ──────────────────────────────────────────────────────────────


def _agent(capabilities):
    from keycase_agent.agent import KeycaseAgent
    from keycase_agent.auth import AuthService

    config = {
        "HTTP_URL": "http://localhost:8080/api",
        "AGENT_TOKEN": "agt_test_token_123456789",
        "AGENT_NAME": "test-agent",
        "AGENT_CAPABILITIES": capabilities,
        "AGENT_TAGS": [],
    }
    with patch.object(
        AuthService, "__init__", lambda self, **kwargs: setattr(self, "kw", kwargs)
    ):
        return KeycaseAgent(config)


def test_capability_reported_only_with_a_reachable_vnc(fake_vnc, monkeypatch):
    monkeypatch.setattr("keycase_agent.agent.playwright_available", lambda: False)
    address, _ = fake_vnc
    monkeypatch.setenv("KEYCASE_LIVE_VIEW_VNC", f"{address[0]}:{address[1]}")
    monkeypatch.delenv("KEYCASE_LIVE_VIEW", raising=False)
    agent = _agent(["selenium"])
    assert agent.capabilities == ["selenium", LIVE_VIEW_CAPABILITY]
    assert agent.auth_service.kw["capabilities"] == ["selenium", LIVE_VIEW_CAPABILITY]
    assert (
        agent.live_view is not None and agent.event_handler.live_view is agent.live_view
    )

    monkeypatch.setenv("KEYCASE_LIVE_VIEW", "0")
    assert LIVE_VIEW_CAPABILITY not in _agent(["selenium"]).capabilities


def test_capability_never_claimed_without_vnc(monkeypatch):
    monkeypatch.setattr("keycase_agent.agent.playwright_available", lambda: False)
    free = socket.socket()
    free.bind(("127.0.0.1", 0))
    port = free.getsockname()[1]
    free.close()
    monkeypatch.setenv("KEYCASE_LIVE_VIEW_VNC", f"127.0.0.1:{port}")
    monkeypatch.delenv("KEYCASE_LIVE_VIEW", raising=False)
    agent = _agent([LIVE_VIEW_CAPABILITY, "api"])  # configured by hand, but no screen
    assert agent.capabilities == ["api"]
    assert agent.live_view is None


def test_discovery_capabilities_follow_playwright_and_the_owner(monkeypatch):
    monkeypatch.delenv("KEYCASE_LIVE_VIEW", raising=False)
    monkeypatch.setenv("KEYCASE_LIVE_VIEW_VNC", "127.0.0.1:1")
    monkeypatch.setattr("keycase_agent.agent.playwright_available", lambda: True)
    monkeypatch.setattr("keycase_agent.agent.agent_folders.load_all", lambda: [])
    monkeypatch.delenv("KEYCASE_ALLOW_GENERATED_CODE", raising=False)
    agent = _agent(["api", "write-generated"])  # claimed by hand: not without the owner's yes
    assert agent.capabilities == ["api", "discovery"]
    assert agent.discovery_runner is None

    monkeypatch.setenv("KEYCASE_ALLOW_GENERATED_CODE", "1")
    # the agent registers a value resolver and an after-run hook: keep them out of other tests
    import keycase_agent.decorators as decorators
    import keycase_agent.step_values as step_values

    monkeypatch.setattr(step_values, "value_resolvers", list(step_values.value_resolvers))
    monkeypatch.setattr(decorators, "after_run_hooks", list(decorators.after_run_hooks))
    agent = _agent(["api"])
    assert agent.capabilities == ["api", "discovery", "write-generated"]
    assert agent.event_handler.discovery_runner is agent.discovery_runner is not None
    from keycase_agent.discovery.verify import generated_values

    assert generated_values in step_values.value_resolvers
