"""The browser session of discovered keywords when they run on an agent.

Generated keywords do ``from _kc_session import get_page, open_path, base_url``. Standalone
(the CLI), that is the ``_kc_session.py`` file in the generated folder. On an agent, the
keywords of several projects are loaded, so this module stands in for ``_kc_session``:

- the base URL is the one of the project whose run (or discovery) is executing, from that
  project's ``kc_config.json`` (``KC_BASE_URL`` overrides it, as standalone);
- the browser belongs to the thread that runs the keywords (Playwright's sync API is bound
  to its thread) and is closed after each run.
"""

import json
import os
import pathlib
import sys
import threading
from typing import Any, Dict, Optional

_projects: Dict[str, Dict[str, Any]] = {}
_local = threading.local()


def register_project(project_id: Any, folder: str) -> None:
    """Reads the project's kc_config.json (base_url, headless)"""
    path = pathlib.Path(folder) / "kc_config.json"
    config = json.loads(path.read_text()) if path.exists() else {}
    _projects[str(project_id)] = config


def install() -> None:
    """Makes ``import _kc_session`` (in generated keywords) use this module"""
    sys.modules["_kc_session"] = sys.modules[__name__]


def _project_config() -> Dict[str, Any]:
    from ..execution_context import get_context

    project = get_context().get("project_id")
    if project is not None and str(project) in _projects:
        return _projects[str(project)]
    if len(_projects) == 1:
        return next(iter(_projects.values()))
    return {}


def base_url() -> str:
    return (os.getenv("KC_BASE_URL") or _project_config().get("base_url", "")).rstrip(
        "/"
    )


def _headless() -> bool:
    value = os.getenv("HEADLESS")
    if value is None:
        return bool(_project_config().get("headless", True))
    return value.strip().lower() in ("1", "true", "yes")


def guard(on: bool) -> None:
    """While keywords are checked during a discovery: refuse risky clicks (browser.VERIFY_GUARD_JS)"""
    _local.guarded = on


def _state() -> Dict[str, Any]:
    if not hasattr(_local, "state"):
        _local.state = {"pw": None, "browser": None, "page": None}
    return _local.state


def get_page():
    """The page shared by the keywords of this run (starts the browser when needed)."""
    state = _state()
    if state["page"] is None or state["page"].is_closed():
        close_session()
        from playwright.sync_api import sync_playwright

        state["pw"] = sync_playwright().start()
        state["browser"] = state["pw"].chromium.launch(headless=_headless())
        context = state["browser"].new_context(viewport={"width": 1440, "height": 900})
        if getattr(_local, "guarded", False):
            from .browser import VERIFY_GUARD_JS

            context.add_init_script(VERIFY_GUARD_JS)
        state["page"] = context.new_page()
        state["page"].set_default_timeout(10_000)
    return state["page"]


def open_path(path: str):
    """Opens base_url() + path and waits until it is loaded."""
    page = get_page()
    page.goto(
        base_url() + ("" if path.startswith("/") else "/") + path,
        wait_until="domcontentloaded",
    )
    settle(page)
    return page


def settle(page=None, timeout_ms: int = 3000):
    """Waits (at most timeout_ms) until the page has stopped loading: the app's scripts are
    ready to react. Acting earlier can be silently ignored (a form that shows no message).
    Apps that never go quiet (live updates) just continue after the timeout."""
    page = page or get_page()
    try:
        page.wait_for_load_state("networkidle", timeout=timeout_ms)
    except Exception:
        pass


def current_page() -> Optional[Any]:
    """The page if a browser is open in this thread, else None (for reporting failures)."""
    page = _state()["page"]
    return page if page is not None and not page.is_closed() else None


def close_session() -> None:
    state = _state()
    try:
        if state["browser"] is not None:
            state["browser"].close()
    except Exception:
        pass
    finally:
        try:
            if state["pw"] is not None:
                state["pw"].stop()
        except Exception:
            pass
        state.update({"pw": None, "browser": None, "page": None})
