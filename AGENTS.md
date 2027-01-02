# Agent ruleset — Claude-Remote-Rescue

This file declares the project's hard constraints for AI-agent sessions
(audit P2 — One-way layering, made machine-enforced). Claude Code reads
`CLAUDE.md`, which points here; other harnesses read this file directly.

## The one-way layering rule (non-negotiable)

Import direction is enforced by `.importlinter` and CI (`lint-imports`).
Higher may import lower; lower importing higher fails the build.

```
crr.cli        composition root — the ONLY module that may import both
   │           adapters and core.
   ▼
crr.adapters   platform adapters — may import crr.core, never crr.cli.
   │
   ▼
crr.core       pure core (stdlib only) — imports neither adapters nor cli.
```

- Do **not** add `import crr.adapters` inside `crr/core/**`. Put the
  interface (a Protocol/ABC) in `crr/core/ports.py` and have the adapter
  implement it. Adapter *selection* happens in `crr.cli`.
- The DESIGN.md diagram arrows (core → adapters) are runtime **call**
  flow — the inverse of the import rule. Don't "fix" `.importlinter` to
  match the diagram.

## Dependencies

- **Runtime deps stay at zero.** The web server is stdlib `http` only;
  the shell shims are dependency-free (they shell out to `crr`). Adding a
  runtime dependency to `pyproject.toml` is a design regression — raise it
  as a design change, don't slip it in.
- Dev deps (pytest, import-linter) live under `[project.optional-dependencies].dev`.

## Testing discipline

- New behavior is test-first (TDD). Watch the test fail before
  implementing.
- Contract shapes (`crr/core/contracts.py`) are versioned. Change a
  stored/served shape → bump its version constant → update its validator
  and tests. An unversioned shape change is the exact laundering the audit
  flagged.
- Every `<script>` block served by the web page must pass `node --check`
  in CI (a served page is not verifiable by curl).
- A change that moves a value on a session card (a threshold, a badge rule,
  a model's context window) fails the golden baseline
  (`tests/test_golden_sessions.py`). Regenerate it on purpose, never by
  habit: `python tests/test_golden_sessions.py --regenerate`, then record
  which input moved in `GOLDEN_PINS`.

## Provenance & honesty (the plumb-line principles)

- Confidence travels with data. `sid_source` (`injected|guessed|verified`)
  must survive from journal → `status --json` → dashboard; never present a
  `guessed` sid as truth.
- Every judgment-call constant is named config with a versioned default,
  never a magic number in logic. `crr config --effective` must report each
  key's origin (`configured` vs `default`).
- Destructive operations gate on the classifier, never bare
  pid-existence (recycled pids kill bystanders).

See DESIGN.md for the full rationale and the `[lesson]` markers that each
rule was paid for.

## Tracking (recursive-spine convention)

Work state lives in GitHub issues and milestones, not in prose files.
- What's in flight: `gh issue list --assignee @me`
- Deferred work: `gh issue list --label deferred`
- Branches: `<prefix>/<issue>-<slug>`; PRs say `Closes #N`.
- Deferral requires a filed issue. Handover files its debts before closing.
Dialect and modules for this repo: [docs/tracking-dialect.md](docs/tracking-dialect.md)

## Plumb-line declaration (principles revision 1)

Bootstrapped 2026-07-31; this repo was *derived from* a plumb-line audit, so
the declaration codifies what the code already does.

- **Layers (P2):** `crr.cli → crr.adapters → crr.core`, one-way down;
  enforced by `.importlinter` + CI; verified by planted-violation test.
- **Source truth (P1):** `crr.core` — no platform, adapter, or mock logic
  may enter it.
- **Composition root (exception):** `crr/cli.py`.
- **Provenance (P3):** `claude.session_id` + `sid_source`
  (`injected|guessed|verified`) journal → status → dashboard; archive
  `reason` lineage.
- **Non-real data:** test fakes only; production absence is expressed as
  honest nulls (`degraded` source lists, "no journaled sessions").
- **Priors (P5):** `crr/core/config.py` DEFAULTS (versioned;
  `crr config --effective` reports origins).
- **Contracts (P7):** journal · sessions · diagnostics · archive · dirs ·
  pane · chat · changes · upload result · config · service · qr · tray poll,
  and the stores read back
  by later builds (config_overrides, tray queue, tray heartbeat, tab health,
  pins, session ends, dashboard login) · `PAGE_VERSION` ·
  `CONFIG_DEFAULTS_VERSION`. The current number of each is its constant in
  `crr/core/contracts.py` (`crr/core/web.py` and `crr/core/config.py` for the
  last two); this list names them and deliberately quotes no numbers. Each
  version constant in `crr/core/contracts.py` carries a per-version ledger
  comment saying what that bump changed; `tests/test_version_ledger.py` fails on a hole.
  **Dashboard-managed stores** — `exclusions.json`, `settings.json`,
  `bridge_kicks.json`, `pinned_folders.json`, `saved_starts.json` in the state dir — are read back by later crr builds
  and so need the same treatment; see #36.
- **Golden baseline (P9):** adopted (#41) — `tests/test_golden_sessions.py`.
  A frozen, made-up journal and the answer of every live probe
  (`tests/golden/sessions_fixture.json`) go through `JournalStore.scan` and
  `status.assemble_sessions` with the shipped config defaults, and the
  resulting `/api/sessions` payloads must equal
  `tests/golden/sessions_expected.json`. The contracts pin SHAPE; this pins
  VALUE: a moved threshold, context window or badge rule fails the test and
  names the cards that changed. If the change is meant, regenerate with
  `python tests/test_golden_sessions.py --regenerate` and append the line it
  prints to `GOLDEN_PINS`, saying which input moved. A new card state, badge
  value or mapped model needs a fixture card (a test says so). Covers
  `/api/sessions` only: diagnostics, the chat and terminal views and the
  page's own rendering have no baseline.
- **Guards:** `.claude/guards/` branch guard (+ CLI shim; bundled hook
  shipped without one) and pre-commit gate, wired via `.git/hooks/pre-commit`
  (local; re-wire after fresh clone); the gate runs `pytest -q` and
  `lint-imports` as two separate single-command invocations (no shell
  operators — each is `shlex`-split and run on its own).
- **Runtime provenance primitive:** offered and declined — `sid_source` is
  this repo's hand-rolled, contract-validated implementation of P3.
