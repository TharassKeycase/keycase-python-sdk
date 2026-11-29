"""Run attachments: binary artifacts produced while executing a keyword.

Keycase is technology agnostic: anything that can produce a file or bytes can attach
it - a browser driver, a mobile/desktop driver, an HTTP client, a CLI tool, a logger.

Usage inside a keyword::

    from keycase_agent import keyword, attach

    @keyword("Check Dashboard")
    def check_dashboard():
        ...
        attach("dashboard.png")                         # a file path
        attach(png_bytes, name="after-login.png")       # raw bytes
        attach(response.text.encode(), name="response.json")
        attach("session.webm", scope="flow")             # whole flow, not this step

Attachments are best effort: a failed upload is logged and never fails the step.
Uploads run in the background so the keyword is not slowed down; the run waits for
them to finish before its results are posted, as the server requires.
"""

import logging
import mimetypes
import os
import re
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import IO, Any, Callable, Dict, List, Optional, Set, Tuple, Union

import requests

from .execution_context import get_attachment_sink, get_context

logger = logging.getLogger(__name__)

MB = 1024 * 1024

#: Content types accepted by the Keycase server, with their maximum size.
#: Kept in sync with the server so problems are reported locally and clearly.
ALLOWED_TYPES: Dict[str, int] = {
    "image/png": 10 * MB,
    "image/jpeg": 10 * MB,
    "image/webp": 10 * MB,
    "image/gif": 10 * MB,
    "video/webm": 100 * MB,
    "video/mp4": 100 * MB,
    "application/zip": 100 * MB,
    "text/plain": 10 * MB,
    "application/json": 10 * MB,
}

KINDS = ("SCREENSHOT", "VIDEO", "TRACE", "LOG", "OTHER")

_DEFAULT_EXTENSION = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/webm": ".webm",
    "video/mp4": ".mp4",
    "application/zip": ".zip",
    "text/plain": ".txt",
    "application/json": ".json",
}

# Extensions the stdlib does not map (or maps inconsistently across platforms)
_EXTRA_EXTENSIONS = {
    ".webp": "image/webp",
    ".webm": "video/webm",
    ".log": "text/plain",
    ".json": "application/json",
}

Source = Union[str, os.PathLike, bytes, bytearray, memoryview, IO[bytes]]
RunId = Union[int, str]


# ─── Type detection ──────────────────────────────────────────────────────────


# (signature check, content type) - checked in order
_SIGNATURES: Tuple[Tuple[Callable[[bytes], bool], str], ...] = (
    (lambda d: d.startswith(b"\x89PNG\r\n\x1a\n"), "image/png"),
    (lambda d: d.startswith(b"\xff\xd8\xff"), "image/jpeg"),
    (lambda d: d[:6] in (b"GIF87a", b"GIF89a"), "image/gif"),
    (lambda d: d[:4] == b"RIFF" and d[8:12] == b"WEBP", "image/webp"),
    (lambda d: d.startswith(b"\x1a\x45\xdf\xa3"), "video/webm"),
    (lambda d: d[4:8] == b"ftyp", "video/mp4"),
    (lambda d: d.startswith(b"PK\x03\x04"), "application/zip"),
)


def _sniff_mime(data: bytes) -> Optional[str]:
    """Detect a content type from the leading bytes."""
    for matches, mime in _SIGNATURES:
        if matches(data):
            return mime
    stripped = data.lstrip()[:1]
    if stripped in (b"{", b"["):
        return "application/json"
    try:
        data[:4096].decode("utf-8")
        return "text/plain"
    except UnicodeDecodeError:
        return None


def _mime_from_name(name: str) -> Optional[str]:
    ext = os.path.splitext(name)[1].lower()
    if ext in _EXTRA_EXTENSIONS:
        return _EXTRA_EXTENSIONS[ext]
    guessed, _ = mimetypes.guess_type(name)
    return guessed


def _kind_from_mime(mime: str) -> str:
    if mime.startswith("image/"):
        return "SCREENSHOT"
    if mime.startswith("video/"):
        return "VIDEO"
    if mime == "application/zip":
        return "TRACE"
    if mime in ("text/plain", "application/json"):
        return "LOG"
    return "OTHER"


def _read_source(source: Source) -> Tuple[bytes, Optional[str]]:
    """Return (bytes, file name if known)."""
    if isinstance(source, (bytes, bytearray, memoryview)):
        return bytes(source), None
    if isinstance(source, (str, os.PathLike)):
        path = Path(source)
        return path.read_bytes(), path.name
    if hasattr(source, "read"):
        data = source.read()
        if isinstance(data, str):
            data = data.encode("utf-8")
        name = getattr(source, "name", None)
        return bytes(data), os.path.basename(name) if isinstance(name, str) else None
    raise TypeError(f"Unsupported attachment source: {type(source).__name__}")


def prepare_attachment(
    source: Source,
    name: Optional[str] = None,
    kind: Optional[str] = None,
    mime_type: Optional[str] = None,
) -> Tuple[bytes, str, str, str]:
    """Resolve and validate an attachment.

    Returns:
        (data, file_name, mime_type, kind)

    Raises:
        ValueError: unsupported type, empty or too large file, unknown kind
        OSError / TypeError: the source cannot be read
    """
    data, source_name = _read_source(source)
    if not data:
        raise ValueError("attachment is empty")

    file_name = (name or source_name or "").strip()
    mime = (
        (mime_type or "").lower()
        or (_mime_from_name(file_name) if file_name else None)
        or _sniff_mime(data)
    )
    if not mime:
        raise ValueError(
            "could not determine the file type; pass mime_type= or a name with an extension"
        )
    if mime not in ALLOWED_TYPES:
        allowed = ", ".join(sorted(ALLOWED_TYPES))
        raise ValueError(f"file type '{mime}' is not allowed (allowed: {allowed})")
    if len(data) > ALLOWED_TYPES[mime]:
        limit = ALLOWED_TYPES[mime]
        raise ValueError(
            f"attachment is {len(data)} bytes, the maximum for {mime} is {limit} bytes"
        )

    if not file_name:
        file_name = "attachment" + _DEFAULT_EXTENSION.get(mime, "")
    file_name = file_name[:255]

    resolved_kind = (kind or _kind_from_mime(mime)).upper()
    if resolved_kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")

    return data, file_name, mime, resolved_kind


# ─── Public API ──────────────────────────────────────────────────────────────


def attach(
    source: Source,
    name: Optional[str] = None,
    *,
    kind: Optional[str] = None,
    mime_type: Optional[str] = None,
    scope: str = "step",
    wait: bool = False,
    timeout: Optional[float] = None,
) -> Optional[str]:
    """Attach a file to the current run, shown with the flow (or step) in Keycase.

    The file is read and validated immediately (so it may be deleted afterwards) and
    uploaded in the background. The run waits for pending uploads before it reports.

    Args:
        source: file path, bytes, or a binary file-like object
        name: display name (defaults to the file name, or ``attachment.<ext>``)
        kind: SCREENSHOT, VIDEO, TRACE, LOG or OTHER (derived from the type if omitted)
        mime_type: content type (derived from the name or the content if omitted)
        scope: ``"step"`` (default) attaches to the executing step, ``"flow"`` to the flow
        wait: block until the upload has finished and return the attachment id
        timeout: with ``wait=True``, the maximum number of seconds to wait

    Returns:
        With ``wait=True``: the attachment id, or None when nothing was uploaded.
        Otherwise always None (the upload continues in the background).
        Problems are logged; this never raises, attachments must not make a step fail.
    """
    if scope not in ("step", "flow"):
        logger.error("attach(): scope must be 'step' or 'flow', got %r", scope)
        return None

    ctx = get_context()
    if ctx.get("run_id") is None or ctx.get("flow_id") is None:
        logger.warning("attach() called outside a running keyword; ignored")
        return None

    sink = get_attachment_sink()
    if sink is None:
        logger.info(
            "attach(): attachments are not available in this execution mode; ignored"
        )
        return None

    try:
        data, file_name, mime, resolved_kind = prepare_attachment(
            source, name, kind, mime_type
        )
    except (ValueError, OSError, TypeError) as e:
        logger.error("attach(): %s", e)
        return None

    step_order = ctx.get("step_order") if scope == "step" else None
    try:
        future = sink(ctx["flow_id"], step_order, data, file_name, mime, resolved_kind)
        if not wait:
            return None
        return future.result(timeout=timeout)
    except Exception as e:  # never let an attachment fail the step
        logger.error("attach(): upload of '%s' failed: %s", file_name, e)
        return None


# ─── Background upload queue ─────────────────────────────────────────────────


class UploadQueue:
    """Runs uploads for one execution run on a few background threads.

    ``submit`` returns at once unless more than ``max_pending_bytes`` are already
    waiting, in which case it waits for room (so memory stays bounded). ``drain``
    blocks until everything submitted so far is done, or the timeout passes.
    Failures are logged by the worker and never propagate to the caller.
    """

    def __init__(
        self,
        upload: Callable[[int, Optional[int], bytes, str, str, str], Optional[str]],
        workers: int = 2,
        max_pending_bytes: int = 200 * MB,
        name: str = "attachments",
    ) -> None:
        self._upload = upload
        self._max_pending_bytes = max_pending_bytes
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, workers), thread_name_prefix=name
        )
        self._cond = threading.Condition()
        self._pending_bytes = 0
        self._futures: List["Future[Optional[str]]"] = []
        self._closed = False

    def submit(
        self,
        flow_id: int,
        step_order: Optional[int],
        data: bytes,
        file_name: str,
        mime_type: str,
        kind: str,
    ) -> "Future[Optional[str]]":
        size = len(data)
        with self._cond:
            if self._closed:
                raise RuntimeError("the run has finished; attachment not uploaded")
            # Back-pressure: wait while the queue is full (a single big file still fits)
            while (
                not self._closed
                and self._pending_bytes > 0
                and self._pending_bytes + size > self._max_pending_bytes
            ):
                self._cond.wait()
            if self._closed:
                raise RuntimeError("the run has finished; attachment not uploaded")
            self._pending_bytes += size
            future = self._executor.submit(
                self._run, flow_id, step_order, data, file_name, mime_type, kind
            )
            self._futures.append(future)
        return future

    def _run(
        self,
        flow_id: int,
        step_order: Optional[int],
        data: bytes,
        file_name: str,
        mime_type: str,
        kind: str,
    ) -> Optional[str]:
        try:
            return self._upload(flow_id, step_order, data, file_name, mime_type, kind)
        except Exception as e:
            logger.error("Attachment '%s' upload failed: %s", file_name, e)
            return None
        finally:
            with self._cond:
                self._pending_bytes -= len(data)
                self._cond.notify_all()

    @property
    def pending(self) -> int:
        """Number of uploads not finished yet."""
        with self._cond:
            return sum(1 for f in self._futures if not f.done())

    def drain(self, timeout: Optional[float] = None) -> bool:
        """Wait for all submitted uploads. Returns False if some are still running."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            futures = list(self._futures)
        for future in futures:
            remaining = (
                None if deadline is None else max(0.0, deadline - time.monotonic())
            )
            try:
                future.result(timeout=remaining)
            except Exception:
                # TimeoutError -> report below; upload errors were already logged
                if not future.done():
                    return False
        return True

    def close(self) -> int:
        """Stop accepting uploads and cancel those not started. Returns cancelled count."""
        with self._cond:
            self._closed = True
            futures = list(self._futures)
            self._cond.notify_all()
        cancelled = sum(1 for f in futures if f.cancel())
        self._executor.shutdown(wait=False)
        return cancelled


# ─── Local mode ──────────────────────────────────────────────────────────────


_UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_file_name(name: str) -> str:
    """A file name that cannot escape its folder or upset any file system."""
    cleaned = _UNSAFE_CHARS.sub("_", os.path.basename(name.replace("\\", "/")))
    cleaned = cleaned.lstrip(".")[:200]
    return cleaned or "attachment"


class LocalAttachmentStore:
    """Saves attachments to disk when running without a server (local mode).

    Layout: ``<base_dir>/<run_id>/flow-<flow_id>/step-<n>/<file>`` (``flow/`` for
    flow-level attachments). Each saved file is recorded so it can be listed in the
    local results.
    """

    def __init__(self, base_dir: Union[str, os.PathLike], run_id: RunId) -> None:
        self.run_dir = Path(base_dir) / _safe_file_name(str(run_id))
        self.records: List[Dict[str, Any]] = []
        self._lock = threading.Lock()

    def save(
        self,
        flow_id: int,
        step_order: Optional[int],
        data: bytes,
        file_name: str,
        mime_type: str,
        kind: str,
    ) -> "Future[Optional[str]]":
        """Write the file; the returned (completed) future holds its path."""
        future: "Future[Optional[str]]" = Future()
        try:
            future.set_result(
                self._write(flow_id, step_order, data, file_name, mime_type, kind)
            )
        except OSError as e:
            logger.error("Attachment '%s' could not be saved: %s", file_name, e)
            future.set_result(None)
        return future

    def _write(
        self,
        flow_id: int,
        step_order: Optional[int],
        data: bytes,
        file_name: str,
        mime_type: str,
        kind: str,
    ) -> str:
        step_dir = f"step-{step_order}" if step_order is not None else "flow"
        folder = self.run_dir / f"flow-{flow_id}" / step_dir
        safe = _safe_file_name(file_name)
        stem, ext = os.path.splitext(safe)
        with self._lock:  # pick a free name and write atomically w.r.t. other threads
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / safe
            counter = 2
            while target.exists():
                target = folder / f"{stem}-{counter}{ext}"
                counter += 1
            target.write_bytes(data)
            self.records.append(
                {
                    "flowId": flow_id,
                    "stepOrder": step_order,
                    "kind": kind,
                    "fileName": file_name,
                    "mimeType": mime_type,
                    "sizeBytes": len(data),
                    "path": str(target),
                }
            )
        logger.info("Saved attachment '%s' to %s", file_name, target)
        return str(target)

    def add_to_results(self, result: Dict[str, Any]) -> None:
        """Add an ``attachments`` list to each flow result (local results only)."""
        with self._lock:
            records = list(self.records)
        seen: Set[Any] = set()
        for flow in result.get("flowResults", []):
            flow_id = flow.get("id")
            if flow_id in seen:  # e.g. extra ABORTED entries of the same flow
                continue
            seen.add(flow_id)
            flow["attachments"] = [
                {k: v for k, v in r.items() if k != "flowId"}
                for r in records
                if r["flowId"] == flow_id
            ]


# ─── Server upload ───────────────────────────────────────────────────────────


class AttachmentUploader:
    """Uploads attachments to the Keycase server.

    Per attachment: register (get a presigned URL) -> PUT the bytes directly to
    storage -> confirm. If the server does not support attachments (404) or has no
    storage configured (503), attachments are switched off for that run after a
    single log message.
    """

    def __init__(
        self,
        http_url: str,
        token_provider: Callable[[], Optional[str]],
        timeout: float = 30.0,
        upload_timeout: float = 300.0,
        retries: int = 2,
    ) -> None:
        self.http_url = http_url.rstrip("/")
        self.token_provider = token_provider
        self.timeout = timeout
        self.upload_timeout = upload_timeout
        self.retries = retries
        self._disabled_runs: Set[str] = set()
        self._lock = threading.Lock()

    def _is_disabled(self, run_id: RunId) -> bool:
        with self._lock:
            return str(run_id) in self._disabled_runs

    def _disable(self, run_id: RunId, reason: str) -> None:
        with self._lock:
            if str(run_id) in self._disabled_runs:
                return
            self._disabled_runs.add(str(run_id))
        logger.warning("Attachments disabled for run %s: %s", run_id, reason)

    def _request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        """Request with retries on network errors and 5xx (except 503, see upload)."""
        last_error: Optional[Exception] = None
        for attempt in range(self.retries + 1):
            try:
                response = requests.request(method, url, **kwargs)
                if response.status_code < 500 or response.status_code == 503:
                    return response
                last_error = RuntimeError(f"HTTP {response.status_code}")
            except requests.RequestException as e:
                last_error = e
            if attempt < self.retries:
                logger.debug("Retrying %s %s (attempt %d)", method, url, attempt + 2)
        raise RuntimeError(
            f"{method} failed after {self.retries + 1} attempts: {last_error}"
        )

    def upload(
        self,
        project_id: RunId,
        run_id: RunId,
        flow_id: int,
        step_order: Optional[int],
        data: bytes,
        file_name: str,
        mime_type: str,
        kind: str,
    ) -> Optional[str]:
        """Upload one attachment. Returns its id, or None if skipped or failed."""
        if self._is_disabled(run_id):
            return None

        token = self.token_provider()
        if not token:
            logger.error("Attachment '%s' skipped: no authentication token", file_name)
            return None
        auth = {"Authorization": f"Bearer {token}"}
        base = f"{self.http_url}/projects/{project_id}/runs/{run_id}/attachments"

        # 1. register
        response = self._request(
            "POST",
            base,
            json={
                "flowId": flow_id,
                "stepOrder": step_order,
                "kind": kind,
                "fileName": file_name,
                "mimeType": mime_type,
                "sizeBytes": len(data),
            },
            headers=auth,
            timeout=self.timeout,
        )
        if response.status_code == 404 and not _is_keycase_error(response):
            self._disable(
                run_id, "the server does not support attachments (upgrade the server)"
            )
            return None
        if response.status_code == 503:
            self._disable(run_id, "attachment storage is not configured on the server")
            return None
        if response.status_code != 201:
            logger.error(
                "Attachment '%s' rejected by server (HTTP %s): %s",
                file_name,
                response.status_code,
                _error_message(response),
            )
            return None
        registered = response.json()
        attachment_id = str(registered["id"])
        upload = registered["upload"]

        # 2. upload the bytes directly to storage (no Authorization header here)
        put = self._request(
            upload.get("method", "PUT"),
            upload["url"],
            data=data,
            headers=upload.get("headers", {}),
            timeout=self.upload_timeout,
        )
        if not (200 <= put.status_code < 300):
            logger.error(
                "Attachment '%s' upload failed (HTTP %s)", file_name, put.status_code
            )
            return None

        # 3. confirm
        done = self._request(
            "POST",
            f"{base}/{attachment_id}/complete",
            headers=auth,
            timeout=self.timeout,
        )
        if done.status_code != 200:
            logger.error(
                "Attachment '%s' could not be confirmed (HTTP %s): %s",
                file_name,
                done.status_code,
                _error_message(done),
            )
            return None

        logger.info(
            "Attached '%s' (%d bytes) to flow %s step %s",
            file_name,
            len(data),
            flow_id,
            step_order,
        )
        return attachment_id


def _error_message(response: requests.Response) -> str:
    try:
        body = response.json()
        if isinstance(body, dict):
            return str(body.get("message") or body)
        return str(body)
    except ValueError:
        return response.text[:300]


def _is_keycase_error(response: requests.Response) -> bool:
    """A 404 with a Keycase error body (e.g. run not found) is not 'endpoint missing'."""
    try:
        body = response.json()
        return isinstance(body, dict) and "code" in body
    except ValueError:
        return False
