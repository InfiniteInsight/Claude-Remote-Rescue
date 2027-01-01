"""Discovery core tests (T-C) — pure, no filesystem, synthetic transcripts.

Covers worktree collapse, `build_adopted_entry`/`adopted_pid` (the
"recoverable entry from an external record" builder), `filter_and_page` and
`is_excluded`.
"""

from crr.core import contracts, discovery

_SID_A = "aaaaaaaa-1111-4111-8111-111111111111"
_SID_B = "bbbbbbbb-2222-4222-8222-222222222222"
_SID_C = "cccccccc-3333-4333-8333-333333333333"


# --- worktree collapse (#34) ------------------------------------------
#
# A subagent fan-out writes dozens of sibling transcripts into ONE worktree
# checkout, all sharing that worktree's cwd. Listed one-per-row they bury
# every other conversation. collapse_worktree_candidates folds each worktree
# cwd into a single representative (the newest), carrying a count + the other
# members' sids for the UI to expand. Only worktree cwds collapse.

_WT = "/home/u/proj/.claude/worktrees/feature-x"
_WT_LOSSY = "/home/u/proj//claude/worktrees/feature/x"  # project-dir decode


def _c(sid, cwd, mtime):
    return {"session_id": sid, "cwd": cwd, "mtime": mtime}


def test_worktree_repo_and_name_splits_an_authoritative_cwd():
    assert discovery.worktree_repo_and_name(
        "/home/u/proj/.claude/worktrees/feature-x"
    ) == ("/home/u/proj", "feature-x")
    # A nested cwd under the worktree still names the worktree, not the subdir.
    assert discovery.worktree_repo_and_name(
        "/home/u/proj/.claude/worktrees/feature-x/src/app"
    ) == ("/home/u/proj", "feature-x")


def test_worktree_repo_and_name_is_none_for_a_normal_cwd():
    assert discovery.worktree_repo_and_name("/home/u/proj/scripts") is None
    assert discovery.worktree_repo_and_name("/home/u/proj") is None


def test_is_worktree_cwd_matches_authoritative_and_lossy_paths():
    assert discovery.is_worktree_cwd(_WT)
    assert discovery.is_worktree_cwd(_WT_LOSSY)
    assert not discovery.is_worktree_cwd("/home/u/proj/scripts")
    assert not discovery.is_worktree_cwd("/home/u/proj")


def test_collapse_folds_a_worktree_into_one_representative():
    # Newest-first input (the candidate list is already recency-sorted).
    cands = [
        _c(_SID_A, _WT, 300),
        _c(_SID_B, _WT, 200),
        _c(_SID_C, _WT, 100),
    ]
    out = discovery.collapse_worktree_candidates(cands)
    assert len(out) == 1
    rep = out[0]
    assert rep["session_id"] == _SID_A  # newest is the representative
    assert rep["dup_count"] == 3
    assert rep["dup_members"] == [
        {"session_id": _SID_B, "sid8": _SID_B[:8]},
        {"session_id": _SID_C, "sid8": _SID_C[:8]},
    ]


def test_collapse_leaves_non_worktree_rows_alone():
    cands = [_c(_SID_A, "/home/u/proj/scripts", 300),
             _c(_SID_B, "/home/u/other", 200)]
    out = discovery.collapse_worktree_candidates(cands)
    assert [r["session_id"] for r in out] == [_SID_A, _SID_B]
    assert all(r["dup_count"] == 1 and r["dup_members"] == [] for r in out)


def test_collapse_preserves_order_and_separates_distinct_worktrees():
    wt2 = "/home/u/proj/.claude/worktrees/feature-y"
    cands = [
        _c(_SID_A, _WT, 500),
        _c(_SID_B, "/home/u/proj/scripts", 400),  # non-worktree between
        _c(_SID_C, wt2, 300),
        _c("dddddddd-4444-4444-8444-444444444444", _WT, 200),  # older sibling of _WT
    ]
    out = discovery.collapse_worktree_candidates(cands)
    # _WT representative stays at its newest position; scripts row untouched;
    # wt2 is its own group. Three rows out of four candidates.
    assert [r["session_id"] for r in out] == [_SID_A, _SID_B, _SID_C]
    assert out[0]["dup_count"] == 2  # _SID_A + the ddd sibling
    assert out[1]["dup_count"] == 1
    assert out[2]["dup_count"] == 1


# --- build_adopted_entry / adopted_pid ---------------------------------


def test_build_adopted_entry_is_a_valid_journal_entry():
    entry = discovery.build_adopted_entry(_SID_A, "/home/u/proj", "2026-08-03T00:00:00+00:00", shell="fish")
    contracts.validate_journal_entry(entry)  # must not raise


def test_build_adopted_entry_fields():
    entry = discovery.build_adopted_entry(_SID_A, "/home/u/proj", "2026-08-03T00:00:00+00:00", shell="fish")
    assert entry["cwd"] == "/home/u/proj"
    assert entry["tmux_session"] is None
    assert entry["boot_id"] == discovery.ADOPTED_BOOT_ID
    assert entry["updated"] == "2026-08-03T00:00:00+00:00"
    assert entry["shell"] == "fish"
    assert entry["claude"] == {
        "session_id": _SID_A,
        "sid_source": "guessed",
        # NOT "now" — see discovery._UNKNOWN_STARTED: epoch zero so
        # resume.verify_guessed upgrades this to "verified" on the very
        # next status/poll pass instead of paying a permanent glob.
        "started": discovery._UNKNOWN_STARTED,
        "skip_permissions": False,
        # (#146) Discoverable lists Claude Code's transcripts.
        "agent": "claude",
    }


def test_adopted_entry_started_lets_verify_guessed_upgrade_immediately():
    # The whole point of _UNKNOWN_STARTED: any real transcript mtime must
    # count as "activity since start" so an adopted entry doesn't stay
    # sid_source="guessed" (and keep costing a poll-path glob) forever.
    from crr.core.resume import verify_guessed

    entry = discovery.build_adopted_entry(_SID_A, "/home/u/proj", "2026-08-03T00:00:00+00:00", shell="fish")
    transcripts = [{"session_id": _SID_A, "mtime": 1.0}]  # any real mtime > epoch 0
    updated = verify_guessed(entry, transcripts, "2026-08-03T00:00:01+00:00")
    assert updated is not None
    assert updated["claude"]["sid_source"] == "verified"


def test_build_adopted_entry_pid_matches_adopted_pid():
    entry = discovery.build_adopted_entry(_SID_A, "/x", "2026-08-03T00:00:00+00:00", shell="fish")
    assert entry["pid"] == discovery.adopted_pid(_SID_A)


def test_adopted_pid_is_deterministic():
    assert discovery.adopted_pid(_SID_A) == discovery.adopted_pid(_SID_A)


def test_adopted_pid_differs_across_sids_in_practice():
    assert discovery.adopted_pid(_SID_A) != discovery.adopted_pid(_SID_B)


def test_adopted_pid_is_well_above_any_real_linux_pid():
    # pid_max defaults to 4194304 (2**22); the synthetic range starts well
    # above even a raised ceiling.
    assert discovery.adopted_pid(_SID_A) >= 100_000_000


# --- filter_and_page (dashboard discoverable modal: search + pagination) ---

def _row(sid, cwd, prompt=""):
    return {"session_id": sid, "sid8": sid[:8], "cwd": cwd, "last_active": "",
            "transcript_bytes": 0, "last_prompt": prompt}


def _rows(n):
    return [_row(f"{i:08d}-0000-4000-8000-000000000000", f"/home/u/p{i}") for i in range(n)]


def test_filter_and_page_slices_a_page_and_reports_the_total():
    out = discovery.filter_and_page(_rows(50), query="", offset=0, limit=20, contract=1)
    assert len(out["rows"]) == 20
    assert out["total"] == 50      # how many exist in all
    assert out["filtered"] == 50   # how many matched the query
    assert out["offset"] == 0 and out["limit"] == 20


def test_filter_and_page_respects_offset():
    out = discovery.filter_and_page(_rows(50), query="", offset=40, limit=20, contract=1)
    assert len(out["rows"]) == 10  # last partial page
    assert out["rows"][0]["cwd"] == "/home/u/p40"


def test_filter_and_page_filters_on_cwd_and_sid_case_insensitively():
    rows = [_row("aaaaaaaa-0000-4000-8000-000000000000", "/home/u/Storefront"),
            _row("bbbbbbbb-0000-4000-8000-000000000000", "/home/u/payments")]
    by_cwd = discovery.filter_and_page(rows, query="STOREFRONT", offset=0, limit=10, contract=1)
    assert [r["cwd"] for r in by_cwd["rows"]] == ["/home/u/Storefront"]
    assert by_cwd["total"] == 2 and by_cwd["filtered"] == 1  # total is unfiltered
    by_sid = discovery.filter_and_page(rows, query="bbbbbbbb", offset=0, limit=10, contract=1)
    assert len(by_sid["rows"]) == 1


def test_filter_and_page_offset_past_the_end_is_empty_not_an_error():
    out = discovery.filter_and_page(_rows(5), query="", offset=99, limit=20, contract=1)
    assert out["rows"] == [] and out["filtered"] == 5


def test_filter_and_page_matches_hyphenated_dirs_despite_the_lossy_decode():
    # Candidates carry the project-dir decode, which turns EVERY '-' into '/'
    # (lossy: "-home-u-Claude-Remote-Rescue" -> "/home/u/Claude/Remote/Rescue").
    # A user filtering by the real directory name types the hyphens, so a
    # naive substring match finds nothing. Separators are normalized on both
    # sides so either spelling matches.
    rows = [_row("aaaaaaaa-0000-4000-8000-000000000000", "/home/u/Claude/Remote/Rescue")]
    for query in ("Claude-Remote-Rescue", "Claude/Remote/Rescue", "claude-remote"):
        out = discovery.filter_and_page(rows, query=query, offset=0, limit=10, contract=1)
        assert len(out["rows"]) == 1, query


def test_filter_and_page_still_matches_a_hyphenated_session_id():
    rows = [_row("aaaaaaaa-1111-4000-8000-000000000000", "/home/u/p")]
    out = discovery.filter_and_page(rows, query="aaaaaaaa-1111", offset=0, limit=10, contract=1)
    assert len(out["rows"]) == 1


# --- is_excluded (keep tool-internal transcripts out of discovery) --------

def test_is_excluded_matches_a_dotted_dir_through_the_lossy_decode():
    # Claude Code encodes "/home/u/.claude-mem/observer-sessions" as
    # "-home-u--claude-mem-observer-sessions" (both '/' and '.' become '-'),
    # which decodes back to "/home/u//claude/mem/observer/sessions" — so a
    # literal ".claude-mem" substring match finds nothing. Separators are
    # normalized on both sides so the configured name still matches.
    cwd = "/home/u//claude/mem/observer/sessions"
    assert discovery.is_excluded(cwd, [".claude-mem"]) is True
    assert discovery.is_excluded(cwd, ["claude-mem"]) is True


def test_is_excluded_leaves_real_projects_alone():
    assert discovery.is_excluded("/home/u/projects/my-app", [".claude-mem"]) is False
    assert discovery.is_excluded("/home/u/Claude/Remote/Rescue", [".claude-mem"]) is False


def test_is_excluded_empty_patterns_excludes_nothing():
    assert discovery.is_excluded("/home/u//claude/mem/x", []) is False
    assert discovery.is_excluded("/anything", [""]) is False  # blank pattern is not a wildcard
