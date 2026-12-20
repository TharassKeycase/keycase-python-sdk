"""HTTP client for Keycase's discovery endpoints (a project API token with scope ai:discover)."""

import threading
from typing import Any, Dict, List, Optional

import requests


class DiscoveryError(Exception):
    """The server refused or failed a discovery call; the message is Keycase's own."""

    def __init__(self, message: str, status: int = 0, code: Optional[int] = None):
        super().__init__(message)
        self.status = status
        self.code = code


class DiscoveryClient:
    def __init__(
        self, server: str, project_id: int, token: str, timeout: float = 600.0
    ):
        base = server.rstrip("/")
        if not base.endswith("/api"):
            base += "/api"
        self.base = f"{base}/projects/{project_id}/ai/discoveries"
        self.timeout = timeout
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        self._local = (
            threading.local()
        )  # fixes run in parallel threads: one HTTP session each

    @property
    def session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = self._local.session = requests.Session()
            session.headers.update(self._headers)
        return session

    def _call(
        self, method: str, path: str, body: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        try:
            res = self.session.request(
                method, self.base + path, json=body, timeout=self.timeout
            )
        except requests.RequestException as e:
            raise DiscoveryError(f"Keycase could not be reached: {e}") from e
        if res.status_code >= 400:
            try:
                data = res.json()
                message = data.get("message") or data.get("error") or res.text
                code = data.get("code")
            except ValueError:
                message, code = res.text[:500], None
            raise DiscoveryError(str(message), res.status_code, code)
        return res.json()

    def create(
        self,
        start_url: str,
        scope: str,
        allow_create: bool,
        budget: Dict[str, int],
        client: Dict[str, str],
        allow_delete: bool = False,
        login: bool = True,
    ) -> Dict[str, Any]:
        return self._call(
            "POST",
            "",
            {
                "startUrl": start_url,
                "scope": scope,
                "allowCreate": allow_create,
                "allowDelete": allow_delete,
                "login": login,
                "budget": budget,
                "client": client,
            },
        )

    def get(self, discovery_id: int) -> Dict[str, Any]:
        return self._call("GET", f"/{discovery_id}")

    def step(
        self,
        discovery_id: int,
        page: Dict[str, str],
        results: List[Dict[str, Any]],
        fields: Optional[List[Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"page": page, "results": results}
        if fields:
            body["fields"] = fields  # proven locators of the form fields on this page
        return self._call("POST", f"/{discovery_id}/step", body)

    def propose(self, discovery_id: int) -> Dict[str, Any]:
        return self._call("POST", f"/{discovery_id}/propose")

    def generate(
        self, discovery_id: int, keywords: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        return self._call(
            "POST",
            f"/{discovery_id}/generate",
            {"keywords": keywords} if keywords else {},
        )

    def fix_file(
        self, discovery_id: int, path: str, code: str, failures: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Fixes every failing keyword of one file in one answer. failures: [{keyword, error, page?}]"""
        return self._call(
            "POST",
            f"/{discovery_id}/fix",
            {"path": path, "code": code, "failures": failures},
        )

    def results(
        self, discovery_id: int, results: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        return self._call("POST", f"/{discovery_id}/results", {"results": results})

    def import_keywords(
        self,
        discovery_id: int,
        keywords: Optional[List[str]] = None,
        include_failed: bool = False,
    ) -> Dict[str, Any]:
        """Creates the discovery's keywords (with categories and example instances) in the project"""
        body: Dict[str, Any] = {"includeFailed": include_failed}
        if keywords:
            body["keywords"] = keywords
        return self._call("POST", f"/{discovery_id}/import", body)

    def stop(self, discovery_id: int, reason: str = "") -> Dict[str, Any]:
        """Stops the discovery; with a reason it is marked failed with that message"""
        return self._call(
            "POST", f"/{discovery_id}/stop", {"reason": reason} if reason else None
        )
