"""keycase-discover: explore a web app with AI and generate working keywords.

    keycase-discover https://staging.shop.com --project 7 --out ./generated_keywords \\
        --username-env SHOP_USER --password-env SHOP_PASSWORD --allow-create

Needs a Keycase project API token with the scope "Discover app with AI" in
KEYCASE_API_TOKEN (or --token-env), and Playwright:
    pip install 'keycase-agent-sdk[discovery]' && playwright install chromium

The AI runs on the Keycase server (your organisation's AI allowance); the browser and
the generated code stay on this machine. See docs/AI-APP-DISCOVERY.md in Keycase.
"""

import argparse
import importlib
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Optional

from .browser import ExplorerBrowser, mask_secrets
from .client import DiscoveryClient, DiscoveryError
from .verify import file_of, load_folder, run_chain, short_error
from .writer import GeneratedFolder

MAX_FIXES = 3
EMPTY_TURNS_LIMIT = 3


def _version() -> str:
    try:
        from importlib.metadata import version

        return version("keycase-agent-sdk")
    except Exception:
        return "dev"


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="keycase-discover",
        description="Explore a web app with AI and generate verified Keycase keywords.",
    )
    p.add_argument(
        "url", help="Start URL of the application (staging or test, never production)"
    )
    p.add_argument("--project", type=int, required=True, help="Keycase project id")
    p.add_argument(
        "--server",
        default=os.getenv("KEYCASE_URL", "http://localhost:3000"),
        help="Keycase URL (default: $KEYCASE_URL or http://localhost:3000)",
    )
    p.add_argument(
        "--token-env",
        default="KEYCASE_API_TOKEN",
        help="Environment variable holding the project API token",
    )
    p.add_argument(
        "--out", default="generated_keywords", help="Folder for the generated keywords"
    )
    p.add_argument(
        "--scope", default="", help='Only these areas, e.g. "customers and orders"'
    )
    p.add_argument(
        "--allow-create",
        action="store_true",
        help="The explorer may submit forms with test data (creates records)",
    )
    p.add_argument(
        "--allow-delete",
        action="store_true",
        help="Also make Delete keywords. The explorer deletes only items it created itself; verification deletes only "
        "items created earlier in the same run. Needs --allow-create",
    )
    p.add_argument(
        "--username-env",
        default="KC_DISCOVER_USERNAME",
        help="Environment variable with the login username",
    )
    p.add_argument(
        "--password-env",
        default="KC_DISCOVER_PASSWORD",
        help="Environment variable with the login password",
    )
    p.add_argument("--headed", action="store_true", help="Show the browser")
    p.add_argument("--max-actions", type=int, default=120)
    p.add_argument("--max-pages", type=int, default=30)
    p.add_argument("--max-model-calls", type=int, default=80)
    p.add_argument(
        "--keywords",
        default="",
        help="Comma-separated keyword names to generate (default: all proposed)",
    )
    p.add_argument(
        "--yes", action="store_true", help="Do not ask before generating code"
    )
    p.add_argument(
        "--no-login",
        action="store_true",
        help="Public pages only: never log in or register (for a public website; no username/password needed)",
    )
    p.add_argument(
        "--no-import",
        action="store_true",
        help="Do not offer to add the working keywords to the Keycase project",
    )
    p.add_argument(
        "--no-verify", action="store_true", help="Write the code but do not run it"
    )
    args = p.parse_args(argv)
    if args.allow_delete and not args.allow_create:
        p.error(
            "--allow-delete needs --allow-create: the explorer may only delete items it created itself"
        )
    return args


def say(text: str = "") -> None:
    print(text, flush=True)


def cost_line(view: Dict[str, Any]) -> str:
    u = view.get("usage") or {}
    cost = u.get("costMicros")
    money = (
        f" · about ${cost / 1_000_000:.2f}" if isinstance(cost, (int, float)) else ""
    )
    return f"{u.get('model') or 'model'} · {u.get('inputTokens', 0):,} input + {u.get('cacheReadTokens', 0):,} cached + {u.get('outputTokens', 0):,} output tokens{money}"


def screenshots_allowed() -> bool:
    """KEYCASE_DISCOVERY_SCREENSHOTS=0 keeps screenshots of the app from being sent"""
    value = os.environ.get("KEYCASE_DISCOVERY_SCREENSHOTS", "1").strip().lower()
    return value not in ("0", "false", "no", "off")


def explore(
    client: DiscoveryClient,
    discovery_id: int,
    browser: ExplorerBrowser,
    secrets: Dict[str, str],
) -> None:
    say("Exploring…")
    results: List[Dict[str, Any]] = []
    empty_turns = 0
    # A screenshot goes along when the text view seems not to be enough: the explorer acted
    # and the page did not change, or an action failed. Once per page view.
    screenshots = screenshots_allowed()
    view_before: Optional[str] = None
    shown: set = set()
    while True:
        page = browser.observe()
        stuck = bool(results) and (
            page["view"] == view_before or any(not r["ok"] for r in results)
        )
        view_before = page["view"]
        page = {k: mask_secrets(v, secrets) for k, v in page.items()}
        if screenshots and stuck and hash(view_before) not in shown:
            shot = browser.screenshot()
            if shot:
                page["screenshot"] = shot
                shown.add(hash(view_before))
                say("  (sent a screenshot: the page did not change as expected)")
        fields = [
            {k: mask_secrets(v, secrets) for k, v in f.items()}
            for f in browser.form_fields()
        ]
        step = client.step(discovery_id, page, results, fields)
        for line in step.get("log", []):
            say(f"  · {line}")
        if step.get("done"):
            ex = step.get("exploration", {})
            say(
                f"  Explored {len(ex.get('pages', []))} page(s) with {ex.get('actions', 0)} action(s); {len(ex.get('notes', []))} note(s). ({ex.get('finishedBecause') or 'done'})"
            )
            return
        actions = step.get("actions", [])
        if not actions:
            empty_turns += 1
            if empty_turns >= EMPTY_TURNS_LIMIT:
                say("  The explorer is not acting any more; moving on.")
                return
            results = []
            continue
        empty_turns = 0
        results = []
        for action in actions:
            ok, message = browser.act(action)
            message = mask_secrets(message, secrets)
            result: Dict[str, Any] = {"id": action["id"], "ok": ok, "message": message}
            record = browser.last_record if ok else None
            if record:
                # how the element can be found again, and what appeared after a submit
                result["at"] = record.get("at", "")
                if record.get("locator"):
                    result["locator"] = mask_secrets(record["locator"], secrets)
                if record.get("how"):
                    result["how"] = record["how"]
                if record.get("landed"):
                    result["landed"] = record["landed"]
                if record.get("appeared"):
                    result["appeared"] = [
                        mask_secrets(t, secrets) for t in record["appeared"]
                    ]
            results.append(result)
            say(f"  {'→' if ok else '✗'} {message}")
            if not ok:
                break


def print_proposal(view: Dict[str, Any]) -> None:
    proposal = view.get("proposal") or {}
    say(f"\nProposed keywords ({len(proposal.get('keywords', []))}):")
    for k in proposal.get("keywords", []):
        ins = ", ".join(
            f"{p['name']}{'*' if p.get('required') else ''}"
            for p in k.get("inputs", [])
        )
        outs = ", ".join(o["name"] for o in k.get("outputs", []))
        say(f"  {k['area']}.py · {k['name']}({ins}){' → ' + outs if outs else ''}")
    for r in proposal.get("reuses", []):
        say(f"  reuse existing: {r['existing']} ({r['reason']})")
    for n in proposal.get("notes", []):
        say(f"  note: {n}")
    for r in proposal.get("repairs", []):
        say(f"  checked: {r}")


LOGIN = re.compile(r"^(log ?in|login|sign ?in)$", re.IGNORECASE)


def verify_and_fix(
    client: DiscoveryClient,
    discovery_id: int,
    folder: GeneratedFolder,
    generated: Dict[str, Any],
    keywords: List[str],
    secrets: Dict[str, str],
    loader: Optional[Callable[[], Any]] = None,
) -> List[Dict[str, Any]]:
    """Runs the chain; each round, every failing keyword is sent for a fix (one AI call per file,
    the files in parallel), then the chain runs again. At most MAX_FIXES attempts per keyword.
    """
    root = str(folder.root)
    if root not in sys.path:
        sys.path.insert(0, root)
    session = importlib.import_module("_kc_session")
    calls = generated.get("verification", [])
    attempts: Dict[str, int] = {}
    given_up: Dict[str, str] = {}
    skip: set = set()
    final: List[Any] = []
    blocked = ""  # a log-in keyword that could not be made to work: everything after it would fail too
    for _round in range(MAX_FIXES + 2):
        # on an agent the folder is loaded into its project's scope instead
        loader() if loader else load_folder(root)
        say(f"\nVerifying ({len(calls) - len(skip)} call(s))…")
        final = run_chain(
            calls,
            secrets,
            session,
            skip=skip,
            on_call=lambda r: say(
                f"  {'✓' if r.ok else '–' if r.skipped else '✗'} {r.index}. {r.keyword}{'' if r.ok or r.skipped else ': ' + short_error(r.error).splitlines()[0][:160]}"
            ),
        )
        failing: Dict[str, Any] = {}
        for r in final:
            if not r.ok and not r.skipped and r.keyword not in failing:
                failing[r.keyword] = r
        if not failing:
            break
        # A failed log-in makes the rest fail too: fix only that first
        login = next((name for name in failing if LOGIN.match(name)), None)
        if login:
            failing = {login: failing[login]}

        files = {
            f["path"]: folder.read(f["path"])
            for f in generated.get("files", [])
            if folder.path_of(f["path"]).exists()
        }
        by_file: Dict[str, List[Any]] = {}
        for name, r in failing.items():
            path = file_of(name, files)
            if path is None or attempts.get(name, 0) >= MAX_FIXES:
                given_up[name] = r.error
                skip.update(x.index for x in final if x.keyword == name)
                continue
            by_file.setdefault(path, []).append(r)
        if login and login in given_up:
            blocked = login
            break
        if not by_file:
            continue  # only give-ups this round: run again without them

        for path, rs in by_file.items():
            for r in rs:
                attempts[r.keyword] = attempts.get(r.keyword, 0) + 1
            say(f"  Asking the AI to fix {', '.join(r.keyword for r in rs)} in {path}…")

        def fix(item):
            path, rs = item
            failures = [
                {
                    "keyword": r.keyword,
                    "error": r.error,
                    **({"page": r.page} if r.page else {}),
                }
                for r in rs
            ]
            return path, rs, client.fix_file(discovery_id, path, files[path], failures)

        with ThreadPoolExecutor(max_workers=min(4, len(by_file))) as pool:
            futures = [pool.submit(fix, item) for item in by_file.items()]
            for future in as_completed(futures):
                try:
                    path, rs, fixed = future.result()
                except DiscoveryError as e:
                    say(f"  A fix failed: {e}")
                    continue
                say(f"  {path}: {fixed.get('explanation', '').strip()}")
                for line in folder.write([fixed["file"]]):
                    say(f"  {line}")
    else:
        # out of rounds: whatever still fails is given up
        for r in final:
            if not r.ok and not r.skipped:
                given_up.setdefault(r.keyword, r.error)

    by_keyword: Dict[str, Dict[str, Any]] = {}
    for r in final:
        entry = by_keyword.setdefault(
            r.keyword, {"ok": True, "skipped": True, "error": ""}
        )
        entry["ok"] = entry["ok"] and (r.ok or r.skipped)
        entry["skipped"] = entry["skipped"] and r.skipped
        if not r.ok and not r.skipped:
            entry["error"] = r.error
    if blocked:
        say(
            f"  {blocked} does not work, so the keywords after it were not verified (no more fixes asked)."
        )
    results = []
    for name in keywords:
        n = attempts.get(name, 0)
        if (
            blocked
            and name not in given_up
            and not (
                name in by_keyword
                and by_keyword[name]["ok"]
                and not by_keyword[name]["skipped"]
            )
        ):
            results.append(
                {
                    "keyword": name,
                    "status": "skipped",
                    "attempts": n,
                    "error": f"not verified: {blocked} failed",
                }
            )
        elif name in given_up:
            results.append(
                {
                    "keyword": name,
                    "status": "failed",
                    "attempts": n,
                    "error": short_error(given_up[name]),
                }
            )
        elif name not in by_keyword:
            results.append(
                {
                    "keyword": name,
                    "status": "skipped",
                    "attempts": n,
                    "error": "not in the verification chain",
                }
            )
        elif by_keyword[name]["skipped"]:
            results.append(
                {
                    "keyword": name,
                    "status": "skipped",
                    "attempts": n,
                    "error": "depends on a keyword that failed",
                }
            )
        elif by_keyword[name]["ok"]:
            results.append(
                {"keyword": name, "status": "fixed" if n else "passed", "attempts": n}
            )
        else:
            results.append(
                {
                    "keyword": name,
                    "status": "failed",
                    "attempts": n,
                    "error": short_error(by_keyword[name]["error"]),
                }
            )
    return results


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["import"]:
        return import_main(argv[1:])
    args = parse_args(argv)
    token = os.getenv(args.token_env, "")
    if not token:
        say(
            f"Set {args.token_env} to a Keycase project API token with the scope 'Discover app with AI'."
        )
        return 2
    secrets = {
        "username": os.getenv(args.username_env, ""),
        "password": os.getenv(args.password_env, ""),
    }
    client = DiscoveryClient(args.server, args.project, token)
    folder = GeneratedFolder(args.out)
    started = time.time()
    timings: Dict[str, int] = {}

    try:
        view = client.create(
            args.url,
            args.scope,
            args.allow_create,
            {
                "maxActions": args.max_actions,
                "maxPages": args.max_pages,
                "maxModelCalls": args.max_model_calls,
            },
            {"name": "keycase-discover", "version": _version()},
            allow_delete=args.allow_delete,
            login=not args.no_login,
        )
    except DiscoveryError as e:
        say(f"Keycase refused to start the discovery: {e}")
        return 1
    discovery_id = view["id"]
    say(f"Discovery {discovery_id} on {args.url} (project {args.project})")

    browser = ExplorerBrowser(
        args.url, secrets, headless=not args.headed, allow_delete=args.allow_delete
    )
    try:
        browser.start()
        explore(client, discovery_id, browser, secrets)
        timings["explore"] = round(time.time() - started)
    except KeyboardInterrupt:
        say("\nStopped.")
        client.stop(discovery_id)
        return 130
    except DiscoveryError as e:
        say(f"Exploring failed: {e}")
        return 1
    finally:
        browser.close()

    try:
        say("\nDesigning keywords…")
        mark = time.time()
        view = client.propose(discovery_id)
        timings["propose"] = round(time.time() - mark)
        print_proposal(view)
        names = [k["name"] for k in (view.get("proposal") or {}).get("keywords", [])]
        wanted = [n.strip() for n in args.keywords.split(",") if n.strip()] or names
        if not wanted:
            say("Nothing to generate.")
            return 1
        if not args.yes:
            answer = (
                input(
                    f"\nGenerate code for {len(wanted)} keyword(s) into {folder.root}? [Y/n] "
                )
                .strip()
                .lower()
            )
            if answer not in ("", "y", "yes"):
                client.stop(discovery_id)
                return 0
        say("\nGenerating code…")
        mark = time.time()
        view = client.generate(discovery_id, wanted)
        timings["generate"] = round(time.time() - mark)
        mark = time.time()
        generated = view.get("generated") or {}
        folder.prepare(args.url, headless=not args.headed)
        for line in folder.write(generated.get("files", [])):
            say(f"  {line}")
        keywords = [k["name"] for k in (view.get("proposal") or {}).get("keywords", [])]
        if args.no_verify:
            results = [
                {
                    "keyword": k,
                    "status": "skipped",
                    "attempts": 0,
                    "error": "not verified (--no-verify)",
                }
                for k in keywords
            ]
        else:
            results = verify_and_fix(
                client, discovery_id, folder, generated, keywords, secrets
            )
        timings["verify"] = round(time.time() - mark)
        view = client.results(discovery_id, results)
    except KeyboardInterrupt:
        say("\nStopped.")
        client.stop(discovery_id)
        return 130
    except DiscoveryError as e:
        say(f"Discovery failed: {e}")
        return 1

    summary = {
        "discoveryId": discovery_id,
        "project": args.project,
        "server": args.server,
        "startUrl": args.url,
        "scope": args.scope,
        "seconds": round(time.time() - started),
        "timings": timings,
        "exploration": view.get("exploration"),
        "proposal": view.get("proposal"),
        "verification": (view.get("generated") or {}).get("verification"),
        "results": view.get("results"),
        "usage": view.get("usage"),
    }
    path = folder.save_summary(summary)
    counts: Dict[str, int] = {}
    for r in view.get("results") or []:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    say(
        f"\nDone in {summary['seconds']} s: "
        + ", ".join(f"{v} {k}" for k, v in sorted(counts.items()))
    )
    say("Time: " + " · ".join(f"{k} {_minutes(v)}" for k, v in timings.items()))
    say(f"AI usage: {cost_line(view)}")
    say(f"Keywords in {folder.root} · summary in {path}")

    working = [
        r["keyword"]
        for r in view.get("results") or []
        if r.get("status") in ("passed", "fixed")
    ]
    if working and not args.no_import:
        if args.yes or _confirm(
            f"\nAdd the {len(working)} working keyword(s) to Keycase project {args.project}? [Y/n] "
        ):
            try:
                print_import(client.import_keywords(discovery_id))
            except DiscoveryError as e:
                say(f"Adding the keywords failed: {e}")
                say(f"Try again later with: keycase-discover import {folder.root}")
                return 1
    return 0


def _minutes(seconds: int) -> str:
    return f"{seconds // 60}m{seconds % 60:02d}s" if seconds >= 60 else f"{seconds}s"


def _confirm(question: str) -> bool:
    try:
        return input(question).strip().lower() in ("", "y", "yes")
    except EOFError:
        return False


def print_import(result: Dict[str, Any]) -> None:
    imported = result.get("imported") or []
    skipped = result.get("skipped") or []
    say(f"\nAdded {len(imported)} keyword(s) to the project:")
    for k in imported:
        say(f"  + {k['name']}  ({k['category']}, {k['instances']} instance(s))")
    if skipped:
        say("Not added:")
        for k in skipped:
            say(f"  - {k['name']}: {k['reason']}")
    if imported:
        say(
            "Start an agent with the generated folder to run them (see start_agent.py in the docs)."
        )


def import_main(argv: List[str]) -> int:
    """keycase-discover import <run folder>: add the keywords of an earlier run to the project"""
    p = argparse.ArgumentParser(
        prog="keycase-discover import",
        description="Add the keywords of a discovery run to its Keycase project.",
    )
    p.add_argument("folder", help="The run folder (it holds discovery.json)")
    p.add_argument(
        "--project", type=int, help="Keycase project id (default: the run's project)"
    )
    p.add_argument(
        "--server",
        help="Keycase URL (default: the run's, else $KEYCASE_URL or http://localhost:3000)",
    )
    p.add_argument(
        "--token-env",
        default="KEYCASE_API_TOKEN",
        help="Environment variable holding the project API token",
    )
    p.add_argument(
        "--all", action="store_true", help="Also add keywords that failed verification"
    )
    p.add_argument(
        "--keywords", default="", help="Only these keywords, comma separated"
    )
    p.add_argument("--yes", action="store_true", help="Do not ask for confirmation")
    args = p.parse_args(argv)

    summary_file = os.path.join(args.folder, "discovery.json")
    if not os.path.exists(summary_file):
        say(f"{summary_file} not found: give the folder of a keycase-discover run.")
        return 2
    with open(summary_file) as f:
        summary = json.load(f)
    project = args.project or summary.get("project")
    if not project:
        say(
            "This run does not say which project it belongs to: pass --project <id> (the project you ran it for)."
        )
        return 2
    server = (
        args.server
        or summary.get("server")
        or os.getenv("KEYCASE_URL", "http://localhost:3000")
    )
    token = os.getenv(args.token_env, "")
    if not token:
        say(
            f"Set {args.token_env} to the project API token (scope 'Discover app with AI')."
        )
        return 2
    only = [n.strip() for n in args.keywords.split(",") if n.strip()] or None
    what = "all generated" if args.all else "the working"
    if not args.yes and not _confirm(
        f"Add {what} keywords of discovery {summary['discoveryId']} to project {project} on {server}? [Y/n] "
    ):
        return 0
    try:
        print_import(
            DiscoveryClient(server, int(project), token).import_keywords(
                summary["discoveryId"], only, include_failed=args.all
            )
        )
    except DiscoveryError as e:
        say(f"Adding the keywords failed: {e}")
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
