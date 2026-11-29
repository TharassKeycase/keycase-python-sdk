"""Step values: the real values a step used and produced, reported with the run.

Keycase shows, per step, the values that were actually passed to the keyword (after
environment variables, connections and any value resolvers) and the values it
produced. This module holds the public helpers for that:

- :func:`ValueResolver` - turn configured values into real ones before a keyword
  runs (generated test data, lookups, decryption, ...). The resolved values are
  what the keyword receives and what is reported.
- :func:`report_value` - report a value produced inside a keyword that is not a
  declared output (an order number read from the screen, a created record id).

Sensitive values are never sent: only their name, marked as masked.
"""

import inspect
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional

from .execution_context import add_reported_value, get_context

logger = logging.getLogger(__name__)

#: Longest value sent (characters); the server applies the same limit.
MAX_VALUE_CHARS = 2000
#: Most values sent per list (inputs or outputs) of one step.
MAX_VALUES_PER_LIST = 200

# Names that look like secrets are masked even when nobody declared them sensitive
_SENSITIVE_NAME = re.compile(
    r"password|passwd|passphrase|pwd|secret|token|api[_-]?key|authorization"
    r"|credential|private[_-]?key|session[_-]?id|cookie",
    re.IGNORECASE,
)
_SENSITIVE_EXACT = {"pass", "pin", "auth", "otp", "cvv", "cvc"}


def looks_sensitive(name: str) -> bool:
    """True for parameter names that usually hold secrets (password, apiKey, token...)."""
    name = name or ""
    return bool(_SENSITIVE_NAME.search(name)) or name.lower() in _SENSITIVE_EXACT


# ─── Value resolvers ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class StepInfo:
    """The step whose inputs are being resolved (passed to value resolvers)."""

    flow_id: int
    flow_name: str
    step_order: int
    keyword_name: str
    instance_name: str


value_resolvers: List[Callable] = []


def ValueResolver(func: Callable) -> Callable:
    """Register a function that resolves a step's input values before the keyword runs.

    The function receives the step's inputs as a dict (and optionally a
    :class:`StepInfo`) and returns the dict to use. Resolvers run in the order they
    were registered; the keyword receives the final values and those are reported
    with the step. An error raised by a resolver fails the step with its message.

    Usage:
        @ValueResolver
        def generated_values(inputs, step):
            return {name: resolve(value) for name, value in inputs.items()}
    """
    if func not in value_resolvers:
        value_resolvers.append(func)
    return func


def _wants_step_info(func: Callable) -> bool:
    try:
        params = [
            p
            for p in inspect.signature(func).parameters.values()
            if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL)
        ]
    except (TypeError, ValueError):
        return False
    return len(params) >= 2 or any(p.kind == p.VAR_POSITIONAL for p in params)


def apply_value_resolvers(inputs: Dict[str, Any], step: StepInfo) -> Dict[str, Any]:
    """Run all registered resolvers over a copy of the inputs."""
    values = dict(inputs)
    for resolver in value_resolvers:
        result = (
            resolver(values, step) if _wants_step_info(resolver) else resolver(values)
        )
        if result is not None:
            if not isinstance(result, dict):
                raise TypeError(
                    f"Value resolver {getattr(resolver, '__name__', resolver)!r} must "
                    f"return a dict of inputs, got {type(result).__name__}"
                )
            values = dict(result)
    return values


# ─── Reporting values from inside a keyword ─────────────────────────────────


def report_value(name: str, value: Any, *, sensitive: bool = False) -> None:
    """Report a value the running keyword produced, shown with the step in Keycase.

    Use it for values that are not declared outputs, e.g. an id read from the
    screen. Sensitive values are reported by name only. Never raises.
    """
    try:
        if get_context().get("flow_id") is None:
            logger.warning("report_value() called outside a running keyword; ignored")
            return
        add_reported_value(
            {"name": str(name), "value": value, "sensitive": bool(sensitive)}
        )
    except Exception as e:  # reporting must never fail a step
        logger.error("report_value(): %s", e)


# ─── Converting to the reported shape ────────────────────────────────────────


def _jsonable(value: Any) -> Any:
    """The value itself when it is plain JSON data, otherwise its text form."""
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return str(value)


def to_step_value(name: str, value: Any, sensitive: bool = False) -> Dict[str, Any]:
    """One reported entry; sensitive values carry no value at all."""
    if sensitive or looks_sensitive(name):
        return {"name": name, "masked": True}
    plain = _jsonable(value)
    text = plain if isinstance(plain, str) else json.dumps(plain)
    if len(text) > MAX_VALUE_CHARS:
        return {"name": name, "value": text[:MAX_VALUE_CHARS], "truncated": True}
    return {"name": name, "value": plain}


def to_step_values(
    values: Iterable[tuple], sensitive_names: Optional[set] = None
) -> List[Dict[str, Any]]:
    """Entries for (name, value) pairs, capped at MAX_VALUES_PER_LIST."""
    sensitive_names = sensitive_names or set()
    entries = [to_step_value(n, v, n in sensitive_names) for n, v in values]
    return entries[:MAX_VALUES_PER_LIST]
