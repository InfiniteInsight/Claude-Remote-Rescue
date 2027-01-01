# Tray app, part 3: the Logs and Settings tabs

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The tray app gains a Logs tab, a refreshing view of crr's service logs, and a Settings tab. The Settings tab lists every crr setting, grouped and editable. Each setting shows where its value comes from and can be reset to its default. The tab offers the restart or reinstall a change needs. Before it ships, crr learns to refuse out-of-range values (#183).

**Architecture:**
- **crr side (Python).** First, range checks: a `RANGES` table next to `DEFAULTS`, enforced in `check_value` and published in `crr config --effective --json`, which becomes config contract v2. Second, a new `crr service restart --service web|awake` command, guarded the same way `crr service stop` is.
- **Tray side (TypeScript).** The client gains config, log and restart calls. Pure view-models drive two new renderer tabs. Every automatic `wsl.exe -d` call goes through a fresh never-wake gate.

**Tech Stack:** Python 3.11+ stdlib with pytest and import-linter; Electron 32, TypeScript, vitest and esbuild in `tray/`.

**Spec:** `docs/superpowers/specs/2026-11-05-tray-app-design.md`, covering the "Logs" and "Settings" tabs, "Changes to crr" item 3 (apply rules), Constraints, Anti-goals, and suggested-order step 3. Part 2's plan, `docs/superpowers/plans/2026-11-06-tray-app-2-app-shell.md`, describes the app this builds on.

## Global Constraints

All of Part 2's Global Constraints still apply. In particular: argv-only `wsl.exe`, never wake WSL, the Electron security settings, no secrets, and the Qwen licence rule. These are added:

- **crr's rules apply to the crr tasks.** They are one-way layering, zero runtime dependencies, test-first, and versioned contracts (constant, ledger comment, validator, `_assert_contiguous` line, and the AGENTS.md Contracts line). A new judgment-call constant goes in DEFAULTS, bumps `CONFIG_DEFAULTS_VERSION` and gets a ledger entry.
- **crr writes all settings.** The app never writes crr's files. Every change is `crr config set -- KEY VALUE` or `crr config unset KEY`, passed as argv, always with `--` before the key.
- **Never wake WSL.** Loading settings and refreshing logs are automatic, so each such call first takes a fresh `runningDistros()` and a live hold read through the same pure gate pattern as Part 2's `qrGate`. Saving a setting, resetting one, and every restart or apply button are explicit user actions and may boot WSL.
- **A restart never ends conversations.** `crr service restart --service web` refuses when crr-web's loaded `KillMode` isn't `process`, using the same check and message as `crr service stop` and `crr deploy`.
- **Read-only settings.**
  - `windows-installer` keys are read-only in the tray. Each shows the command that re-applies it: `crr harden --apply` for `harden_*` and `crr reachable-at-boot --install` for `boot_*`.
  - `fixed` keys are read-only, and their note says crr doesn't read them from settings.
- **Renderer text** is set with `textContent` only. No `innerHTML`.
- **Commits** use `PYTEST_ADDOPTS="--deselect tests/test_e2e_linux.py::test_register_launch_crash_revive_status_web"` (#176) and `PYTHONPATH=$PWD`, and never `--no-verify`.

## Review Focus

1. **An existing `config.toml` with a value the new ranges refuse.** Today one bad value makes crr ignore the whole file. If range checks follow that rule, a single out-of-range setting would quietly reset all of the owner's settings to defaults. Owned by Task 1: `test_out_of_range_toml_value_drops_only_that_key` and the live-config check in Step 5.
2. **Restarting the dashboard from the Settings tab on an old crr-web unit** must not kill tmux sessions. Owned by Task 2: `test_restart_web_refuses_without_killmode_process`.
3. **The Logs tab left open while WSL shuts down or a hold is set.** No log refresh may wake it. Owned by Task 6: `test_logs_refresh_refused_when_distro_not_running` and `…_when_held`.
4. **A value the user types that crr refuses**, such as a port out of range, a non-integer or bad JSON in a list. crr's own message must show next to the field, and nothing else changes. Owned by Task 5: `test_rejected_set_shows_crrs_message`.
5. **A degraded settings store.** With an unreadable overlay, `settings.json` or `exclusions.json`, the tab shows a banner. crr then refuses writes to that store (exit 1), and the tray shows crr's refusal rather than pretending to save. Owned by Task 4: `test_degraded_payload_shows_banner`, and Task 5: `test_refused_write_keeps_old_value`.

---

### Task 1: crr range checks (#183) and config contract v2

**Files:**
- Modify: `crr/core/config.py`, `crr/core/contracts.py`, `crr/cli.py` (the `crr config --effective --json` payload) and `tests/test_version_ledger.py`, plus `AGENTS.md`, `CHANGELOG.md` and `README.md` as needed.
- Test: `tests/test_config.py`, `tests/test_contracts.py`, `tests/test_cli.py`.

**Interfaces:**
- **Produces:**
  - `config.RANGES: dict[str, tuple[float, float]]`. It holds an inclusive `(min, max)` for every DEFAULTS key whose type is `int` or `float`. A new numeric key fails a coverage test until it has a range.
  - `check_value(key, value)` raises `ConfigError` for a value outside its range, with a message naming the key, the value and the range.
  - The config payload's key fields gain a `range` field: `[min, max]` for numeric keys and `null` otherwise. `contracts.CONFIG_CONTRACT_VERSION = 2`, with a `# v2: …` ledger comment and the validator updated.
  - `CONFIG_DEFAULTS_VERSION` goes to 31, with a ledger entry: "added RANGES".
- **Range rules.** Some values are pinned; the rest come from an audit.
  - **Pinned:**
    - `dashboard_port` (1024, 65535)
    - `interop_timeout_seconds` (1, 120)
    - `logs_default_lines` (1, 10000)
    - `zombie_strikes` (1, 100)
    - `context_tight_fraction` (0, 1)
  - **Everything else:** choose by auditing what each key's reader does.
    - Counts and strikes are ≥ 1.
    - Durations in seconds are ≥ 0 unless 0 breaks the reader, in which case ≥ 1.
    - Fractions are within [0, 1].
    - Maxima are generous: about 100× the default, or a natural limit.
  - Record the reasoning for each key in the report.
- **`config.toml` behaviour change** (Review Focus 1). An out-of-range value in `config.toml` or the overlay drops **only that key**, which falls back to the next layer down. The other keys are kept, and a stderr warning names the key. Type errors keep today's behaviour unless the same change falls out naturally; if it does, apply the same per-key rule and say so in the report.

- [ ] **Step 1: Write the failing tests.**
  - `test_every_numeric_default_has_a_range`: covers all numeric DEFAULTS keys, and each default lies inside its own range.
  - `test_pinned_ranges`.
  - `test_check_value_refuses_out_of_range`: `dashboard_port` 80 and 70000, and `context_tight_fraction` 1.5.
  - `test_out_of_range_toml_value_drops_only_that_key`.
  - `test_config_set_out_of_range_exits_2_with_the_range`.
  - `test_config_payload_v2_has_range`.
  - The ledger tests.
- [ ] **Step 2:** Run them. Expected: they fail.
- [ ] **Step 3: Implement.**
- [ ] **Step 4:** Run the touched test files and `lint-imports`. Expected: they pass.
- [ ] **Step 5: Live-config check.** Run `crr config --effective` against the owner's real config with the worktree code. This is read-only. Expected: no "ignoring" warning, and every origin is the same as before the change.
- [ ] **Step 6: Commit** with `feat: crr refuses out-of-range settings, and publishes the ranges (#183)`. Closes #183.

### Task 2: `crr service restart`

**Files:**
- Modify: `crr/cli.py` (the `service` parser and `_service_action`), `crr/adapters/systemd.py` (`restart_argv`), `crr/core/config.py` (the `restart-web` and `restart-awake` hints that `crr config set` prints), `README.md` and `CHANGELOG.md`.
- Test: `tests/test_cli.py`, `tests/test_systemd.py`.

**Interfaces:**
- **Produces:**
  - `systemd.restart_argv(unit: str) -> list[str]`, which returns `["systemctl", "--user", "restart", unit]`.
  - The command `crr service restart --service web|awake`. `web` maps to `WEB_SERVICE_NAME` and `awake` to `AWAKE_SERVICE_NAME`; reuse `LOG_UNITS`, which maps the same names. Exit codes:
    - **2**, plus the reason: the backend is unsupported, or `--service` is missing or unknown.
    - **1**, plus the pointer to `crr systemd --install`: the units are not installed.
    - **1**, plus the shared `_web_unit_refusal` message: `web` is requested and the loaded KillMode isn't `process` (it is unknown, or anything else). This is checked before any `systemctl` runs.
    - **1**, plus the existing "still in progress" message: systemctl timed out. Any other systemctl failure passes systemctl's stderr through and exits 1.
    - **0**, printing `restarted <unit>`, on success.
  - The `crr config set` hints become `crr service restart --service web` and `crr service restart --service awake`. The `reinstall` hint becomes `crr systemd --install, then crr service restart --service web`. Keep the existing rule that a hint never names a command that would end conversations: if crr-web's loaded KillMode isn't `process`, the web hint says to run `crr systemd --install` first.

- [ ] **Step 1: Write the failing tests.**
  - `test_restart_argv`.
  - `test_restart_web_refuses_without_killmode_process`: a fake KillMode of `control-group` and of unknown. Both give exit 1, and no `systemctl` call happens.
  - `test_restart_web_with_killmode_process_runs_exact_argv`.
  - `test_restart_awake_needs_no_killmode`.
  - `test_restart_unsupported_exits_2`.
  - `test_restart_timeout_says_in_progress`.
  - `test_set_hints_name_service_restart`.
- [ ] **Step 2:** Run them. Expected: they fail.
- [ ] **Step 3: Implement.** Reuse `_service_backend`, the KillMode reader and the timeout handling from start and stop. Don't duplicate them.
- [ ] **Step 4:** Run the tests and `lint-imports`. Expected: they pass.
- [ ] **Step 5: Commit** with `feat: crr service restart, guarded like stop (#161)`.

### Task 3: The tray client learns config, logs and restart

**Files:**
- Modify: `tray/src/main/contracts.ts`, `tray/src/main/crrClient.ts`, and their tests. Add a fixture, `tray/src/main/fixtures/config.json`: crr's config v2 payload from this branch's crr, sanitised.

**Interfaces:**
- **Consumes:** Task 1's config v2 payload, and Task 2's `service restart`.
- **Produces:**
  - `CONFIG_CONTRACT = 2`.
  - `interface ConfigKey { value: unknown; default: unknown; origin: 'default' | 'configured' | 'override'; type: 'bool' | 'int' | 'float' | 'str' | 'list'; apply: 'live' | 'restart-web' | 'restart-awake' | 'reinstall' | 'windows-installer' | 'fixed'; range: [number, number] | null }`.
  - `interface ConfigPayload { contract: 2; defaults_version: number; keys: Record<string, ConfigKey>; degraded: boolean }`.
  - `parseConfig(stdout): ConfigPayload`, with exact keys mirroring `validate_config_payload`.
  - New `CrrClient` methods:
    - `configEffective(): Promise<CrrResult<ConfigPayload>>`, with argv `[crr, 'config', '--effective', '--json']`.
    - `configSet(key: string, value: string): Promise<CrrResult<string>>`, with argv `[crr, 'config', 'set', '--', key, value]`.
    - `configUnset(key: string): Promise<CrrResult<string>>`, with argv `[crr, 'config', 'unset', '--', key]`.
    - `logs(service: 'revive' | 'web' | 'awake', lines: number): Promise<CrrResult<string>>`, with argv `[crr, 'logs', '--service', service, '--lines', String(lines)]`.
    - `restart(service: 'web' | 'awake'): Promise<CrrResult<string>>`, with argv `[crr, 'service', 'restart', '--service', service]`.
  - On `configSet` and `configUnset`, crr's stderr hint, such as "run crr service restart --service web", is kept in `CrrResult` as a separate `note` on success. Extend the ok variant as `{ ok: true; value: T; note?: string }`.
  - A config contract of 1, from an older crr, is a `mismatch`.

- [ ] **Step 1: Write the failing tests.**
  - `test_parse_config_fixture`.
  - `test_config_v1_is_a_mismatch`.
  - `test_client_argv_for_config_logs_restart`. A key or value starting with `-` reaches crr after `--`.
  - `test_set_keeps_crrs_hint_as_note`.
  - `test_refused_set_surfaces_crrs_message`.
- [ ] **Step 2:** Run them. Expected: they fail.
- [ ] **Step 3: Implement.**
- [ ] **Step 4:** Run them. Expected: they pass.
- [ ] **Step 5: Commit** with `feat: the tray client reads settings and logs, and restarts a service (#161)`.

### Task 4: The Settings view-model

**Files:**
- Create: `tray/src/main/settingsView.ts` and `settingsView.test.ts`.

**Interfaces:**
- **Consumes:** `ConfigPayload` (Task 3).
- **Produces:**
  - `type SettingRow = { key: string; label: string; value: string; type: ConfigKey['type']; origin: ConfigKey['origin']; editable: boolean; resettable: boolean; range?: [number, number]; note?: string; error?: string }`.
    - `label` is the key with underscores turned into spaces.
    - `value` is display text: lists as JSON, bools as `on` or `off`.
    - `editable` is false for `windows-installer` and `fixed`.
    - `resettable` is true when `origin === 'override'`.
    - `note` holds the re-apply command for windows-installer keys, or "crr doesn't read this from settings" for fixed keys.
  - `type SettingsView = { groups: Array<{ name: string; rows: SettingRow[] }>; banner?: string; pending: Array<'restart-web' | 'restart-awake' | 'reinstall'> }`.
  - `settingsView(input: { payload?: CrrResult<ConfigPayload>; pending: Set<'restart-web' | 'restart-awake' | 'reinstall'>; errors: Record<string, string> }): SettingsView`.
    - **Grouping** is by the first underscore segment of the key: `dashboard`, `boot`, `harden`, `power`, `remote`, `tunnel` and so on. A group with a single key goes into `other`. Groups are sorted by name, and keys within a group are sorted.
    - **Banner:** a failed load shows crr's error, and `degraded` shows `Some settings files couldn't be read; crr won't save changes to them until they're fixed.`
  - `validateInput(key: ConfigKey, raw: string): string | undefined`. It returns a message for an obvious mistake before anything is sent: a non-number for int or float, a non-integer for int, a value outside the range, or bad JSON or a non-string element for list. crr still validates everything; this only saves a round trip.
  - `pendingFor(apply: ConfigKey['apply']): 'restart-web' | 'restart-awake' | 'reinstall' | undefined`.

- [ ] **Step 1: Write the failing tests.**
  - `test_rows_and_groups_from_fixture`.
  - `test_installer_and_fixed_rows_read_only_with_notes`.
  - `test_reset_only_for_overrides`.
  - `test_degraded_payload_shows_banner`.
  - `test_validate_input_table`, covering int, float, range, bool, list and str.
  - `test_pending_for`.
- [ ] **Step 2:** Run them. Expected: they fail.
- [ ] **Step 3: Implement.**
- [ ] **Step 4:** Run them. Expected: they pass.
- [ ] **Step 5: Commit** with `feat: the Settings tab's view-model (#161)`.

### Task 5: The Settings tab

**Files:**
- Modify: `tray/src/main/main.ts`, `ipc.ts`, `appGates.ts` (a shared fresh gate) and their tests, `tray/src/preload/preload.ts`, and `tray/src/renderer/{index.html, renderer.ts, styles.css}`.

**Interfaces:**
- **Consumes:** Tasks 3 and 4.
- **Produces:**
  - A pure fresh gate, `wslCallGate({ running, distro, held, state, suspended }): boolean`, in `appGates.ts`. It generalises `qrGate`; `qrGate` becomes `wslCallGate` plus its dashboard-active condition. Both are tested.
  - Settings load when the Settings tab opens and after every save, reset or apply, and only through `wslCallGate`. They never load on a timer.
  - New preload methods on `window.crr`:
    - `onSettings(cb)`;
    - `setSetting(key, value)`;
    - `resetSetting(key)`;
    - `applyPending(kind)`.
  - Each IPC handler checks the sender and validates its input: `key` must be a key in the last loaded payload, `value` a string under 10 kB, and `kind` one of the three pending kinds.
  - **Save.** Run `validateInput` first. If it fails, show the message on the field and send nothing. If it passes, run `configSet`.
    - On success: reload the settings and add `pendingFor(apply)` to the pending set.
    - On refusal: show crr's message on that field, and leave the value unchanged.
  - **Reset** runs `configUnset` the same way.
  - **Apply buttons** show only for the kinds that are pending:
    - `Restart dashboard to apply` runs `restart('web')`.
    - `Restart keep-awake to apply` runs `restart('awake')`.
    - `Reinstall and restart to apply` runs `repair()`, which is `crr systemd --install`, then `restart('web')`.
    - On success, clear that kind and call `poller.pollNow()`. The Sessions view already reloads when the dashboard origin changes, for example after a port change.
    - On refusal, for example the KillMode guard, show crr's message in the banner and keep the kind pending.
  - **The renderer** builds inputs by type: a checkbox for bool, a number input with min and max for int and float, a text input for str, and a textarea with JSON for list. It has Save and Reset per row. All text is set with `textContent`.

- [ ] **Step 1: Write the failing tests.**
  - `test_wsl_call_gate_table`, and `qrGate` still passes its old tests.
  - `test_rejected_set_shows_crrs_message`.
  - `test_refused_write_keeps_old_value`.
  - `test_apply_clears_only_on_success`. Drive these three through a small pure controller, `settingsController.ts`, with fake client functions, so they don't need Electron.
- [ ] **Step 2:** Run them. Expected: they fail.
- [ ] **Step 3: Implement.**
- [ ] **Step 4:** Run `npm run typecheck && npx vitest run && npm run build`. Expected: all pass.
- [ ] **Step 5: Commit** with `feat: the tray app's Settings tab (#161)`.

### Task 6: The Logs tab

**Files:**
- Create: `tray/src/main/logsView.ts` and `logsView.test.ts`. Modify: `main.ts`, `ipc.ts`, `preload.ts` and the renderer files.

**Interfaces:**
- **Consumes:** `CrrClient.logs` (Task 3) and `wslCallGate` (Task 5).
- **Produces:**
  - `LOGS_POLL_MS = 3_000` and `LOGS_LINES = 200`.
  - `LOG_SERVICES = [{ id: 'revive', label: 'Watchdog' }, { id: 'web', label: 'Dashboard' }, { id: 'awake', label: 'Keep-awake' }]`. This mapping is Part 1's ruling R4.
  - `logsRefreshAllowed(input: { tabVisible: boolean; windowVisible: boolean; paused: boolean; gate: boolean }): boolean`.
  - **Ruling: refresh, don't follow.** While the Logs tab is visible, the window is shown and the user hasn't paused it, `crr logs --service <s> --lines 200` runs every 3 s after the previous refresh finishes, and replaces the text. There is no `--follow` child process, so nothing can be orphaned inside WSL. Each refresh takes the fresh `wslCallGate`.
  - **The renderer:** a service picker, a Pause/Resume button, and a `<pre>` filled via `textContent`. It sticks to the bottom unless the user has scrolled up. When a refresh is refused or fails, it shows the poll's status line in place of the text.

- [ ] **Step 1: Write the failing tests.**
  - `test_logs_refresh_allowed_table`.
  - `test_logs_refresh_refused_when_distro_not_running`.
  - `test_logs_refresh_refused_when_held`.
  - `test_logs_refreshes_never_overlap`.
  - `test_switching_service_refreshes_once`.
  - Put the timing in a pure `logsController.ts` with fake timers and a fake client, as Task 5 does.
- [ ] **Step 2:** Run them. Expected: they fail.
- [ ] **Step 3: Implement.**
- [ ] **Step 4:** Run `npm run typecheck && npx vitest run && npm run build`. Expected: all pass.
- [ ] **Step 5: Commit** with `feat: the tray app's Logs tab (#161)`.

### Task 7: The checklist, the build, and the whole-branch check

**Files:**
- Modify: `tray/OPERATOR-VERIFY.md` and `tray/README.md`.

- [ ] **Step 1: Add checks to `OPERATOR-VERIFY.md`.**
  - **Settings:**
    - Change a live setting and confirm the change.
    - Change a restart-web setting, then click Restart dashboard. Confirm with `tmux ls` before and after that the sessions survive.
    - Change `dashboard_port`, click Reinstall and restart, and confirm the Sessions tab follows the new port. Then change it back.
    - Reset an override.
    - Type an out-of-range value and see the message.
    - Confirm windows-installer rows are read-only and show their command.
  - **Logs:** confirm all three services show, Pause holds the text, and switching service works.
  - **Never wake:** with the Logs tab open, run `wsl --shutdown`. ⚠ This ends every WSL session. Expect no wake.
- [ ] **Step 2: Build.** Run `WINEPREFIX=<fresh dir> WINEDEBUG=-all xvfb-run -a npm run package:win`. Expected: `release/win-unpacked/CRR.exe`.
- [ ] **Step 3: Whole-branch check.** Run the tray typecheck, tests and build; the Python suite with the #176 deselect; and `lint-imports`. Expected: all green.
- [ ] **Step 4: Commit** with `docs: operator checks for the Logs and Settings tabs (#161)`.

---

## As built

Where the build differs from the plan above, and why.

- **Task 1 (range checks, #183) was done separately, and its `range` is not
  the `[min, max]` list written above.** crr serves config contract **v2**
  with `"range": {"min": …, "max": …, "zero_ok": …}` for a numeric setting and
  `null` for the rest: a value is accepted when `min <= value <= max`, or when
  it is exactly 0 and `zero_ok` is true (`Bounds` in `crr/core/config.py`).
  The tray reads that shape, checks it as `crr/core/contracts.py` does, and
  uses it to catch an out-of-range number before asking crr ("Enter a value
  from 1 to 36500, or 0."). It still reads contract v1 (a crr from before the
  range checks, no `range`): there it has no range to show and crr's refusal
  under the field is the only check.
- **`reinstall` is not one thing.** crr marks the `wsl_repair_*` keys
  `reinstall`, but they are applied by `crr wsl-repair --install`, not `crr
  systemd --install`. The tab offers no button for those; crr's own note after
  the save says what to run.
- **Whole messages.** The tray's status line shortens an error to one 90
  character line. A refusal from `config set`, `config unset` or `service
  restart` is kept whole instead (`fullError`), because it says what to run.
- **The reload after an explicit action is not gated.** `load()` (the tab was
  opened) goes through the fresh never-wake gate. The reload that follows a
  Save, Reset or apply is part of that explicit action: crr answered a moment
  earlier, so it wakes nothing, and gating it would show a stale value under a
  hold.
- **A refused or failed load retries.** A Settings tab opened before the first
  poll, or while WSL is down, loads by itself once a poll says it can (still
  through the gate). Once loaded it never reloads on a timer.
- **A restart button never starts a stopped service.** `systemctl restart`
  starts a stopped unit. If the latest poll says the service is stopped, the
  tab restarts nothing and says the service reads the new value when it
  starts.
- **Pending only for a real change.** Saving the value a setting already has
  offers no restart.
- **`freshWslGate`** is the one function that takes the fresh readings (state
  first, then the listing, then the hold) for the phone link, the log refresh
  and the settings load. This also gives the phone link's gate order the test
  that #188 asked for.
- **Task 7 Step 2 (the Windows package build) was not run** where this was
  built: no wine. The typecheck, unit tests and esbuild bundle were.
