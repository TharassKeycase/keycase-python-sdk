"""AI discovery on the agent (phase 2a): project scopes, discovered folders, the runner."""

import json
import threading

import pytest

from keycase_agent.discovery import agent_folders, agent_runner, session
from keycase_agent.discovery.client import DiscoveryError
from keycase_agent.execution_context import set_context
from keycase_agent.registry import keyword_registry


def _write_project(root, project_id, base_url, keyword_body):
    folder = root / f"project-{project_id}"
    folder.mkdir(parents=True)
    (folder / "kc_config.json").write_text(json.dumps({"base_url": base_url, "headless": True}))
    (folder / "_kc_session.py").write_text("raise RuntimeError('the standalone session must not be used on an agent')")
    (folder / "auth.py").write_text(
        "from keycase_agent import keyword\n"
        "from _kc_session import base_url\n\n\n"
        '@keyword("Log In")\n'
        "def log_in():\n"
        f"    return {{'who': {keyword_body!r}, 'url': base_url()}}\n"
    )
    return folder


@pytest.fixture
def discovered(tmp_path, monkeypatch):
    monkeypatch.setenv("KEYCASE_DISCOVERY_DIR", str(tmp_path))
    monkeypatch.delenv("KC_BASE_URL", raising=False)
    yield tmp_path
    for pid in ("31", "18"):
        keyword_registry.clear_project(pid)
    set_context(None, None)


def test_two_projects_each_get_their_own_log_in_and_base_url(discovered):
    _write_project(discovered, 31, "https://shop.test", "shop")
    _write_project(discovered, 18, "https://crm.test", "crm")
    assert agent_folders.load_all() == [18, 31]
    assert "Log In" in keyword_registry.all_names()
    assert keyword_registry.keywords.get("Log In") is None  # not global

    set_context(1, 31)
    assert keyword_registry.get("Log In")() == {"who": "shop", "url": "https://shop.test"}
    set_context(2, 18)
    assert keyword_registry.get("Log In")() == {"who": "crm", "url": "https://crm.test"}
    set_context(3, 99)  # another project: not visible
    assert keyword_registry.get("Log In") is None


def test_a_project_scope_wins_over_a_global_keyword_of_the_same_name(discovered):
    def global_log_in():
        return "global"

    global_log_in.keyword_name = "Log In"
    keyword_registry.register(global_log_in)
    try:
        _write_project(discovered, 31, "https://shop.test", "shop")
        agent_folders.load_all()
        set_context(1, 31)
        assert keyword_registry.get("Log In")()["who"] == "shop"
        set_context(1, 5)
        assert keyword_registry.get("Log In")() == "global"
    finally:
        keyword_registry.keywords.pop("Log In", None)


def test_session_browser_state_is_per_thread():
    seen = {}

    def other():
        seen["page"] = session.current_page()

    t = threading.Thread(target=other)
    t.start()
    t.join()
    assert seen["page"] is None
    session.close_session()  # nothing open: no error


# --------------------------------------------------------------------- runner


class FakeClient:
    def __init__(self, statuses, fail_generate=False):
        self.calls = []
        self.statuses = list(statuses)
        self.fail_generate = fail_generate

    def propose(self, discovery_id):
        self.calls.append("propose")
        return {"proposal": {"keywords": [{"name": "Log In"}, {"name": "Add Customer"}]}}

    def get(self, discovery_id):
        self.calls.append("get")
        return {"status": self.statuses.pop(0) if self.statuses else "approved"}

    def generate(self, discovery_id, keywords=None):
        self.calls.append(("generate", keywords))
        if self.fail_generate:
            raise DiscoveryError("cannot generate code: the discovery is stopped", 409)
        code = 'from keycase_agent import keyword\n\n\n@keyword("Log In")\ndef log_in():\n    return {}\n'
        return {
            "settings": {"approved": ["Log In"]},
            "proposal": {"keywords": [{"name": "Log In"}, {"name": "Add Customer"}]},
            "generated": {"files": [{"path": "auth.py", "code": code}], "verification": [{"keyword": "Log In", "args": {}}]},
        }

    def results(self, discovery_id, results):
        self.calls.append(("results", results))
        return {}

    def stop(self, discovery_id, reason=""):
        self.calls.append(("stop", reason))
        return {}


class FakeBrowser:
    def __init__(self, *a, **k):
        pass

    def start(self):
        pass

    def close(self):
        pass


def _runner(client, busy_log, monkeypatch):
    monkeypatch.setattr(agent_runner, "ExplorerBrowser", FakeBrowser)
    monkeypatch.setattr(agent_runner, "generated_code_allowed", lambda: True)
    monkeypatch.setattr(agent_runner, "playwright_available", lambda: True)
    monkeypatch.setattr(agent_runner.time, "sleep", lambda s: None)
    monkeypatch.setattr(agent_runner, "POLL_SECONDS", 0.01)
    import keycase_agent.discovery.cli as cli

    monkeypatch.setattr(cli, "explore", lambda *a, **k: None)
    state = {"busy": False}

    def try_set_busy():
        if state["busy"]:
            return False
        state["busy"] = True
        return True

    def set_busy(b):
        state["busy"] = b
        busy_log.append(b)

    return agent_runner.DiscoveryRunner("http://localhost:3000/api", try_set_busy, set_busy, client_factory=lambda *a: client)


PAYLOAD = {
    "discoveryId": 7,
    "projectId": 31,
    "token": "kc_ci_x",
    "startUrl": "https://shop.test",
    "settings": {"allowCreate": True},
    "secrets": {"username": "u", "password": "p"},
}


def test_runner_explores_waits_for_approval_then_generates_verifies_and_reports(discovered, monkeypatch):
    client = FakeClient(["proposed", "proposed", "approved"])
    busy = []
    runner = _runner(client, busy, monkeypatch)
    runner.start(PAYLOAD)
    runner._thread.join(10)
    assert client.calls[0] == "propose"
    assert client.calls.count("get") == 3
    assert ("generate", None) in client.calls
    results = [c for c in client.calls if isinstance(c, tuple) and c[0] == "results"][0][1]
    assert results == [{"keyword": "Log In", "status": "passed", "attempts": 0}]
    # busy while exploring, free during the review, busy again while generating, free at the end
    assert busy == [True, False, True, False]
    assert (discovered / "project-31" / "auth.py").exists()
    set_context(1, 31)
    assert keyword_registry.get("Log In") is not None


def test_runner_stops_when_the_discovery_is_stopped_during_review(discovered, monkeypatch):
    client = FakeClient(["proposed", "stopped"])
    busy = []
    runner = _runner(client, busy, monkeypatch)
    runner.start(PAYLOAD)
    runner._thread.join(10)
    assert not any(isinstance(c, tuple) and c[0] == "generate" for c in client.calls)
    assert busy == [True, False]


def test_runner_refuses_without_permission_for_generated_code(discovered, monkeypatch):
    client = FakeClient([])
    runner = _runner(client, [], monkeypatch)
    monkeypatch.setattr(agent_runner, "generated_code_allowed", lambda: False)
    runner.start(PAYLOAD)
    assert runner._thread is None
    assert client.calls == [("stop", "this agent does not accept generated code (start it with KEYCASE_ALLOW_GENERATED_CODE=1)")]


def test_runner_does_not_report_a_failure_for_a_stopped_discovery(discovered, monkeypatch):
    client = FakeClient(["approved"], fail_generate=True)
    runner = _runner(client, [], monkeypatch)
    runner.start(PAYLOAD)
    runner._thread.join(10)
    assert not any(isinstance(c, tuple) and c[0] == "stop" for c in client.calls)


def test_generated_values_are_fresh_per_run():
    from keycase_agent.discovery.verify import generated_values

    a = generated_values({"name": "Discovery Test {{$uniqueId}}", "n": 3})
    b = generated_values({"name": "Discovery Test {{$uniqueId}}", "n": 3})
    assert a["name"].startswith("Discovery Test ") and "{{" not in a["name"]
    assert a["name"] != b["name"]
    assert a["n"] == 3


def test_settle_waits_for_a_quiet_page_but_never_fails():
    from keycase_agent.discovery import session, writer

    class Page:
        def __init__(self, fail):
            self.fail, self.calls = fail, []

        def wait_for_load_state(self, state, timeout):
            self.calls.append((state, timeout))
            if self.fail:
                raise TimeoutError("never idle")

    for fail in (False, True):
        page = Page(fail)
        session.settle(page)  # an app that never goes quiet just continues
        assert page.calls == [("networkidle", 3000)]
    # the standalone session module written next to generated keywords has it too
    assert "def settle(" in writer.SESSION_TEMPLATE and "settle(page)" in writer.SESSION_TEMPLATE


GUARD_PAGE = """<!doctype html><html><body>
<h1>Klanten</h1>
<table>
  <tr><td>Real Customer B.V.</td><td><button onclick="done('delete real')">Verwijderen</button><button onclick="done('archive')">Archiveren</button></td></tr>
  <tr><td>Discovery Test 1a2b</td><td><button onclick="document.getElementById('d').style.display='block'; done('delete own')">Verwijderen</button><button onclick="done('archive own')">Archiveren</button></td></tr>
</table>
<button onclick="done('pay')">Betalen</button>
<button onclick="done('cancel subscription')">Abonnement annuleren</button>
<div role="dialog" id="d" style="display:none">Zeker weten?
  <button onclick="done('confirmed')">Verwijderen</button>
  <button onclick="done('cancelled')">Annuleren</button>
</div>
<script>window.done = (what) => { (window.happened = window.happened || []).push(what); };</script>
</body></html>"""


def test_checking_keywords_cannot_delete_real_data(tmp_path):
    pytest.importorskip("playwright")
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(GUARD_PAGE.encode())

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    from keycase_agent.discovery import session

    (tmp_path / "kc_config.json").write_text('{"base_url": "http://127.0.0.1:%d", "headless": true}' % server.server_port)
    session._projects.clear()
    session.register_project("guard", str(tmp_path))
    session.guard(True)
    try:
        try:
            page = session.open_path("/klanten")
        except Exception as e:  # browsers not installed
            pytest.skip(f"no browser: {e}")
        real = page.get_by_role("row").filter(has_text="Real Customer")
        own = page.get_by_role("row").filter(has_text="Discovery Test")
        real.get_by_role("button", name="Verwijderen").click()
        real.get_by_role("button", name="Archiveren").click()
        page.get_by_role("button", name="Betalen").click()
        page.get_by_role("button", name="Abonnement annuleren").click()
        assert page.evaluate("sessionStorage.getItem('kcBlocked')") == "Abonnement annuleren"
        own.get_by_role("button", name="Verwijderen").click()
        page.get_by_role("dialog").get_by_role("button", name="Verwijderen").click()
        page.get_by_role("dialog").get_by_role("button", name="Annuleren").click()
        own.get_by_role("button", name="Archiveren").click()
        assert page.evaluate("window.happened") == ["delete own", "confirmed", "cancelled", "archive own"]
    finally:
        session.close_session()
        session.guard(False)
        session._projects.clear()
        server.shutdown()


def test_keywords_run_unguarded_outside_a_check(tmp_path):
    from keycase_agent.discovery import session

    session.guard(False)
    assert getattr(session._local, "guarded", False) is False


def test_run_chain_guards_the_browser_only_while_checking():
    from keycase_agent.discovery.verify import run_chain

    class Session:
        def __init__(self):
            self.calls = []

        def guard(self, on):
            self.calls.append(("guard", on))

        def close_session(self):
            self.calls.append(("close",))

        def current_page(self):
            return None

    s = Session()
    run_chain([], {}, s)
    # on before the fresh browser starts, off after it is closed
    assert s.calls == [("guard", True), ("close",), ("close",), ("guard", False)]
