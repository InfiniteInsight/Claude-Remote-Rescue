"""Versioned contracts for the five lazy API payloads (#36 — run-3 P7).

/api/sessions and /api/diagnostics have carried a `contract` version, a
validator, and a canonical key list since early on. The five endpoints
added later — discoverable, untracked, recall, exclusions, settings — had
none, so any consumer of them silently depended on whatever shape they
happened to have that day. AGENTS.md calls an unversioned shape change
"the exact laundering the audit flagged".
"""

import pathlib

import pytest

from conftest import set_home  # tests/ is on sys.path (no __init__.py)
from crr.core import contracts


def _rows_payload(version, rows=None):
    return {"contract": version, "rows": rows if rows is not None else [],
            "total": 0, "filtered": 0, "offset": 0, "limit": 20}


def _disc_row():
    return {"session_id": "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", "sid8": "8a1b2c3d",
            "cwd": "/home/u/p", "cwd_source": "verified", "last_active": "",
            "transcript_bytes": 0, "last_prompt": "", "mtime": 0.0, "running": False,
            "dup_count": 1, "dup_members": []}


def _untracked_row():
    return {"session_id": "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", "sid8": "8a1b2c3d",
            "cwd": "/home/u/p", "archived_at": "", "last_prompt": ""}


def test_every_lazy_payload_has_a_version_constant():
    for name in ("UNTRACKED_CONTRACT_VERSION", "RECALL_CONTRACT_VERSION",
                 "EXCLUSIONS_CONTRACT_VERSION", "SETTINGS_CONTRACT_VERSION",
                 "HOST_CRASH_LOOP_CONTRACT_VERSION"):
        assert getattr(contracts, name) == 1, name
    # discoverable moved to v2 when #34 added `cwd_source` to its rows, then
    # v3 when the same issue added worktree collapse (`dup_count`/`dup_members`).
    assert contracts.DISCOVERABLE_CONTRACT_VERSION == 3
    # tunnel moved to v2 when the UX rework (2026-09-09) split the override
    # values out from the effective values so the page can seed fields from
    # overrides only.
    assert contracts.TUNNEL_PAYLOAD_CONTRACT_VERSION == 2


def test_discoverable_payload_roundtrips():
    contracts.validate_discoverable_payload(
        _rows_payload(contracts.DISCOVERABLE_CONTRACT_VERSION, [_disc_row()]))


def test_untracked_payload_roundtrips():
    contracts.validate_untracked_payload(
        _rows_payload(contracts.UNTRACKED_CONTRACT_VERSION, [_untracked_row()]))


def test_host_crash_loop_payload_roundtrips():
    # #147: the dashboard's "Host crash loop" panel — same row shape as the
    # untracked panel (both list archive records), its own version.
    contracts.validate_host_crash_loop_payload(
        _rows_payload(contracts.HOST_CRASH_LOOP_CONTRACT_VERSION, [_untracked_row()]))


def test_recall_payload_roundtrips():
    contracts.validate_recall_payload({
        "contract": contracts.RECALL_CONTRACT_VERSION,
        "matches": [{"session_id": "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
                     "role": "user", "text": "x", "index": 0, "timestamp": ""}],
        "scanned": 1, "skipped": 0,
    })


def test_exclusions_payload_roundtrips():
    contracts.validate_exclusions_payload({
        "contract": contracts.EXCLUSIONS_CONTRACT_VERSION,
        "configured": [".claude-mem"], "managed": [],
        "config_path": "/x/config.toml", "config_from_file": False,
    })


def test_settings_payload_roundtrips():
    contracts.validate_settings_payload({
        "contract": contracts.SETTINGS_CONTRACT_VERSION,
        "autokick": None, "resolved": True, "config_default": True, "degraded": False,
    })


def test_tunnel_payload_roundtrips():
    contracts.validate_tunnel_payload({
        "contract": contracts.TUNNEL_PAYLOAD_CONTRACT_VERSION,
        "provider": "tailscale", "origin": "configured", "override": None,
        "config_default": "tailscale", "cloudflare_tunnel_name": "",
        "cloudflare_hostname": "", "override_tunnel_name": None,
        "override_hostname": None, "health": "up",
        "health_detail": "tailscale serve is live",
        "url": "https://x.ts.net/", "degraded": False,
    })


@pytest.mark.parametrize("validator,payload", [
    ("validate_discoverable_payload", _rows_payload(99)),
    ("validate_untracked_payload", _rows_payload(99)),
    ("validate_host_crash_loop_payload", _rows_payload(99)),
    ("validate_recall_payload", {"contract": 99, "matches": [], "scanned": 0, "skipped": 0}),
    ("validate_tunnel_payload", {
        "contract": 99, "provider": "tailscale", "origin": "configured",
        "override": None, "config_default": "tailscale",
        "cloudflare_tunnel_name": "", "cloudflare_hostname": "", "override_tunnel_name": None,
        "override_hostname": None, "health": "up",
        "health_detail": "tailscale serve is live", "url": None, "degraded": False,
    }),
])
def test_wrong_contract_version_is_rejected(validator, payload):
    with pytest.raises(contracts.ContractError):
        getattr(contracts, validator)(payload)


def test_a_dropped_row_field_is_caught():
    # The regression this exists to catch: a field silently disappearing
    # from one payload while every consumer still expects it.
    row = _disc_row()
    del row["running"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_discoverable_payload(
            _rows_payload(contracts.DISCOVERABLE_CONTRACT_VERSION, [row]))


def test_an_extra_row_field_is_caught():
    row = _disc_row(); row["surprise"] = 1
    with pytest.raises(contracts.ContractError):
        contracts.validate_discoverable_payload(
            _rows_payload(contracts.DISCOVERABLE_CONTRACT_VERSION, [row]))


# --- the endpoints actually serve what they now promise --------------------
# The validators above prove the SHAPES are declared. These prove the live
# providers emit them — a contract nothing is checked against is decoration.

def _seed_transcript(home, sid):
    """A real (tiny) transcript on disk, so the paged endpoints return a
    NON-EMPTY `rows` list.

    Without this the providers return `rows: []` and the row validator never
    executes — the test would pass while proving only that the envelope is
    right. Caught by mutation: deleting a field from the row builder did not
    fail this test until rows were seeded.
    """
    import json as _json
    d = home / ".claude" / "projects" / "-home-u-proj"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{sid}.jsonl").write_text(
        _json.dumps({"type": "user", "cwd": "/home/u/proj",
                     "timestamp": "2026-01-01T00:00:00Z",
                     "message": {"role": "user", "content": "hello"}}) + "\n",
        encoding="utf-8",
    )


def test_live_endpoints_satisfy_their_contracts(tmp_path, monkeypatch):
    import json

    from crr import cli
    from crr.core import web

    home = tmp_path / "home"
    home.mkdir()
    sid = "8a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    _seed_transcript(home, sid)
    set_home(monkeypatch, str(home))
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    # A parked session, so the host-crash-loop panel returns a ROW and its
    # row validator actually runs (see _seed_transcript's docstring).
    from crr.adapters import state_dir
    from crr.core.archive import ArchiveStore
    from crr.core.journal import new_entry
    ArchiveStore(state_dir.state_dir()).archive(new_entry(
        pid=4242, cwd="/home/u/proj", host="tmux", shell="zsh", boot_id="old-boot",
        now="2026-10-09T08:00:00+00:00",
        claude={"session_id": sid, "sid_source": "injected",
                "started": "2026-10-09T08:00:00+00:00", "skip_permissions": False},
    ), "host-crash-loop", "2026-10-09T08:18:00+00:00")
    handler_holder = {}

    real_make = cli.make_web_handler

    def capture(provider, allowed, suffixes, **kw):
        handler_holder.update(kw)
        return real_make(provider, allowed, suffixes, **kw)

    class _NoServer:
        def __init__(self, *a, **k): pass
        def serve_forever(self): raise KeyboardInterrupt   # return immediately
        def server_close(self): pass

    monkeypatch.setattr(cli, "make_web_handler", capture)
    monkeypatch.setattr(cli, "ThreadingHTTPServer", _NoServer)
    cli.main(["web", "--port", "0"])

    checks = [
        ("discoverable_provider", ("", 0, 20), contracts.validate_discoverable_payload),
        ("untracked_provider", ("", 0, 20), contracts.validate_untracked_payload),
        ("host_crash_loop_provider", ("", 0, 20), contracts.validate_host_crash_loop_payload),
        ("exclusions_provider", (), contracts.validate_exclusions_payload),
        ("settings_provider", (), contracts.validate_settings_payload),
        ("recall_provider", ("zzz-no-such-term-zzz", None), contracts.validate_recall_payload),
        ("tunnel_provider_fn", (), contracts.validate_tunnel_payload),
    ]
    saw_rows = False
    for name, args, validate in checks:
        provider = handler_holder.get(name)
        assert provider is not None, f"{name} was not wired into the handler"
        payload = provider(*args)
        if payload.get("rows"):
            saw_rows = True
        # Round-trips through JSON exactly as the server serialises it, so a
        # non-serialisable value fails here rather than at request time.
        validate(json.loads(json.dumps(payload)))

    # Guard the guard: if no endpoint returned a row, the row validators
    # above never ran and this test proved far less than it appears to.
    assert saw_rows, "no endpoint returned rows — the row contracts went unchecked"
    assert handler_holder["host_crash_loop_provider"]("", 0, 20)["rows"], \
        "the seeded host-crash-loop record produced no row — its row contract went unchecked"

    # The writer closures are captured above but never CALLED by the checks
    # loop (it only reads GET-style providers) — a renamed kwarg or a wrong
    # SettingsStore.write_tunnel argument would still ship green without
    # this. Drive the real tunnel_writer end to end: write a valid
    # override, confirm the returned payload both satisfies the contract
    # and shows the write actually landed.
    tunnel_writer = handler_holder.get("tunnel_writer")
    assert tunnel_writer is not None, "tunnel_writer was not wired into the handler"
    written = tunnel_writer({
        "provider": "none", "cloudflare_tunnel_name": None, "cloudflare_hostname": None,
    })
    contracts.validate_tunnel_payload(json.loads(json.dumps(written)))
    assert written["override"] == "none"
    assert written["provider"] == "none"
    assert written["origin"] == "override"
    # And a fresh GET (not just the writer's own echo) sees the same state.
    assert handler_holder["tunnel_provider_fn"]()["override"] == "none"

    # tunnel_action_provider drives the REAL tunnel provider's start/stop —
    # calling it here (e.g. action "down") could tear down the operator's
    # own live tailscale serve, so this only proves the wiring exists and
    # is callable; it must never actually be invoked from this test.
    tunnel_action_provider = handler_holder.get("tunnel_action_provider")
    assert tunnel_action_provider is not None, \
        "tunnel_action_provider was not wired into the handler"
    assert callable(tunnel_action_provider)


# --------------------------------------------------------------------------
# /api/dirs — the "New session" folder picker's listing.
# --------------------------------------------------------------------------

def _dirs_payload(**over):
    base = {"contract": contracts.DIRS_CONTRACT_VERSION, "path": "/home/u",
            "parent": "/home", "home": "/home/u",
            "entries": [{"name": "p", "path": "/home/u/p"}],
            "hidden": False, "truncated": False, "trusted": None, "suggested": ["/home/u/p"],
            "pinned": [{"path": "/home/u/p", "exists": True}], "pinned_degraded": False,
            "limits": {"prompt_max_bytes": 8000, "max_live": 8, "live": 2},
            "prompt": "login-required", "clone": "login-required"}
    base.update(over)
    return base


def test_dirs_payload_roundtrips():
    assert contracts.DIRS_CONTRACT_VERSION == 3
    contracts.validate_dirs_payload(_dirs_payload())
    # The filesystem root has no parent; trust is tri-state.
    contracts.validate_dirs_payload(_dirs_payload(path="/", parent=None))
    for trusted in (True, False, None):
        contracts.validate_dirs_payload(_dirs_payload(trusted=trusted))


def test_dirs_payload_v2_carries_pins_limits_and_the_prompt_state():
    # A pinned folder's `exists` is tri-state: gone is not "could not tell".
    for exists in (True, False, None):
        contracts.validate_dirs_payload(_dirs_payload(
            pinned=[{"path": "/home/u/p", "exists": exists}]))
    contracts.validate_dirs_payload(_dirs_payload(pinned=[], pinned_degraded=True))
    # `live` is null when tmux could not say; 0 is a real limit value ("none").
    contracts.validate_dirs_payload(_dirs_payload(
        limits={"prompt_max_bytes": 8000, "max_live": 0, "live": None}))
    for state in contracts.DIRS_PROMPT_STATES:
        contracts.validate_dirs_payload(_dirs_payload(prompt=state))
    assert contracts.DIRS_PROMPT_STATES == ("available", "login-required")


def test_dirs_payload_v3_says_whether_cloning_is_on_offer():
    for state in contracts.DIRS_CLONE_STATES:
        contracts.validate_dirs_payload(_dirs_payload(clone=state))
    assert contracts.DIRS_CLONE_STATES == ("available", "login-required", "no-git", "off")
    for bad in ("yes", True, None, ""):
        with pytest.raises(contracts.ContractError):
            contracts.validate_dirs_payload(_dirs_payload(clone=bad))
    short = _dirs_payload()
    del short["clone"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_dirs_payload(short)


@pytest.mark.parametrize("over", [
    {"contract": 99},
    {"contract": 1},                                   # the shape before pins
    {"contract": 2},                                   # the shape before clone
    {"path": None},
    {"parent": 5},
    {"truncated": "no"},
    {"hidden": 0},
    {"trusted": "yes"},
    {"entries": [{"name": "p"}]},
    {"entries": [{"name": "p", "path": "/home/u/p", "is_dir": True}]},
    {"entries": [{"name": 1, "path": "/home/u/p"}]},
    {"suggested": [1]},
    {"suggested": "/home/u"},
    {"pinned": ["/home/u/p"]},                         # a bare path hides the flag
    {"pinned": [{"path": "/home/u/p"}]},
    {"pinned": [{"path": "/home/u/p", "exists": "yes"}]},
    {"pinned": [{"path": 5, "exists": True}]},
    {"pinned": [{"path": "/home/u/p", "exists": True, "trusted": True}]},
    {"pinned": None},
    {"pinned_degraded": None},
    {"limits": None},
    {"limits": {"prompt_max_bytes": 8000, "max_live": 8}},
    {"limits": {"prompt_max_bytes": 8000, "max_live": 8, "live": 2, "extra": 1}},
    {"limits": {"prompt_max_bytes": "8000", "max_live": 8, "live": 2}},
    {"limits": {"prompt_max_bytes": 8000, "max_live": True, "live": 2}},
    {"limits": {"prompt_max_bytes": 8000, "max_live": -1, "live": 2}},
    {"limits": {"prompt_max_bytes": 0, "max_live": 8, "live": 2}},
    {"limits": {"prompt_max_bytes": 8000, "max_live": 8, "live": -1}},
    {"limits": {"prompt_max_bytes": 8000, "max_live": 8, "live": False}},
    {"prompt": "yes"},
    {"prompt": True},
])
def test_dirs_payload_rejects_a_wrong_shape(over):
    with pytest.raises(contracts.ContractError):
        contracts.validate_dirs_payload(_dirs_payload(**over))


# --- the folder result (/api/mkdir, /api/clone) ----------------------------

def _folder_result(**over):
    base = {"contract": contracts.FOLDER_RESULT_CONTRACT_VERSION, "ok": True,
            "message": "created /home/u/new", "path": "/home/u/new"}
    base.update(over)
    return base


def test_folder_result_roundtrips():
    assert contracts.FOLDER_RESULT_CONTRACT_VERSION == 1
    contracts.validate_folder_result(_folder_result())
    contracts.validate_folder_result(_folder_result(ok=False, message="no", path=None))


@pytest.mark.parametrize("over", [
    {"contract": 2},
    {"ok": "yes"},
    {"message": None},
    {"path": 5},
    {"path": None},                               # ok without the folder it made
    {"ok": False, "path": "/home/u/new"},         # a refusal that names a folder
    {"path": ""},
    {"path": "relative"},
])
def test_folder_result_rejects_a_wrong_shape(over):
    with pytest.raises(contracts.ContractError):
        contracts.validate_folder_result(_folder_result(**over))


def test_folder_result_rejects_a_missing_or_extra_key():
    short = _folder_result()
    del short["path"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_folder_result(short)
    with pytest.raises(contracts.ContractError):
        contracts.validate_folder_result({**_folder_result(), "degraded": False})


def test_dirs_payload_rejects_a_missing_or_extra_key():
    short = _dirs_payload()
    del short["truncated"]
    with pytest.raises(contracts.ContractError):
        contracts.validate_dirs_payload(short)
    with pytest.raises(contracts.ContractError):
        contracts.validate_dirs_payload({**_dirs_payload(), "extra": 1})
