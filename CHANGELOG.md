# Changelog

All notable changes to the Keycase Agent SDK will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.2.0b8] - 2026-12-21

### Added
- **Discovery sees anything a person can click.** Elements that react to a click without
  being a link or button (a card, a menu entry, a home-made dropdown's box and its choices)
  show up as `clickable`, and table rows that open something as `row (clickable)`. The
  explorer uses them like a person would, and their recorded locators find them again.
- **Searchable dropdowns** (Chosen, Select2, Selectize, Tom Select, bootstrap-select,
  Choices, jQuery UI): the explorer uses the hidden `<select>` behind the widget
  (`select_option(..., force=True)`) and leaves the widget's own parts out of the page view.
  Generated keywords are told to do the same.
- **Screenshot when stuck**: when the page did not change after the explorer's actions, or an
  action failed, a screenshot of the page goes to Keycase with it, once per page.
  `KEYCASE_DISCOVERY_SCREENSHOTS=0` turns this off.

### Fixed
- Fields in forms laid out in a table (label in one cell, field in the next) were left out of
  the page view; they are now shown, named by the cell before them. Data tables are still
  summarised.
- Buttons made with `<input type="submit">` showed as an empty textbox; they now show as a
  button with their text.
- Recorded locators also work for fields whose name or id contains a colon (`form:org`).

## [0.2.0b7] - 2026-12-20

### Added
- **AI app discovery** (beta). Install with `pip install "keycase-agent-sdk[discovery]"`
  and `playwright install chromium`.
  - The agent runs "Discover with AI" from the Keycase web app. It explores your app in
    a real browser, waits while you choose keywords in Keycase, then writes and checks the
    Python code. Keywords that work are added to the project.
  - The agent reports a `discovery` capability when Playwright is installed. It adds
    `write-generated`, and accepts generated code, only when you set
    `KEYCASE_ALLOW_GENERATED_CODE=1` on a machine you trust it on.
  - Generated code goes to `KEYCASE_DISCOVERY_DIR` (default `discovered/`), in one folder
    per project, and is loaded again on every start. Files you edit are never overwritten.
    When a new run replaces a file, the keywords it does not define again move to
    `<area>_kept_<n>.py`.
  - Keywords generated for a project are scoped to that project, so two projects can both
    have a "Log In".
  - Example data can use generated values such as `{{$uniqueId}}`, which get a fresh value
    on every run.
  - `keycase-discover` command line tool for a single discovery without the web app.
  - Safe mode: the explorer never pays, sends, cancels or unsubscribes. It may log out once,
    at the end. It may delete or archive only items it created itself ("Discovery Test …"),
    and only when deleting is allowed. While generated code is checked, a guard in the
    browser applies the same rules.

## [0.2.0b6] - 2026-12-15

### Added
- **`should_stop()` and `stoppable_sleep(seconds)`** for keywords. Stop takes
  effect after the current step; a long keyword (polling, waiting, big loops)
  can check `should_stop()` and return early, and `stoppable_sleep` wakes up as
  soon as someone presses Stop (it returns True then).

### Fixed
- **Stop is reliable.**
  - A stop only applies to the run it names; a late stop for an earlier run no
    longer stops the next one.
  - The agent stays busy until the stopped run has really ended (its current
    step finished and its result sent). Before, it said "available" at once, so
    a new run could start while the old one was still going, and the old run
    could even carry on after the new one started.
  - The stop no longer blocks the connection for up to 10 seconds.
  - Flows that never started get one "aborted" result each ("Not run: the run
    was stopped"), instead of one result per step, which listed the same flow
    several times. The flow that was running ends as aborted ("Stopped after
    step N"): its steps that ran keep their result, the rest are "not run".
- **Status requests are answered again.** Runs are tracked under the run id as
  text, but a status request was looked up with the id as sent (a number), so
  the agent never answered "Refresh" in the run overview, nor the server's check
  whether a run is still going. It now looks the run up as text, whatever the
  server sends. A finished run is also removed from the tracker by its text id.

## [0.2.0b5] - 2026-12-03

### Added
- **Keyword check**: when signing in, the agent tells Keycase the names of the
  keywords it implements (the `@keyword` registry, read at every sign-in, so
  keywords added by hot reload count after the next reconnect). Keycase then
  only gives the agent runs it can complete: an agent missing a keyword a run
  needs is refused or skipped *before* the run starts, instead of failing at
  that step after earlier steps already ran ("Function for … not found").
  Nothing to configure. Requires a Keycase server with the keyword check; older
  servers ignore the extra field.

## [0.2.0b4] - 2026-11-30

### Added
- **Live view**: Keycase users can watch the agent's screen while a run
  executes. When a VNC server is reachable on the agent's machine (for example
  the quickstart's `docker/live-view` image), the agent reports the `live-view`
  capability and, on request, streams the local VNC server to Keycase over its
  own outbound connection; nothing is exposed on the agent's side. Settings:
  `KEYCASE_LIVE_VIEW` (unset: offered when VNC is reachable at start-up; `1`:
  expected, waits for VNC; `0`: off) and `KEYCASE_LIVE_VIEW_VNC` (default
  `127.0.0.1:5900`). Requires a Keycase server with live view support.

## [0.2.0b3] - 2026-11-29

### Added
- **Step values**: each step result now includes the values the keyword
  actually received (`inputs`, after environment variables, connections and
  value resolvers) and produced (`outputs`). Keycase shows them next to the
  configured values in the run results.
- **`@ValueResolver`**: register functions that turn configured values into
  real ones (generated test data, lookups) before a keyword runs; the resolved
  values are what the keyword gets and what is reported.
- **`report_value(name, value, sensitive=False)`**: report a value produced
  inside a keyword (an id read from the screen); shown with the step.
- `sensitive=True` on `@param` / `@input_param` / `@output_param`.

### Security
- Sensitive values are never sent, only their name: parameters marked
  sensitive by the server (sensitive keyword parameters or variables) or in
  the SDK, names that look like secrets (password, token, apiKey, ...), and
  values reported with `sensitive=True`.
- Inputs fed by a sensitive output of an earlier step (through a connection)
  are treated as sensitive too.
- **Logs no longer contain secrets**: step inputs, connected values and outputs
  are logged with sensitive values as `***`; the agent's access token is
  redacted from logged websocket events; the execution plan is no longer logged
  in full (only its size).

### Changed
- Servers that do not accept step values get the result without them (step
  durations kept); servers without per-step results get it without those.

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

[Unreleased]: https://github.com/TharassKeycase/keycase-python-sdk/compare/v0.2.0b6...HEAD
[0.2.0b6]: https://github.com/TharassKeycase/keycase-python-sdk/compare/v0.2.0b5...v0.2.0b6
[0.2.0b5]: https://github.com/TharassKeycase/keycase-python-sdk/compare/v0.2.0b4...v0.2.0b5
[0.2.0b4]: https://github.com/TharassKeycase/keycase-python-sdk/compare/v0.2.0b3...v0.2.0b4
[0.2.0b3]: https://github.com/TharassKeycase/keycase-python-sdk/compare/v0.2.0b2...v0.2.0b3
[0.2.0b2]: https://github.com/TharassKeycase/keycase-python-sdk/compare/v0.2.0b1...v0.2.0b2
[0.2.0b1]: https://github.com/TharassKeycase/keycase-python-sdk/compare/v0.1.0b3...v0.2.0b1
[0.1.0b3]: https://github.com/TharassKeycase/keycase-python-sdk/compare/v0.1.0b2...v0.1.0b3
[0.1.0b1]: https://github.com/TharassKeycase/keycase-python-sdk/releases/tag/v0.1.0b1
