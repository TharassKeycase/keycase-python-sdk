"""Thread-local execution context.

Holds where the current execution is (run, project, flow, step) so helpers such as
:func:`keycase_agent.attach` can work without the keyword author passing any ids.
"""

import threading
from concurrent.futures import Future
from typing import Any, Callable, Dict, List, Optional

_context = threading.local()

# Signature of the per-run attachment sink installed by the ExecutionManager:
#   sink(flow_id, step_order, data, file_name, mime_type, kind) -> Future of the id
# The future resolves to the attachment id, or None when the upload was skipped.
AttachmentSink = Callable[
    [int, Optional[int], bytes, str, str, str], "Future[Optional[str]]"
]


def set_context(run_id: Any, project_id: Any, step_id: Optional[int] = None) -> None:
    _context.run_id = run_id
    _context.project_id = project_id
    _context.step_id = step_id
    _context.flow_id = None
    _context.step_order = None


def update_step_id(step_id: int) -> None:
    _context.step_id = step_id


def set_step(
    flow_id: Optional[int], step_order: Optional[int], step_id: Optional[int] = None
) -> None:
    """Mark which flow / step is currently executing (None clears it)."""
    _context.flow_id = flow_id
    _context.step_order = step_order
    _context.step_id = step_id
    _context.reported_values = []


def add_reported_value(entry: Dict[str, Any]) -> None:
    """Record a value reported by the running keyword (see report_value)."""
    if not hasattr(_context, "reported_values"):
        _context.reported_values = []
    _context.reported_values.append(entry)


def get_reported_values() -> List[Dict[str, Any]]:
    """Values the current step reported so far."""
    return list(getattr(_context, "reported_values", []))


def set_attachment_sink(sink: Optional[AttachmentSink]) -> None:
    _context.attachment_sink = sink


def get_attachment_sink() -> Optional[AttachmentSink]:
    return getattr(_context, "attachment_sink", None)


def get_context() -> dict:
    return {
        "run_id": getattr(_context, "run_id", None),
        "project_id": getattr(_context, "project_id", None),
        "step_id": getattr(_context, "step_id", None),
        "flow_id": getattr(_context, "flow_id", None),
        "step_order": getattr(_context, "step_order", None),
    }


def clear_context() -> None:
    _context.run_id = None
    _context.project_id = None
    _context.step_id = None
    _context.flow_id = None
    _context.step_order = None
    _context.attachment_sink = None
    _context.reported_values = []
