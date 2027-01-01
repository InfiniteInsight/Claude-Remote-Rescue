"""Version-ledger guard (#38 — audit run-3 P9/P6).

A version constant's comment block IS this project's drift record: the
whole point of bumping is that a reader can later ask "what changed at
v7?" and get an answer. Run 3 found three shape changes with no recorded
reason and one prior reason deleted outright, which makes the ledger worse
than absent — it looks complete while having holes.

These tests make the ledger mechanically checkable: every version from the
floor to the shipped constant must be accounted for, either by an entry
saying what it added or by an explicit `(skipped)` note saying it never
shipped. Silence is no longer a valid state.
"""

import re
from pathlib import Path

from crr.core import config as cfg
from crr.core import contracts

_SRC = Path(__file__).resolve().parent.parent / "crr" / "core"


def _ledger_versions(path: Path, constant: str) -> set[int]:
    """Versions with an entry in the comment block directly above ``constant``.

    Only the contiguous ``#`` lines immediately above the assignment count.
    Scanning everything before the constant (the original rule) let one
    constant's ledger borrow another's: ARCHIVE_CONTRACT_VERSION sits below
    the journal ledger, whose "# v2" entry would have papered over a
    missing archive v2 entry (#147).
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith(f"{constant} ="))
    block = []
    for line in reversed(lines[:at]):
        if not line.startswith("#"):
            break
        block.append(line)
    return {int(n) for n in re.findall(r"^#\s*v(\d+)\b", "\n".join(block), re.M)}


def _assert_contiguous(path: Path, constant: str, current: int, floor: int = 2) -> None:
    have = _ledger_versions(path, constant)
    missing = sorted(v for v in range(floor, current + 1) if v not in have)
    assert not missing, (
        f"{path.name} {constant} = {current}: no ledger entry for v{missing}. "
        "Every bump records what changed — or says '(skipped, never shipped)' "
        "if the number was burned. A hole here is undocumented drift."
    )


def test_sessions_contract_ledger_has_no_holes():
    # v5 (last_reply) and v6 (title+slug) shipped undocumented, and v3's
    # entry ("adds the per-session nullable tmux_session field") was deleted
    # by a later edit rather than superseded.
    _assert_contiguous(_SRC / "contracts.py", "SESSIONS_CONTRACT_VERSION",
                       contracts.SESSIONS_CONTRACT_VERSION, floor=3)


def test_diagnostics_contract_ledger_has_no_holes():
    _assert_contiguous(_SRC / "contracts.py", "DIAGNOSTICS_CONTRACT_VERSION",
                       contracts.DIAGNOSTICS_CONTRACT_VERSION)


def test_config_defaults_ledger_has_no_holes():
    # The real defect here was not a missing entry but a SKIPPED NUMBER:
    # 553134e bumped 8 -> 10 in one step while labelling its entry "v9", so
    # every comment after it sat one behind the constant it described.
    _assert_contiguous(_SRC / "config.py", "CONFIG_DEFAULTS_VERSION",
                       cfg.CONFIG_DEFAULTS_VERSION)


def test_archive_contract_ledger_has_no_holes():
    # Archive reasons are a stored contract (#147): a record read back by a
    # later — or, after a rollback, an earlier — crr must be explainable.
    _assert_contiguous(_SRC / "contracts.py", "ARCHIVE_CONTRACT_VERSION",
                       contracts.ARCHIVE_CONTRACT_VERSION)


def test_journal_schema_ledger_has_no_holes():
    _assert_contiguous(_SRC / "contracts.py", "JOURNAL_SCHEMA_VERSION",
                       contracts.JOURNAL_SCHEMA_VERSION)


def test_config_overrides_store_ledger_has_no_holes():
    _assert_contiguous(_SRC / "contracts.py", "CONFIG_OVERRIDES_STORE_VERSION",
                       contracts.CONFIG_OVERRIDES_STORE_VERSION)


def test_interactive_path_store_ledger_has_no_holes():
    # interactive_path.json (#205) is read back by every revival, by
    # whichever crr is installed then.
    _assert_contiguous(_SRC / "contracts.py", "INTERACTIVE_PATH_STORE_VERSION",
                       contracts.INTERACTIVE_PATH_STORE_VERSION)


def test_revive_task_path_store_ledger_has_no_holes():
    # revive_task_path.json (#191) is read back by every revival on a host
    # whose watchdog is a Scheduled Task.
    _assert_contiguous(_SRC / "contracts.py", "REVIVE_TASK_PATH_STORE_VERSION",
                       contracts.REVIVE_TASK_PATH_STORE_VERSION)


def test_tab_health_store_ledger_has_no_holes():
    # v2 added the tray tier and the `tray` note (#161).
    _assert_contiguous(_SRC / "contracts.py", "TAB_HEALTH_STORE_VERSION",
                       contracts.TAB_HEALTH_STORE_VERSION)


def test_config_contract_ledger_has_no_holes():
    _assert_contiguous(_SRC / "contracts.py", "CONFIG_CONTRACT_VERSION",
                       contracts.CONFIG_CONTRACT_VERSION)


def test_service_contract_ledger_has_no_holes():
    _assert_contiguous(_SRC / "contracts.py", "SERVICE_CONTRACT_VERSION",
                       contracts.SERVICE_CONTRACT_VERSION)


def test_qr_contract_ledger_has_no_holes():
    _assert_contiguous(_SRC / "contracts.py", "QR_CONTRACT_VERSION",
                       contracts.QR_CONTRACT_VERSION)


def test_tray_handoff_ledgers_have_no_holes():
    # The tab handoff to the Windows tray app (#161): what the app is served,
    # and the two files crr keeps for it.
    for constant in ("TRAY_POLL_CONTRACT_VERSION", "TRAY_QUEUE_STORE_VERSION",
                     "TRAY_HEARTBEAT_STORE_VERSION"):
        _assert_contiguous(_SRC / "contracts.py", constant, getattr(contracts, constant))


def test_status_docstring_version_matches_the_shipped_contract():
    """The drift that regressed: run-2 F1 fixed "contract v2" -> v3, and the
    same docstring was later found saying v4 against a shipped v8."""
    text = (_SRC / "status.py").read_text(encoding="utf-8")
    claimed = re.search(r"payload \(contract v(\d+)\)", text)
    assert claimed, "status.py's module docstring no longer names its contract version"
    assert int(claimed.group(1)) == contracts.SESSIONS_CONTRACT_VERSION


def test_session_end_store_ledger_has_no_holes():
    # session_ends/<sid>.json (#170) is read back by the watchdog of
    # whichever crr is installed then.
    _assert_contiguous(_SRC / "contracts.py", "SESSION_END_STORE_VERSION",
                       contracts.SESSION_END_STORE_VERSION)
