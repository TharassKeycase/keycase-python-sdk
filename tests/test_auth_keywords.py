"""The agent tells Keycase which keywords it implements when it signs in."""
from keycase_agent.auth import AuthService
from keycase_agent.decorators import keyword_registry
from keycase_agent.utils import auth_helper


class _Response:
    def raise_for_status(self):
        pass

    def json(self):
        return {"agentId": 1, "organizationId": 1, "token": "t", "refreshToken": "r", "sessionId": "s", "wsUrl": "ws://x"}


def _capture(monkeypatch):
    sent = {}

    def fake_post(url, json=None, **kwargs):
        sent.update(json or {})
        return _Response()

    monkeypatch.setattr(auth_helper.requests, "post", fake_post)
    return sent


def test_sends_keyword_names_sorted_and_unique(monkeypatch):
    sent = _capture(monkeypatch)
    auth_helper.authenticate_agent("http://k/api", "agt_x", "agent", keywords=["Log In", "Add Customer", "Log In"])
    assert sent["keywords"] == ["Add Customer", "Log In"]


def test_sends_nothing_when_not_given(monkeypatch):
    sent = _capture(monkeypatch)
    auth_helper.authenticate_agent("http://k/api", "agt_x", "agent")
    assert "keywords" not in sent


def test_reads_the_registry_at_sign_in(monkeypatch):
    monkeypatch.setattr(keyword_registry, "keywords", {"Verify Order": object(), "Add Customer": object()})
    assert AuthService._registered_keywords() == ["Add Customer", "Verify Order"]
