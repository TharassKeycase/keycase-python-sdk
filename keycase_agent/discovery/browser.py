"""The explorer's browser: shows a page as compact text and runs the actions the AI asks for.

Every element the AI can use gets a ``data-kc-ref`` attribute (e1, e2, ...) when the
page is observed, so actions point at exactly what the AI saw. Safety checks run here
too, whatever the server sent: no destructive clicks, no leaving the app's origin.
Login values are typed from the ``{{username}}`` / ``{{password}}`` placeholders and
never appear in what is sent back.
"""

import base64
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

DESTRUCTIVE = re.compile(
    r"\b(delete|remove|destroy|erase|purge|cancel|pay|payment|checkout|check out|purchase|buy|"
    r"order now|send|transfer|deactivate|disable|archive|revoke|reset|uninstall|"
    # Dutch: stems with any ending (verwijderen, annuleren, betalen, versturen, ...)
    r"verwijder\w*|annule\w*|beta(?:al|l)\w*|verzend\w*|verst(?:uur|ur)\w*|archive\w*|archiveer\w*|deactive\w*|afmeld\w*)\b",
    re.IGNORECASE,
)
# Logging out is not destructive (logging in again undoes it), so the explorer may click it once, at
# the end, to record its locator and where it leads. "afmelden" stays: it also means unsubscribe.

# Deleting (only with allow_delete): words, and the marker every name the explorer types starts with
DELETE_WORDS = re.compile(r"\b(delete|remove|verwijder\w*)\b", re.IGNORECASE)
TEST_MARKER = "Discovery Test"

# The item a delete button belongs to: its row, list item or card; on a detail page, the heading
OWNER_TEXT_JS = """
(el) => {
  const box = el.closest('tr, li, [role=row], [role=listitem], article, .card, .MuiCard-root, .MuiListItem-root');
  if (box) return box.innerText || '';
  const h = document.querySelector('main h1, main h2, h1, h2');
  return h ? h.innerText || '' : '';
}
"""
IN_DIALOG_JS = "(el) => !!el.closest('[role=dialog], [role=alertdialog], dialog, .modal, .MuiDialog-root')"

MAX_ELEMENTS = 400
MAX_SCREENSHOT_BYTES = 400_000
SETTLE_MS = 700

# While generated keywords are checked, their code runs on the real app. This script (added to
# that browser only) refuses clicks that delete, archive, pay, send, ... Allowed: deleting or
# archiving an item whose row, card or heading holds "Discovery Test" (what the check created), its
# confirmation right after, and a cancel inside a form or dialog. A refused click is noted in
# sessionStorage "kcBlocked" so the failure can say why.
VERIFY_GUARD_JS = r"""
(() => {
  if (window.__kcGuard) return;
  window.__kcGuard = true;
  const RISKY = /\b(delete|remove|destroy|erase|purge|pay|payment|checkout|check out|purchase|buy|order now|send|transfer|deactivate|archive|revoke|uninstall|verwijder\w*|beta(?:al|l)\w*|verzend\w*|verst(?:uur|ur)\w*|archive\w*|archiveer\w*|deactive\w*)\b/i;
  // deleting or archiving the check's own item is allowed (same rule for both)
  const DELETE = /\b(delete|remove|verwijder\w*|archive\w*|archiveer\w*)\b/gi;
  const CANCEL = /\b(cancel|annule\w*)\b/i;
  const MARKER = 'discovery test';
  let confirmUntil = 0;   // a confirmation right after an allowed delete
  let markerUntil = 0;    // the explorer's own item was just used (its row menu may open elsewhere)
  const textOf = (el) => (el.innerText || el.value || el.getAttribute('aria-label') || el.getAttribute('title') || '').replace(/\s+/g, ' ').trim().slice(0, 120);
  const ownerText = (el) => {
    const box = el.closest('tr, li, [role=row], [role=listitem], article, .card, .MuiCard-root, .MuiListItem-root');
    if (box) return box.innerText || '';
    const h = document.querySelector('main h1, main h2, h1, h2');
    return h ? h.innerText || '' : '';
  };
  document.addEventListener('click', (ev) => {
    const el = ev.target && ev.target.closest ? ev.target.closest('button, a, [role=button], [role=menuitem], input[type=submit], input[type=button]') : null;
    if (!el) return;
    const text = textOf(el);
    const inDialog = !!el.closest('[role=dialog], [role=alertdialog], dialog');
    const inMenu = !!el.closest('[role=menu], [role=listbox], [data-radix-popper-content-wrapper]');
    const now = Date.now();
    const ownItem = ownerText(el).toLowerCase().includes(MARKER);
    let refuse = false;
    if (CANCEL.test(text)) {
      refuse = !inDialog && !el.closest('form');
    } else if (RISKY.test(text)) {
      const onlyDelete = DELETE.test(text) && !RISKY.test(text.replace(DELETE, ' '));
      DELETE.lastIndex = 0;
      if (onlyDelete && inDialog && now < confirmUntil) refuse = false;
      else if (onlyDelete && (ownItem || (inMenu && now < markerUntil))) { refuse = false; confirmUntil = now + 15000; }
      else refuse = true;
    }
    if (refuse) {
      ev.preventDefault();
      ev.stopImmediatePropagation();
      try { sessionStorage.setItem('kcBlocked', text); } catch (e) {}
      return;
    }
    if (ownItem) markerUntil = now + 10000;
  }, true);
})();
"""

# Helpers shared by the page scripts below (put in their place by _with_helpers):
# - searchable dropdowns of older apps (Chosen, Select2, Selectize, Tom Select, bootstrap-select,
#   Choices, jQuery UI): the real <select> is hidden and a widget is shown next to it. The explorer
#   uses the hidden <select> (select_option with force) and ignores the widget's own parts.
# - layout tables: forms laid out in a table (label in one cell, field in the next). Unlike data
#   tables they have no header cells; their fields are shown like any other field.
PAGE_HELPERS_JS = r"""
  const KC_WIDGETS = '.chosen-container, .chosen-drop, .select2-container, .select2-dropdown, .selectize-control, .selectize-dropdown, .ts-wrapper, .ts-dropdown, .bootstrap-select, .choices, .ui-selectmenu-button, .ui-selectmenu-menu';
  const kcEnhanced = (el) => {
    if (!el || el.tagName.toLowerCase() !== 'select') return false;
    const cls = typeof el.className === 'string' ? el.className : '';
    if (/(^|\s)(select2-hidden-accessible|chosen-select|selectized|tomselected|selectpicker|choices__input)(\s|$)/.test(cls)) return true;
    const next = el.nextElementSibling;
    if (next && next.matches(KC_WIDGETS)) return true;
    return !!el.closest('.bootstrap-select, .choices');
  };
  const kcLayoutTable = (t) => !!t && (['presentation', 'none'].includes(t.getAttribute('role')) ||
    (!t.querySelector('th') && !!t.querySelector('input:not([type=hidden]), select, textarea')));
  // in a layout table: the text of the cell before the field's cell
  const kcCellLabel = (el) => {
    const td = el.closest('td');
    if (!td || !kcLayoutTable(td.closest('table'))) return '';
    const prev = td.previousElementSibling;
    if (!prev || prev.querySelector('input, select, textarea, button')) return '';
    return (prev.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 80);
  };
"""


def _with_helpers(script: str) -> str:
    """A page script with PAGE_HELPERS_JS put in at its /*HELPERS*/ marker"""
    return script.replace("/*HELPERS*/", PAGE_HELPERS_JS)


IS_ENHANCED_SELECT_JS = _with_helpers("(el) => { /*HELPERS*/ return kcEnhanced(el); }")
# After choosing in the hidden <select>: let the widget show the new value (when it is there)
REFRESH_WIDGET_JS = r"""
(el) => {
  const $ = window.jQuery;
  if ($) {
    try { $(el).trigger('chosen:updated'); } catch (e) {}
    try { $(el).trigger('change.select2'); } catch (e) {}
    try { if ($.fn.selectpicker) $(el).selectpicker('refresh'); } catch (e) {}
  }
  try { if (el.tomselect) el.tomselect.sync(); } catch (e) {}
  try { if (el.selectize) el.selectize.setValue(el.value, true); } catch (e) {}
}
"""

# What a recorded locator is built from (see ExplorerBrowser._record_locator)
ELEMENT_INFO_JS = _with_helpers(r"""
(el) => {
  /*HELPERS*/
  const clean = (t) => (t || '').replace(/\s+/g, ' ').trim();
  const dialog = el.closest('[role=dialog], [role=alertdialog], dialog');
  const scope = dialog || document.body;
  const tag0 = el.tagName.toLowerCase();
  // a custom dropdown (MUI and the like): a div with role combobox, or a button that opens a listbox
  const dropdown = !['input', 'select', 'textarea'].includes(tag0) && (el.getAttribute('role') === 'combobox' || el.getAttribute('aria-haspopup') === 'listbox');
  let label = '';
  const by = (el.getAttribute('aria-labelledby') || '').split(' ').filter((i) => i && i !== el.id);
  if (dropdown && by.length) label = clean(by.map((i) => document.getElementById(i)?.innerText || '').join(' '));
  if (!label && el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) label = clean(l.innerText); }
  if (!label) { const w = el.closest('label'); if (w) label = clean(w.innerText); }
  if (!label) {
    // a label next to the field without a link to it (no for=, not wrapping it)
    let box = el.parentElement;
    for (let i = 0; i < 3 && box && !label && box.querySelectorAll('input, select, textarea').length === 1; i += 1, box = box.parentElement) {
      const l = box.querySelector('label');
      if (l && !l.contains(el)) label = clean(l.innerText);
    }
  }
  const cell = kcCellLabel(el);
  if (!label) label = cell;
  const tag = el.tagName.toLowerCase();
  return {
    tag,
    dropdown,
    enhanced: kcEnhanced(el),
    cell,
    firstCell: tag === 'tr' && el.cells && el.cells[0] ? clean(el.cells[0].innerText).slice(0, 80) : '',
    inDialog: !!dialog,
    id: el.id || '',
    name: el.getAttribute('name') || '',
    testid: el.getAttribute('data-testid') || el.getAttribute('data-test') || '',
    placeholder: el.getAttribute('placeholder') || '',
    text: clean(el.innerText).slice(0, 80),
    label: label.slice(0, 80),
    // its position among the same tag in its dialog (or the page): the last resort
    index: [...scope.querySelectorAll(tag)].indexOf(el),
  };
}
""")

# The tagged fields of visible forms and dialogs (after OBSERVE_JS ran): their refs and labels
FORM_FIELDS_JS = _with_helpers(r"""
(max) => {
  /*HELPERS*/
  const clean = (t) => (t || '').replace(/\s+/g, ' ').trim().slice(0, 80);
  const out = [];
  document.querySelectorAll('[data-kc-ref]').forEach((el) => {
    if (out.length >= max) return;
    const tag = el.tagName.toLowerCase();
    const dropdown = !['input', 'select', 'textarea'].includes(tag) && (el.getAttribute('role') === 'combobox' || el.getAttribute('aria-haspopup') === 'listbox');
    if (!dropdown && !['input', 'select', 'textarea'].includes(tag)) return;
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (['hidden', 'submit', 'button'].includes(type)) return;
    const box = el.closest('form, [role=dialog], [role=alertdialog], dialog');
    if (!box) return;
    let label = el.getAttribute('aria-label') || '';
    const by = (el.getAttribute('aria-labelledby') || '').split(' ').filter((i) => i && i !== el.id);
    if (!label && dropdown && by.length) label = by.map((i) => document.getElementById(i)?.innerText || '').join(' ');
    if (!label && el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) label = l.innerText; }
    if (!label) { const w = el.closest('label'); if (w) label = w.innerText; }
    for (let i = 0, b = el.parentElement; !label && i < 3 && b && b.querySelectorAll('input, select, textarea').length === 1; i += 1, b = b.parentElement) {
      const l = b.querySelector('label'); if (l && !l.contains(el)) label = l.innerText;
    }
    label = clean(label || kcCellLabel(el) || el.getAttribute('placeholder') || el.getAttribute('name') || '');
    const same = dropdown ? '[role=combobox]:not(input), [aria-haspopup=listbox]:not(input)' : tag;
    const kind = dropdown ? 'dropdown' : tag === 'select' ? (kcEnhanced(el) ? 'searchable' : 'select') : type || tag;
    out.push({ ref: el.getAttribute('data-kc-ref'), label, kind,
               index: [...box.querySelectorAll(same)].indexOf(el) });
  });
  return out;
}
""")
MAX_FORM_FIELDS = 40
REAL_SELECT_HOW = "a real <select>: .select_option(label=...)"
CUSTOM_DROPDOWN_HOW = (
    "a custom dropdown: .click() it, then page.get_by_role('option', name=...).click()"
)
ENHANCED_SELECT_HOW = (
    "a hidden <select> behind a searchable dropdown (Chosen, Select2 and the like): "
    ".select_option(label=..., force=True) on it; never click the widget"
)

# Visible text lines of the page: what is new after a submit are its messages
TEXT_LINES_JS = r"""
() => (document.body.innerText || '').split('\n').map(t => t.replace(/\s+/g, ' ').trim()).filter(t => t.length > 1 && t.length <= 200)
"""
MAX_APPEARED = 8

# Runs in the page: tags usable elements and renders the page as lines of text
OBSERVE_JS = _with_helpers(r"""
(maxElements) => {
  /*HELPERS*/
  document.querySelectorAll('[data-kc-ref]').forEach(e => e.removeAttribute('data-kc-ref'));
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) return false;
    const s = getComputedStyle(el);
    return s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0';
  };
  const clean = (t) => (t || '').replace(/\s+/g, ' ').trim().slice(0, 120);
  // A field's label, and whether the page links it to the field (only then can Playwright's
  // get_by_label find it); a label that merely sits next to the field is marked "not linked"
  const labelInfo = (el) => {
    if (el.getAttribute('aria-label')) return { text: clean(el.getAttribute('aria-label')), linked: true };
    const by = (el.getAttribute('aria-labelledby') || '').split(' ').filter(id => id && id !== el.id);
    if (by.length) { const t = clean(by.map(id => document.getElementById(id)?.innerText || '').join(' ')); if (t) return { text: t, linked: true }; }
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) return { text: clean(l.innerText), linked: true }; }
    const wrap = el.closest('label'); if (wrap) return { text: clean(wrap.innerText), linked: true };
    // a label next to it: only within the field's own box (one form control in it)
    let box = el.parentElement;
    for (let i = 0; i < 3 && box && box.querySelectorAll('input, select, textarea').length === 1; i += 1, box = box.parentElement) {
      const l = box.querySelector('label');
      if (l && !l.contains(el)) return { text: clean(l.innerText), linked: false };
    }
    const cell = kcCellLabel(el);
    if (cell) return { text: clean(cell), linked: false };
    return { text: clean(el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('name') || ''), linked: true };
  };
  const labelOf = (el) => labelInfo(el).text;
  const unlinked = (el) => {
    const info = labelInfo(el);
    if (info.linked || !info.text) return [];
    const ph = el.getAttribute('placeholder');
    return ['label not linked: get_by_label will not find it' + (ph ? `; placeholder "${clean(ph)}"` : '')];
  };
  const lines = [];
  let n = 0;
  const ref = (el) => { n += 1; el.setAttribute('data-kc-ref', 'e' + n); return 'e' + n; };
  const interactive = 'a[href], button, input, select, textarea, [role=button], [role=link], [role=tab], [role=menuitem], [role=checkbox], [role=switch], [role=combobox], [role=option]';
  // Anything else a person can click: a click handler, keyboard focus or a hand cursor (custom
  // dropdowns, cards, rows, menu items of any library). The outermost such element counts, not
  // each part inside it, and never one with a link or button inside (that one is used instead).
  const screen = window.innerWidth * window.innerHeight;
  const tooBig = (e) => { const r = e.getBoundingClientRect(); return r.width * r.height > screen * 0.4; };
  const pointer = (e) => !!e && e.nodeType === 1 && getComputedStyle(e).cursor === 'pointer';
  const clickable = (e) => {
    if (tooBig(e)) return false;
    const marked = e.hasAttribute('onclick') || (e.hasAttribute('tabindex') && e.tabIndex >= 0);
    // a hand cursor of its own (the cursor is inherited: a parent with one sets it for all inside)
    if (!marked && !(pointer(e) && !pointer(e.parentElement))) return false;
    return !e.querySelector(interactive);
  };
  const clickName = (e) => clean(e.innerText || e.getAttribute('aria-label') || e.getAttribute('title') || '');
  const seenText = new Set();
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_ELEMENT);
  let el = walker.currentNode;
  while ((el = walker.nextNode())) {
    if (n >= maxElements) { lines.push('[… more elements not shown]'); break; }
    const tag = el.tagName.toLowerCase();
    if (['script', 'style', 'noscript', 'svg'].includes(tag)) continue;
    const enhanced = tag === 'select' && kcEnhanced(el);
    if (!enhanced && !visible(el)) continue;
    const role = el.getAttribute('role');
    if (/^h[1-4]$/.test(tag)) { lines.push('#'.repeat(+tag[1]) + ' ' + clean(el.innerText)); continue; }
    if (role === 'dialog' || tag === 'dialog') { lines.push('--- dialog: ' + clean(el.getAttribute('aria-label') || el.querySelector('h1,h2,h3,[class*=title]')?.innerText || '') + ' ---'); continue; }
    if (tag === 'table' && !kcLayoutTable(el)) {
      const heads = [...el.querySelectorAll('thead th, tr:first-child th')].map(th => clean(th.innerText));
      const rows = [...el.querySelectorAll('tbody tr')];
      lines.push(`table (${rows.length} rows): ${heads.join(' | ')}`);
      rows.slice(0, 3).forEach(tr => {
        const cells = [...tr.querySelectorAll('td')].map(td => clean(td.innerText)).join(' | ');
        // a row that opens something when clicked
        const opens = clickable(tr) || (tr.cells[0] && clickable(tr.cells[0]));
        lines.push(opens ? `[${ref(tr)}] row (clickable): ${cells}` : '  row: ' + cells);
      });
      continue;
    }
    const cls = (el.className && typeof el.className === 'string') ? el.className : '';
    if (role === 'alert' || role === 'status' || /error|helper|invalid|toast|snackbar|alert|notification/i.test(cls)) {
      const t = clean(el.innerText);
      if (t && !seenText.has(t) && !el.querySelector(interactive)) { seenText.add(t); lines.push('message: ' + t); }
    }
    const generic = !el.matches(interactive) && !el.closest('label') &&
      !['tr', 'td', 'th', 'tbody', 'thead', 'option', 'label', 'form'].includes(tag) && clickable(el);
    if (!el.matches(interactive) && !generic) continue;
    if (el.closest('table') && !kcLayoutTable(el.closest('table')) && tag !== 'a' && tag !== 'button' && !role) continue;
    if (!enhanced && el.closest(KC_WIDGETS)) continue;  // the parts of a searchable dropdown's widget
    if (generic) {
      const name = clickName(el);
      if (name) lines.push(`[${ref(el)}] clickable "${name}"`);
      continue;
    }
    const id = ref(el);
    if (tag === 'input' || tag === 'textarea') {
      const type = (el.getAttribute('type') || (tag === 'textarea' ? 'textarea' : 'text')).toLowerCase();
      if (type === 'hidden') continue;
      if (['submit', 'button', 'reset', 'image'].includes(type)) {
        // a button made with <input> (older apps): its text is its value
        const name = clean(el.value || el.getAttribute('alt') || labelOf(el));
        lines.push(`[${id}] button "${name}"${type === 'submit' && el.closest('form') ? ' (submits form)' : ''}${el.disabled ? ' (disabled)' : ''}`);
        continue;
      }
      const flags = unlinked(el);
      if (el.required || el.getAttribute('aria-required') === 'true') flags.push('required');
      if (el.getAttribute('aria-invalid') === 'true') flags.push('invalid');
      if (el.disabled) flags.push('disabled');
      if (type === 'checkbox' || type === 'radio') flags.push(el.checked ? 'checked' : 'unchecked');
      else if (type !== 'password' && el.value) flags.push(`value "${clean(el.value)}"`);
      lines.push(`[${id}] ${type === 'textarea' ? 'textarea' : type === 'checkbox' || type === 'radio' ? type : 'textbox'} "${labelOf(el)}"${type !== 'text' && type !== 'textarea' ? ' type=' + type : ''}${flags.length ? ' (' + flags.join(', ') + ')' : ''}`);
    } else if (tag === 'select') {
      const opts = [...el.options].map(o => clean(o.text)).slice(0, 15);
      const flags = unlinked(el);
      if (el.required) flags.push('required');
      if (enhanced) {
        const chosen = el.selectedIndex >= 0 ? clean(el.options[el.selectedIndex].text) : '';
        flags.push('searchable dropdown: use select with the option text');
        lines.push(`[${id}] select "${labelOf(el)}" value "${chosen}" options: ${opts.join(' / ')}${el.options.length > 15 ? ' / …' : ''} (${flags.join(', ')})`);
      } else {
        lines.push(`[${id}] select "${labelOf(el)}" options: ${opts.join(' / ')}${flags.length ? ' (' + flags.join(', ') + ')' : ''}`);
      }
    } else if (tag !== 'a' && (role === 'combobox' || el.getAttribute('aria-haspopup') === 'listbox')) {
      // a custom dropdown: its text is the chosen value, not its name
      const flags = unlinked(el);
      if (el.getAttribute('aria-required') === 'true') flags.push('required');
      if (el.getAttribute('aria-invalid') === 'true') flags.push('invalid');
      lines.push(`[${id}] dropdown "${labelOf(el)}" value "${clean(el.innerText)}" (custom: use select with the option text)${flags.length ? ' (' + flags.join(', ') + ')' : ''}`);
    } else if (tag === 'a') {
      let href = el.getAttribute('href') || '';
      try { const u = new URL(href, location.href); href = u.origin === location.origin ? u.pathname + u.search : u.origin; } catch (e) {}
      lines.push(`[${id}] link "${clean(el.innerText) || labelOf(el)}" -> ${href}`);
    } else {
      const kind = role || (tag === 'button' ? 'button' : tag);
      const type = tag === 'button' ? (el.getAttribute('type') || 'submit') : '';
      const name = clean(el.innerText) || labelOf(el);
      lines.push(`[${id}] ${kind} "${name}"${type === 'submit' && el.closest('form') ? ' (submits form)' : ''}${el.disabled ? ' (disabled)' : ''}`);
    }
  }
  return lines.join('\n');
}
""")


class ExplorerBrowser:
    """A Playwright browser that the explorer drives (sync API)."""

    def __init__(
        self,
        start_url: str,
        secrets: Dict[str, str],
        headless: bool = True,
        allow_delete: bool = False,
    ):
        self.start_url = start_url
        self.allow_delete = allow_delete
        # set by a delete click on the explorer's own item; allows the confirmation right after it
        self._delete_armed = False
        self.origin = _origin(start_url)
        self.secrets = secrets
        self.headless = headless
        self._pw = None
        self._browser = None
        self.page = None
        # set by act(): how the element it used can be found again, and texts that appeared after a submit
        self.last_record: Optional[Dict[str, Any]] = None
        self._fields_done: set = set()

    def start(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as e:  # pragma: no cover - depends on the environment
            raise RuntimeError(
                "Playwright is needed: pip install 'keycase-agent-sdk[discovery]' "
                "&& playwright install chromium"
            ) from e
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=self.headless)
        context = self._browser.new_context(viewport={"width": 1440, "height": 900})
        self.page = context.new_page()
        self.page.set_default_timeout(10_000)
        # browser confirm() dialogs: accepted only right after a delete of the explorer's own item
        self.page.on("dialog", self._on_dialog)
        self.page.goto(self.start_url, wait_until="domcontentloaded")
        self._settle()

    def close(self) -> None:
        try:
            if self._browser:
                self._browser.close()
        finally:
            if self._pw:
                self._pw.stop()
            self._browser = self._pw = self.page = None

    def observe(self) -> Dict[str, str]:
        """The page as the AI sees it: url, title and the compact view"""
        try:
            view = self.page.evaluate(OBSERVE_JS, MAX_ELEMENTS)
        except Exception as e:  # page navigating while observed: try once more
            self._settle()
            try:
                view = self.page.evaluate(OBSERVE_JS, MAX_ELEMENTS)
            except Exception:
                view = f"(the page could not be read: {e})"
        return {"url": self.page.url, "title": self.page.title(), "view": view}

    def screenshot(self) -> str:
        """The visible part of the page as a base64 JPEG ("" when it cannot be taken). Sent only
        when the text view seems not to be enough: the page did not change after an action.
        """
        try:
            data = self.page.screenshot(type="jpeg", quality=55)
            if len(data) > MAX_SCREENSHOT_BYTES:
                data = self.page.screenshot(type="jpeg", quality=30)
        except Exception:
            return ""
        if len(data) > MAX_SCREENSHOT_BYTES:
            return ""
        return base64.b64encode(data).decode("ascii")

    def form_fields(self) -> List[Dict[str, str]]:
        """A proven locator for every field of the forms and dialogs on screen (call after observe(),
        which tags the elements). Fields the explorer never fills get one too, so the code writer
        does not have to guess them. Each field is worked out once per page."""
        try:
            fields = self.page.evaluate(FORM_FIELDS_JS, MAX_FORM_FIELDS)
        except Exception:
            return []
        at = _path(self.page.url)
        out = []
        for f in fields:
            key = (at, f.get("label", ""), f.get("kind", ""), f.get("index", 0))
            if key in self._fields_done:
                continue
            self._fields_done.add(key)
            el = self._element(f.get("ref", ""))
            locator = self._record_locator(el, f["ref"]) if el is not None else ""
            if locator:
                field = {
                    "at": at,
                    "label": f.get("label", ""),
                    "kind": f.get("kind", ""),
                    "locator": locator,
                }
                how = {
                    "dropdown": CUSTOM_DROPDOWN_HOW,
                    "select": REAL_SELECT_HOW,
                    "searchable": ENHANCED_SELECT_HOW,
                }.get(field["kind"])
                if how:
                    field["how"] = how
                out.append(field)
        return out

    def act(self, action: Dict[str, Any]) -> Tuple[bool, str]:
        """Runs one action; returns (ok, what happened). Never raises for page errors."""
        name = action.get("name")
        inp = action.get("input") or {}
        armed, self._delete_armed = self._delete_armed, False
        self.last_record = None
        try:
            if name == "navigate":
                url = urljoin(self.page.url, inp.get("url", ""))
                if _origin(url) != self.origin:
                    return (
                        False,
                        f"Refused: {url} is outside the application ({self.origin})",
                    )
                if DESTRUCTIVE.search(url):
                    return (
                        False,
                        "Refused by safe mode: the URL looks like a destructive action",
                    )
                self.page.goto(url, wait_until="domcontentloaded")
                self._settle()
                return True, f"opened {_path(self.page.url)}"
            if name == "back":
                self.page.go_back(wait_until="domcontentloaded")
                self._settle()
                return True, f"went back to {_path(self.page.url)}"

            el = self._element(inp.get("ref", ""))
            if el is None:
                return False, f"element [{inp.get('ref')}] is not on the page any more"
            actual = _element_text(el)
            # before acting: a click can close the dialog the element is in
            record: Dict[str, Any] = {
                "at": _path(self.page.url),
                "locator": self._record_locator(el, inp.get("ref", "")),
            }
            if name in ("click", "submit"):
                label = inp.get("label", "")
                if DESTRUCTIVE.search(actual) or DESTRUCTIVE.search(label):
                    refused = self._delete_refusal(el, actual, label, armed)
                    if refused:
                        return False, refused
                before = self.page.url
                texts_before = self._text_lines() if name == "submit" else []
                el.click()
                self._settle()
                if name == "submit":
                    seen = set(texts_before)
                    record["appeared"] = list(
                        dict.fromkeys(t for t in self._text_lines() if t not in seen)
                    )[:MAX_APPEARED]
                self.last_record = record
                if self.page.url != before:
                    record["landed"] = _path(self.page.url)
                moved = (
                    ""
                    if self.page.url == before
                    else f", now at {_path(self.page.url)}"
                )
                return (
                    True,
                    f'{"submitted" if name == "submit" else "clicked"} "{actual}"{moved}',
                )
            if name == "fill":
                raw = inp.get("value", "")
                el.fill(self._fill_value(raw))
                self.last_record = record
                return True, f'typed "{raw}" into "{inp.get("label", actual)}"'
            if name == "select":
                option = inp.get("option", "")
                tag = el.evaluate("e => e.tagName.toLowerCase()")
                if tag == "select" and el.evaluate(IS_ENHANCED_SELECT_JS):
                    # hidden behind a searchable widget: choose in the <select> itself
                    el.select_option(label=option, force=True)
                    el.evaluate(REFRESH_WIDGET_JS)
                    record["how"] = ENHANCED_SELECT_HOW
                elif tag == "select":
                    el.select_option(label=option)
                    record["how"] = REAL_SELECT_HOW
                else:  # custom dropdowns (MUI and the like): open, then pick the option
                    el.click()
                    self.page.get_by_role("option", name=option).first.click()
                    record["how"] = CUSTOM_DROPDOWN_HOW
                self._settle()
                self.last_record = record
                return True, f'chose "{option}" in "{inp.get("label", actual)}"'
            return False, f"unknown action {name}"
        except Exception as e:
            return False, f"{name} failed: {_short_error(e)}"

    # ------------------------------------------------------------------ helpers

    def _delete_refusal(
        self, el, actual: str, label: str, armed: bool
    ) -> Optional[str]:
        """None when this destructive click may run: a delete of the explorer's own item, or its confirmation"""
        refused = f'Refused by safe mode: "{actual}" looks like a destructive action'
        if not self.allow_delete:
            return refused
        words = f"{actual} {label}"
        if DESTRUCTIVE.search(DELETE_WORDS.sub(" ", words)):
            return refused  # something else destructive besides deleting (pay, send, …)
        if not DELETE_WORDS.search(words):
            return refused
        if armed and el.evaluate(IN_DIALOG_JS):
            return None  # the confirmation of the delete just clicked
        owner = el.evaluate(OWNER_TEXT_JS) or ""
        if TEST_MARKER.lower() not in owner.lower():
            return f'Refused: only items created in this exploration (named "{TEST_MARKER} …") may be deleted'
        self._delete_armed = True
        return None

    def _record_locator(self, el, ref: str) -> str:
        """Python code for a Playwright locator that finds exactly this element (proven on the
        page now), or "" when none does. The code writer uses it instead of guessing from notes.
        """
        try:
            info = el.evaluate(ELEMENT_INFO_JS)
            role, name = _aria_role_name(el.aria_snapshot())
        except Exception:
            return ""
        scope: List[Tuple[str, tuple, dict]] = []
        if info.get("inDialog"):
            try:
                if self.page.get_by_role("dialog").count() == 1:
                    scope = [("get_by_role", ("dialog",), {})]
            except Exception:
                pass
        tag = info.get("tag", "")
        candidates: List[Tuple[str, tuple, dict]] = []
        if info.get("dropdown") and role and info.get("label"):
            # its accessible name often includes the chosen value ("Role Admin"): find it by the label part
            candidates.append(("get_by_role", (role,), {"name": info["label"]}))
        if role and name:
            candidates.append(("get_by_role", (role,), {"name": name, "exact": True}))
        if info.get("label"):
            candidates.append(("get_by_label", (info["label"],), {"exact": True}))
        if info.get("placeholder"):
            candidates.append(
                ("get_by_placeholder", (info["placeholder"],), {"exact": True})
            )
        if info.get("testid"):
            candidates.append(("get_by_test_id", (info["testid"],), {}))
        if tag in ("button", "a") and info.get("text"):
            candidates.append(("get_by_text", (info["text"],), {"exact": True}))
        elif tag == "tr" and info.get("firstCell"):
            candidates.append(("locator", ("tr",), {"has_text": info["firstCell"]}))
        elif tag not in ("input", "select", "textarea") and info.get("text"):
            # a clickable element that is not a link or button (a card, a dropdown's box or choice)
            candidates.append(("get_by_text", (info["text"],), {"exact": True}))
        if info.get("name") and re.fullmatch(r"[\w.:\-\[\]]{1,80}", info["name"]):
            candidates.append(("locator", (f'{tag}[name="{info["name"]}"]',), {}))
        if info.get("id") and re.fullmatch(r"[A-Za-z][A-Za-z_-]{1,40}", info["id"]):
            candidates.append(
                ("locator", (f"#{info['id']}",), {})
            )  # ids with digits are often generated per page load
        elif info.get("id") and re.fullmatch(r"[A-Za-z][A-Za-z_:.-]{1,60}", info["id"]):
            candidates.append(("locator", (f'[id="{info["id"]}"]',), {}))  # "form:zorg"
        literal = _xpath_literal(info.get("label", ""))
        if literal and tag in ("input", "select", "textarea", "button"):
            # a label that is not linked to its field: the first such field after it
            candidates.append(
                (
                    "locator",
                    (
                        f"xpath=.//label[normalize-space(.)={literal}]/following::{tag}[1]",
                    ),
                    {},
                )
            )
        cell = _xpath_literal(info.get("cell", ""))
        if cell and tag in ("input", "select", "textarea"):
            # a layout table: the label is the text of the cell before the field's cell
            candidates.append(
                (
                    "locator",
                    (f"xpath=.//td[normalize-space(.)={cell}]/following::{tag}[1]",),
                    {},
                )
            )
        for step in candidates:
            if self._finds_only(scope + [step], ref):
                return _render_locator(scope + [step])
        index = info.get("index", -1)
        if (
            not role
            and tag in ("input", "select", "textarea")
            and isinstance(index, int)
            and index >= 0
        ):
            # no role (a hidden <select>): its place among the same fields
            chain = scope + [("locator", (tag,), {})]
            try:
                if (
                    _build_locator(self.page, chain)
                    .nth(index)
                    .get_attribute("data-kc-ref")
                    == ref
                ):
                    return _render_locator(chain) + f".nth({index})"
            except Exception:
                pass
        if role and isinstance(index, int) and index >= 0:
            for step in (("get_by_role", (role,), {}),):
                chain = scope + [step]
                try:
                    loc = _build_locator(self.page, chain)
                    matches = loc.count()
                    for i in range(min(matches, 50)):
                        if loc.nth(i).get_attribute("data-kc-ref") == ref:
                            return _render_locator(chain) + f".nth({i})"
                except Exception:
                    pass
        return ""

    def _finds_only(self, chain: List[Tuple[str, tuple, dict]], ref: str) -> bool:
        try:
            loc = _build_locator(self.page, chain)
            return loc.count() == 1 and loc.get_attribute("data-kc-ref") == ref
        except Exception:
            return False

    def _text_lines(self) -> List[str]:
        try:
            return self.page.evaluate(TEXT_LINES_JS)
        except Exception:
            return []

    def _on_dialog(self, dialog) -> None:
        try:
            if self._delete_armed and dialog.type == "confirm":
                dialog.accept()
            else:
                dialog.dismiss()
        except Exception:
            pass

    def _element(self, ref: str):
        if not re.fullmatch(r"e\d{1,5}", ref or ""):
            return None
        loc = self.page.locator(f'[data-kc-ref="{ref}"]')
        return loc.first if loc.count() > 0 else None

    def _fill_value(self, raw: str) -> str:
        value = raw
        for key, secret in self.secrets.items():
            value = value.replace("{{" + key + "}}", secret)
        return value

    def _settle(self) -> None:
        try:
            self.page.wait_for_load_state("domcontentloaded", timeout=10_000)
        except Exception:
            pass
        self.page.wait_for_timeout(SETTLE_MS)


def _origin(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}"


def _path(url: str) -> str:
    p = urlparse(url)
    return p.path + (f"?{p.query}" if p.query else "")


def _element_text(el) -> str:
    try:
        text = el.evaluate(
            "e => (e.innerText || e.value || e.getAttribute('aria-label') || "
            "e.getAttribute('title') || '').replace(/\\s+/g, ' ').trim().slice(0, 80)"
        )
        return text or ""
    except Exception:
        return ""


def _aria_role_name(snapshot: str) -> Tuple[str, str]:
    """Role and accessible name from the first line of an aria snapshot: '- combobox "Soort klant": Bedrijf'"""
    m = re.match(r'\s*-\s+([a-z]+)(?:\s+"((?:[^"\\]|\\.)*)")?', snapshot or "")
    if not m:
        return "", ""
    return m.group(1), (m.group(2) or "").replace('\\"', '"').replace("\\\\", "\\")


def _xpath_literal(text: str) -> str:
    if not text:
        return ""
    if "'" not in text:
        return f"'{text}'"
    if '"' not in text:
        return f'"{text}"'
    return ""


def _build_locator(page, chain: List[Tuple[str, tuple, dict]]):
    loc = page
    for method, args, kwargs in chain:
        loc = getattr(loc, method)(*args, **kwargs)
    return loc


def _render_locator(chain: List[Tuple[str, tuple, dict]]) -> str:
    parts = []
    for method, args, kwargs in chain:
        params = [repr(a) for a in args] + [f"{k}={v!r}" for k, v in kwargs.items()]
        parts.append(f"{method}({', '.join(params)})")
    return "page." + ".".join(parts)


def _short_error(e: Exception) -> str:
    text = str(e).strip().splitlines()
    return (text[0] if text else type(e).__name__)[:300]


def summarize_actions(actions: List[Dict[str, Any]]) -> str:
    return ", ".join(
        f"{a.get('name')} {a.get('input', {}).get('label') or a.get('input', {}).get('url') or ''}".strip()
        for a in actions
    )


def mask_secrets(text: str, secrets: Dict[str, str]) -> str:
    for key, secret in secrets.items():
        if secret:
            text = text.replace(secret, "{{" + key + "}}")
    return text


def page_text_for(page) -> Optional[Dict[str, str]]:
    """Observes any Playwright page (used for the page at a failing keyword)"""
    if page is None:
        return None
    try:
        return {
            "url": page.url,
            "title": page.title(),
            "view": page.evaluate(OBSERVE_JS, MAX_ELEMENTS),
        }
    except Exception:
        return None
