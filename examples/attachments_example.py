"""Attachments - keep evidence with the run results.

Keycase is technology agnostic: ``attach()`` takes whatever your tooling produces
(a file path, bytes or a file-like object). These keywords use only the standard
library, so the example runs anywhere; in a real project the bytes would come from
your browser / mobile / desktop driver, HTTP client, CLI tool or logger.

Run it locally (no server needed) to see where the files go::

    python examples/attachments_example.py

Connected to a Keycase server, the same keywords upload the files instead, and they
appear with the step (or flow) in the run results.
"""

import json
import logging
import struct
import zlib
from collections import deque
from typing import Deque

from keycase_agent import OnStepFailure, attach, input_param, keyword, output_param

logger = logging.getLogger("examples.attachments")


# ─── Keep the last log lines, so a failure can attach them ──────────────────


class RecentLogs(logging.Handler):
    """Remembers the most recent log lines of this example."""

    def __init__(self, size: int = 50) -> None:
        super().__init__()
        self.lines: Deque[str] = deque(maxlen=size)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


recent_logs = RecentLogs()
logger.addHandler(recent_logs)
logger.setLevel(logging.INFO)


# ─── Keywords ────────────────────────────────────────────────────────────────


@keyword("Attachments Write Report")
@input_param("title", type="string", required=True, description="Report title")
@output_param("lines", type="string", description="Number of lines written")
def write_report(title: str) -> dict:
    """Attach generated text (a log, a report, command output...)."""
    lines = [title, "=" * len(title), "checked: 3", "warnings: 0"]
    logger.info("Report '%s' written", title)
    attach("\n".join(lines).encode(), name="report.txt")
    return {"lines": str(len(lines))}


@keyword("Attachments Fetch Status")
@input_param("service", type="string", required=True, description="Service name")
@output_param("status", type="string", description="Reported status")
def fetch_status(service: str) -> dict:
    """Attach a response body. Here it is built locally; normally it comes from
    your HTTP client, e.g. ``attach(response.content, name="status.json")``."""
    response = {"service": service, "status": "ok", "latencyMs": 42}
    logger.info("Service %s status: %s", service, response["status"])
    attach(json.dumps(response, indent=2).encode(), name=f"{service}-status.json")
    return {"status": response["status"]}


@keyword("Attachments Render Chart")
@input_param("values", type="string", required=True, description="Comma separated")
def render_chart(values: str) -> dict:
    """Attach an image made in memory. With a UI driver this is where you would
    attach its screenshot bytes, e.g. ``attach(driver.screenshot(), name=...)``."""
    numbers = [int(v) for v in values.split(",")]
    attach(_bar_chart_png(numbers), name="chart.png")
    logger.info("Chart rendered for %d values", len(numbers))
    return {}


@keyword("Attachments Check Limit")
@input_param("value", type="string", required=True, description="Measured value")
@input_param("limit", type="string", required=True, description="Maximum allowed")
def check_limit(value: str, limit: str) -> dict:
    """Fails when the value is over the limit - the failure hook below then runs."""
    logger.info("Checking %s against limit %s", value, limit)
    if float(value) > float(limit):
        raise AssertionError(f"value {value} is over the limit {limit}")
    return {}


# ─── Evidence on failure ─────────────────────────────────────────────────────


@OnStepFailure
def attach_failure_evidence(failure) -> None:
    """Runs when any keyword raises; attachments land on the failed step.

    Attach whatever your tooling can capture at this moment: a screenshot, the
    page or screen source, recent logs, a recording...
    """
    attach("\n".join(recent_logs.lines).encode(), name="recent-logs.txt")
    summary = {
        "flow": failure.flow_name,
        "step": failure.step_order,
        "keyword": failure.keyword_name,
        "instance": failure.instance_name,
        "error": type(failure.error).__name__,
        "message": failure.message,
    }
    attach(json.dumps(summary, indent=2).encode(), name="failure.json")


# ─── Helpers ─────────────────────────────────────────────────────────────────


def _bar_chart_png(values, bar=24, gap=8, height=120) -> bytes:
    """A tiny bar chart as PNG bytes, using only the standard library."""
    top = max(values) or 1
    width = len(values) * (bar + gap) + gap
    rows = []
    for y in range(height):
        row = bytearray([0])  # filter type: none
        for x in range(width):
            index, offset = divmod(x - gap, bar + gap)
            filled = (
                x >= gap
                and offset < bar
                and index < len(values)
                and height - y <= values[index] * (height - 10) // top
            )
            row += bytes((37, 99, 235) if filled else (248, 250, 252))
        rows.append(bytes(row))

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(b"".join(rows)))
        + chunk(b"IEND", b"")
    )


# ─── Run locally ─────────────────────────────────────────────────────────────


def _step(step_id: int, instance_id: int) -> dict:
    return {"id": step_id, "instanceId": instance_id, "sequenceOrder": step_id - 1}


def _instance(instance_id: int, keyword_name: str, **params: str) -> dict:
    return {
        "id": instance_id,
        "name": f"example {instance_id}",
        "keywordId": instance_id,
        "keywordName": keyword_name,
        "params": [
            {
                "id": instance_id * 10 + i,
                "name": name,
                "direction": "input",
                "type": "string",
                "isMandatory": True,
                "value": value,
            }
            for i, (name, value) in enumerate(params.items())
        ],
    }


if __name__ == "__main__":
    from keycase_agent import ExecutionManager

    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("keycase_agent").setLevel(logging.WARNING)
    logger.propagate = False  # still collected by RecentLogs, just not printed
    plan = {
        "keywordInstances": [
            _instance(1, "Attachments Write Report", title="Nightly check"),
            _instance(2, "Attachments Fetch Status", service="billing"),
            _instance(3, "Attachments Render Chart", values="3,7,4,9"),
            _instance(4, "Attachments Check Limit", value="9", limit="8"),
        ],
        "flows": [
            {
                "id": 1,
                "flowId": 1,
                "name": "Attachments demo",
                "runMode": "CONTINUE_ON_FAILURE",
                "steps": [_step(i, i) for i in range(1, 5)],
                "connections": [],
            }
        ],
    }

    manager = ExecutionManager(mode="local", attachments_dir="keycase-results")
    output = manager.execute_local(plan, run_id="attachments-demo")

    for flow in output["result"]["flowResults"]:
        print(f"{flow['name']}: {flow['status']} - {flow['message'] or 'ok'}")
        for item in flow.get("attachments", []):
            print(f"  step {item['stepOrder']}  {item['kind']:<10} {item['path']}")
