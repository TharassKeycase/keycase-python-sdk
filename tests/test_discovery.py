"""AI app discovery (keycase_agent.discovery): writer, verification chain, fix loop, browser."""

import http.server
import json
import sys
import threading
import types

import pytest

from keycase_agent.discovery import cli
from keycase_agent.discovery.browser import DESTRUCTIVE, mask_secrets
from keycase_agent.discovery.verify import depends_on, file_of, fill_value, run_chain
from keycase_agent.discovery.writer import GeneratedFolder, sha256
from keycase_agent.registry import keyword_registry

# --------------------------------------------------------------------- writer


def test_writer_writes_only_plain_names_inside_the_folder(tmp_path):
    folder = GeneratedFolder(str(tmp_path / "gen"))
    folder.prepare("http://shop.test/", headless=True)
    report = folder.write(
        [
            {"path": "customers.py", "code": "x = 1\n"},
            {"path": "../evil.py", "code": "boom"},
            {"path": "/etc/passwd", "code": "boom"},
            {"path": "_kc_session.py", "code": "boom"},
        ]
    )
    assert report[0] == "wrote customers.py"
    assert all("Refused" in line for line in report[1:])
    assert (tmp_path / "gen" / "customers.py").read_text() == "x = 1\n"
    assert not (tmp_path / "evil.py").exists()
    assert "def get_page" in (tmp_path / "gen" / "_kc_session.py").read_text()
    assert json.loads((tmp_path / "gen" / "kc_config.json").read_text())["base_url"] == "http://shop.test"


def test_writer_never_overwrites_a_file_the_user_edited(tmp_path):
    folder = GeneratedFolder(str(tmp_path))
    folder.write([{"path": "orders.py", "code": "v1\n"}])
    (tmp_path / "orders.py").write_text("my edit\n")
    report = folder.write([{"path": "orders.py", "code": "v2\n"}])
    assert "kept your edited orders.py" in report[0]
    assert (tmp_path / "orders.py").read_text() == "my edit\n"
    assert (tmp_path / "orders.py.new").read_text() == "v2\n"


def test_writer_replaces_its_own_unchanged_file_and_leaves_foreign_files(tmp_path):
    folder = GeneratedFolder(str(tmp_path))
    folder.write([{"path": "auth.py", "code": "v1\n"}])
    assert folder.write([{"path": "auth.py", "code": "v2\n"}]) == ["wrote auth.py"]
    assert (tmp_path / "auth.py").read_text() == "v2\n"
    (tmp_path / "mine.py").write_text("hand written\n")
    assert "not written by Keycase" in folder.write([{"path": "mine.py", "code": "gen\n"}])[0]
    assert (tmp_path / "mine.py").read_text() == "hand written\n"
    manifest = json.loads((tmp_path / ".keycase-generated.json").read_text())["files"]
    assert manifest == {"auth.py": sha256("v2\n")}


# --------------------------------------------------------------------- verification chain


def test_fill_value_uses_secrets_outputs_and_generated_values():
    outputs = {2: {"customer_id": 42}}
    assert fill_value("{{username}}", {"username": "admin"}, outputs) == "admin"
    assert fill_value("${2.customer_id}", {}, outputs) == "42"
    unique = fill_value("Test {{$uniqueId}}", {}, outputs)
    assert unique.startswith("Test ") and "{{" not in unique
    with pytest.raises(KeyError):
        fill_value("${1.customer_id}", {}, outputs)
    assert depends_on({"args": {"a": "${1.x}", "b": "${3.y} and ${1.z}"}}) == {1, 3}


class FakeSession:
    def __init__(self):
        self.closed = 0

    def close_session(self):
        self.closed += 1

    def current_page(self):
        return None


@pytest.fixture
def fake_keywords():
    calls = []

    def log_in(username: str, password: str) -> dict:
        calls.append(("Log In", username))
        return {}

    def add_customer(name: str) -> dict:
        calls.append(("Add Customer", name))
        return {"customer_id": "c-7"}

    def search(query: str) -> dict:
        calls.append(("Search Customers", query))
        if query != "c-7":
            raise AssertionError("not found")
        return {"count": 1}

    saved = dict(keyword_registry.keywords)
    keyword_registry.keywords.update({"Log In": log_in, "Add Customer": add_customer, "Search Customers": search})
    yield calls
    keyword_registry.keywords.clear()
    keyword_registry.keywords.update(saved)


def test_run_chain_passes_outputs_on_and_masks_secrets(fake_keywords):
    calls = [
        {"keyword": "Log In", "args": {"username": "{{username}}", "password": "{{password}}", "unknown": "dropped"}},
        {"keyword": "Add Customer", "args": {"name": "Test {{$uniqueId}}"}},
        {"keyword": "Search Customers", "args": {"query": "${2.customer_id}"}},
    ]
    session = FakeSession()
    results = run_chain(calls, {"username": "admin", "password": "s3cret"}, session)
    assert [r.ok for r in results] == [True, True, True]
    assert fake_keywords[0] == ("Log In", "admin")
    assert fake_keywords[2] == ("Search Customers", "c-7")
    assert session.closed == 2


def test_run_chain_skips_calls_that_depend_on_a_failure(fake_keywords):
    calls = [
        {"keyword": "Add Customer", "args": {"name": "x"}},
        {"keyword": "Search Customers", "args": {"query": "wrong"}},
        {"keyword": "Search Customers", "args": {"query": "${1.customer_id}"}},
        {"keyword": "Missing Keyword", "args": {}},
    ]
    results = run_chain(calls, {}, FakeSession(), skip={1})
    assert results[0].skipped
    assert not results[1].ok and "not found" in results[1].error
    assert results[2].skipped
    assert "not defined" in results[3].error


def test_file_of_finds_the_defining_file():
    files = {"auth.py": '@keyword("Log In")\ndef x(): pass', "customers.py": "@keyword( 'Add Customer' )"}
    assert file_of("Add Customer", files) == "customers.py"
    assert file_of("Log Out", files) is None


# --------------------------------------------------------------------- fix loop

GOOD = '''from keycase_agent import keyword


@keyword("Count Things")
def count_things(n: str = "1") -> dict:
    return {"count": int(n)}
'''
BAD = GOOD.replace('return {"count": int(n)}', 'raise AssertionError("expected a table, saw nothing")')


class FakeClient:
    def __init__(self):
        self.fixes = []

    def fix_file(self, discovery_id, path, code, failures):
        for f in failures:
            self.fixes.append((f["keyword"], path, "saw nothing" in f["error"]))
        return {"file": {"path": path, "code": GOOD, "sha256": sha256(GOOD)}, "explanation": "Wait for the table."}


def test_verify_and_fix_fixes_the_failing_keyword_and_reruns(tmp_path, monkeypatch, capsys):
    folder = GeneratedFolder(str(tmp_path / "gen"))
    folder.prepare("http://shop.test", headless=True)
    folder.write([{"path": "things.py", "code": BAD}])
    fake_session = types.ModuleType("_kc_session")
    fake_session.close_session = lambda: None
    fake_session.current_page = lambda: None
    monkeypatch.setitem(sys.modules, "_kc_session", fake_session)
    client = FakeClient()
    generated = {"files": [{"path": "things.py"}], "verification": [{"keyword": "Count Things", "args": {"n": "3"}}]}
    try:
        results = cli.verify_and_fix(client, 1, folder, generated, ["Count Things", "Other"], {})
    finally:
        keyword_registry.keywords.pop("Count Things", None)
        sys.modules.pop("things", None)
    assert client.fixes == [("Count Things", "things.py", True)]
    assert results[0] == {"keyword": "Count Things", "status": "fixed", "attempts": 1}
    assert results[1]["status"] == "skipped"
    assert (tmp_path / "gen" / "things.py").read_text() == GOOD


LOGIN_BAD = '''from keycase_agent import keyword


@keyword("Log In")
def log_in(username: str = "", password: str = ""):
    raise AssertionError("no username field")


@keyword("Add Customer")
def add_customer():
    raise AssertionError("not logged in")
'''


class NeverFixes(FakeClient):
    def fix_file(self, discovery_id, path, code, failures):
        for f in failures:
            self.fixes.append((f["keyword"], path, True))
        return {"file": {"path": path, "code": LOGIN_BAD, "sha256": sha256(LOGIN_BAD)}, "explanation": "Try again."}


def test_verify_and_fix_stops_when_log_in_cannot_be_fixed(tmp_path, monkeypatch):
    folder = GeneratedFolder(str(tmp_path / "gen"))
    folder.prepare("http://shop.test", headless=True)
    folder.write([{"path": "auth.py", "code": LOGIN_BAD}])
    fake_session = types.ModuleType("_kc_session")
    fake_session.close_session = lambda: None
    fake_session.current_page = lambda: None
    monkeypatch.setitem(sys.modules, "_kc_session", fake_session)
    client = NeverFixes()
    generated = {"files": [{"path": "auth.py"}], "verification": [{"keyword": "Log In", "args": {}}, {"keyword": "Add Customer", "args": {}}]}
    try:
        results = cli.verify_and_fix(client, 1, folder, generated, ["Log In", "Add Customer"], {})
    finally:
        keyword_registry.keywords.pop("Log In", None)
        keyword_registry.keywords.pop("Add Customer", None)
        sys.modules.pop("auth", None)
    # only Log In was sent for fixes; nothing was spent on the keywords after it
    assert [k for k, _, _ in client.fixes] == ["Log In"] * cli.MAX_FIXES
    assert results[0]["status"] == "failed"
    assert results[1]["status"] == "skipped" and "Log In" in results[1]["error"]


# --------------------------------------------------------------------- browser


def test_destructive_words_and_secret_masking():
    assert DESTRUCTIVE.search("Delete customer")
    assert not DESTRUCTIVE.search("Log out")  # allowed once, at the end of exploring
    assert not DESTRUCTIVE.search("Uitloggen")
    assert DESTRUCTIVE.search("Afmelden")
    assert not DESTRUCTIVE.search("Add customer")
    assert mask_secrets("typed s3cret", {"password": "s3cret"}) == "typed {{password}}"


PAGE = """<!doctype html><html><head><title>Shop</title></head><body>
<h1>Customers</h1>
<a href="/orders">Orders</a>
<form onsubmit="event.preventDefault(); document.getElementById('msg').textContent='Name is required'">
  <label for="n">Name</label><input id="n" required>
  <label for="p">Password</label><input id="p" type="password" value="hunter2">
  <select aria-label="Country"><option>NL</option><option>BE</option></select>
  <button type="submit">Save</button>
  <button type="button">Delete all</button>
  <div id="msg" role="alert"></div>
</form>
<table><thead><tr><th>Name</th><th>City</th></tr></thead><tbody><tr><td>Ann</td><td>Utrecht</td></tr></tbody></table>
</body></html>"""


@pytest.fixture
def shop_server():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(PAGE.encode())

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_explorer_browser_observes_and_acts(shop_server):
    pytest.importorskip("playwright")
    from keycase_agent.discovery.browser import ExplorerBrowser

    browser = ExplorerBrowser(shop_server + "/customers", {"username": "admin"}, headless=True)
    try:
        browser.start()
    except Exception as e:  # browsers not installed
        pytest.skip(f"no browser: {e}")
    try:
        page = browser.observe()
        view = page["view"]
        assert page["title"] == "Shop"
        assert "# Customers" in view
        assert '[e1] link "Orders" -> /orders' in view
        assert 'textbox "Name" (required)' in view
        assert "hunter2" not in view
        assert "select \"Country\" options: NL / BE" in view
        assert "table (1 rows): Name | City" in view
        ref = lambda label: next(line.split("]")[0][1:] for line in view.splitlines() if label in line)  # noqa: E731

        ok, message = browser.act({"name": "fill", "input": {"ref": ref('"Name"'), "label": "Name", "value": "{{username}}"}})
        assert ok and "{{username}}" in message and "admin" not in message
        assert browser.page.input_value("#n") == "admin"

        ok, message = browser.act({"name": "click", "input": {"ref": ref("Delete all"), "label": "Delete all"}})
        assert not ok and "safe mode" in message

        ok, _ = browser.act({"name": "submit", "input": {"ref": ref('"Save"'), "label": "Save", "withData": "false"}})
        assert ok
        assert "message: Name is required" in browser.observe()["view"]

        ok, message = browser.act({"name": "navigate", "input": {"url": "https://elsewhere.example/"}})
        assert not ok and "outside the application" in message
        ok, message = browser.act({"name": "navigate", "input": {"url": "/orders"}})
        assert ok and message == "opened /orders"
    finally:
        browser.close()


DELETE_PAGE = """<!doctype html><html><body><h1>Customers</h1>
<table><tr><th>Name</th><th></th></tr>
<tr id="mine"><td>Discovery Test Customer 1</td><td><button onclick="if (confirm('Delete?')) this.closest('tr').remove()">Delete</button></td></tr>
<tr id="real"><td>Real Customer</td><td><button onclick="if (confirm('Delete?')) this.closest('tr').remove()">Delete</button></td></tr>
</table>
<button onclick="document.getElementById('dlg').showModal()">Remove all</button>
<dialog id="dlg"><p>Sure?</p><button onclick="document.querySelectorAll('tr[id]').forEach(r => r.remove()); this.closest('dialog').close()">Delete</button></dialog>
</body></html>"""


def test_explorer_browser_deletes_only_its_own_items(shop_server):
    pytest.importorskip("playwright")
    from keycase_agent.discovery.browser import ExplorerBrowser

    def run(allow_delete):
        browser = ExplorerBrowser(shop_server + "/customers", {}, headless=True, allow_delete=allow_delete)
        try:
            browser.start()
        except Exception as e:  # browsers not installed
            pytest.skip(f"no browser: {e}")
        browser.page.set_content(DELETE_PAGE)
        return browser

    def click(browser, row_or_text):
        view = browser.observe()["view"]
        lines = [line for line in view.splitlines() if line.startswith("[e") and "Delete" in line or "Remove all" in line]
        refs = {}
        for el in browser.page.locator("[data-kc-ref]").all():
            refs[el.get_attribute("data-kc-ref")] = el
        for ref, el in refs.items():
            inside = el.evaluate("e => (e.closest('tr') || {}).id || ''")
            if (row_or_text == inside) or (row_or_text == "Remove all" and el.inner_text() == "Remove all"):
                return browser.act({"name": "click", "input": {"ref": ref, "label": el.inner_text()}})
        raise AssertionError(f"no element for {row_or_text}: {lines}")

    # without --allow-delete nothing is deleted
    browser = run(False)
    try:
        ok, message = click(browser, "mine")
        assert not ok and "safe mode" in message
        assert browser.page.locator("#mine").count() == 1
    finally:
        browser.close()

    browser = run(True)
    try:
        ok, message = click(browser, "real")
        assert not ok and "only items created in this exploration" in message
        assert browser.page.locator("#real").count() == 1
        ok, _ = click(browser, "mine")
        assert ok
        assert browser.page.locator("#mine").count() == 0  # confirm() was accepted
        assert browser.page.locator("#real").count() == 1
        ok, message = click(browser, "Remove all")
        assert not ok  # not the explorer's own item
    finally:
        browser.close()


def test_import_command_adds_the_keywords_of_an_earlier_run(tmp_path, monkeypatch, capsys):
    import json as _json

    calls = []

    class FakeDiscoveryClient:
        def __init__(self, server, project_id, token):
            calls.append(("init", server, project_id, token))

        def import_keywords(self, discovery_id, keywords=None, include_failed=False):
            calls.append(("import", discovery_id, keywords, include_failed))
            return {"imported": [{"name": "Add Customer", "id": 5, "category": "Customers", "instances": 2}], "skipped": [{"name": "Add Product", "reason": "verification failed"}]}

    monkeypatch.setattr(cli, "DiscoveryClient", FakeDiscoveryClient)
    monkeypatch.setenv("KEYCASE_API_TOKEN", "kc_ci_test")
    run = tmp_path / "run"
    run.mkdir()
    (run / "discovery.json").write_text(_json.dumps({"discoveryId": 12, "startUrl": "http://shop.test"}))

    # an old run does not know its project
    assert cli.main(["import", str(run), "--yes"]) == 2
    assert calls == []

    assert cli.main(["import", str(run), "--project", "18", "--server", "http://localhost:3000", "--yes", "--all"]) == 0
    assert calls == [("init", "http://localhost:3000", 18, "kc_ci_test"), ("import", 12, None, True)]
    out = capsys.readouterr().out
    assert "+ Add Customer  (Customers, 2 instance(s))" in out
    assert "- Add Product: verification failed" in out


TWO_BAD = {
    "a.py": '''from keycase_agent import keyword


@keyword("Kw A1")
def a1():
    raise AssertionError("a1 broken")


@keyword("Kw A2")
def a2():
    raise AssertionError("a2 broken")
''',
    "b.py": '''from keycase_agent import keyword


@keyword("Kw B")
def b():
    raise AssertionError("b broken")
''',
}
TWO_GOOD = {path: code.replace('raise AssertionError', 'return {}  #') for path, code in TWO_BAD.items()}


class BatchClient:
    def __init__(self):
        self.calls = []

    def fix_file(self, discovery_id, path, code, failures):
        self.calls.append((path, sorted(f["keyword"] for f in failures)))
        good = TWO_GOOD[path]
        return {"file": {"path": path, "code": good, "sha256": sha256(good)}, "explanation": "fixed"}


def test_verify_and_fix_fixes_all_failures_of_a_round_with_one_call_per_file(tmp_path, monkeypatch):
    folder = GeneratedFolder(str(tmp_path / "gen"))
    folder.prepare("http://shop.test", headless=True)
    folder.write([{"path": p, "code": c} for p, c in TWO_BAD.items()])
    fake_session = types.ModuleType("_kc_session")
    fake_session.close_session = lambda: None
    fake_session.current_page = lambda: None
    monkeypatch.setitem(sys.modules, "_kc_session", fake_session)
    client = BatchClient()
    names = ["Kw A1", "Kw A2", "Kw B"]
    generated = {"files": [{"path": "a.py"}, {"path": "b.py"}], "verification": [{"keyword": n, "args": {}} for n in names]}
    try:
        results = cli.verify_and_fix(client, 1, folder, generated, names, {})
    finally:
        for n in names:
            keyword_registry.keywords.pop(n, None)
        sys.modules.pop("a", None)
        sys.modules.pop("b", None)
    # one round: one call per file, both keywords of a.py together
    assert sorted(client.calls) == [("a.py", ["Kw A1", "Kw A2"]), ("b.py", ["Kw B"])]
    assert [r["status"] for r in results] == ["fixed", "fixed", "fixed"]


PLAYWRIGHT_FAILURE = '''Traceback (most recent call last):
  File "/x/customers.py", line 70, in add_customer
    expect(page.get_by_text('Klant toegevoegd').first).to_be_visible(timeout=10000)
  File "/venv/lib/python3.12/site-packages/playwright/sync_api/_generated.py", line 15028, in to_be_visible
    self._sync(
  File "/venv/lib/python3.12/site-packages/playwright/_impl/_assertions.py", line 50, in _record_soft_or_raise
    raise error
AssertionError: Locator expected to be visible
Actual value: None
Error: element(s) not found 
Call log:
  - Expect "to_be_visible" get_by_text("Klant toegevoegd").first with timeout 10000ms

Aria snapshot:
- navigation:
  - link "Voor IT'ers":
    - /url: /it
- table:
  - row "Discovery Test Customer 1"

During handling of the above exception, another exception occurred:

Traceback (most recent call last):
  File "/x/customers.py", line 72, in add_customer
    raise AssertionError("Expected the toast 'Klant toegevoegd' after saving, but it was not shown")
AssertionError: Expected the toast 'Klant toegevoegd' after saving, but it was not shown
'''


def test_errors_lose_the_page_dump_and_playwright_frames():
    from keycase_agent.discovery.verify import clean_traceback

    text = clean_traceback(PLAYWRIGHT_FAILURE)
    assert "Aria snapshot" not in text and "Voor IT'ers" not in text
    assert "site-packages/playwright" not in text
    assert 'File "/x/customers.py", line 70' in text
    assert "element(s) not found" in text
    assert text.endswith("but it was not shown")


def test_short_error_puts_the_clearest_message_first():
    from keycase_agent.discovery.verify import short_error

    text = short_error(PLAYWRIGHT_FAILURE)
    assert text.startswith("AssertionError: Expected the toast 'Klant toegevoegd'")
    assert "While handling:\nAssertionError: Locator expected to be visible" in text
    assert "Traceback" not in text and "File " not in text


def test_long_errors_keep_both_ends():
    from keycase_agent.discovery.verify import clean_traceback

    text = clean_traceback("START\n" + "x" * 10_000 + "\nEND", limit=300)
    assert text.startswith("START") and text.endswith("END") and len(text) < 310


FORM_PAGE = """<!doctype html><html><head><title>Klanten</title></head><body>
<h1>Klanten</h1>
<input placeholder="Zoek klant">
<div role="dialog" aria-label="Klant toevoegen">
  <h2>Klant toevoegen</h2>
  <div class="field"><label>Soort klant</label><select><option>Bedrijf</option><option>Particulier</option></select></div>
  <div class="field"><label>Bedrijfsnaam *</label><input><p id="err" style="color:red"></p></div>
  <div class="field"><label>Plaats</label><input></div>
  <div class="field"><label id="role-label">Rol</label>
    <div role="combobox" id="role-value" aria-labelledby="role-label role-value" aria-haspopup="listbox" tabindex="0"
         onclick="document.getElementById('role-list').style.display='block'">Admin</div>
    <input aria-hidden="true" tabindex="-1" style="opacity:0;position:absolute;pointer-events:none;bottom:0;left:0" value="admin">
    <ul role="listbox" id="role-list" style="display:none"><li role="option">Admin</li><li role="option">Gebruiker</li></ul>
  </div>
  <button onclick="document.getElementById('err').textContent = document.querySelectorAll('input')[1].value ? '' : 'Bedrijfsnaam is verplicht'">Opslaan</button>
</div>
</body></html>"""


@pytest.fixture
def form_server():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(FORM_PAGE.encode())

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_explorer_records_locators_that_find_the_element_again(form_server):
    pytest.importorskip("playwright")
    from keycase_agent.discovery.browser import ExplorerBrowser

    browser = ExplorerBrowser(form_server + "/klanten", {}, headless=True)
    try:
        browser.start()
    except Exception as e:  # browsers not installed
        pytest.skip(f"no browser: {e}")
    try:
        view = browser.observe()["view"]
        ref = lambda label: next(line.split("]")[0][1:] for line in view.splitlines() if label in line)  # noqa: E731
        page = browser.page

        def finds(code, ref_):
            loc = eval(code, {"page": page})  # the recorded code, run as generated keywords would
            return loc.count() == 1 and loc.get_attribute("data-kc-ref") == ref_

        # a dropdown whose label is not linked to it (no for=, not wrapping it)
        r = ref("select")
        ok, _ = browser.act({"name": "select", "input": {"ref": r, "label": "Soort klant", "option": "Particulier"}})
        rec = browser.last_record
        assert ok and rec["at"] == "/klanten" and "select_option" in rec["how"]
        assert rec["locator"].startswith("page.get_by_role('dialog')")
        assert finds(rec["locator"], r)

        r = ref("Bedrijfsnaam")
        ok, _ = browser.act({"name": "fill", "input": {"ref": r, "label": "Bedrijfsnaam", "value": ""}})
        assert ok and finds(browser.last_record["locator"], r)

        r = ref("Zoek klant")
        browser.act({"name": "fill", "input": {"ref": r, "label": "Zoek", "value": "x"}})
        assert browser.last_record["locator"].startswith("page.get_by_") and finds(browser.last_record["locator"], r)

        # after a submit: the texts that appeared are recorded word for word
        r = ref('"Opslaan"')
        ok, _ = browser.act({"name": "submit", "input": {"ref": r, "label": "Opslaan", "withData": "false"}})
        rec = browser.last_record
        assert ok and rec["appeared"] == ["Bedrijfsnaam is verplicht"]
        assert rec["locator"] == "page.get_by_role('dialog').get_by_role('button', name='Opslaan', exact=True)"
    finally:
        browser.close()


def test_aria_role_and_name():
    from keycase_agent.discovery.browser import _aria_role_name

    assert _aria_role_name('- combobox "Soort klant": Bedrijf') == ("combobox", "Soort klant")
    assert _aria_role_name('- button "Say \\"hi\\""') == ("button", 'Say "hi"')
    assert _aria_role_name("- textbox") == ("textbox", "")
    assert _aria_role_name("") == ("", "")


def _kw_file(*names, helper="_open_list"):
    out = ["# Generated by Keycase discovery.", "from keycase_agent import keyword", "", f"def {helper}():", "    return 'page'  # helper comment", ""]
    for n in names:
        fn = n.lower().replace(" ", "_")
        out += ["", f"@keyword({n!r})", f"def {fn}() -> dict:", f"    # does {n}", f"    {helper}()", "    return {}", ""]
    return "\n".join(out)


def test_a_new_run_keeps_the_earlier_keywords_it_does_not_redefine(tmp_path):
    from keycase_agent.discovery.writer import GeneratedFolder, keyword_names

    folder = GeneratedFolder(str(tmp_path))
    folder.prepare("http://app.test", True)
    folder.write([{"path": "customers.py", "code": _kw_file("Add Customer", "Search Customers")}])
    folder.write([{"path": "auth.py", "code": _kw_file("Log In")}])

    # run 2 writes customers.py again, with a new Search Customers and Delete Customer
    report = folder.write([{"path": "customers.py", "code": _kw_file("Search Customers", "Delete Customer", helper="_go")}])
    kept = (tmp_path / "customers_kept_1.py").read_text()
    assert keyword_names(kept) == {"add customer"}
    assert "_open_list" in kept and "# does Add Customer" in kept  # its helper and comments stay
    assert kept.startswith("# Kept by Keycase")
    assert keyword_names((tmp_path / "customers.py").read_text()) == {"search customers", "delete customer"}
    assert any("kept 1 earlier keyword" in line for line in report)
    assert (tmp_path / "auth.py").exists()

    # run 3 defines Add Customer again: the kept copy goes, one definition per name
    report = folder.write([{"path": "customers.py", "code": _kw_file("Add Customer", "Delete Customer", "Search Customers")}])
    assert not (tmp_path / "customers_kept_1.py").exists()
    assert not (tmp_path / "customers_kept_2.py").exists()  # nothing left to keep
    assert any("removed customers_kept_1.py" in line for line in report)


def test_keeping_leaves_files_the_user_edited_alone(tmp_path):
    from keycase_agent.discovery.writer import GeneratedFolder, keyword_names

    folder = GeneratedFolder(str(tmp_path))
    folder.write([{"path": "orders.py", "code": _kw_file("Add Order", "Delete Order")}])
    (tmp_path / "orders.py").write_text(_kw_file("Add Order", "Delete Order") + "\n# my change\n")
    folder.write([{"path": "billing.py", "code": _kw_file("Delete Order")}])
    assert keyword_names((tmp_path / "orders.py").read_text()) == {"add order", "delete order"}


def test_a_fix_of_the_same_file_keeps_nothing_extra(tmp_path):
    from keycase_agent.discovery.writer import GeneratedFolder

    folder = GeneratedFolder(str(tmp_path))
    folder.write([{"path": "customers.py", "code": _kw_file("Add Customer")}])
    folder.write([{"path": "customers.py", "code": _kw_file("Add Customer", helper="_fixed")}])
    assert sorted(p.name for p in tmp_path.glob("*.py")) == ["customers.py"]


def test_every_form_field_gets_a_locator_and_unlinked_labels_are_marked(form_server):
    pytest.importorskip("playwright")
    from keycase_agent.discovery.browser import ExplorerBrowser

    browser = ExplorerBrowser(form_server + "/klanten", {}, headless=True)
    try:
        browser.start()
    except Exception as e:  # browsers not installed
        pytest.skip(f"no browser: {e}")
    try:
        view = browser.observe()["view"]
        # the page view tells the AI that get_by_label will not work here
        assert 'textbox "Plaats" (label not linked: get_by_label will not find it)' in view
        assert 'textbox "Zoek klant"' in view and "Zoek klant\" (label not linked" not in view
        fields = browser.form_fields()
        by_label = {f["label"]: f for f in fields}
        # fields the explorer never touched still get a proven locator
        assert set(by_label) >= {"Soort klant", "Bedrijfsnaam *", "Plaats"}
        for f in fields:
            loc = eval(f["locator"], {"page": browser.page})
            assert loc.count() == 1
        assert by_label["Plaats"]["at"] == "/klanten"
        # a custom dropdown: named by its label (not its value), found by the label, with how to use it
        assert 'dropdown "Rol" value "Admin" (custom' in view
        assert by_label["Rol"]["kind"] == "dropdown"
        assert by_label["Rol"]["locator"] == "page.get_by_role('dialog').get_by_role('combobox', name='Rol')"
        assert "click() it" in by_label["Rol"]["how"]
        assert by_label["Soort klant"]["how"].startswith("a real <select>")
        assert browser.form_fields() == []  # worked out once per page
    finally:
        browser.close()


def test_a_change_check_is_skipped_when_the_action_between_failed(tmp_path):
    from keycase_agent.discovery.verify import run_chain
    from keycase_agent.registry import keyword_registry

    calls_made = []

    class Session:
        def close_session(self):
            pass

        def current_page(self):
            return None

    def count():
        calls_made.append("count")
        return {"count": "13"}

    def add():
        calls_made.append("add")
        raise AssertionError("could not add")

    def changed(previous, expected_change):
        calls_made.append("changed")
        return {}

    saved = dict(keyword_registry.keywords)
    try:
        keyword_registry.keywords.update({"Get Count": count, "Add Thing": add, "Verify Count Changed": changed})
        results = run_chain(
            [
                {"keyword": "Get Count", "args": {}},
                {"keyword": "Add Thing", "args": {}},
                {"keyword": "Verify Count Changed", "args": {"previous": "${1.count}", "expected_change": "1"}},
            ],
            {},
            Session(),
        )
    finally:
        keyword_registry.keywords.clear()
        keyword_registry.keywords.update(saved)
    assert calls_made == ["count", "add"]
    assert results[2].skipped and "call 2 between the two readings failed" in results[2].error


def test_drop_keywords_removes_helpers_nothing_uses_any_more():
    from keycase_agent.discovery.writer import drop_keywords

    code = '''import re
from keycase_agent import keyword

SEARCH = "Zoek"
COUNT = re.compile(r"\\d+")


def _open_list():
    return 1


def _search(page):
    return SEARCH


def _read_count(page):
    return COUNT


@keyword("Search")
def search() -> dict:
    _search(_open_list())
    return {}


@keyword("Archive")
def archive() -> dict:
    _open_list()
    return {}
'''
    kept = drop_keywords(code, {"search"})
    assert '@keyword("Archive")' in kept and "_open_list" in kept
    assert "_search" not in kept and "SEARCH" not in kept  # only Search used it
    assert "_read_count" not in kept and "COUNT" not in kept  # unused before, now tidied too
    assert "\n\n\n\n" not in kept


def _serve(html):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(html.encode())

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _open_browser(url):
    from keycase_agent.discovery.browser import ExplorerBrowser

    browser = ExplorerBrowser(url, {}, headless=True)
    try:
        browser.start()
    except Exception as e:  # browsers not installed
        pytest.skip(f"no browser: {e}")
    return browser


def _finds(page, code, ref_):
    loc = eval(code, {"page": page})  # the recorded code, run as generated keywords would
    return loc.count() == 1 and loc.get_attribute("data-kc-ref") == ref_


# An older app: a form laid out in a table, a Chosen-style searchable dropdown (the real
# <select> hidden, a widget next to it), a Select2-style one, and a data table with a header
SEARCHABLE_PAGE = """<!doctype html><html><head><title>Organisation</title></head><body>
<p>You work for more than one organisation.</p>
<form id="form" onsubmit="event.preventDefault(); document.getElementById('msg').textContent =
    'Chosen: ' + document.getElementById('form:org').value + ' / ' + document.getElementById('role').value">
  <table>
    <tr><td>Organisation</td>
      <td><select id="form:org" name="form:org" style="display:none">
            <option value="">Make a choice</option><option>North Clinic</option><option>South Clinic</option></select>
          <div class="chosen-container"><a class="chosen-single"><span>Make a choice</span></a>
            <div class="chosen-drop" style="position:absolute;left:-9999px"><input type="text" autocomplete="off">
              <ul class="chosen-results"><li class="active-result">North Clinic</li></ul></div></div></td></tr>
    <tr><td><label for="role">Role</label></td>
      <td><select id="role" class="select2-hidden-accessible"
                  style="border:0;clip:rect(0 0 0 0);height:1px;width:1px;overflow:hidden;position:absolute">
            <option>Doctor</option><option>Nurse</option></select>
          <span class="select2-container"><span role="combobox" aria-haspopup="listbox" tabindex="0">Doctor</span></span></td></tr>
    <tr><td></td><td><input type="submit" value="Continue"></td></tr>
  </table>
</form>
<p id="msg"></p>
<table><thead><tr><th>Name</th><th>Pick</th></tr></thead>
  <tbody><tr><td>North Region</td><td><input type="checkbox"></td></tr></tbody></table>
</body></html>"""


def test_searchable_dropdowns_and_forms_in_layout_tables():
    pytest.importorskip("playwright")
    from keycase_agent.discovery.browser import ENHANCED_SELECT_HOW

    server = _serve(SEARCHABLE_PAGE)
    browser = _open_browser(f"http://127.0.0.1:{server.server_port}/choose")
    try:
        view = browser.observe()["view"]
        lines = view.splitlines()
        # the hidden <select> is shown, named by the cell before it, with its options
        org = next(line for line in lines if '"Organisation"' in line)
        assert 'select "Organisation" value "Make a choice"' in org
        assert "North Clinic" in org and "searchable dropdown" in org
        assert any('select "Role"' in line and "searchable dropdown" in line for line in lines)
        # the widgets' own parts are left out: no Select2 combobox, no Chosen search box
        assert not any("combobox" in line or 'dropdown "' in line for line in lines)
        assert not any('textbox ""' in line or "clickable" in line for line in lines)
        # an <input type=submit> is a button; a data table is still summarised, its checkbox not
        assert any('button "Continue" (submits form)' in line for line in lines)
        assert "table (1 rows): Name | Pick" in view
        assert not any("checkbox" in line for line in lines)

        ref = lambda label: next(line.split("]")[0][1:] for line in lines if label in line)  # noqa: E731
        page = browser.page

        r = ref('"Organisation"')
        ok, msg = browser.act(
            {"name": "select", "input": {"ref": r, "label": "Organisation", "option": "North Clinic"}}
        )
        assert ok, msg
        assert page.evaluate("document.getElementById('form:org').value") == "North Clinic"
        assert browser.last_record["how"] == ENHANCED_SELECT_HOW
        assert _finds(page, browser.last_record["locator"], r)

        r = ref('"Role"')
        ok, msg = browser.act({"name": "select", "input": {"ref": r, "label": "Role", "option": "Nurse"}})
        assert ok, msg
        assert browser.last_record["how"] == ENHANCED_SELECT_HOW
        assert _finds(page, browser.last_record["locator"], r)

        # every field gets a proven locator; the searchable ones say how to use them
        browser.observe()
        fields = {f["label"]: f for f in browser.form_fields()}
        assert fields["Organisation"]["kind"] == "searchable"
        assert fields["Organisation"]["how"] == ENHANCED_SELECT_HOW
        for f in fields.values():
            assert eval(f["locator"], {"page": page}).count() == 1

        # the form submits with the chosen values
        ok, _ = browser.act({"name": "submit", "input": {"ref": ref("Continue"), "label": "Continue", "withData": "false"}})
        assert ok and "Chosen: North Clinic / Nurse" in browser.last_record["appeared"]
    finally:
        browser.close()
        server.shutdown()


# Elements that are neither links nor buttons but react to a click: a home-made dropdown (a box
# with a hand cursor, its choices appear on click), a card with a click handler, rows that open
# a detail, a large clickable wrapper (not one element), and a label (not clickable itself)
CLICKABLE_PAGE = """<!doctype html><html><head><title>Clickables</title><style>
  .box, .choice, .card, tbody tr { cursor: pointer }
  #wrap { cursor: pointer; width: 100vw; height: 100vh }
</style></head><body><div id="wrap">
<div class="field"><span>Organisation</span>
  <div class="box" onclick="document.getElementById('choices').style.display='block'">Make a choice</div>
  <div id="choices" style="display:none">
    <div class="choice" onclick="pick('North Clinic')">North Clinic</div>
    <div class="choice" onclick="pick('South Clinic')">South Clinic</div></div></div>
<div class="card" onclick="document.getElementById('msg').textContent='Card opened'"><b>Reports</b> <span>Monthly</span></div>
<label style="cursor:pointer"><input type="checkbox"> Remember me</label>
<table><thead><tr><th>Name</th><th>City</th></tr></thead>
  <tbody><tr onclick="document.getElementById('msg').textContent='Opened Anna'"><td>Anna</td><td>Utrecht</td></tr>
         <tr><td>Bram</td><td>Delft</td></tr></tbody></table>
<p id="msg"></p></div>
<script>function pick(v){ document.querySelector('.box').textContent = v;
  document.getElementById('choices').style.display='none'; }</script>
</body></html>"""


def test_anything_a_person_can_click_is_shown_and_usable():
    pytest.importorskip("playwright")
    server = _serve(CLICKABLE_PAGE)
    browser = _open_browser(f"http://127.0.0.1:{server.server_port}/home")
    try:
        lines = browser.observe()["view"].splitlines()
        ref = lambda text: next(line.split("]")[0][1:] for line in lines if text in line)  # noqa: E731
        page = browser.page
        assert any('clickable "Make a choice"' in line for line in lines)
        assert any('clickable "Reports Monthly"' in line for line in lines)
        assert any("row (clickable): Anna | Utrecht" in line for line in lines)
        # not the wrapper that fills the screen, not the parts of the card, not the label
        assert not any("clickable" in line and ("Reports" in line) != ("Monthly" in line) for line in lines)
        assert not any("Remember me" in line and "clickable" in line for line in lines)
        assert sum("clickable" in line for line in lines) == 3

        # a home-made dropdown, used like a person would: open it, then click the choice
        r = ref('clickable "Make a choice"')
        ok, msg = browser.act({"name": "click", "input": {"ref": r, "label": "Organisation"}})
        assert ok, msg
        assert _finds(page, browser.last_record["locator"], r)
        lines = browser.observe()["view"].splitlines()
        r = ref('clickable "South Clinic"')
        ok, msg = browser.act({"name": "click", "input": {"ref": r, "label": "South Clinic"}})
        assert ok, msg
        assert page.inner_text(".box") == "South Clinic"

        # a clickable row, found again by its first cell
        lines = browser.observe()["view"].splitlines()
        r = ref("row (clickable): Anna")
        ok, msg = browser.act({"name": "click", "input": {"ref": r, "label": "Anna"}})
        assert ok, msg
        assert page.inner_text("#msg") == "Opened Anna"
        assert "row" in browser.last_record["locator"] or "'tr'" in browser.last_record["locator"]
        assert _finds(page, browser.last_record["locator"], r)

        shot = browser.screenshot()
        assert shot.startswith("/9j/")  # a JPEG, base64
    finally:
        browser.close()
        server.shutdown()


class _StuckBrowser:
    """A page that does not change after the first action"""

    def __init__(self):
        self.views = ["login page", "home", "home", "home", "orders"]
        self.shots = 0

    def observe(self):
        return {"url": "http://app/x", "title": "T", "view": self.views.pop(0)}

    def form_fields(self):
        return []

    def act(self, action):
        return True, "clicked"

    last_record = None

    def screenshot(self):
        self.shots += 1
        return "/9j/abc"


class _Client:
    def __init__(self, turns):
        self.turns = turns
        self.pages = []

    def step(self, discovery_id, page, results, fields):
        self.pages.append(page)
        return self.turns.pop(0)


def _act(n):
    return {"actions": [{"id": f"a{n}", "name": "click", "input": {"ref": "e1"}}]}


def test_a_screenshot_goes_along_only_when_the_page_did_not_change(monkeypatch, capsys):
    from keycase_agent.discovery import cli

    monkeypatch.delenv("KEYCASE_DISCOVERY_SCREENSHOTS", raising=False)
    browser = _StuckBrowser()
    client = _Client([_act(1), _act(2), _act(3), _act(4), {"done": True}])
    cli.explore(client, 1, browser, {})
    has = ["screenshot" in p for p in client.pages]
    # login → home (changed), home → home (stuck: screenshot), again (same view: not again), orders
    assert has == [False, False, True, False, False]
    assert browser.shots == 1

    monkeypatch.setenv("KEYCASE_DISCOVERY_SCREENSHOTS", "0")
    browser = _StuckBrowser()
    client = _Client([_act(1), _act(2), _act(3), _act(4), {"done": True}])
    cli.explore(client, 1, browser, {})
    assert not any("screenshot" in p for p in client.pages) and browser.shots == 0
