"""Tests for run attachments (attach() and AttachmentUploader)."""

import io
import json
import threading
import time
from concurrent.futures import Future
from unittest.mock import MagicMock, patch

import pytest

from keycase_agent.attachments import (
    ALLOWED_TYPES,
    AttachmentUploader,
    UploadQueue,
    attach,
    prepare_attachment,
)
from keycase_agent.execution_context import (
    clear_context,
    set_attachment_sink,
    set_context,
    set_step,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


@pytest.fixture(autouse=True)
def _reset_context():
    clear_context()
    yield
    clear_context()


def _done(value):
    f = Future()
    f.set_result(value)
    return f


def _in_step(sink, flow_id=12, step_order=3):
    set_context(88, 4)
    set_attachment_sink(sink)
    set_step(flow_id, step_order)


def _response(status, body=None, text=""):
    r = MagicMock()
    r.status_code = status
    if body is None:
        r.json.side_effect = ValueError("no json")
    else:
        r.json.return_value = body
    r.text = text or (json.dumps(body) if body is not None else "")
    return r


# ─── prepare_attachment ──────────────────────────────────────────────────────


class TestPrepareAttachment:
    def test_file_path(self, tmp_path):
        f = tmp_path / "login.png"
        f.write_bytes(PNG)
        data, name, mime, kind = prepare_attachment(str(f))
        assert (data, name, mime, kind) == (PNG, "login.png", "image/png", "SCREENSHOT")

    def test_pathlike(self, tmp_path):
        f = tmp_path / "trace.zip"
        f.write_bytes(b"PK\x03\x04" + b"\x00" * 10)
        _, name, mime, kind = prepare_attachment(f)
        assert (name, mime, kind) == ("trace.zip", "application/zip", "TRACE")

    @pytest.mark.parametrize(
        "data,mime,kind",
        [
            (PNG, "image/png", "SCREENSHOT"),
            (JPEG, "image/jpeg", "SCREENSHOT"),
            (b"GIF89a" + b"\x00" * 10, "image/gif", "SCREENSHOT"),
            (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp", "SCREENSHOT"),
            (b"\x1a\x45\xdf\xa3" + b"\x00" * 10, "video/webm", "VIDEO"),
            (b"\x00\x00\x00\x18ftypmp42", "video/mp4", "VIDEO"),
            (b'{"status": "ok"}', "application/json", "LOG"),
            (b"line 1\nline 2\n", "text/plain", "LOG"),
        ],
    )
    def test_bytes_are_sniffed(self, data, mime, kind):
        _, name, got_mime, got_kind = prepare_attachment(data)
        assert (got_mime, got_kind) == (mime, kind)
        assert name.startswith("attachment.")

    def test_name_extension_wins_over_sniffing(self):
        _, name, mime, _ = prepare_attachment(b"plain text", name="out.log")
        assert (name, mime) == ("out.log", "text/plain")

    def test_explicit_mime_and_kind(self):
        _, _, mime, kind = prepare_attachment(
            PNG, name="x", mime_type="IMAGE/PNG", kind="other"
        )
        assert (mime, kind) == ("image/png", "OTHER")

    def test_file_like_object(self):
        buf = io.BytesIO(PNG)
        data, _, mime, _ = prepare_attachment(buf, name="shot.png")
        assert data == PNG and mime == "image/png"

    def test_text_file_like_is_encoded(self):
        _, _, mime, _ = prepare_attachment(io.StringIO("hello"), name="run.txt")
        assert mime == "text/plain"

    @pytest.mark.parametrize(
        "kwargs,message",
        [
            ({"source": b""}, "empty"),
            ({"source": b"<html></html>", "name": "page.html"}, "not allowed"),
            ({"source": b"<svg/>", "name": "icon.svg"}, "not allowed"),
            ({"source": b"\x00\x01\xfe\xff\x80"}, "could not determine"),
            ({"source": PNG, "kind": "MALWARE"}, "kind must be"),
        ],
    )
    def test_rejections(self, kwargs, message):
        with pytest.raises(ValueError, match=message):
            prepare_attachment(**kwargs)

    def test_too_large(self):
        big = PNG + b"\x00" * ALLOWED_TYPES["image/png"]
        with pytest.raises(ValueError, match="maximum"):
            prepare_attachment(big, name="big.png")

    def test_missing_file(self, tmp_path):
        with pytest.raises(OSError):
            prepare_attachment(str(tmp_path / "nope.png"))


# ─── attach() ────────────────────────────────────────────────────────────────


class TestAttach:
    def test_attaches_to_current_step(self):
        sink = MagicMock(return_value=_done("att-1"))
        _in_step(sink, flow_id=12, step_order=3)

        assert attach(PNG, name="login.png") is None  # queued, returns at once
        sink.assert_called_once_with(12, 3, PNG, "login.png", "image/png", "SCREENSHOT")

    def test_wait_returns_the_id(self):
        _in_step(MagicMock(return_value=_done("att-1")))
        assert attach(PNG, name="login.png", wait=True) == "att-1"

    def test_wait_timeout_never_raises(self):
        _in_step(MagicMock(return_value=Future()))  # never completes
        assert attach(PNG, wait=True, timeout=0.01) is None

    def test_closed_queue_never_raises(self):
        _in_step(MagicMock(side_effect=RuntimeError("the run has finished")))
        assert attach(PNG, wait=True) is None

    def test_flow_scope_has_no_step(self):
        sink = MagicMock(return_value=_done("att-2"))
        _in_step(sink)
        attach(PNG, name="session.png", scope="flow")
        assert sink.call_args[0][1] is None

    def test_outside_a_step_is_ignored(self):
        sink = MagicMock()
        set_context(88, 4)
        set_attachment_sink(sink)  # run context but no step
        assert attach(PNG) is None
        sink.assert_not_called()

    def test_without_sink_is_ignored(self):
        set_context(88, 4)
        set_step(12, 0)
        assert attach(PNG) is None

    def test_invalid_file_never_raises(self):
        sink = MagicMock()
        _in_step(sink)
        assert attach(b"<html/>", name="page.html") is None
        assert attach("/definitely/not/here.png") is None
        assert attach(PNG, scope="everything") is None
        sink.assert_not_called()

    def test_sink_errors_never_raise(self):
        _in_step(MagicMock(side_effect=RuntimeError("boom")))
        assert attach(PNG) is None


# ─── AttachmentUploader ──────────────────────────────────────────────────────


REGISTERED = {
    "id": "a3f9",
    "upload": {
        "method": "PUT",
        "url": "https://bucket.r2.example/key?sig=1",
        "headers": {"Content-Type": "image/png", "Content-Length": str(len(PNG))},
    },
}


def _uploader():
    return AttachmentUploader(
        "http://test/api/", token_provider=lambda: "tok", retries=1
    )


def _upload(uploader, run_id=88):
    return uploader.upload(
        4, run_id, 12, 3, PNG, "login.png", "image/png", "SCREENSHOT"
    )


@patch("keycase_agent.attachments.requests.request")
class TestAttachmentUploader:
    def test_register_put_complete(self, request):
        request.side_effect = [
            _response(201, REGISTERED),
            _response(200),
            _response(200, {"id": "a3f9"}),
        ]
        assert _upload(_uploader()) == "a3f9"

        register, put, complete = request.call_args_list
        assert register.args == (
            "POST",
            "http://test/api/projects/4/runs/88/attachments",
        )
        assert register.kwargs["json"] == {
            "flowId": 12,
            "stepOrder": 3,
            "kind": "SCREENSHOT",
            "fileName": "login.png",
            "mimeType": "image/png",
            "sizeBytes": len(PNG),
        }
        assert register.kwargs["headers"] == {"Authorization": "Bearer tok"}

        assert put.args == ("PUT", "https://bucket.r2.example/key?sig=1")
        assert put.kwargs["data"] == PNG
        assert put.kwargs["headers"] == REGISTERED["upload"]["headers"]
        assert (
            "Authorization" not in put.kwargs["headers"]
        )  # never send the token to storage

        assert complete.args == (
            "POST",
            "http://test/api/projects/4/runs/88/attachments/a3f9/complete",
        )

    def test_endpoint_missing_disables_run(self, request):
        request.return_value = _response(404, None, text="<html>Not found</html>")
        uploader = _uploader()
        assert _upload(uploader) is None
        assert _upload(uploader) is None
        assert request.call_count == 1  # second attach makes no request
        # other runs are unaffected
        request.side_effect = [
            _response(201, REGISTERED),
            _response(200),
            _response(200, {}),
        ]
        assert _upload(uploader, run_id=89) == "a3f9"

    def test_keycase_404_does_not_disable(self, request):
        request.return_value = _response(404, {"code": 4000, "message": "not found"})
        uploader = _uploader()
        _upload(uploader)
        _upload(uploader)
        assert request.call_count == 2

    def test_storage_not_configured_disables_run(self, request):
        request.return_value = _response(
            503, {"code": 5206, "message": "not configured"}
        )
        uploader = _uploader()
        assert _upload(uploader) is None
        assert _upload(uploader) is None
        assert request.call_count == 1

    def test_validation_error_from_server(self, request):
        request.return_value = _response(
            400, {"code": 5200, "message": "run not active"}
        )
        assert _upload(_uploader()) is None
        assert request.call_count == 1

    def test_failed_put_skips_complete(self, request):
        request.side_effect = [
            _response(201, REGISTERED),
            _response(403, None, "SignatureDoesNotMatch"),
        ]
        assert _upload(_uploader()) is None
        assert request.call_count == 2

    def test_retries_server_errors(self, request):
        request.side_effect = [
            _response(502),
            _response(201, REGISTERED),
            _response(200),
            _response(200, {}),
        ]
        assert _upload(_uploader()) == "a3f9"

    def test_gives_up_after_retries(self, request):
        request.return_value = _response(500)
        with pytest.raises(RuntimeError):
            _upload(_uploader())
        assert request.call_count == 2  # 1 + retries

    def test_no_token(self, request):
        uploader = AttachmentUploader("http://test/api", token_provider=lambda: None)
        assert _upload(uploader) is None
        request.assert_not_called()


# ─── UploadQueue ─────────────────────────────────────────────────────────────


ARGS = (12, 3, PNG, "a.png", "image/png", "SCREENSHOT")


class TestUploadQueue:
    def test_runs_in_background_and_drains(self):
        release = threading.Event()
        calls = []

        def upload(*args):
            release.wait(5)
            calls.append(args)
            return "att-1"

        queue = UploadQueue(upload)
        future = queue.submit(*ARGS)
        assert not future.done() and queue.pending == 1  # submit did not block
        release.set()
        assert queue.drain(timeout=5) is True
        assert future.result() == "att-1" and calls == [ARGS] and queue.pending == 0
        queue.close()

    def test_drain_timeout(self):
        release = threading.Event()
        queue = UploadQueue(lambda *a: release.wait(5))
        queue.submit(*ARGS)
        assert queue.drain(timeout=0.05) is False
        release.set()
        queue.close()

    def test_upload_errors_are_swallowed(self):
        queue = UploadQueue(MagicMock(side_effect=RuntimeError("network down")))
        future = queue.submit(*ARGS)
        assert queue.drain(timeout=5) is True
        assert future.result() is None
        queue.close()

    def test_close_cancels_queued_and_rejects_new(self):
        release = threading.Event()
        queue = UploadQueue(lambda *a: release.wait(5), workers=1)
        running = queue.submit(*ARGS)
        waiting = queue.submit(*ARGS)
        time.sleep(0.05)
        assert queue.close() == 1
        assert waiting.cancelled() and not running.cancelled()
        with pytest.raises(RuntimeError):
            queue.submit(*ARGS)
        release.set()

    def test_back_pressure_bounds_memory(self):
        release = threading.Event()
        queue = UploadQueue(lambda *a: release.wait(5), max_pending_bytes=len(PNG) + 1)
        queue.submit(*ARGS)  # fills the queue
        second_done = threading.Event()

        def second():
            queue.submit(*ARGS)
            second_done.set()

        threading.Thread(target=second, daemon=True).start()
        assert not second_done.wait(0.1)  # blocked: no room
        release.set()
        assert second_done.wait(5)  # room again once the first finished
        queue.drain(timeout=5)
        queue.close()

    def test_single_file_larger_than_limit_still_goes(self):
        queue = UploadQueue(lambda *a: "ok", max_pending_bytes=1)
        assert queue.submit(*ARGS).result(timeout=5) == "ok"
        queue.close()


# ─── ExecutionManager integration ────────────────────────────────────────────


def test_execution_manager_uploads_before_results():
    """A keyword calling attach() is uploaded for its flow/step, before results are sent."""
    from keycase_agent.decorators import keyword, keyword_registry
    from keycase_agent.execution_manager import ExecutionManager

    events = []

    @keyword("Attach Something")
    def attach_something():
        attach(PNG, name="evidence.png")
        return {}

    uploader = MagicMock()
    uploader.upload.side_effect = lambda *a: events.append(("upload", a)) or "att-1"

    def send_result(project_id, run_id, result):
        events.append(("result", result))

    manager = ExecutionManager(
        send_result_callback=send_result,
        update_status_callback=lambda busy: None,
        attachment_uploader=uploader,
    )
    plan = {
        "keywordInstances": [
            {
                "id": 501,
                "name": "inst",
                "keywordId": 9,
                "keywordName": "Attach Something",
                "params": [],
            }
        ],
        "flows": [
            {
                "id": 12,
                "flowId": 7,
                "runMode": "CONTINUE_ON_FAILURE",
                "name": "f",
                "steps": [{"id": 1, "instanceId": 501, "sequenceOrder": 0}],
                "connections": [],
            }
        ],
    }
    try:
        with patch("keycase_agent.execution_manager.progress_event"), patch(
            "keycase_agent.execution_manager.completed_execution"
        ):
            manager._process_plan(4, 88, json.dumps(plan))
    finally:
        keyword_registry.keywords.pop("Attach Something", None)

    assert [e[0] for e in events] == ["upload", "result"]
    assert events[0][1] == (
        4,
        88,
        12,
        0,
        PNG,
        "evidence.png",
        "image/png",
        "SCREENSHOT",
    )
    assert events[1][1]["flowResults"][0]["status"] == "PASSED"


def _run_plan(keyword_name, uploader, drain_timeout=300.0):
    """Run a one-flow, one-step plan; returns the posted result (or None)."""
    from keycase_agent.execution_manager import ExecutionManager

    posted = []
    manager = ExecutionManager(
        send_result_callback=lambda p, r, result: posted.append(result),
        update_status_callback=lambda busy: None,
        attachment_uploader=uploader,
        attachment_drain_timeout=drain_timeout,
    )
    plan = {
        "keywordInstances": [
            {
                "id": 501,
                "name": "inst-a",
                "keywordId": 9,
                "keywordName": keyword_name,
                "params": [],
            }
        ],
        "flows": [
            {
                "id": 12,
                "flowId": 7,
                "runMode": "CONTINUE_ON_FAILURE",
                "name": "Login flow",
                "steps": [{"id": 1, "instanceId": 501, "sequenceOrder": 0}],
                "connections": [],
            }
        ],
    }
    with patch("keycase_agent.execution_manager.progress_event"), patch(
        "keycase_agent.execution_manager.completed_execution"
    ):
        manager._process_plan(4, 88, json.dumps(plan))
    return posted[0] if posted else None


@pytest.fixture
def registry():
    """Register keywords / failure hooks for one test and remove them afterwards."""
    from keycase_agent.decorators import keyword_registry, on_step_failure_hooks

    names = []
    hooks_before = list(on_step_failure_hooks)
    yield names
    for name in names:
        keyword_registry.keywords.pop(name, None)
    on_step_failure_hooks[:] = hooks_before


def test_results_wait_for_background_uploads(registry):
    from keycase_agent.decorators import keyword

    events = []
    registry.append("Slow Attach")

    @keyword("Slow Attach")
    def slow_attach():
        attach(PNG, name="a.png")
        events.append("keyword returned")
        return {}

    uploader = MagicMock()
    uploader.upload.side_effect = (
        lambda *a: (time.sleep(0.1), events.append("uploaded"))[1] or "x"
    )

    result = _run_plan("Slow Attach", uploader)
    events.append("result")
    # the keyword did not wait for the upload, the result did
    assert events == ["keyword returned", "uploaded", "result"]
    assert result["flowResults"][0]["status"] == "PASSED"


def test_results_sent_when_uploads_hang(registry):
    from keycase_agent.decorators import keyword

    registry.append("Hanging Attach")
    release = threading.Event()

    @keyword("Hanging Attach")
    def hanging_attach():
        attach(PNG, name="a.png")
        return {}

    uploader = MagicMock()
    uploader.upload.side_effect = lambda *a: release.wait(5)
    try:
        result = _run_plan("Hanging Attach", uploader, drain_timeout=0.1)
    finally:
        release.set()
    assert result is not None and result["flowResults"][0]["status"] == "PASSED"


def test_step_failure_hook_attaches_to_failed_step(registry):
    from keycase_agent.decorators import OnStepFailure, keyword

    registry.append("Broken Step")
    seen = []

    @keyword("Broken Step")
    def broken_step():
        raise AssertionError("button not found")

    @OnStepFailure
    def capture(failure):
        seen.append(failure)
        attach(b"last 20 log lines", name="failure.log")

    @OnStepFailure
    def no_args_hook():
        seen.append("no-args")

    @OnStepFailure
    def broken_hook(failure):
        raise RuntimeError("hook crashed")

    uploader = MagicMock()
    uploader.upload.return_value = "att-1"
    result = _run_plan("Broken Step", uploader)

    failure = seen[0]
    assert (failure.flow_id, failure.flow_name, failure.step_order) == (
        12,
        "Login flow",
        0,
    )
    assert (failure.keyword_name, failure.instance_name) == ("Broken Step", "inst-a")
    assert isinstance(failure.error, AssertionError)
    assert failure.message == "button not found"
    assert seen[1] == "no-args"

    # attached to the failed step (flow 12, step 0)
    uploader.upload.assert_called_once_with(
        4, 88, 12, 0, b"last 20 log lines", "failure.log", "text/plain", "LOG"
    )
    # the crashing hook did not change the outcome
    flow = result["flowResults"][0]
    assert flow["status"] == "FAILED" and flow["message"] == "button not found"


def test_step_failure_hook_not_called_on_success(registry):
    from keycase_agent.decorators import OnStepFailure, keyword

    registry.append("Good Step")
    calls = []

    @keyword("Good Step")
    def good_step():
        return {}

    OnStepFailure(lambda failure: calls.append(failure))
    _run_plan("Good Step", MagicMock())
    assert calls == []


# ─── Local mode ──────────────────────────────────────────────────────────────


def _local_plan(keyword_name, steps=1):
    return {
        "keywordInstances": [
            {
                "id": 501,
                "name": "inst",
                "keywordId": 9,
                "keywordName": keyword_name,
                "params": [],
            }
        ],
        "flows": [
            {
                "id": 12,
                "flowId": 7,
                "runMode": "CONTINUE_ON_FAILURE",
                "name": "Local flow",
                "steps": [
                    {"id": i + 1, "instanceId": 501, "sequenceOrder": i}
                    for i in range(steps)
                ],
                "connections": [],
            }
        ],
    }


def test_local_mode_saves_files_and_lists_them(registry, tmp_path):
    from keycase_agent.decorators import OnStepFailure, keyword
    from keycase_agent.execution_manager import ExecutionManager

    registry.append("Local Evidence")
    paths = []

    @keyword("Local Evidence")
    def local_evidence():
        paths.append(attach(PNG, name="shot.png", wait=True))
        attach(PNG, name="shot.png")  # same name again -> shot-2.png
        attach(b"whole flow", name="flow.log", scope="flow")
        raise AssertionError("nope")

    OnStepFailure(lambda failure: attach(b"hook log", name="../../escape.log"))

    manager = ExecutionManager(mode="local", attachments_dir=str(tmp_path))
    out = manager.execute_local(_local_plan("Local Evidence"), run_id="run-1")

    step_dir = tmp_path / "run-1" / "flow-12" / "step-0"
    assert paths == [str(step_dir / "shot.png")]
    assert (step_dir / "shot.png").read_bytes() == PNG
    assert (step_dir / "shot-2.png").exists()
    assert (step_dir / "escape.log").read_bytes() == b"hook log"  # stayed in its folder
    assert (tmp_path / "run-1" / "flow-12" / "flow" / "flow.log").exists()

    flow = out["result"]["flowResults"][0]
    assert flow["status"] == "FAILED"
    listed = [(a["fileName"], a["stepOrder"], a["kind"]) for a in flow["attachments"]]
    assert listed == [
        ("shot.png", 0, "SCREENSHOT"),
        ("shot.png", 0, "SCREENSHOT"),
        ("flow.log", None, "LOG"),
        ("../../escape.log", 0, "LOG"),
    ]
    assert flow["attachments"][1]["path"] == str(step_dir / "shot-2.png")


def test_local_mode_without_attachments_dir(registry, tmp_path):
    from keycase_agent.decorators import keyword
    from keycase_agent.execution_manager import ExecutionManager

    registry.append("Local Ignored")

    @keyword("Local Ignored")
    def local_ignored():
        assert attach(PNG, wait=True) is None
        return {}

    manager = ExecutionManager(mode="local", attachments_dir=None)
    out = manager.execute_local(_local_plan("Local Ignored"), run_id="run-2")
    flow = out["result"]["flowResults"][0]
    assert flow["status"] == "PASSED" and "attachments" not in flow


def test_local_mode_lists_empty_attachments(registry, tmp_path):
    from keycase_agent.decorators import keyword
    from keycase_agent.execution_manager import ExecutionManager

    registry.append("Local Nothing")

    @keyword("Local Nothing")
    def local_nothing():
        return {}

    manager = ExecutionManager(mode="local", attachments_dir=str(tmp_path))
    out = manager.execute_local(_local_plan("Local Nothing"), run_id="run-3")
    assert out["result"]["flowResults"][0]["attachments"] == []
    assert not (tmp_path / "run-3").exists()  # folders only created when needed


def test_local_save_error_never_raises(tmp_path):
    from keycase_agent.attachments import LocalAttachmentStore

    blocker = tmp_path / "file"
    blocker.write_text("not a folder")
    store = LocalAttachmentStore(blocker, "run")
    assert store.save(12, 0, PNG, "a.png", "image/png", "SCREENSHOT").result() is None


def test_server_results_have_no_local_paths(registry):
    from keycase_agent.decorators import keyword

    registry.append("Server Attach")

    @keyword("Server Attach")
    def server_attach():
        attach(PNG, name="a.png")
        return {}

    uploader = MagicMock()
    uploader.upload.return_value = "att-1"
    result = _run_plan("Server Attach", uploader)
    assert "attachments" not in result["flowResults"][0]
