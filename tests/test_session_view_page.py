"""The dashboard page's Chat and Terminal views (the screens on top of
``GET /api/chat``, ``GET /api/pane`` and ``POST /api/pane-input``).

Two kinds of test, both at the level the page's other features are tested:

- structural checks on the served page (markup, substitutions, what the
  section's script may never contain);
- behaviour, by running the page's own script under node against a small
  stand-in DOM with a scripted ``fetch``: what is requested, what is shown,
  what is enabled, what is posted.

Nothing here starts a server or a browser.
"""

import json
import re
import shutil
import subprocess

import pytest

from crr.core import pane, web

_SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
_SECTION_START = "// --- Session view: Chat and Terminal"
_SECTION_END = "// --- New session: the folder picker"


def _section(page):
    start = page.index(_SECTION_START)
    return page[start:page.index(_SECTION_END, start)]


# --------------------------------------------------------------------------
# Structure
# --------------------------------------------------------------------------

def test_template_takes_both_session_view_substitutions():
    raw = web.load_page()
    assert "var SESSION_VIEW = @SESSION_VIEW@;" in raw
    assert "var SESSION_VIEW_POLL_MS = @SESSION_VIEW_POLL_MS@;" in raw
    page = web.render_page()
    assert "var SESSION_VIEW = true;" in page
    assert "@SESSION_VIEW" not in page
    off = web.render_page(session_view_poll_seconds=7, session_view=False)
    assert "var SESSION_VIEW = false;" in off
    assert "var SESSION_VIEW_POLL_MS = 7000;" in off


def test_page_has_the_session_view_dialog_with_two_tabs():
    page = web.render_page()
    assert '<div id="sv-modal" role="dialog" aria-modal="true" aria-labelledby="sv-title">' in page
    assert "#sv-modal.open { display: flex; }" in page
    for needle in (
        'id="sv-title"', 'id="sv-close"',
        'id="sv-tabs" role="tablist"',
        'id="sv-tab-chat" type="button" role="tab" aria-selected="true" aria-controls="sv-chat"',
        'id="sv-tab-term" type="button" role="tab" aria-selected="false" aria-controls="sv-term"',
        'id="sv-chat" role="tabpanel"', 'id="sv-term" role="tabpanel"',
        'id="sv-earlier"', 'id="sv-chat-list"', 'id="sv-pane"',
        'id="sv-status" role="status"', 'id="sv-error" role="alert"',
        'id="sv-gate"', 'id="sv-gate-text"', 'id="sv-gate-settings"',
        'id="sv-compose"', 'id="sv-send"', 'id="sv-termbar"', 'id="sv-line"',
        'id="sv-type"', 'id="sv-keys"',
    ):
        assert needle in page, needle
    # The composer is a multi-line box.
    assert "<textarea id=\"sv-text\"" in page


def test_session_view_controls_start_hidden_and_disabled():
    # Nothing can be typed before the first answer says it may.
    page = web.render_page()
    assert '<div id="sv-compose" hidden>' in page
    assert '<div id="sv-termbar" hidden>' in page
    for control in ("sv-text", "sv-send", "sv-line", "sv-type"):
        tag = page[page.index(f'id="{control}"'):]
        assert " disabled" in tag[:tag.index(">")], control


def test_session_view_renders_everything_as_text_only():
    # Transcript text, pane text, tool names and the server's own reasons
    # are all untrusted: nothing in this section may build markup from them.
    page = web.render_page()
    script = _section(page)
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
                   "eval(", "new Function", ".href", "setAttribute(\"style\"",
                   "cssText", "srcdoc"):
        assert banned not in script, banned
    assert "textContent" in script
    # And the page as a whole gained no innerHTML use with this feature
    # (the five it has are fixed strings of its own).
    assert page.count("innerHTML") == 5


def test_session_view_polls_on_the_named_interval_only():
    script = _section(web.render_page())
    assert "setTimeout(svPoll, SESSION_VIEW_POLL_MS)" in script
    assert "setInterval" not in script
    assert script.count("setTimeout(") == 1
    assert '"visibilitychange"' in script and "document.hidden" in script


def test_session_view_never_hard_codes_the_key_list():
    # The keys are the pane payload's `keys`. The one key the page names
    # itself is the composer's Enter.
    script = _section(web.render_page())
    # Reading the browser's own keyboard events (Escape closes the view) is
    # not a key sent to a session.
    script = re.sub(r'\be\.key [!=]== "[A-Za-z]+"', "", script)
    for name in pane.KEYS:
        if name == "Enter":
            continue
        assert f'"{name}"' not in script and f"'{name}'" not in script, name
    assert 'svSend({ text: text, key: "Enter" }' in script
    assert script.count('"Enter"') == 1
    assert "svRenderKeys(Array.isArray(p.keys) ? p.keys : [])" in script


def test_card_button_is_behind_the_session_view_switch():
    page = web.render_page()
    card = page[page.index("function renderCard("):page.index("function searchBtnFor(")]
    assert "if (SESSION_VIEW) {" in card
    assert "viewBtnFor(s)" in card
    # Not on a conflicted card: that arm returns before it.
    conflict = card[card.index("if (s.conflict)"):card.index('if (s.state === "crashed")')]
    assert "viewBtnFor" not in conflict


def test_sessions_poll_tells_an_ended_view_about_new_sessions():
    page = web.render_page()
    render = page[page.index("function render(payload)"):page.index("function pollSessions()")]
    assert "if (payload) svSessionsUpdated();" in render
    # The sessions poll itself is untouched.
    assert "setInterval(pollSessions, POLL_MS);" in page


# --------------------------------------------------------------------------
# Behaviour, under node
# --------------------------------------------------------------------------

_DOM = r"""
const calls = [];
const timers = [];
let timerSeq = 0;
let reloads = 0;
function classes(e) { return e.className.split(/\s+/).filter(Boolean); }
function makeEl(tag) {
  const e = {
    tag: String(tag).toLowerCase(), id: "", className: "", _text: "", children: [],
    parentNode: null, attrs: {}, style: {}, listeners: {}, hidden: false,
    disabled: false, value: "", title: "", type: "", innerHTML: "",
    scrollTop: 0, scrollHeight: 0, clientHeight: 0,
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    removeAttribute(k) { delete this.attrs[k]; },
    addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
    removeEventListener() {},
    appendChild(child) {
      if (!child || typeof child !== "object") throw new TypeError("appendChild: not a node");
      if (child.tag === "#fragment") {
        child.children.slice().forEach((c) => this.appendChild(c));
        child.children = [];
        return child;
      }
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = this;
      this.children.push(child);
      return child;
    },
    insertBefore(child, ref) {
      if (!ref) return this.appendChild(child);
      const kids = child.tag === "#fragment" ? child.children.slice() : [child];
      if (child.tag === "#fragment") child.children = [];
      kids.forEach((c) => {
        if (c.parentNode) c.parentNode.removeChild(c);
        c.parentNode = this;
        this.children.splice(this.children.indexOf(ref), 0, c);
      });
      return child;
    },
    removeChild(child) {
      const i = this.children.indexOf(child);
      if (i >= 0) this.children.splice(i, 1);
      child.parentNode = null;
      return child;
    },
    getElementsByTagName(name) {
      const out = [];
      (function walk(n) {
        n.children.forEach((c) => { if (c.tag === name) out.push(c); walk(c); });
      })(this);
      return out;
    },
    contains(other) {
      for (let n = other; n; n = n.parentNode) if (n === this) return true;
      return false;
    },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    focus() { document.activeElement = this; },
    blur() {},
    select() {},
    scrollIntoView() {},
    click() { fire(this, "click"); },
  };
  e.classList = {
    add(c) { if (!classes(e).includes(c)) e.className = classes(e).concat([c]).join(" "); },
    remove(c) { e.className = classes(e).filter((x) => x !== c).join(" "); },
    contains(c) { return classes(e).includes(c); },
  };
  Object.defineProperty(e, "textContent", {
    get() { return this._text + this.children.map((c) => c.textContent).join(""); },
    set(v) { this._text = String(v); this.children.forEach((c) => { c.parentNode = null; }); this.children = []; },
  });
  Object.defineProperty(e, "firstChild", { get() { return this.children[0] || null; } });
  return e;
}
function fire(target, type, extra) {
  const ev = Object.assign({
    type: type, target: target, key: "", stopped: false, prevented: false,
    preventDefault() { this.prevented = true; },
    stopPropagation() { this.stopped = true; },
  }, extra || {});
  (target.listeners[type] || []).slice().forEach((fn) => fn.call(target, ev));
  return ev;
}
const byId = {};
globalThis.document = {
  listeners: {},
  hidden: false,
  activeElement: null,
  body: makeEl("body"),
  createElement: makeEl,
  createTextNode(t) { const n = makeEl("#text"); n._text = String(t); return n; },
  createDocumentFragment() { return makeEl("#fragment"); },
  getElementById(id) {
    if (!byId[id]) { byId[id] = makeEl("div"); byId[id].id = id; }
    return byId[id];
  },
  querySelector() { return null; },
  querySelectorAll() { return []; },
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
  contains() { return true; },
};
globalThis.location = { search: "", reload() { reloads += 1; } };
globalThis.window = { addEventListener() {}, location: globalThis.location };
globalThis.localStorage = { getItem() { return null; }, setItem() {} };
globalThis.fetch = function (url, opts) {
  return new Promise((resolve, reject) => { calls.push({ url, opts: opts || {}, resolve, reject }); });
};
globalThis.setInterval = function () { return 0; };
globalThis.setTimeout = function (fn, ms) { timers.push({ id: ++timerSeq, fn, ms }); return timerSeq; };
globalThis.clearTimeout = function (id) {
  const i = timers.findIndex((t) => t.id === id);
  if (i >= 0) timers.splice(i, 1);
};
"""

_HELPERS = r"""
const SID = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d";
const C1 = "100.0123456789abcdef", C2 = "200.0123456789abcdef", E1 = "50.0123456789abcdef";
const tick = async () => { for (let i = 0; i < 6; i++) await new Promise((r) => setImmediate(r)); };
function answer(call, status, body) {
  const text = typeof body === "string" ? body : JSON.stringify(body);
  call.resolve({
    status: status, ok: status >= 200 && status < 300,
    json() { return Promise.resolve(JSON.parse(text)); },
    text() { return Promise.resolve(text); },
  });
}
function viewCalls() { return calls.filter((c) => /^\/api\/(chat|pane)\?/.test(c.url)); }
function last() { const v = viewCalls(); return v[v.length - 1]; }
function viewTimers() { return timers.filter((t) => t.fn === svPoll); }
function msg(role, text, extra) {
  return Object.assign({ role: role, text: text, timestamp: "", tool: "", truncated: false }, extra || {});
}
function chat(over) {
  return Object.assign({
    contract: 1, pid: 4242, session_id: SID, state: "ok", detail: "", messages: [],
    cursor: C1, earlier: null, more: false, reset: false, pane: "ok", pane_detail: "",
    input: "allowed", input_detail: "", input_max_chars: 10000,
  }, over || {});
}
function paneBody(over) {
  return Object.assign({
    contract: 1, pid: 4242, session_id: SID, tmux_session: "crr-" + SID, state: "ok",
    detail: "", text: "$ ", truncated: false, cols: 80, rows: 24, input: "allowed",
    input_detail: "", input_max_chars: 10000, keys: ["Enter", "Zed"],
  }, over || {});
}
function card(over) {
  return Object.assign({
    pid: 4242, session_id: SID, sid8: "8a1b2c3d", sid_source: "injected", state: "parked",
    cwd: "/home/u/proj", conflict: false, duplicate_group: null, remote_control: "reachable",
    context_pressure: "ok", autokick: "on", skip_permissions: false, revive_strikes: 0,
    running_elsewhere: false, can_take_over: false, attached: false, adopted: false,
    tmux_session: "crr-" + SID, title: "A session",
  }, over || {});
}
const $ = (id) => document.getElementById(id);
const shown = () => $("sv-chat-list").children.map((n) => n.className + "|" + n.textContent);
function assert(cond, what) { if (!cond) throw new Error("FAILED: " + what); }
function eq(a, b, what) {
  if (JSON.stringify(a) !== JSON.stringify(b)) {
    throw new Error("FAILED: " + what + "\n  got  " + JSON.stringify(a) + "\n  want " + JSON.stringify(b));
  }
}
"""


def _run(tmp_path, scenario, *, page=None):
    if shutil.which("node") is None:
        pytest.skip("node not available")
    page = page if page is not None else web.render_page()
    body = page.split("<script>")[1].split("</script>")[0]
    source = (_DOM + body + _HELPERS
              + "(async () => {\n" + scenario + "\n})().then("
              + "() => console.log('OK'), "
              + "(e) => { console.error(e && e.stack || e); process.exit(1); });\n")
    f = tmp_path / "session_view.js"
    f.write_text(source, encoding="utf-8")
    res = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip().endswith("OK"), res.stdout


def _labels(tmp_path, page):
    if shutil.which("node") is None:
        pytest.skip("node not available")
    body = page.split("<script>")[1].split("</script>")[0]
    source = (_DOM + body + _HELPERS + r"""
const c = renderCard(card(), {}, null, {});
const actions = c.children.find((n) => n.className === "actions");
console.log(JSON.stringify(actions.children.filter((n) => n.tag === "button").map((n) => n.textContent)));
const conflicted = renderCard(card({ conflict: true }), {}, null, {});
const ca = conflicted.children.find((n) => n.className === "actions");
console.log(JSON.stringify(ca.children.filter((n) => n.tag === "button").map((n) => n.textContent)));
""")
    f = tmp_path / "labels.js"
    f.write_text(source, encoding="utf-8")
    res = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert res.returncode == 0, res.stderr
    normal, conflicted = res.stdout.strip().splitlines()[-2:]
    return json.loads(normal), json.loads(conflicted)


def test_card_has_a_chat_button_when_the_view_is_on(tmp_path):
    normal, conflicted = _labels(tmp_path, web.render_page())
    assert "Chat" in normal
    # Two agents on one conversation: nothing that could type is offered.
    assert "Chat" not in conflicted


def test_card_has_no_chat_button_when_the_view_is_off(tmp_path):
    normal, conflicted = _labels(tmp_path, web.render_page(session_view=False))
    assert "Chat" not in normal and "Chat" not in conflicted
    # Everything else on the card is still there.
    assert "Search" in normal and "Reopen" in normal


def test_opening_reads_the_chat_and_shows_messages_as_text(tmp_path):
    _run(tmp_path, r"""
const opener = makeEl("button");
opener.setAttribute("data-sv-pid", "4242");
$("sessions").appendChild(opener);
openSessionView(card());
assert($("sv-modal").classList.contains("open"), "dialog opened");
eq(document.activeElement.id, "sv-tab-chat", "focus moved into the view");
eq(viewCalls().map((c) => c.url), ["/api/chat?pid=4242"], "first read is the newest chat page");
const evil = '<img src=x onerror="alert(1)"><script>alert(2)</scr' + 'ipt>';
answer(last(), 200, chat({ messages: [
  msg("user", "hello\nthere"),
  msg("tool", "npm test", { tool: "Bash" }),
  msg("assistant", evil, { truncated: true }),
] }));
await tick();
const rows = $("sv-chat-list").children;
eq(rows.map((n) => n.className), ["sv-msg sv-user", "sv-msg sv-tool", "sv-msg sv-assistant"], "roles");
assert(rows[0].textContent.includes("hello\nthere"), "newlines kept");
assert(rows[1].textContent.includes("Bash") && rows[1].textContent.includes("npm test"), "tool marker");
assert(rows[2].textContent.includes(evil), "markup shown as text");
assert(rows[2].textContent.includes("cut"), "a cut message says so");
(function walk(n) { eq(n.innerHTML, "", "no markup set on " + n.className); n.children.forEach(walk); })($("sv-chat-list"));
// The next read is scheduled on the named interval and continues from the cursor.
eq(viewTimers().map((t) => t.ms), [SESSION_VIEW_POLL_MS], "one poll timer");
viewTimers()[0].fn();
eq(last().url, "/api/chat?pid=4242&after=" + C1, "poll continues after the cursor");
// Escape closes, stops polling, and hands focus back to the card's button.
answer(last(), 200, chat());
await tick();
const ev = { type: "keydown", key: "Escape", stopPropagation() {}, preventDefault() {} };
document.listeners.keydown.forEach((fn) => fn.call(document, ev));
assert(!$("sv-modal").classList.contains("open"), "escape closed it");
eq(viewTimers().length, 0, "no poll timer after close");
assert(document.activeElement === opener, "focus back on the card button");
""")


def test_fenced_code_becomes_a_pre_built_from_text(tmp_path):
    _run(tmp_path, r"""
openSessionView(card());
answer(last(), 200, chat({ messages: [msg("assistant", "run this:\n```sh\nls <b>\n```\ndone")] }));
await tick();
const parts = $("sv-chat-list").children[0].children.filter((n) => n.tag === "pre" || n.className === "sv-text");
eq(parts.map((n) => n.tag + ":" + n.textContent), ["div:run this:", "pre:ls <b>", "div:done"], "fence split");
""")


def test_typing_is_off_until_the_answer_allows_it(tmp_path):
    _run(tmp_path, r"""
openSessionView(card());
const controls = ["sv-text", "sv-send", "sv-line", "sv-type"];
// Before any answer: nothing can be typed or sent.
svSendMessage();
$("sv-send").click();
eq(calls.filter((c) => c.url === "/api/pane-input").length, 0, "no post before an answer");
const why = "Typing into a session needs the dashboard login. Open Settings, set a passphrase under Dashboard Login, and sign in.";
answer(last(), 200, chat({ messages: [msg("user", "hi")], input: "login-required", input_detail: why }));
await tick();
controls.forEach((id) => assert($(id).disabled === true, id + " disabled"));
assert($("sv-compose").hidden && $("sv-termbar").hidden, "composer and keys hidden");
assert(!$("sv-gate").hidden, "the reason is shown instead");
eq($("sv-gate-text").textContent, why, "the server's own reason");
assert(!$("sv-gate-settings").hidden, "points at Settings");
$("sv-text").value = "hello";
svSendMessage();
eq(calls.filter((c) => c.url === "/api/pane-input").length, 0, "no post while login is required");

// session_input = false: the reason changes, and Settings is not the fix.
viewTimers()[0].fn();
answer(last(), 200, chat({ input: "disabled", input_detail: "Typing into sessions is turned off on this machine (session_input = false in crr's config)." }));
await tick();
assert($("sv-gate-text").textContent.includes("session_input = false"), "disabled reason");
assert($("sv-gate-settings").hidden, "no Settings pointer for a config switch");
assert($("sv-compose").hidden, "still no composer");

// Not in tmux: the pane's reason wins, even though input is allowed.
viewTimers()[0].fn();
answer(last(), 200, chat({ pane: "not-in-tmux", pane_detail: "session 4242 runs in a terminal tab" }));
await tick();
eq($("sv-gate-text").textContent, "session 4242 runs in a terminal tab", "pane reason");
assert($("sv-compose").hidden && $("sv-text").disabled, "composer off for a session outside tmux");

// tmux could not say: never typed into on an unknown.
viewTimers()[0].fn();
answer(last(), 200, chat({ pane: "unknown", pane_detail: "cannot determine tmux state" }));
await tick();
assert($("sv-compose").hidden && $("sv-send").disabled, "composer off on unknown");

// Allowed and ok: the composer appears.
viewTimers()[0].fn();
answer(last(), 200, chat());
await tick();
assert(!$("sv-compose").hidden && !$("sv-text").disabled && !$("sv-send").disabled, "composer on");
assert($("sv-gate").hidden, "no reason shown when typing is allowed");
assert($("sv-termbar").hidden, "the terminal's controls stay with the terminal tab");
""")


def test_composer_posts_text_then_enter_with_the_sid_and_shows_each_answer(tmp_path):
    _run(tmp_path, r"""
openSessionView(card());
answer(last(), 200, chat());
await tick();
const posts = () => calls.filter((c) => c.url === "/api/pane-input");
const text = 'say "hi"; echo $(id)\nsecond line';
$("sv-text").value = text;
$("sv-send").click();
eq(posts().length, 1, "one post");
eq(posts()[0].opts.method, "POST", "method");
eq(posts()[0].opts.headers, { "Content-Type": "application/json" }, "json content type");
eq(JSON.parse(posts()[0].opts.body), { pid: 4242, text: text, key: "Enter", sid: SID }, "body");
assert($("sv-send").disabled, "send is off while the request is out");
$("sv-send").click();
eq(posts().length, 1, "no second post while one is out");
// 409: the server's reason, and the text is kept.
answer(posts()[0], 409, { contract: 1, ok: false, message: "not sent: tmux session crr-x has ended", degraded: false });
await tick();
eq($("sv-error").textContent, "not sent: tmux session crr-x has ended", "409 message shown");
assert(!$("sv-error").hidden, "error visible");
eq($("sv-text").value, text, "the message is kept after a refusal");
// 403: login required.
$("sv-send").click();
answer(posts()[1], 403, { contract: 1, ok: false, message: "Typing into a session needs the dashboard login.", degraded: false });
await tick();
assert($("sv-error").textContent.includes("needs the dashboard login"), "403 message shown");
// 400: plain text.
$("sv-send").click();
answer(posts()[2], 400, "text contains a control character (U+001B); only newline and tab are accepted");
await tick();
assert($("sv-error").textContent.includes("U+001B"), "400 text shown");
// 503: the surface is off.
$("sv-send").click();
answer(posts()[3], 503, "session input unavailable");
await tick();
assert($("sv-error").textContent.includes("session_view"), "503 explained");
// A failed request.
$("sv-send").click();
posts()[4].reject(new Error("offline"));
await tick();
assert($("sv-error").textContent.includes("request failed"), "network failure shown");
eq($("sv-text").value, text, "still kept");
// 200: cleared, the error goes, and the view reads again at once.
const before = viewCalls().length;
$("sv-send").click();
answer(posts()[5], 200, { contract: 1, ok: true, message: "typed 31 characters and pressed Enter", degraded: false });
await tick();
eq($("sv-text").value, "", "composer cleared after a send");
assert($("sv-error").hidden, "error cleared");
assert($("sv-sent").textContent.includes("typed 31 characters and pressed Enter"), "says what was sent");
eq(viewCalls().length, before + 1, "reads again right after a send");
// 401: signed out, like the sessions poll.
$("sv-text").value = "again";
$("sv-send").click();
answer(posts()[6], 401, { error: "unauthorized" });
await tick();
eq(reloads, 1, "401 reloads to the login page");
""")


def test_chat_paging_honours_cursor_earlier_more_and_reset(tmp_path):
    _run(tmp_path, r"""
openSessionView(card());
answer(last(), 200, chat({ messages: [msg("user", "m3"), msg("assistant", "m4")], cursor: C1, earlier: E1 }));
await tick();
assert(!$("sv-earlier").hidden, "older messages exist");
// Load earlier: before=<earlier>; its null cursor must not replace ours.
$("sv-earlier").click();
eq(last().url, "/api/chat?pid=4242&before=" + E1, "older page request");
answer(last(), 200, chat({ messages: [msg("user", "m1"), msg("assistant", "m2")], cursor: null, earlier: null }));
await tick();
eq(shown().map((s) => s.slice(-2)), ["m1", "m2", "m3", "m4"], "older page goes on top, in order");
assert($("sv-earlier").hidden, "start reached: nothing earlier to load");
assert(!$("sv-start").hidden, "says it is the start");
viewTimers()[0].fn();
eq(last().url, "/api/chat?pid=4242&after=" + C1, "the forward cursor survived the older page");
// more: read again at once, without waiting for the timer.
answer(last(), 200, chat({ messages: [msg("user", "m5")], cursor: C2, more: true }));
await tick();
eq(last().url, "/api/chat?pid=4242&after=" + C2, "more is fetched immediately");
eq(viewTimers().length, 0, "not waiting on the timer while more is pending");
assert($("sv-earlier").hidden, "a forward page's null `earlier` changes nothing");
// reset: what is shown is dropped and replaced.
answer(last(), 200, chat({ messages: [msg("assistant", "fresh")], cursor: C1, earlier: E1, reset: true }));
await tick();
eq(shown().map((s) => s.slice(-5)), ["fresh"], "reset replaces the list");
assert(!$("sv-earlier").hidden, "and takes the new page's earlier");
// unknown: nothing shown changes, and the reason is visible.
viewTimers()[0].fn();
answer(last(), 200, chat({ state: "unknown", detail: "the transcript could not be read", cursor: C1 }));
await tick();
eq(shown().length, 1, "unknown drops nothing");
eq($("sv-status").textContent, "the transcript could not be read", "unknown reason shown");
eq(viewTimers().length, 1, "and it keeps polling");
""")


def test_reader_stays_at_the_bottom_only_while_at_the_bottom(tmp_path):
    _run(tmp_path, r"""
openSessionView(card());
const box = $("sv-chat");
box.clientHeight = 300; box.scrollHeight = 1000; box.scrollTop = 0;
answer(last(), 200, chat({ messages: [msg("user", "one")] }));
await tick();
eq(box.scrollTop, 1000, "first page lands at the bottom");
// Reader at the bottom (1000 - 300 = 700): follows.
box.scrollTop = 700; fire(box, "scroll");
viewTimers()[0].fn();
answer(last(), 200, chat({ messages: [msg("assistant", "two")], cursor: C2 }));
await tick();
eq(box.scrollTop, 1000, "pinned reader is taken to the new bottom");
assert($("sv-newer").hidden, "nothing to jump to");
// Reader scrolled up: left where they are, and told.
box.scrollTop = 100; fire(box, "scroll");
viewTimers()[0].fn();
answer(last(), 200, chat({ messages: [msg("assistant", "three")], cursor: C1 }));
await tick();
eq(box.scrollTop, 100, "a reader who scrolled up is not moved");
assert(!$("sv-newer").hidden, "new messages are announced instead");
// A row appearing under the list (an error, the reason) must not move them either.
svError("not sent");
eq(box.scrollTop, 100, "a layout change leaves a scrolled-up reader alone");
// Jumping to the newest pins them again.
$("sv-newer").click();
eq(box.scrollTop, 1000, "jump to newest");
svError("not sent again");
eq(box.scrollTop, 1000, "and a reader at the end stays at the end through a layout change");
""")


def test_a_session_with_no_transcript_opens_on_its_terminal(tmp_path):
    _run(tmp_path, r"""
openSessionView(card());
answer(last(), 200, chat({ state: "no-transcript", detail: "no transcript yet", cursor: null }));
await tick();
eq($("sv-tab-term").getAttribute("aria-selected"), "true", "terminal tab selected");
assert($("sv-chat").hidden && !$("sv-term").hidden, "terminal panel shown");
eq(last().url, "/api/pane?pid=4242", "and it reads the pane");
""")


def test_terminal_shows_the_pane_and_builds_keys_from_the_payload(tmp_path):
    _run(tmp_path, r"""
openSessionView(card());
answer(last(), 200, chat());
await tick();
$("sv-tab-term").click();
eq(last().url, "/api/pane?pid=4242", "terminal tab reads the pane");
const text = "line one\n  <b>indented</b>\n> ";
answer(last(), 200, paneBody({ text: text, truncated: true }));
await tick();
eq($("sv-pane").textContent, text, "pane text verbatim");
eq($("sv-pane").innerHTML, "", "as text");
assert($("sv-term-note").textContent.includes("80"), "size shown");
assert(!$("sv-term-note").hidden && /older/.test($("sv-term-note").textContent), "truncation is said");
const keys = $("sv-keys").children;
eq(keys.map((k) => k.textContent), ["Enter", "Zed"], "keys are the payload's, not a list of the page's own");
assert(!$("sv-termbar").hidden && !keys[1].disabled, "keys enabled when allowed");
assert($("sv-compose").hidden, "the composer stays with the chat tab");
const posts = () => calls.filter((c) => c.url === "/api/pane-input");
keys[1].click();
eq(JSON.parse(posts()[0].opts.body), { pid: 4242, key: "Zed", sid: SID }, "key post");
answer(posts()[0], 200, { contract: 1, ok: true, message: "pressed Zed", degraded: false });
await tick();
// The input line types text and nothing else.
$("sv-line").value = "y";
$("sv-type").click();
eq(JSON.parse(posts()[1].opts.body), { pid: 4242, text: "y", sid: SID }, "line post has no key");
answer(posts()[1], 200, { contract: 1, ok: true, message: "typed 1 characters", degraded: false });
await tick();
eq($("sv-line").value, "", "line cleared");
// The same keys again: the row is left alone, so focus is not lost on a poll.
const first = $("sv-keys").children[0];
answer(last(), 200, paneBody({ text: text + "y" }));
await tick();
assert($("sv-keys").children[0] === first, "keys are not rebuilt when unchanged");
// Login required: the row is disabled and hidden, with the reason.
viewTimers()[0].fn();
answer(last(), 200, paneBody({ text: text + "y", input: "login-required", input_detail: "needs the login" }));
await tick();
assert($("sv-termbar").hidden, "keys hidden");
$("sv-keys").children.forEach((k) => assert(k.disabled, "key disabled"));
keys[0].click();
eq(posts().length, 2, "a disabled key posts nothing");
eq($("sv-gate-text").textContent, "needs the login", "reason shown");
// tmux could not say: the last text stays, and nothing can be typed.
viewTimers()[0].fn();
answer(last(), 200, paneBody({ state: "unknown", detail: "cannot determine tmux state", text: "", cols: null, rows: null }));
await tick();
eq($("sv-pane").textContent, text + "y", "unknown does not blank the pane");
assert($("sv-termbar").hidden, "no typing on unknown");
eq(viewTimers().length, 1, "keeps polling");
""")


def test_gone_follows_the_conversation_to_its_new_pid(tmp_path):
    _run(tmp_path, r"""
lastSessions = [card(), card({ pid: 5555 })];
openSessionView(card());
answer(last(), 200, chat({ messages: [msg("user", "hi")], pane: "gone", pane_detail: "tmux session crr-x has ended" }));
await tick();
eq(last().url, "/api/chat?pid=5555&after=" + C1, "re-resolved by session id, same transcript cursor");
answer(last(), 200, chat({ pid: 5555 }));
await tick();
assert(!$("sv-compose").hidden, "typing is back on the new entry");
$("sv-text").value = "x";
$("sv-send").click();
eq(JSON.parse(calls.filter((c) => c.url === "/api/pane-input")[0].opts.body).pid, 5555, "posts go to the new pid");
""")


def test_gone_with_nowhere_to_go_says_ended_and_stops(tmp_path):
    _run(tmp_path, r"""
lastSessions = [card()];
openSessionView(card());
answer(last(), 200, chat({ messages: [msg("user", "hi")] }));
await tick();
$("sv-tab-term").click();
answer(last(), 200, paneBody());
await tick();
viewTimers()[0].fn();
const n = viewCalls().length;
answer(last(), 200, paneBody({ state: "gone", detail: "tmux session crr-x has ended", text: "", cols: null, rows: null }));
await tick();
assert(/ended/.test($("sv-gate-text").textContent), "says the session ended");
assert(/Reopen it from its card/.test($("sv-gate-text").textContent), "and what to do, while it has a card");
assert(!$("sv-gate").hidden && $("sv-termbar").hidden, "reason in place of the controls");
$("sv-keys").children.forEach((k) => assert(k.disabled, "keys off"));
eq(viewTimers().length, 0, "no poll is scheduled");
eq(viewCalls().length, n, "and none was sent");
// Switching tabs does not start it again.
$("sv-tab-chat").click();
await tick();
eq(viewCalls().length, n, "an ended view does not read");
eq(shown().length, 1, "the conversation read so far is still shown");
// A send that was out when the view moved on must not leave the buttons waiting.
assert(svState.sending === false, "not stuck sending");
// The same pid is never tried again; a NEW entry for the conversation is followed.
svSessionsUpdated();
eq(viewCalls().length, n, "the ended pid is not re-resolved to itself");
lastSessions = [card({ pid: 7777 })];
svSessionsUpdated();
eq(last().url, "/api/chat?pid=7777&after=" + C1, "picked up when the sessions poll shows it again");
""")


def test_a_pid_that_now_holds_another_conversation_is_not_shown(tmp_path):
    _run(tmp_path, r"""
lastSessions = [card()];
openSessionView(card());
answer(last(), 200, chat({ session_id: "11111111-2222-4333-8444-555555555555",
                           messages: [msg("user", "someone else's")], reset: true }));
await tick();
eq(shown().length, 0, "another conversation's messages are not rendered");
assert(/different conversation/.test($("sv-gate-text").textContent), "and the view says why");
eq(viewTimers().length, 0, "polling stopped");
""")


def test_read_errors_are_visible_and_the_view_off_stops_polling(tmp_path):
    _run(tmp_path, r"""
openSessionView(card());
// A failed request: said, and retried on the timer.
last().reject(new Error("offline"));
await tick();
assert(/Could not reach/.test($("sv-status").textContent), "network failure shown");
eq(viewTimers().length, 1, "retries");
// 5xx: said, retried.
viewTimers()[0].fn();
answer(last(), 500, "boom");
await tick();
assert(/500/.test($("sv-status").textContent), "server error shown");
eq(viewTimers().length, 1, "retries after a server error");
// 404: the surface is off on this machine. Said once; no more reads.
viewTimers()[0].fn();
answer(last(), 404, "not found");
await tick();
assert(/session_view = false/.test($("sv-gate-text").textContent), "says the view is off");
eq(viewTimers().length, 0, "stops polling");
closeSessionView();

// 400 and 403 are answers, not blips: shown, and not retried.
openSessionView(card());
answer(last(), 400, "chat: pid must be a positive integer");
await tick();
assert(/pid must be a positive integer/.test($("sv-gate-text").textContent), "400 text shown");
eq(viewTimers().length, 0, "400 is not retried");
closeSessionView();
openSessionView(card());
answer(last(), 403, "forbidden");
await tick();
assert(/forbidden/.test($("sv-gate-text").textContent), "403 shown");
closeSessionView();

// 401: signed out.
openSessionView(card());
answer(last(), 401, { error: "unauthorized" });
await tick();
eq(reloads, 1, "401 reloads to the login page");
""")


def test_polling_stops_when_closed_or_hidden_and_late_answers_are_dropped(tmp_path):
    _run(tmp_path, r"""
openSessionView(card());
answer(last(), 200, chat({ messages: [msg("user", "hi")] }));
await tick();
eq(viewTimers().length, 1, "polling while open");
// Tab hidden: the timer is dropped, and nothing is read.
document.hidden = true;
document.listeners.visibilitychange.forEach((fn) => fn.call(document, {}));
eq(viewTimers().length, 0, "hidden tab: no timer");
const n = viewCalls().length;
svPoll();
eq(viewCalls().length, n, "hidden tab: no read");
// Visible again: reads at once.
document.hidden = false;
document.listeners.visibilitychange.forEach((fn) => fn.call(document, {}));
eq(viewCalls().length, n + 1, "visible again: reads");
// Closed with a read in flight: the late answer changes nothing.
const pending = last();
closeSessionView();
answer(pending, 200, chat({ messages: [msg("assistant", "late")], cursor: C2 }));
await tick();
eq(shown().length, 1, "a late answer is dropped");
eq(viewTimers().length, 0, "closed: no timer");
// A hidden tab with no view open does nothing at all.
document.listeners.visibilitychange.forEach((fn) => fn.call(document, {}));
eq(viewCalls().length, n + 1, "no view, no read");
""")


def test_an_ended_session_can_still_be_read_back(tmp_path):
    # A crashed card: the conversation is on disk, the pane is gone. The
    # first page says so and stops the poll; Load earlier still works, and an
    # older page that cannot be given never empties what is shown.
    _run(tmp_path, r"""
lastSessions = [card({ state: "crashed" })];
openSessionView(card({ state: "crashed" }));
answer(last(), 200, chat({ messages: [msg("user", "m3")], earlier: E1, pane: "gone", pane_detail: "tmux session crr-x has ended" }));
await tick();
assert(/ended/.test($("sv-gate-text").textContent), "ended");
eq(viewTimers().length, 0, "no poll");
assert(!$("sv-earlier").hidden, "older messages are still offered");
$("sv-earlier").click();
eq(last().url, "/api/chat?pid=4242&before=" + E1, "older page is read");
answer(last(), 200, chat({ messages: [msg("user", "m1"), msg("assistant", "m2")], cursor: null, earlier: E1.replace("50.", "20."), pane: "gone", pane_detail: "tmux session crr-x has ended" }));
await tick();
eq(shown().map((s) => s.slice(-2)), ["m1", "m2", "m3"], "prepended");
eq(viewTimers().length, 0, "still no poll");
assert(/ended/.test($("sv-gate-text").textContent), "still ended");
// The entry is gone by the next click: said, and nothing shown is dropped.
$("sv-earlier").click();
answer(last(), 200, chat({ state: "gone", detail: "session 4242 is no longer tracked", cursor: null, reset: true, pane: "gone", pane_detail: "session 4242 is no longer tracked" }));
await tick();
eq(shown().length, 3, "a failed older page leaves the list alone");
eq($("sv-status").textContent, "session 4242 is no longer tracked", "and says why");
""")


def test_a_send_in_flight_does_not_jam_the_buttons_when_the_view_moves(tmp_path):
    _run(tmp_path, r"""
lastSessions = [card(), card({ pid: 5555 })];
openSessionView(card());
answer(last(), 200, chat());
await tick();
$("sv-text").value = "hello";
$("sv-send").click();
const post = calls.filter((c) => c.url === "/api/pane-input")[0];
// While the send is out, the pane is found gone and the view follows the new pid.
viewTimers().forEach((t) => t.fn());
svPoll();
answer(last(), 200, chat({ pane: "gone", pane_detail: "ended" }));
await tick();
eq(svState.pid, 5555, "followed");
answer(post, 409, { contract: 1, ok: false, message: "not sent: tmux session has ended", degraded: false });
await tick();
answer(last(), 200, chat({ pid: 5555 }));
await tick();
assert(svState.sending === false, "sending cleared");
assert(!$("sv-send").disabled, "send usable on the new entry");
eq($("sv-text").value, "hello", "the unsent message is still there");
""")
