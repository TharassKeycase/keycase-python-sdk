"""Hiding secrets in log output.

Logs end up in consoles, files and CI output, so they must never contain
passwords, tokens or other sensitive values. Use these helpers whenever a log line
includes data received from the server or passed to a keyword.
"""

import json
from typing import Any, Dict, Iterable, Optional, Set

from ..step_values import looks_sensitive

#: Shown in logs instead of a hidden value.
REDACTED = "***"


def redact(data: Any) -> Any:
    """A copy of JSON-like data with sensitive values replaced by ``***``.

    Hidden: values under keys that look sensitive (``accessToken``, ``password``,
    ...), and the ``value`` of entries shaped like parameters
    (``{"name": ..., "value": ...}``) whose name looks sensitive or that are marked
    ``"sensitive": true`` or ``"masked": true``.
    """
    if isinstance(data, dict):
        is_param = "name" in data and "value" in data
        hide_value = is_param and (
            bool(data.get("sensitive"))
            or bool(data.get("masked"))
            or looks_sensitive(str(data.get("name", "")))
        )
        out: Dict[Any, Any] = {}
        for key, value in data.items():
            if (hide_value and key == "value") or (
                isinstance(key, str) and looks_sensitive(key)
            ):
                out[key] = REDACTED if value not in (None, "") else value
            else:
                out[key] = redact(value)
        return out
    if isinstance(data, (list, tuple)):
        return [redact(item) for item in data]
    return data


def redact_values(
    values: Dict[str, Any], sensitive_names: Optional[Iterable[str]] = None
) -> Dict[str, Any]:
    """Keyword arguments for logging: sensitive ones replaced by ``***``."""
    hidden: Set[str] = set(sensitive_names or ())
    return {
        name: (REDACTED if name in hidden or looks_sensitive(name) else value)
        for name, value in values.items()
    }


def redact_value(
    name: str, value: Any, sensitive_names: Optional[Iterable[str]] = None
) -> Any:
    """One value for logging: ``***`` when the name is sensitive."""
    hidden: Set[str] = set(sensitive_names or ())
    return REDACTED if name in hidden or looks_sensitive(name) else value


def redact_text(data: Any) -> str:
    """A JSON message for logging, redacted; other text is summarised by its size."""
    if not isinstance(data, (str, bytes)):
        return str(redact(data))
    try:
        return json.dumps(redact(json.loads(data)))
    except (TypeError, ValueError):
        return f"<{len(data)} characters, not JSON>"
