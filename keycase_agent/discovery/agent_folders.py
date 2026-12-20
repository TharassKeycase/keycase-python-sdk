"""Discovered keywords on an agent: one folder per project, loaded into that project's scope.

    <KEYCASE_DISCOVERY_DIR, default ./discovered>/project-<id>/
        kc_config.json, customers.py, orders.py, … (and _kc_session.py for standalone use)

Every area file is imported under its own module name (``kc_discovered_<id>_<area>``), so
two projects may both have a ``customers.py`` and a "Log In" keyword.
"""

import importlib.util
import logging
import os
import pathlib
import re
import sys
from typing import List

from ..registry import keyword_registry
from . import session

logger = logging.getLogger(__name__)

PROJECT_FOLDER = re.compile(r"^project-(\d+)$")


def discovery_dir() -> pathlib.Path:
    return pathlib.Path(os.getenv("KEYCASE_DISCOVERY_DIR", "discovered")).resolve()


def project_folder(project_id: int) -> pathlib.Path:
    return discovery_dir() / f"project-{int(project_id)}"


def load_project(project_id: int, folder=None) -> int:
    """(Re)loads one project's discovered keywords; returns the number of files loaded"""
    folder = pathlib.Path(folder) if folder else project_folder(project_id)
    session.install()
    session.register_project(project_id, str(folder))
    keyword_registry.clear_project(project_id)
    loaded = 0
    with keyword_registry.project_scope(project_id):
        for path in sorted(folder.glob("*.py")):
            if path.name.startswith("_"):
                continue
            name = f"kc_discovered_{int(project_id)}_{path.stem}"
            sys.modules.pop(name, None)
            spec = importlib.util.spec_from_file_location(name, path)
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            try:
                spec.loader.exec_module(module)
                loaded += 1
            except Exception as e:  # one broken file must not stop the agent
                sys.modules.pop(name, None)
                logger.error("Could not load discovered keywords %s: %s", path, e)
    return loaded


def load_all() -> List[int]:
    """Loads every project folder under the discovery dir; returns the project ids"""
    root = discovery_dir()
    projects: List[int] = []
    if not root.is_dir():
        return projects
    for folder in sorted(root.iterdir()):
        m = PROJECT_FOLDER.match(folder.name)
        if m and (folder / "kc_config.json").exists():
            files = load_project(int(m.group(1)), folder)
            logger.info(
                "Loaded %d discovered keyword file(s) for project %s", files, m.group(1)
            )
            projects.append(int(m.group(1)))
    return projects
