# Changelog

All notable changes to the Keycase Agent SDK will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Nothing yet

## [0.2.0b2] - 2026-11-29

### Added
- **Per-step results**: each flow result now includes `stepResults` with every
  step's status (`PASSED`, `FAILED`, `NOT_RUN`, `SKIPPED`) and duration in
  milliseconds, measured with a monotonic clock. Keycase shows the durations on
  the steps of the run results. Time spent in `@OnStepFailure` hooks is not
  counted in the failed step's duration.
- Servers that do not know `stepResults` yet reject it as a schema mismatch
  (code 4002); the agent then resends the result once without it, so no
  results are lost.

## [0.2.0b1] - 2026-11-29

### Added
- **Run attachments**: `attach()` uploads files produced by a keyword
  (screenshots, videos, traces, logs) so they appear with the step - or the
  whole flow - in the Keycase run results. Technology agnostic: accepts a file
  path, bytes or a binary file-like object; the type is derived from the name
  or the content. Files go straight to object storage through a presigned URL.
  Attachments are best effort: problems are logged and never fail a step.
  Requires a Keycase server with attachment support; on older servers (404) or
  without storage configured (503) attachments are switched off for the run.
- Attachments upload in the background (`attach()` returns at once; memory is
  bounded). The run waits for them before posting results, up to
  `ExecutionManager(attachment_drain_timeout=300)` seconds.
  `attach(..., wait=True)` blocks and returns the attachment id.
- **`@OnStepFailure` hook**: runs when a keyword raises, with a `StepFailure`
  (flow, step, keyword, instance, error, message), while the failed step is
  still current - so `attach()` in the hook lands on the failed step.
- **Attachments in local mode**: `attach()` saves files to
  `keycase-results/<run_id>/flow-<id>/step-<n>/` (configurable with
  `ExecutionManager(attachments_dir=...)`, `None` to ignore) and each local flow
  result lists them under `attachments` with their path.
- Execution context now tracks the current `flow_id` and `step_order`.
- `examples/attachments_example.py`: attachments and `@OnStepFailure` with the
  standard library only; runs locally with `python examples/attachments_example.py`.

### Changed
- Requires Python 3.10 or newer (3.8 and 3.9 are end-of-life and no longer
  available on current CI runners). Older Pythons stay on 0.1.0b3.

### Fixed
- `keycase_agent.__version__` now matches the package version.

## [0.1.0b3] - 2026-07-14

### Fixed
- `_update_status` sent the raw string `"AGENT_STATUS_NOTIFY"` instead of the
  `WebSocketEventType.AGENT_STATUS_NOTIFY` enum member, so the event name was
  transmitted uppercase and unrecognized by the server (logged as `Unknown
  event received`). Agent busy/available status updates were silently
  dropped as a result.

## [0.1.0b1] - 2024-12-10

### Added
- Initial release of Keycase Agent SDK
- `@keyword` decorator for registering automation keywords
- `@param`, `@input_param`, `@output_param` decorators for parameter metadata
- Parameter validation (name matching, required parameters)
- WebSocket-based connection to Keycase server
- Local execution mode for standalone testing
- Automatic reconnection with exponential backoff
- Token refresh management
- Execution hooks (`@BeforeRun`, `@AfterRun`)
- `get_keyword_schema()` and `get_all_keyword_schemas()` for schema generation
- Support for parameter choices (dropdown rendering)
- Comprehensive type hints throughout the codebase
- Example keywords (calculator, string operations, advanced features)

### Notes
- Parameter types (number, integer, boolean, object, array) are accepted but treated as strings
- Full type validation planned for Phase 2 (see ROADMAP.md)

[Unreleased]: https://github.com/TharassKeycase/keycase-python-sdk/compare/v0.2.0b2...HEAD
[0.2.0b2]: https://github.com/TharassKeycase/keycase-python-sdk/compare/v0.2.0b1...v0.2.0b2
[0.2.0b1]: https://github.com/TharassKeycase/keycase-python-sdk/compare/v0.1.0b3...v0.2.0b1
[0.1.0b3]: https://github.com/TharassKeycase/keycase-python-sdk/compare/v0.1.0b2...v0.1.0b3
[0.1.0b1]: https://github.com/TharassKeycase/keycase-python-sdk/releases/tag/v0.1.0b1
