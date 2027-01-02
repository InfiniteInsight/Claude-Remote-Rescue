"""Golden baseline: a frozen journal -> the pinned /api/sessions payload (#41).

The versioned contracts catch a change of SHAPE. They do not catch a change
of VALUE: move `context_tight_fraction`, a model's context window, the
login's "expiring" window or the rule behind a badge, and every card can
change what it says while every validator stays green. This is the pin for
that.

What is frozen
--------------
`tests/golden/sessions_fixture.json` is made-up data: a journal (entries of
every schema version) plus the answer of every live probe `crr web` makes
(the process table, tmux, Claude Code's state files, transcript facts, the
settings store, the credentials file, the keep-awake report) and a clock.
Nothing here reads the machine. Each scenario in it is run through the real
code (`JournalStore.scan`, `status.assemble_sessions`, and the pure
derivations that feed it) with the shipped config defaults, and the result
must equal `tests/golden/sessions_expected.json`.

When this test fails
--------------------
A value moved. Either that is a bug (fix the code), or it is the change you
meant. Then regenerate the pin deliberately, with ONE command from the repo
root:

    python tests/test_golden_sessions.py --regenerate

It rewrites `sessions_expected.json` and prints the line to APPEND to
`GOLDEN_PINS` below. Replace its placeholder with which input moved and why,
read the diff of the expected file (it is the list of badges you changed),
and commit all of it together. Same shape as `PAGE_PINS` in
`test_page_version_guard.py` and the version ledgers in
`test_version_ledger.py`: the pin cannot move without a recorded reason.
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    # Run as a script: read THIS checkout's crr, whatever is installed.
    sys.path.insert(0, str(_REPO))

import hashlib  # noqa: E402
import json  # noqa: E402
import tempfile  # noqa: E402
from typing import Any  # noqa: E402

import pytest  # noqa: E402

from crr import cli  # noqa: E402
from crr.adapters import session_state  # noqa: E402
from crr.core import attention, auth, contracts, power, status  # noqa: E402
from crr.core import config as cfg  # noqa: E402
from crr.core.journal import JournalStore  # noqa: E402

_GOLDEN = _REPO / "tests" / "golden"
FIXTURE = _GOLDEN / "sessions_fixture.json"
EXPECTED = _GOLDEN / "sessions_expected.json"
REGENERATE = "python tests/test_golden_sessions.py --regenerate"

# revision -> (sha256 of the expected payloads, which input moved and why).
# APPEND an entry for every regeneration; never edit an existing one.
GOLDEN_PINS: dict[int, tuple[str, str]] = {
    1: ("805e76fdc7f6a197d853cd0bcb0f40731b2d3f90daa39196834b43d959781d3b",
        "first baseline (#41): sessions contract v22, config defaults v40"),
    2: ("cd53bce71244a925585a6c224c80ca00ef02be2033edf7e77fe106eea0912186",
        "sessions contract v24 (needs you): every card gains `attention` and the payload "
        "gains `attention_hook_installed`; the fixture gains `probes.attention` (records at "
        "and one step past attention_clear_margin_seconds and attention_max_age_hours) and "
        "two scenarios for the hook-installed fact being false and unknown. No existing "
        "value moved other than `contract`"),
}


# --- the fakes: every live probe answers from the fixture ------------------------

class _Boot:
    def __init__(self, boot_id: str) -> None:
        self._boot_id = boot_id

    def current(self) -> str:
        return self._boot_id


class _ProcessTable:
    """The ProcessProbe port, answered from the fixture's process table."""

    def __init__(self, probes: dict[str, Any]) -> None:
        self._alive = set(probes["alive_pids"])
        self._tty = set(probes["tty_pids"])
        self._claude = {int(pid): list(pids) for pid, pids in probes["claude_pids"].items()}

    def is_alive(self, pid: int) -> bool:
        return pid in self._alive

    def has_controlling_tty(self, pid: int) -> bool:
        return pid in self._tty

    def controlling_ttys(self, pids) -> set[int]:
        return {pid for pid in pids if pid in self._tty}

    def claude_pids(self, pids) -> dict[int, list[int]]:
        return {pid: list(self._claude.get(pid, [])) for pid in pids}


def _as_set(names: list[str] | None) -> set[str] | None:
    return None if names is None else set(names)


# --- fixture -> payload ------------------------------------------------------------

def load_fixture() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def build_payload(fixture: dict[str, Any], scenario: str, workdir: Path,
                  config: cfg.Config | None = None) -> dict[str, Any]:
    """One scenario's /api/sessions payload, built the way `crr web` builds
    it, with every probe answered from the fixture."""
    config = config or cfg.Config()
    spec = fixture["scenarios"][scenario]
    probes = {**fixture["probes"], **spec.get("probes", {})}
    now = fixture["now"]

    # The journal goes to disk and comes back through the real store, so the
    # contract check and the read of older schema versions are in the pin.
    state_dir = workdir / scenario
    tabs = state_dir / "tabs"
    tabs.mkdir(parents=True)
    only = spec.get("only_pids")
    for raw in fixture["journal"]:
        if only is None or raw["pid"] in only:
            (tabs / f"{raw['pid']}.json").write_text(json.dumps(raw), encoding="utf-8")
    scan = JournalStore(state_dir).scan()
    assert scan.problems == [], scan.problems
    entries = scan.entries

    boot = _Boot(fixture["current_boot"])
    table = _ProcessTable(probes)
    owners = table.claude_pids([e["pid"] for e in entries if e.get("claude") is not None])
    states = {sid: session_state.SessionState(**fields)
              for sid, fields in probes["claude_state_files"].items()}
    transcripts = probes["transcripts"]

    def tail_facts(entry):
        # The real extractor's shape; its honest empty for a transcript that
        # gave nothing.
        facts = status._empty_facts(entry)
        facts.update(transcripts.get(entry["claude"]["session_id"], {}))
        return facts

    login = auth.resolve_auth_state(
        probes["credentials"], now=now, logged_in=probes["auth_probe_logged_in"])

    awake = probes["keep_awake"]
    report = power.interpret(
        awake["snapshot"], now=now, pid_alive=awake["writer_alive"],
        max_age_seconds=(config.get("power_poll_seconds")
                         * config.get("power_state_max_age_multiplier")))
    withheld = None
    if not report.unknown and not report.held:
        withheld = power.decide(
            live_sessions=cli._live_claude_count(entries, owners), on_ac=awake["on_ac"],
            mode=str(config.get("power_block")),
            requires_ac=bool(config.get("power_block_requires_ac"))).withheld
    keep_awake = power.keep_awake_view(
        report, cli._nothing_held_reason(report, withheld), cli._NO_REASON)

    settings = probes["settings"]
    waits = probes["attention"]
    payload = status.assemble_sessions(
        entries, boot, table,
        tail_facts=tail_facts,
        live_tmux_sessions=_as_set(probes["tmux_live"]),
        attached_tmux_sessions=_as_set(probes["tmux_attached"]),
        reachability_by_sid=cli._reachability_by_sid(
            entries, table, config, owners=owners, read_session_state=lambda: states),
        claude_versions=cli._claude_versions(entries, owners, states),
        running_sids=set(probes["running_sids"]),
        stoppable_sids=set(probes["named_sids"]),
        claude_owners=owners,
        context_tight_fraction=config.get("context_tight_fraction"),
        context_compact_fraction=config.get("context_compact_fraction"),
        autokick_config_default=config.get("remote_control_autokick"),
        autokick_global_override=settings["global_autokick"],
        autokick_degraded=settings["degraded"],
        autokick_session_overrides=settings["session_autokick"],
        auth_state=login.state,
        auth_expires_in_seconds=login.expires_in_seconds,
        auth_reauth_url=probes["reauth"]["url"],
        auth_source=login.source,
        auth_reauth_state=probes["reauth"]["state"],
        keep_awake=keep_awake,
        attention_records={
            sid: attention.Record(sid, rec["kind"], rec["message"], float(rec["at"]))
            for sid, rec in waits["records"].items()},
        attention_transcript_mtimes=waits["transcript_mtimes"],
        attention_now=float(now),
        attention_clear_margin_seconds=config.get("attention_clear_margin_seconds"),
        attention_max_age_hours=config.get("attention_max_age_hours"),
        attention_hook_installed=waits["hook_installed"],
    )
    contracts.validate_sessions_payload(payload)
    return payload


def build_all(config: cfg.Config | None = None) -> dict[str, Any]:
    """Every scenario's payload, by scenario name."""
    fixture = load_fixture()
    with tempfile.TemporaryDirectory(prefix="crr-golden-") as tmp:
        return {name: build_payload(fixture, name, Path(tmp), config)
                for name in fixture["scenarios"]}


def canonical(payloads: dict[str, Any]) -> str:
    """The one serialization: what is written, compared and hashed."""
    return json.dumps(payloads, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def pin_of(payloads: dict[str, Any]) -> str:
    return hashlib.sha256(canonical(payloads).encode("utf-8")).hexdigest()


def load_expected() -> dict[str, Any]:
    return json.loads(EXPECTED.read_text(encoding="utf-8"))


def differences(expected: dict[str, Any], got: dict[str, Any]) -> list[str]:
    """What moved, one line per value: scenario, card, field, was -> is."""
    lines: list[str] = []
    for name in sorted(set(expected) | set(got)):
        if name not in expected or name not in got:
            lines.append(f"{name}: scenario {'added' if name in got else 'removed'}")
            continue
        was, now = expected[name], got[name]
        for key in sorted(set(was) | set(now)):
            if key != "sessions" and was.get(key) != now.get(key):
                lines.append(f"{name}: {key}: {was.get(key)!r} -> {now.get(key)!r}")
        was_cards = {c["pid"]: c for c in was.get("sessions", [])}
        now_cards = {c["pid"]: c for c in now.get("sessions", [])}
        for pid in sorted(set(was_cards) | set(now_cards)):
            a, b = was_cards.get(pid), now_cards.get(pid)
            if a is None or b is None:
                lines.append(f"{name}: card {pid} {'added' if a is None else 'removed'}")
                continue
            for field in sorted(set(a) | set(b)):
                if a.get(field) != b.get(field):
                    lines.append(f"{name}: card {pid}: {field}: "
                                 f"{a.get(field)!r} -> {b.get(field)!r}")
        if ([c["pid"] for c in was.get("sessions", [])]
                != [c["pid"] for c in now.get("sessions", [])]
                and set(was_cards) == set(now_cards)):
            lines.append(f"{name}: the cards changed order")
    return lines


# --- the pin -------------------------------------------------------------------------

def test_the_payloads_equal_the_pinned_baseline():
    moved = differences(load_expected(), build_all())
    assert not moved, (
        "the /api/sessions payload for the frozen fixture changed:\n  "
        + "\n  ".join(moved)
        + "\nIf that is a bug, fix it. If it is the change you meant, regenerate the "
        f"baseline:\n  {REGENERATE}\nand append the line it prints to GOLDEN_PINS, "
        "saying which input moved."
    )


def test_the_expected_file_is_the_one_the_newest_pin_names():
    """The expected file cannot be regenerated (or edited by hand) without a
    new GOLDEN_PINS entry, and an entry carries the reason."""
    revision = max(GOLDEN_PINS)
    pinned, _why = GOLDEN_PINS[revision]
    actual = pin_of(load_expected())
    assert actual == pinned, (
        f"tests/golden/sessions_expected.json changed but GOLDEN_PINS still ends at "
        f"revision {revision}.\nAppend:\n"
        f"    {revision + 1}: (\"{actual}\",\n"
        f"        \"<which input moved, and why>\"),\n"
        "Never edit an existing entry."
    )


def test_the_expected_file_is_in_its_canonical_form():
    # Hand edits and other serializers are refused, so a diff of this file is
    # always a diff of values.
    assert EXPECTED.read_text(encoding="utf-8") == canonical(load_expected()), (
        f"rewrite it with: {REGENERATE}")


def test_every_pin_is_a_sha256_with_a_reason():
    assert sorted(GOLDEN_PINS) == list(range(1, len(GOLDEN_PINS) + 1)), \
        "GOLDEN_PINS revisions must run 1..N with no gap"
    for revision, (sha, why) in GOLDEN_PINS.items():
        assert len(sha) == 64 and all(c in "0123456789abcdef" for c in sha), revision
        assert why.strip() and "<" not in why, (
            f"GOLDEN_PINS[{revision}] must say which input moved")
    shas = [sha for sha, _ in GOLDEN_PINS.values()]
    assert len(set(shas)) == len(shas), "two revisions with one sha: nothing moved"


def test_building_it_twice_gives_the_same_payloads():
    assert canonical(build_all()) == canonical(build_all())


# --- the baseline bites: a moved prior moves a pinned value ----------------------------
#
# The fixture keeps a card (or a clock reading) exactly AT each threshold, so
# the smallest move of the prior changes something pinned. These tests move
# each prior by one step from whatever its default is NOW and require the
# payloads to move. If you changed a default on purpose and one of these
# fails, the fixture no longer has anything at the new threshold: put a
# transcript size (or timestamp) back on it in sessions_fixture.json, then
# regenerate.

def _moved_fields(config: cfg.Config | None = None) -> set[str]:
    """The fields that differ from the baseline when built with ``config``."""
    fields = set()
    for line in differences(load_expected(), build_all(config)):
        head = line.split(": ")
        fields.add(head[2] if head[1].startswith("card ") else head[1])
    return fields


_NOTHING_AT_THRESHOLD = (
    "moving {what} by one step changed nothing in the baseline: the fixture "
    "has nothing at that threshold any more")


@pytest.mark.parametrize("key, step", [
    ("context_tight_fraction", 0.01),
    ("context_compact_fraction", 0.01),
])
def test_a_moved_context_threshold_is_caught(key, step):
    moved = _moved_fields(cfg.Config({key: cfg.DEFAULTS[key] + step}))
    assert moved == {"context_pressure"}, _NOTHING_AT_THRESHOLD.format(what=key)


def test_a_moved_bytes_per_token_prior_is_caught(monkeypatch):
    # `context_bytes_per_token` is an import-time prior (a "fixed" key), so
    # it is moved where its reader holds it.
    from crr.core import context_pressure
    real = context_pressure.pressure
    monkeypatch.setattr(status, "_pressure", lambda *a, **k: real(
        *a, **{**k, "bytes_per_token": cfg.DEFAULTS["context_bytes_per_token"] + 1}))
    assert _moved_fields() == {"context_pressure"}, \
        _NOTHING_AT_THRESHOLD.format(what="context_bytes_per_token")


def test_a_moved_context_window_is_caught(monkeypatch):
    from crr.core import context_pressure
    for model, window in context_pressure.MODEL_CONTEXT_WINDOWS.items():
        monkeypatch.setitem(context_pressure.MODEL_CONTEXT_WINDOWS, model, window + 1000)
        assert _moved_fields() == {"context_pressure"}, \
            _NOTHING_AT_THRESHOLD.format(what=f"{model}'s context window")
        monkeypatch.setitem(context_pressure.MODEL_CONTEXT_WINDOWS, model, window)


def test_a_moved_keep_awake_staleness_prior_is_caught():
    for key in ("power_state_max_age_multiplier", "power_poll_seconds"):
        moved = _moved_fields(cfg.Config({key: cfg.DEFAULTS[key] - 1}))
        assert moved == {"keep_awake"}, _NOTHING_AT_THRESHOLD.format(what=key)


def test_a_moved_login_expiring_window_is_caught(monkeypatch):
    monkeypatch.setattr(auth, "EXPIRING_WINDOW_SECONDS", auth.EXPIRING_WINDOW_SECONDS + 1)
    assert _moved_fields() == {"auth_state"}, \
        _NOTHING_AT_THRESHOLD.format(what="auth.EXPIRING_WINDOW_SECONDS")


def test_a_changed_autokick_default_is_caught():
    default = cfg.DEFAULTS["remote_control_autokick"]
    assert _moved_fields(cfg.Config({"remote_control_autokick": not default})) == {"autokick"}


@pytest.mark.parametrize("key", ["attention_clear_margin_seconds", "attention_max_age_hours"])
@pytest.mark.parametrize("step", [-1, 1])
def test_a_moved_needs_you_prior_is_caught(key, step):
    # One card sits exactly AT each threshold and one a single step past it,
    # so a move in either direction changes what a card says.
    moved = _moved_fields(cfg.Config({key: cfg.DEFAULTS[key] + step}))
    assert moved == {"attention"}, _NOTHING_AT_THRESHOLD.format(what=key)


def test_the_difference_report_names_the_scenario_the_card_and_the_field():
    expected = load_expected()
    got = json.loads(json.dumps(expected))
    card = got["main"]["sessions"][0]
    card["remote_control"] = "made-up"
    got["main"]["auth_state"] = "made-up"
    assert differences(expected, got) == [
        f"main: auth_state: {expected['main']['auth_state']!r} -> 'made-up'",
        f"main: card {card['pid']}: remote_control: "
        f"{expected['main']['sessions'][0]['remote_control']!r} -> 'made-up'",
    ]
    assert differences(expected, expected) == []


# --- what the fixture covers -----------------------------------------------------------

def _all_cards(payloads):
    return [card for payload in payloads.values() for card in payload["sessions"]]


def test_every_card_state_and_badge_value_is_in_the_baseline():
    """A value no fixture card reaches is a value whose drift nothing here
    would see. Every member of each enumeration must appear, so a new member
    fails this until the fixture grows a card for it."""
    expected = load_expected()
    cards = _all_cards(expected)

    def seen(field):
        return {card[field] for card in cards}

    assert seen("state") == set(contracts.STATES)
    assert seen("context_pressure") == set(contracts.CONTEXT_PRESSURE_LEVELS)
    assert seen("remote_control") == set(contracts.REMOTE_CONTROL_STATES)
    assert seen("autokick") == set(contracts.AUTOKICK_STATES)
    assert seen("sid_source") == set(contracts.SID_SOURCES)
    assert seen("host") == set(contracts.HOSTS) | {""}       # "" is the adopted card
    assert seen("shell") == set(contracts.SHELLS) | {""}
    for flag in ("attached", "conflict", "adopted", "running_elsewhere",
                 "can_take_over", "skip_permissions"):
        assert seen(flag) == {True, False}, flag
    assert None in seen("duplicate_group") and len(seen("duplicate_group")) > 1
    assert None in seen("claude_version") and len(seen("claude_version")) > 1
    assert None in seen("tmux_session") and len(seen("tmux_session")) > 1
    assert "" in seen("waiting_for") and len(seen("waiting_for")) > 1
    assert "" in seen("model") and len(seen("model")) > 1
    assert 0 in seen("revive_strikes") and max(seen("revive_strikes")) > 0

    waiting = [card["attention"] for card in cards if card["attention"] is not None]
    assert {wait["kind"] for wait in waiting} == set(contracts.ATTENTION_KINDS)
    assert {card["state"] for card in cards if card["attention"]} == {"live", "parked"}
    assert any(card["attention"] is None for card in cards)
    assert "" in {wait["message"] for wait in waiting} and len(waiting) > 1

    payloads = list(expected.values())
    assert {p["attention_hook_installed"] for p in payloads} == {True, False, None}
    assert {p["auth_state"] for p in payloads} == set(contracts.AUTH_STATES)
    assert {p["auth_source"] for p in payloads} == set(contracts.AUTH_SOURCES)
    assert {p["auth_reauth_state"] for p in payloads} == set(contracts.REAUTH_STATES)
    assert {p["keep_awake"]["state"] for p in payloads} == set(contracts.KEEP_AWAKE_STATES)
    assert any(p["keep_awake"]["missing"] for p in payloads)
    assert any(p["auth_reauth_url"] for p in payloads)


def test_every_model_with_a_known_window_is_in_the_baseline():
    # A window that moves must move a pinned badge, so each mapped model
    # needs a card. A new model fails this until the fixture has one.
    from crr.core import context_pressure
    models = {card["model"] for card in _all_cards(load_expected())}
    assert set(context_pressure.MODEL_CONTEXT_WINDOWS) <= models


def test_a_shell_with_no_conversation_is_not_a_card():
    fixture = load_fixture()
    shells = [e["pid"] for e in fixture["journal"] if e["claude"] is None]
    assert shells, "the fixture keeps one registered shell with no conversation"
    pids = {card["pid"] for card in load_expected()["main"]["sessions"]}
    assert not pids & set(shells)
    assert pids == {e["pid"] for e in fixture["journal"] if e["claude"] is not None}


# --- the fixture is a fixture ------------------------------------------------------------

def test_the_fixture_says_it_is_made_up_and_reads_as_a_real_journal():
    fixture = load_fixture()
    assert "MADE-UP DATA" in fixture["_fixture"]
    versions = set()
    for raw in fixture["journal"]:
        contracts.validate_journal_entry(raw)     # what is frozen is a real shape
        versions.add(raw["v"])
        assert raw["cwd"].startswith("/fixture/"), raw["cwd"]
        if raw["claude"] is not None:
            assert raw["claude"]["session_id"].startswith("f1c7ed00-0000-4000-8000-")
    # Entries written by every journal schema version this build still reads.
    assert versions == set(range(1, contracts.JOURNAL_SCHEMA_VERSION + 1))
    assert set(fixture["what_each_entry_is_for"]) == {str(e["pid"]) for e in fixture["journal"]}
    for name, spec in fixture["scenarios"].items():
        assert spec["what"].strip(), name
        assert set(spec.get("probes", {})) <= set(fixture["probes"]), name


def test_every_pinned_payload_is_a_valid_sessions_payload():
    expected = load_expected()
    assert set(expected) == set(load_fixture()["scenarios"])
    for payload in expected.values():
        contracts.validate_sessions_payload(payload)


# --- regenerate ------------------------------------------------------------------------------

def _regenerate() -> int:
    payloads = build_all()
    before = load_expected() if EXPECTED.exists() else {}
    EXPECTED.write_text(canonical(payloads), encoding="utf-8")
    sha = pin_of(payloads)
    newest = max(GOLDEN_PINS)
    if GOLDEN_PINS[newest][0] == sha:
        print(f"wrote {EXPECTED.relative_to(_REPO)}: it is what GOLDEN_PINS revision "
              f"{newest} names, so there is nothing to append.")
        return 0
    for line in differences(before, payloads):
        print(f"  moved: {line}")
    print(f"wrote {EXPECTED.relative_to(_REPO)}")
    print("Append this to GOLDEN_PINS in tests/test_golden_sessions.py, with the "
          "placeholder replaced\nby which input moved and why:\n")
    print(f"    {newest + 1}: (\"{sha}\",\n"
          f"        \"<which input moved, and why>\"),")
    return 0


if __name__ == "__main__":
    if sys.argv[1:] != ["--regenerate"]:
        print(f"usage: {REGENERATE}", file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(_regenerate())
