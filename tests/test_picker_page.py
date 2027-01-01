"""The New session picker's extras on the dashboard page: a first prompt,
the session limit, New folder, Clone and pinned folders (the controls on top
of ``GET /api/dirs`` v3, ``POST /api/new-session``, ``/api/mkdir``,
``/api/clone`` and ``/api/pins``).

Tested the way ``test_session_view_page.py`` tests the Chat and Terminal
views: structural checks on the served page, and behaviour by running the
page's own script under node against a stand-in DOM with a scripted
``fetch``. Nothing here starts a server, a browser, tmux or git.
"""

import shutil
import subprocess

import pytest

from crr.core import contracts, web
from test_session_view_page import _DOM  # tests/ is on sys.path (no __init__.py)

_SECTION_START = "// --- New session: the folder picker"
_SECTION_END = "pollSessions();\npollVersion();"


def _section(page):
    start = page.index(_SECTION_START)
    return page[start:page.index(_SECTION_END, start)]


# --------------------------------------------------------------------------
# Structure
# --------------------------------------------------------------------------

def test_picker_has_the_controls_for_every_extra():
    page = web.render_page()
    for needle in (
        'id="ns-pins"', 'id="ns-pins-note"', 'id="ns-pin"',
        'id="ns-mkdir-toggle"', 'id="ns-mkdir"', 'id="ns-mkdir-name"',
        'id="ns-mkdir-go"', 'id="ns-mkdir-msg" role="alert"',
        'id="ns-clone-toggle"', 'id="ns-clone-why"', 'id="ns-clone"',
        'id="ns-clone-url"', 'id="ns-clone-name"', 'id="ns-clone-go"',
        'id="ns-clone-status" role="status"', 'id="ns-clone-open"',
        'id="ns-prompt-wrap"', 'id="ns-prompt-count"',
        'id="ns-prompt-gate"', 'id="ns-prompt-gate-text"', 'id="ns-prompt-settings"',
        'id="ns-limit"', 'id="ns-limit-text"', 'id="ns-limit-check"',
    ):
        assert needle in page, needle
    # The first prompt is a multi-line box.
    assert '<textarea id="ns-prompt"' in page


def test_picker_extras_start_hidden_until_a_listing_says_what_is_on_offer():
    # Nothing is offered before /api/dirs has answered: not the prompt box,
    # not Clone, not the login reason.
    page = web.render_page()
    for block in ('<div id="ns-pins" hidden>', '<div id="ns-pins-note" hidden>',
                  '<div id="ns-mkdir" hidden>', '<div id="ns-clone" hidden>',
                  '<div id="ns-prompt-wrap" hidden>', '<div id="ns-prompt-gate" hidden>',
                  '<div id="ns-limit" hidden>'):
        assert block in page, block
    for control in ("ns-clone-toggle", "ns-clone-why", "ns-clone-status", "ns-pin"):
        tag = page[page.index(f'id="{control}"'):]
        head = tag[:tag.index(">")]
        assert " hidden" in head or " disabled" in head, control


def test_picker_renders_everything_as_text_only():
    # Folder names, pinned paths, repository addresses and git's own error
    # text (chosen by a server) all reach the page: nothing in this section
    # may build markup from them.
    page = web.render_page()
    script = _section(page)
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
                   "eval(", "new Function", ".href", "cssText", "srcdoc"):
        assert banned not in script, banned
    assert "textContent" in script
    # And the page as a whole gained no innerHTML use with this feature
    # (the five it has are fixed strings of its own).
    assert page.count("innerHTML") == 5


def test_picker_uses_no_timers():
    # A clone can take a minute and a half; its progress is a CSS animation
    # and one pending request, not a timer with a number in it.
    script = _section(web.render_page())
    assert "setTimeout" not in script and "setInterval" not in script


def test_picker_counts_the_prompt_in_utf8_bytes():
    script = _section(web.render_page())
    assert "new TextEncoder().encode(" in script
    # The limit is the listing's, never a number of the page's own.
    assert "prompt_max_bytes" in script
    assert "8000" not in script


def test_picker_names_every_state_the_listing_can_report():
    # A state added to the contract must be handled here on purpose.
    script = _section(web.render_page())
    for state in contracts.DIRS_PROMPT_STATES + contracts.DIRS_CLONE_STATES:
        if state == "off":
            continue    # shown as nothing at all
        assert f'"{state}"' in script, state


def test_terminal_input_hint_fits_a_phone():
    # "Type into the terminal (no Enter)" was cut off at 390px.
    page = web.render_page()
    tag = page[page.index('<input id="sv-line"'):]
    tag = tag[:tag.index(">")]
    hint = tag.split('placeholder="')[1].split('"')[0]
    assert len(hint) <= 20, hint
    assert "no Enter" in hint
    # The full wording stays for a screen reader.
    assert 'aria-label="Text to type into the terminal, without pressing Enter"' in tag


# --------------------------------------------------------------------------
# Behaviour, under node
# --------------------------------------------------------------------------

_HELPERS = r"""
const tick = async () => { for (let i = 0; i < 8; i++) await new Promise((r) => setImmediate(r)); };
function answer(call, status, body) {
  const text = typeof body === "string" ? body : JSON.stringify(body);
  call.resolve({
    status: status, ok: status >= 200 && status < 300,
    json() { return Promise.resolve(JSON.parse(text)); },
    text() { return Promise.resolve(text); },
  });
}
function dirs(over) {
  return Object.assign({
    contract: 3, path: "/home/u", parent: "/home", home: "/home/u",
    entries: [{ name: "proj", path: "/home/u/proj" }], hidden: false, truncated: false,
    trusted: true, suggested: [], pinned: [], pinned_degraded: false,
    limits: { prompt_max_bytes: 8000, max_live: 8, live: 0 },
    prompt: "available", clone: "available",
  }, over || {});
}
function folder(ok, message, path) { return { contract: 1, ok: ok, message: message, path: path || null }; }
function act(ok, message, degraded) { return { contract: 1, ok: ok, message: message, degraded: !!degraded }; }
const $ = (id) => document.getElementById(id);
function gets() { return calls.filter((c) => /^\/api\/dirs\?/.test(c.url)); }
function lastGet() { const g = gets(); return g[g.length - 1]; }
function posts(url) { return calls.filter((c) => c.url === url && c.opts.method === "POST"); }
function sent(call) { return JSON.parse(call.opts.body); }
function under(node) {
  const out = [];
  (function walk(n) { n.children.forEach((c) => { out.push(c); walk(c); }); })(node);
  return out;
}
async function openWith(over) {
  openNewSession();
  answer(lastGet(), 200, dirs(over));
  await tick();
}
function type(id, text) { $(id).value = text; fire($(id), "input"); }
function enter(id) { return fire($(id), "keydown", { key: "Enter" }); }
function assert(cond, what) { if (!cond) throw new Error("FAILED: " + what); }
function eq(a, b, what) {
  if (JSON.stringify(a) !== JSON.stringify(b)) {
    throw new Error("FAILED: " + what + "\n  got  " + JSON.stringify(a) + "\n  want " + JSON.stringify(b));
  }
}
// Nothing anywhere in the picker was given markup.
function noMarkup() {
  Object.keys(byId).filter((id) => id.indexOf("ns-") === 0).forEach((id) => {
    eq(byId[id].innerHTML, "", "no markup set on #" + id);
    under(byId[id]).forEach((n) => eq(n.innerHTML, "", "no markup set under #" + id));
  });
}
"""


def _run(tmp_path, scenario):
    if shutil.which("node") is None:
        pytest.skip("node not available")
    page = web.render_page()
    body = page.split("<script>")[1].split("</script>")[0]
    source = (_DOM + body + _HELPERS
              + "(async () => {\n" + scenario + "\n})().then("
              + "() => console.log('OK'), "
              + "(e) => { console.error(e && e.stack || e); process.exit(1); });\n")
    f = tmp_path / "picker.js"
    f.write_text(source, encoding="utf-8")
    res = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8")
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip().endswith("OK"), res.stdout


# ---- first prompt -----------------------------------------------------------

def test_nothing_extra_is_used_before_the_first_listing(tmp_path):
    _run(tmp_path, r"""
openNewSession();
// The listing has not answered yet, so nothing has said a prompt or a clone
// would be accepted: neither is sent, whatever the fields hold.
$("ns-path").value = "/home/u";
$("ns-prompt").value = "do the thing";
nsStart();
eq(sent(posts("/api/new-session")[0]), { cwd: "/home/u" }, "no prompt on the strength of no answer");
$("ns-clone-url").value = "https://example.com/a/b.git";
nsClone();
eq(posts("/api/clone").length, 0, "no clone either");
nsMkdir();
nsPinToggle();
eq(posts("/api/mkdir").length + posts("/api/pins").length, 0, "and no folder to act in yet");
""")


def test_prompt_box_is_offered_when_the_listing_says_available(tmp_path):
    _run(tmp_path, r"""
await openWith({ prompt: "available" });
eq($("ns-prompt-wrap").hidden, false, "prompt box shown");
eq($("ns-prompt").disabled, false, "prompt box enabled");
eq($("ns-prompt-gate").hidden, true, "no login reason");
const text = 'fix "the" bug; $(id)\nthen say h\u00e9llo ';
type("ns-prompt", text);
nsStart();
const p = posts("/api/new-session");
eq(p.length, 1, "one start");
// Exactly what was typed: not trimmed, not escaped.
eq(sent(p[0]), { cwd: "/home/u", prompt: text }, "cwd and the prompt as typed");
eq(p[0].opts.headers["Content-Type"], "application/json", "JSON content type");
answer(p[0], 200, act(true, "started a new session in /home/u with your first prompt"));
await tick();
assert(!$("ns-modal").classList.contains("open"), "picker closed on success");
eq($("ns-prompt").value, "", "the prompt is not kept after it was sent");
""")


def test_an_empty_or_blank_prompt_sends_no_prompt_key(tmp_path):
    _run(tmp_path, r"""
await openWith({ prompt: "available" });
nsStart();
let p = posts("/api/new-session");
eq(sent(p[0]), { cwd: "/home/u" }, "empty box: the folder alone");
assert(!("prompt" in sent(p[0])), "no prompt key at all");
answer(p[0], 409, act(false, "new session: refused for the test"));
await tick();
type("ns-prompt", "  \n\t  ");
nsStart();
p = posts("/api/new-session");
eq(p.length, 2, "second start sent");
eq(sent(p[1]), { cwd: "/home/u" }, "blank box: the folder alone");
""")


def test_prompt_limit_is_counted_in_utf8_bytes(tmp_path):
    _run(tmp_path, r"""
await openWith({ limits: { prompt_max_bytes: 10, max_live: 0, live: 0 } });
// Five two-byte letters are exactly the limit: allowed, and the count says
// none are left.
type("ns-prompt", "\u00e9\u00e9\u00e9\u00e9\u00e9");
eq($("ns-start").disabled, false, "10 bytes of 10 may be sent");
eq($("ns-prompt-count").hidden, false, "count shown at the limit");
assert($("ns-prompt-count").textContent.indexOf("0 of 10 bytes left") === 0, "0 left: " + $("ns-prompt-count").textContent);
// Six of them are six characters but twelve bytes: over.
type("ns-prompt", "\u00e9\u00e9\u00e9\u00e9\u00e9\u00e9");
eq($("ns-start").disabled, true, "12 bytes of 10 may not be sent");
assert($("ns-prompt-count").textContent.indexOf("2 bytes over the limit of 10") === 0, "says how far over: " + $("ns-prompt-count").textContent);
nsStart();
$("ns-start").click();
eq(posts("/api/new-session").length, 0, "an over-long prompt is never posted");
// A four-byte emoji counts as four.
type("ns-prompt", "abcde\ud83d\ude00");
assert($("ns-prompt-count").textContent.indexOf("1 of 10 bytes left") === 0, "emoji is four bytes: " + $("ns-prompt-count").textContent);
eq($("ns-start").disabled, false, "back under the limit");
// Far from the limit the count stays out of the way.
type("ns-prompt", "hi");
eq($("ns-prompt-count").hidden, true, "no count for a short prompt");
// Blank text is no prompt, whatever its length.
type("ns-prompt", "                    ");
eq($("ns-start").disabled, false, "blank is not over the limit");
""")


def test_prompt_is_replaced_by_the_login_reason_when_login_is_required(tmp_path):
    _run(tmp_path, r"""
await openWith({ prompt: "login-required" });
eq($("ns-prompt-wrap").hidden, true, "no prompt box");
eq($("ns-prompt").disabled, true, "and it cannot be typed into");
eq($("ns-prompt-gate").hidden, false, "the reason is shown in its place");
const why = $("ns-prompt-gate-text").textContent;
assert(why.indexOf("dashboard login") >= 0 && why.indexOf("Settings") >= 0, "says what is needed and where: " + why);
assert(why.indexOf("without a prompt") >= 0, "says a plain start still works");
// Text left in the box from an earlier visit is not sent.
$("ns-prompt").value = "left over";
nsStart();
eq(sent(posts("/api/new-session")[0]), { cwd: "/home/u" }, "no prompt without the login");
// Open Settings closes the picker and opens Settings as the gear does.
let gear = 0;
$("admin-btn").addEventListener("click", () => { gear += 1; });
$("ns-prompt-settings").click();
assert(!$("ns-modal").classList.contains("open"), "picker closed");
eq(gear, 1, "Settings opened");
""")


def test_a_refused_prompt_shows_the_servers_message_and_keeps_the_text(tmp_path):
    _run(tmp_path, r"""
await openWith();
type("ns-prompt", "--dangerously-skip-permissions");
nsStart();
const refusal = "new session: first prompt cannot begin with '-': claude would read it as a command-line option, not as a message";
answer(posts("/api/new-session")[0], 409, act(false, refusal));
await tick();
eq($("ns-error").textContent, refusal, "the server's reason, as it wrote it");
eq($("ns-error").hidden, false, "shown");
assert($("ns-modal").classList.contains("open"), "picker stays open");
eq($("ns-prompt").value, "--dangerously-skip-permissions", "the text is kept to edit");
eq($("ns-start").disabled, false, "Start is usable again");
// A 403 (the login went away since the listing) is shown the same way.
nsStart();
answer(posts("/api/new-session")[1], 403, act(false, "a first prompt needs the dashboard login: turn it on in Settings"));
await tick();
assert($("ns-error").textContent.indexOf("needs the dashboard login") >= 0, "403 message shown");
""")


# ---- session limit ----------------------------------------------------------

def test_limit_line_says_how_many_are_running(tmp_path):
    _run(tmp_path, r"""
await openWith({ limits: { prompt_max_bytes: 8000, max_live: 8, live: 3 } });
eq($("ns-limit").hidden, false, "limit shown");
eq($("ns-limit-text").textContent, "3 of 8 running", "N of M running");
eq($("ns-start").disabled, false, "under the limit");
eq($("ns-limit-check").hidden, true, "nothing to re-check");
""")


def test_no_limit_line_when_there_is_no_limit(tmp_path):
    _run(tmp_path, r"""
await openWith({ limits: { prompt_max_bytes: 8000, max_live: 0, live: 5 } });
eq($("ns-limit").hidden, true, "max_live 0 is no limit");
eq($("ns-start").disabled, false, "Start is open");
""")


def test_unknown_live_count_is_said_and_is_never_shown_as_zero(tmp_path):
    _run(tmp_path, r"""
await openWith({ limits: { prompt_max_bytes: 8000, max_live: 8, live: null } });
eq($("ns-limit").hidden, false, "limit line shown");
const text = $("ns-limit-text").textContent;
assert(text.indexOf("could not") >= 0, "says it could not count: " + text);
assert(!/\b0 of\b/.test(text) && text.indexOf("0 running") < 0, "not shown as zero: " + text);
assert(text.indexOf("8") >= 0, "still names the limit");
// Unknown is not "full": the server decides.
eq($("ns-start").disabled, false, "Start stays available");
""")


def test_start_is_disabled_with_the_reason_at_the_limit(tmp_path):
    _run(tmp_path, r"""
await openWith({ limits: { prompt_max_bytes: 8000, max_live: 2, live: 2 } });
eq($("ns-start").disabled, true, "Start disabled at the limit");
const text = $("ns-limit-text").textContent;
assert(text.indexOf("2 of 2") >= 0 && text.indexOf("limit") >= 0, "says why: " + text);
assert(text.indexOf("new_session_max_live") >= 0, "names the setting");
nsStart();
$("ns-start").click();
eq(posts("/api/new-session").length, 0, "nothing posted at the limit");
// The count is as old as the listing: it can be asked again without
// leaving the folder or losing a typed path.
eq($("ns-limit-check").hidden, false, "Check again offered");
$("ns-path").value = "/somewhere/typed";
const before = gets().length;
$("ns-limit-check").click();
eq(gets().length, before + 1, "asked again");
answer(lastGet(), 200, dirs({ limits: { prompt_max_bytes: 8000, max_live: 2, live: 1 } }));
await tick();
eq($("ns-start").disabled, false, "a free slot re-enables Start");
eq($("ns-limit-text").textContent, "1 of 2 running", "count updated");
eq($("ns-path").value, "/somewhere/typed", "the typed path was left alone");
""")


def test_a_409_at_the_limit_is_shown_and_the_count_is_asked_again(tmp_path):
    _run(tmp_path, r"""
await openWith({ limits: { prompt_max_bytes: 8000, max_live: 2, live: 1 } });
nsStart();
const refusal = "new session: 2 sessions started from here are already running and the limit is 2 (new_session_max_live). Close one, or raise the limit";
const before = gets().length;
answer(posts("/api/new-session")[0], 409, act(false, refusal));
await tick();
eq($("ns-error").textContent, refusal, "the server's refusal is shown");
eq(gets().length, before + 1, "the listing's facts are asked again");
answer(lastGet(), 200, dirs({ limits: { prompt_max_bytes: 8000, max_live: 2, live: 2 } }));
await tick();
eq($("ns-start").disabled, true, "now known to be full");
eq($("ns-error").textContent, refusal, "and the refusal is still on screen");
// If that second read fails, the refusal is not replaced by a lesser error.
$("ns-limit-check").click();
answer(lastGet(), 500, "boom");
await tick();
eq($("ns-error").textContent, refusal, "a failed re-read leaves the refusal alone");
// With nothing else on screen, a failed re-read is said.
nsError("");
$("ns-limit-check").click();
answer(lastGet(), 500, "boom");
await tick();
assert($("ns-error").textContent.indexOf("Could not refresh") === 0, "a failed re-read is reported: " + $("ns-error").textContent);
""")


# ---- new folder -------------------------------------------------------------

def test_new_folder_posts_parent_and_name_and_opens_the_new_folder(tmp_path):
    _run(tmp_path, r"""
await openWith();
$("ns-mkdir-toggle").click();
eq($("ns-mkdir").hidden, false, "form opened");
eq($("ns-mkdir-toggle").getAttribute("aria-expanded"), "true", "expanded");
type("ns-mkdir-name", "  notes ");
const ev = enter("ns-mkdir-name");
assert(ev.prevented, "Enter handled here");
eq(posts("/api/new-session").length, 0, "Enter in the name box never starts a session");
const p = posts("/api/mkdir");
eq(p.length, 1, "one mkdir");
eq(sent(p[0]), { parent: "/home/u", name: "notes" }, "the listed folder and the name");
// A second Enter while it is out does nothing.
enter("ns-mkdir-name");
$("ns-mkdir-go").click();
eq(posts("/api/mkdir").length, 1, "not sent twice");
answer(p[0], 200, folder(true, "created /home/u/notes", "/home/u/notes"));
await tick();
eq(lastGet().url, "/api/dirs?path=" + encodeURIComponent("/home/u/notes"), "went into the folder the server named");
eq($("ns-mkdir-name").value, "", "name cleared after it worked");
eq($("ns-mkdir").hidden, true, "form closed");
""")


def test_a_refused_new_folder_shows_the_message_and_keeps_the_name(tmp_path):
    _run(tmp_path, r"""
await openWith();
$("ns-mkdir-toggle").click();
const evil = '<img src=x onerror="alert(1)">';
type("ns-mkdir-name", evil);
$("ns-mkdir-go").click();
eq(sent(posts("/api/mkdir")[0]).name, evil, "sent as typed");
const before = gets().length;
answer(posts("/api/mkdir")[0], 409, folder(false, "new folder: /home/u/" + evil + " already exists"));
await tick();
eq($("ns-mkdir-msg").textContent, "new folder: /home/u/" + evil + " already exists", "message shown as text");
eq($("ns-mkdir-msg").hidden, false, "shown");
eq($("ns-mkdir-name").value, evil, "typed name kept");
eq(gets().length, before, "no navigation on a refusal");
eq($("ns-mkdir-go").disabled, false, "can try again");
// An empty name asks nothing of the server.
type("ns-mkdir-name", "   ");
$("ns-mkdir-go").click();
eq(posts("/api/mkdir").length, 1, "blank name not posted");
assert($("ns-mkdir-msg").textContent.length > 0, "and says a name is needed");
// A plain-text answer (a 400 or 503) is shown too.
type("ns-mkdir-name", "x");
$("ns-mkdir-go").click();
answer(posts("/api/mkdir")[1], 503, "new sessions unavailable");
await tick();
eq($("ns-mkdir-msg").textContent, "new sessions unavailable", "plain-text refusal shown");
noMarkup();
""")


# ---- clone ------------------------------------------------------------------

@pytest.mark.parametrize("state,button,reason", [
    ("available", True, None),
    ("login-required", False, "dashboard login"),
    ("no-git", False, "git is not installed"),
    ("off", False, None),
])
def test_clone_is_offered_only_when_available(tmp_path, state, button, reason):
    _run(tmp_path, r"""
const state = %r, button = %s, reason = %s;
await openWith({ clone: state });
eq($("ns-clone-toggle").hidden, !button, "clone button for " + state);
eq($("ns-clone").hidden !== false, true, "the form is not open by itself");
if (reason === null) {
  eq($("ns-clone-why").hidden, true, "no reason line for " + state);
  eq($("ns-clone-why").textContent, "", "and no text");
} else {
  eq($("ns-clone-why").hidden, false, "one-line reason for " + state);
  assert($("ns-clone-why").textContent.indexOf(reason) >= 0, "reason: " + $("ns-clone-why").textContent);
}
// Whatever the state, nothing can post a clone unless it is available.
$("ns-clone-url").value = "https://example.com/a/b.git";
nsClone();
eq(posts("/api/clone").length, button ? 1 : 0, "clone posted only when available");
""" % (state, "true" if button else "false", "null" if reason is None else repr(reason)))


def test_clone_trims_the_address_and_leaves_out_a_blank_name(tmp_path):
    _run(tmp_path, r"""
await openWith();
$("ns-clone-toggle").click();
eq($("ns-clone").hidden, false, "form opened");
type("ns-clone-url", "  https://example.com/owner/repo.git \n");
type("ns-clone-name", "   ");
const ev = enter("ns-clone-url");
assert(ev.prevented, "Enter handled here");
eq(posts("/api/new-session").length, 0, "Enter in the address box never starts a session");
let p = posts("/api/clone");
eq(p.length, 1, "one clone");
eq(sent(p[0]), { parent: "/home/u", url: "https://example.com/owner/repo.git" }, "trimmed address, no name key");
answer(p[0], 409, folder(false, "clone: refused for the test"));
await tick();
type("ns-clone-name", " mine ");
enter("ns-clone-name");
p = posts("/api/clone");
eq(sent(p[1]), { parent: "/home/u", url: "https://example.com/owner/repo.git", name: "mine" }, "with a name");
// No address: nothing is asked of the server.
answer(p[1], 409, folder(false, "clone: refused for the test"));
await tick();
type("ns-clone-url", "   ");
$("ns-clone-go").click();
eq(posts("/api/clone").length, 2, "blank address not posted");
""")


def test_a_clone_in_flight_shows_progress_and_cannot_be_sent_twice(tmp_path):
    _run(tmp_path, r"""
await openWith();
$("ns-clone-toggle").click();
type("ns-clone-url", "https://example.com/owner/repo.git");
$("ns-clone-go").click();
eq(posts("/api/clone").length, 1, "sent");
// While it runs: progress is on screen, the form is locked, and neither the
// button, Enter nor a direct call sends a second one.
eq($("ns-clone-status").hidden, false, "progress shown");
assert($("ns-clone-status").classList.contains("busy"), "marked as in progress");
assert($("ns-clone-status-text").textContent.indexOf("Cloning") === 0, "says it is cloning");
eq($("ns-clone-go").disabled, true, "Clone disabled");
eq($("ns-clone-url").disabled, true, "address locked");
eq($("ns-clone-name").disabled, true, "name locked");
$("ns-clone-go").click();
enter("ns-clone-url");
nsClone();
eq(posts("/api/clone").length, 1, "still one");
// Starting a session and browsing are not blocked by it.
eq($("ns-start").disabled, false, "Start unaffected");
// It worked: go into the folder the server named.
answer(posts("/api/clone")[0], 200, folder(true, "cloned into /home/u/repo", "/home/u/repo"));
await tick();
eq(lastGet().url, "/api/dirs?path=" + encodeURIComponent("/home/u/repo"), "went into the clone");
assert(!$("ns-clone-status").classList.contains("busy"), "no longer in progress");
eq($("ns-clone-status-text").textContent, "cloned into /home/u/repo", "result shown");
eq($("ns-clone-go").disabled, false, "Clone usable again");
eq($("ns-clone-url").disabled, false, "address unlocked");
eq($("ns-clone-url").value, "", "address cleared after it worked");
""")


def test_a_failed_clone_shows_gits_text_as_text(tmp_path):
    _run(tmp_path, r"""
await openWith();
$("ns-clone-toggle").click();
type("ns-clone-url", "https://example.com/owner/repo.git");
type("ns-clone-name", "mine");
$("ns-clone-go").click();
const evil = 'clone: git could not clone it: remote: <img src=x onerror="window.pwned=1"><script>alert(1)</scr' + 'ipt>';
const before = gets().length;
answer(posts("/api/clone")[0], 409, folder(false, evil));
await tick();
eq($("ns-clone-status-text").textContent, evil, "git's text, as text");
eq($("ns-clone-status").hidden, false, "shown");
assert($("ns-clone-status").classList.contains("err"), "marked as a failure");
eq(gets().length, before, "no navigation on a failure");
eq($("ns-clone-url").value, "https://example.com/owner/repo.git", "address kept");
eq($("ns-clone-name").value, "mine", "name kept");
noMarkup();
// The message can be dismissed.
$("ns-clone-dismiss").click();
eq($("ns-clone-status").hidden, true, "dismissed");
""")


def test_a_clone_result_survives_closing_and_reopening_the_picker(tmp_path):
    _run(tmp_path, r"""
await openWith();
$("ns-clone-toggle").click();
type("ns-clone-url", "git@example.com:owner/repo.git");
$("ns-clone-go").click();
closeNewSession();
let noticed = [];
const realNotice = showNotice;
showNotice = function (text, kind, opts) { noticed.push([text, kind]); };
answer(posts("/api/clone")[0], 409, folder(false, "clone: git could not clone it: denied"));
await tick();
// Closed when the answer came: the page's own notice bar carries it.
eq(noticed, [["clone: git could not clone it: denied", "error"]], "notice shown behind the closed picker");
await openWith();
eq($("ns-clone-status").hidden, false, "still there after reopening");
eq($("ns-clone-status-text").textContent, "clone: git could not clone it: denied", "same message");
// Reopening with a clone still running shows it running, and still locked.
type("ns-clone-url", "git@example.com:owner/repo.git");
$("ns-clone-go").click();
closeNewSession();
await openWith();
assert($("ns-clone-status").classList.contains("busy"), "still in progress after reopening");
eq($("ns-clone-go").disabled, true, "still locked");
nsClone();
eq(posts("/api/clone").length, 2, "no second clone");
showNotice = realNotice;
""")


def test_a_clone_that_finishes_after_the_user_moved_on_does_not_move_them(tmp_path):
    _run(tmp_path, r"""
await openWith();
$("ns-clone-toggle").click();
type("ns-clone-url", "https://example.com/owner/repo.git");
$("ns-clone-go").click();
// The user browses somewhere else while it runs.
nsLoad("/srv/other");
answer(lastGet(), 200, dirs({ path: "/srv/other", parent: "/srv", entries: [] }));
await tick();
const before = gets().length;
answer(posts("/api/clone")[0], 200, folder(true, "cloned into /home/u/repo", "/home/u/repo"));
await tick();
// Start must never land in a folder the user did not choose: the picker
// stays where it is and offers the way there.
eq(gets().length, before, "not moved");
eq($("ns-path").value, "/srv/other", "path box untouched");
eq($("ns-clone-status-text").textContent, "cloned into /home/u/repo", "result shown");
eq($("ns-clone-open").hidden, false, "Open folder offered");
$("ns-clone-open").click();
eq(lastGet().url, "/api/dirs?path=" + encodeURIComponent("/home/u/repo"), "Open folder goes there");
""")


def test_a_dropped_clone_request_does_not_claim_the_clone_failed(tmp_path):
    _run(tmp_path, r"""
await openWith();
$("ns-clone-toggle").click();
type("ns-clone-url", "https://example.com/owner/repo.git");
$("ns-clone-go").click();
posts("/api/clone")[0].reject(new Error("network"));
await tick();
const text = $("ns-clone-status-text").textContent;
assert(text.indexOf("may") >= 0, "says the outcome is not known: " + text);
eq($("ns-clone-go").disabled, false, "unlocked");
""")


# ---- pinned folders ---------------------------------------------------------

def test_pins_are_listed_above_the_listing_and_open_on_tap(tmp_path):
    _run(tmp_path, r"""
const evil = "/srv/<img src=x onerror=alert(1)>";
await openWith({ pinned: [{ path: "/home/u/proj", exists: true }, { path: evil, exists: true }] });
eq($("ns-pins").hidden, false, "pins row shown");
eq($("ns-pins-note").hidden, true, "no degraded note");
const chips = under($("ns-pins")).filter((n) => n.tag === "button" && n.classList.contains("ns-chip"));
eq(chips.map((c) => c.textContent), ["u/proj", "srv/<img src=x onerror=alert(1)>"], "one chip per pin, as text");
eq(chips.map((c) => c.title), ["/home/u/proj", evil], "full path on hover");
chips[1].click();
eq(lastGet().url, "/api/dirs?path=" + encodeURIComponent(evil), "tap opens the pinned folder");
// Folders that are there carry no unpin cross of their own.
eq(under($("ns-pins")).filter((n) => n.classList.contains("ns-unpin")).length, 0, "no cross on a healthy pin");
noMarkup();
""")


def test_a_missing_pin_is_marked_and_can_still_be_unpinned(tmp_path):
    _run(tmp_path, r"""
await openWith({ pinned: [{ path: "/home/u/gone", exists: false }, { path: "/home/u/proj", exists: true }] });
const nodes = under($("ns-pins"));
const missing = nodes.filter((n) => n.classList.contains("ns-pin-missing"));
eq(missing.length, 1, "one pin marked missing");
assert(missing[0].textContent.indexOf("u/gone") >= 0 && missing[0].textContent.indexOf("missing") >= 0, "says which and that it is missing: " + missing[0].textContent);
// It is not a way into a folder that is not there.
const before = gets().length;
missing[0].click();
eq(gets().length, before, "a missing pin does not navigate");
const cross = nodes.filter((n) => n.classList.contains("ns-unpin"));
eq(cross.length, 1, "an unpin control for the missing one only");
eq(cross[0].getAttribute("aria-label"), "Unpin /home/u/gone", "labelled for a screen reader");
cross[0].click();
const p = posts("/api/pins");
eq(sent(p[0]), { op: "unpin", path: "/home/u/gone" }, "unpins that path");
answer(p[0], 200, act(true, "unpinned /home/u/gone"));
await tick();
// The pins are read again from the server, not assumed.
answer(lastGet(), 200, dirs({ pinned: [{ path: "/home/u/proj", exists: true }] }));
await tick();
eq(under($("ns-pins")).filter((n) => n.classList.contains("ns-pin-missing")).length, 0, "gone from the row");
""")


def test_a_pin_that_could_not_be_checked_is_not_shown_as_missing(tmp_path):
    _run(tmp_path, r"""
await openWith({ pinned: [{ path: "/mnt/nas/work", exists: null }] });
const nodes = under($("ns-pins"));
eq(nodes.filter((n) => n.classList.contains("ns-pin-missing")).length, 0, "null is not missing");
const chip = nodes.filter((n) => n.tag === "button" && n.classList.contains("ns-chip"))[0];
assert(chip.textContent.indexOf("missing") < 0, "does not say missing: " + chip.textContent);
assert(chip.textContent.indexOf("not checked") >= 0, "says it could not be checked: " + chip.textContent);
// Still a way in (it may well be there), and it can be unpinned without
// getting in.
chip.click();
eq(lastGet().url, "/api/dirs?path=" + encodeURIComponent("/mnt/nas/work"), "tap still tries it");
eq(nodes.filter((n) => n.classList.contains("ns-unpin")).length, 1, "and it can be unpinned from the row");
""")


def test_unreadable_pins_are_said_and_an_empty_row_is_not_no_pins(tmp_path):
    _run(tmp_path, r"""
await openWith({ pinned: [], pinned_degraded: true });
eq($("ns-pins-note").hidden, false, "note shown");
assert($("ns-pins-note").textContent.indexOf("could not be read") >= 0, "says pins could not be read: " + $("ns-pins-note").textContent);
// The server would refuse a change to a store it cannot read.
eq($("ns-pin").disabled, true, "pin toggle off");
nsPinToggle();
eq(posts("/api/pins").length, 0, "nothing posted");
// A readable, empty store says nothing.
await openWith({ pinned: [], pinned_degraded: false });
eq($("ns-pins-note").hidden, true, "no note for a healthy empty store");
eq($("ns-pins").hidden, true, "and no empty row");
eq($("ns-pin").disabled, false, "pin toggle on");
""")


def test_pin_toggle_pins_and_unpins_the_listed_folder(tmp_path):
    _run(tmp_path, r"""
await openWith({ pinned: [] });
eq($("ns-pin").getAttribute("aria-pressed"), "false", "not pinned");
assert($("ns-pin").textContent.indexOf("Pin") >= 0, "offers Pin");
// The listed folder, not a path that was typed and never opened.
$("ns-path").value = "/typed/but/not/opened";
$("ns-pin").click();
let p = posts("/api/pins");
eq(sent(p[0]), { op: "pin", path: "/home/u" }, "pins the listed folder");
$("ns-pin").click();
eq(posts("/api/pins").length, 1, "not sent twice while it is out");
answer(p[0], 200, act(true, "pinned /home/u"));
await tick();
answer(lastGet(), 200, dirs({ pinned: [{ path: "/home/u", exists: true }] }));
await tick();
eq($("ns-pin").getAttribute("aria-pressed"), "true", "now pinned");
assert($("ns-pin").textContent.indexOf("Unpin") >= 0, "offers Unpin");
eq($("ns-path").value, "/typed/but/not/opened", "the typed path was left alone");
$("ns-pin").click();
p = posts("/api/pins");
eq(sent(p[1]), { op: "unpin", path: "/home/u" }, "unpins it");
// A refusal is shown.
answer(p[1], 409, act(false, "pin: 20 folders are pinned already and the limit is 20 (new_session_pin_cap). Unpin one first"));
await tick();
assert($("ns-error").textContent.indexOf("new_session_pin_cap") >= 0, "refusal shown: " + $("ns-error").textContent);
""")


# ---- signed out -------------------------------------------------------------

def test_every_picker_request_reloads_when_signed_out(tmp_path):
    _run(tmp_path, r"""
await openWith();
let want = 0;
async function expectReload(call, what) {
  answer(call, 401, "login required");
  await tick();
  want += 1;
  eq(reloads, want, what + " reloads on 401");
}
nsStart();
await expectReload(posts("/api/new-session")[0], "start");
eq($("ns-error").textContent, "", "no error text for a sign-out");
$("ns-mkdir-toggle").click();
type("ns-mkdir-name", "a");
$("ns-mkdir-go").click();
await expectReload(posts("/api/mkdir")[0], "mkdir");
$("ns-clone-toggle").click();
type("ns-clone-url", "https://example.com/a/b");
$("ns-clone-go").click();
await expectReload(posts("/api/clone")[0], "clone");
$("ns-pin").click();
await expectReload(posts("/api/pins")[0], "pins");
nsLoad("/home/u/proj");
await expectReload(lastGet(), "listing");
""")
