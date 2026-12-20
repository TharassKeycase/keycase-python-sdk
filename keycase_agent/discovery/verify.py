"""Proves generated keywords work: runs the verification chain against the real app.

The chain is a list of calls ``{"keyword": "Add Customer", "args": {"name": "..."}}``.
Values may use ``{{username}}`` / ``{{password}}`` (filled from the CLI's secrets),
``{{$uniqueId}}`` and friends (fresh per call), and ``${N.output}`` (an output of call N,
1-based). Keywords are called the way the agent calls them: ``func(**kwargs)``.
"""

import inspect
import random
import re
import string
import sys
import traceback
import uuid
from typing import Any, Callable, Dict, List, Optional, Set

from ..loader import load_keywords
from ..registry import keyword_registry
from .browser import mask_secrets, page_text_for

OUTPUT_REF = re.compile(r"\$\{(\d+)\.([A-Za-z_][A-Za-z0-9_]*)\}")
GENERATED = {
    "$uniqueId": lambda: uuid.uuid4().hex[:8],
    "$randomName": lambda: "Test "
    + "".join(random.choices(string.ascii_uppercase, k=1))
    + "".join(random.choices(string.ascii_lowercase, k=6)),
    "$randomEmail": lambda: f"test.{uuid.uuid4().hex[:8]}@example.com",
    "$randomInt": lambda: str(random.randint(1, 1000)),
}


def generated_values(inputs: Dict[str, Any]) -> Dict[str, Any]:
    """{{$uniqueId}}, {{$randomName}}, ... in a step's inputs: a fresh value on every run.

    Discovered keywords' example data uses these (Keycase leaves unknown {{...}} as written);
    the agent registers this as a ValueResolver when it accepts generated code.
    """
    out: Dict[str, Any] = {}
    for name, value in inputs.items():
        if isinstance(value, str):
            for key, make in GENERATED.items():
                while "{{" + key + "}}" in value:
                    value = value.replace("{{" + key + "}}", make(), 1)
        out[name] = value
    return out


class CallResult:
    def __init__(self, index: int, keyword: str):
        self.index = index
        self.keyword = keyword
        self.ok = False
        self.skipped = False
        self.outputs: Dict[str, Any] = {}
        self.error = ""
        self.page: Optional[Dict[str, str]] = None


def fill_value(
    value: str, secrets: Dict[str, str], outputs: Dict[int, Dict[str, Any]]
) -> str:
    def output(m: "re.Match[str]") -> str:
        n, name = int(m.group(1)), m.group(2)
        if n not in outputs or name not in outputs[n]:
            raise KeyError(
                f"${{{n}.{name}}} is not available (call {n} failed or has no output {name!r})"
            )
        return str(outputs[n][name])

    value = OUTPUT_REF.sub(output, value)
    for key, secret in secrets.items():
        value = value.replace("{{" + key + "}}", secret)
    for key, make in GENERATED.items():
        while "{{" + key + "}}" in value:
            value = value.replace("{{" + key + "}}", make(), 1)
    return value


def depends_on(call: Dict[str, Any]) -> Set[int]:
    deps: Set[int] = set()
    for v in (call.get("args") or {}).values():
        deps.update(int(m.group(1)) for m in OUTPUT_REF.finditer(str(v)))
    return deps


def load_folder(folder: str) -> None:
    """(Re)loads the generated keywords; a reloaded file replaces its keywords"""
    if folder not in sys.path:
        sys.path.insert(0, folder)
    load_keywords(folder)


def run_chain(
    calls: List[Dict[str, Any]],
    secrets: Dict[str, str],
    session,
    skip: Set[int] = frozenset(),
    on_call: Optional[Callable[[CallResult], None]] = None,
) -> List[CallResult]:
    """Runs the calls in order on a fresh browser. ``session`` is the _kc_session module.
    The browser refuses risky clicks meanwhile (delete, pay, send, ...; see VERIFY_GUARD_JS).
    """
    guard = getattr(
        session, "guard", None
    )  # folders written by an older SDK have no guard
    if guard:
        guard(True)
    session.close_session()
    results: List[CallResult] = []
    outputs: Dict[int, Dict[str, Any]] = {}
    failed: Set[int] = set()
    for i, call in enumerate(calls, start=1):
        r = CallResult(i, call.get("keyword", ""))
        results.append(r)
        if i in skip or depends_on(call) & (failed | set(skip)):
            r.skipped = True
            r.error = "skipped: depends on a call that failed or was left out"
            failed.add(i)
            if on_call:
                on_call(r)
            continue
        between = _failed_between(call, i, failed)
        if between:
            # a "… Changed" check compares with an earlier reading: an action in between that
            # failed makes it fail too, and that is not the check's fault (no fix is asked for it)
            r.skipped = True
            r.error = f"skipped: call {between} between the two readings failed"
            failed.add(i)
            if on_call:
                on_call(r)
            continue
        func = keyword_registry.get(r.keyword)
        if func is None:
            r.error = f"keyword {r.keyword!r} is not defined in the generated files"
            failed.add(i)
            if on_call:
                on_call(r)
            continue
        try:
            kwargs = {
                k: fill_value(str(v), secrets, outputs)
                for k, v in (call.get("args") or {}).items()
            }
            accepted = inspect.signature(func).parameters
            if not any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in accepted.values()
            ):
                kwargs = {k: v for k, v in kwargs.items() if k in accepted}
            value = func(**kwargs)
            r.outputs = value if isinstance(value, dict) else {}
            outputs[i] = r.outputs
            r.ok = True
        except Exception:
            r.error = mask_secrets(_trimmed_traceback(), secrets)
            blocked = _blocked_click(session.current_page())
            if blocked:
                r.error += (
                    f"\n\nSafe mode refused the click on {blocked!r} while checking the keywords: only items "
                    f'named "Discovery Test …" that this check created may be deleted, and nothing may be paid, sent or archived.'
                )
            r.page = page_text_for(session.current_page())
            if r.page:
                r.page = {k: mask_secrets(v, secrets) for k, v in r.page.items()}
            failed.add(i)
        if on_call:
            on_call(r)
    session.close_session()
    if guard:
        guard(False)
    return results


CHANGE_CHECK = re.compile(r"\bchanged?$", re.IGNORECASE)


def _failed_between(call: Dict[str, Any], position: int, failed: Set[int]) -> int:
    """For a "… Changed" check: the first failed call after the reading it compares with, else 0"""
    if not CHANGE_CHECK.search(call.get("keyword", "").strip()):
        return 0
    refs = depends_on(call)
    if not refs:
        return 0
    return next((n for n in range(min(refs) + 1, position) if n in failed), 0)


def _blocked_click(page) -> str:
    """The text of a click the guard refused on this page, or ''"""
    if page is None:
        return ""
    try:
        return (
            page.evaluate(
                "() => { const t = sessionStorage.getItem('kcBlocked') || ''; sessionStorage.removeItem('kcBlocked'); return t; }"
            )
            or ""
        )
    except Exception:
        return ""


# Playwright adds the whole page to a failed check ("Aria snapshot:" and an indented YAML tree).
# The page is sent separately, so it is cut from errors: otherwise it buries the actual message.
_ARIA_SNAPSHOT = re.compile(
    r"\n*Aria snapshot:\n(?:[ \t]*-.*(?:\n|$)|[ \t]+\S.*(?:\n|$))*"
)
# Traceback frames inside Playwright itself say nothing about the generated code
_PLAYWRIGHT_FRAME = re.compile(
    r'  File "[^"]*[/\\]playwright[/\\][^"]*", line \d+, in .*\n(?:    .*\n)*'
)
_CHAIN = re.compile(
    r"\n\s*(?:During handling of the above exception, another exception occurred:|The above exception was the direct cause of the following exception:)\s*\n"
)
_FRAME_LINE = re.compile(
    r"^(?:Traceback \(most recent call last\):|  File \".*|    .*)$"
)


def clean_traceback(text: str, limit: int = 4000) -> str:
    """The traceback without page dumps and Playwright's own frames; long ones keep both ends."""
    text = _PLAYWRIGHT_FRAME.sub("", _ARIA_SNAPSHOT.sub("\n", text)).strip()
    if len(text) <= limit:
        return text
    head = limit // 3
    return text[:head] + "\n…\n" + text[-(limit - head) :]


def short_error(text: str, limit: int = 1000) -> str:
    """For people: the exception messages only, the last raised first (it is usually the clearest)."""
    blocks = []
    for block in _CHAIN.split(clean_traceback(text, limit=100_000)):
        lines = [line for line in block.splitlines() if not _FRAME_LINE.match(line)]
        message = "\n".join(lines).strip()
        if message:
            blocks.append(message)
    return (
        "\n\nWhile handling:\n".join(reversed(blocks))[:limit] or text.strip()[:limit]
    )


def _trimmed_traceback(limit: int = 4000) -> str:
    return clean_traceback(traceback.format_exc(), limit)


def file_of(keyword: str, files: Dict[str, str]) -> Optional[str]:
    """The generated file that defines a keyword"""
    pattern = re.compile(r"@keyword\(\s*['\"]" + re.escape(keyword) + r"['\"]")
    for name, code in files.items():
        if pattern.search(code):
            return name
    return None
