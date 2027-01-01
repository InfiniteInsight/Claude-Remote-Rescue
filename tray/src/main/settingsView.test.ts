import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import {
  parseConfig,
  type ConfigKey,
  type ConfigPayload,
  type ConfigRange,
} from './contracts.js';
import type { CrrResult } from './crrClient.js';
import {
  DEGRADED_BANNER,
  PENDING_LABELS,
  displayValue,
  pendingFor,
  settingsView,
  validateInput,
  type PendingKind,
  type SettingRow,
  type SettingsViewInput,
} from './settingsView.js';

const payload = (): ConfigPayload =>
  parseConfig(readFileSync(new URL('./fixtures/config.json', import.meta.url), 'utf8'));
const payloadV1 = (): ConfigPayload =>
  parseConfig(readFileSync(new URL('./fixtures/config-v1.json', import.meta.url), 'utf8'));
const ok = (value: ConfigPayload): CrrResult<ConfigPayload> => ({ ok: true, value });

function view(over: Partial<SettingsViewInput> = {}) {
  return settingsView({ payload: ok(payload()), pending: new Set(), errors: {}, ...over });
}

function row(v: ReturnType<typeof settingsView>, key: string): SettingRow {
  for (const group of v.groups) {
    const found = group.rows.find((r) => r.key === key);
    if (found) return found;
  }
  throw new Error(`no row for ${key}`);
}

describe('settingsView', () => {
  // test_rows_and_groups_from_fixture
  it('lists every setting crr reports, once', () => {
    const v = view();
    const keys = v.groups.flatMap((g) => g.rows.map((r) => r.key));
    expect(keys.slice().sort()).toEqual(Object.keys(payload().keys).sort());
    expect(new Set(keys).size).toBe(keys.length);
  });

  it('groups by the first word of the key, sorted, with single keys under "other" at the end', () => {
    const v = view();
    const names = v.groups.map((g) => g.name);
    expect(names.at(-1)).toBe('other');
    expect(names.slice(0, -1)).toEqual(names.slice(0, -1).slice().sort());
    expect(names).toContain('dashboard');
    expect(names).toContain('power');
    const dashboard = v.groups.find((g) => g.name === 'dashboard');
    expect(dashboard?.rows.map((r) => r.key)).toEqual([
      'dashboard_poll_seconds',
      'dashboard_port',
      'dashboard_session_hours',
    ]);
    // `terminal` has no second key beside it, and `zombie_strikes` is the only zombie_ key.
    const other = v.groups.find((g) => g.name === 'other')?.rows.map((r) => r.key) ?? [];
    expect(other).toContain('terminal');
    expect(other).toContain('zombie_strikes');
    expect(other).toEqual(other.slice().sort());
    for (const g of v.groups) {
      if (g.name !== 'other') expect(g.rows.length, g.name).toBeGreaterThan(1);
    }
  });

  it('shows each value as the text the user would type', () => {
    const v = view();
    expect(row(v, 'zombie_strikes')).toMatchObject({
      label: 'zombie strikes',
      value: '7',
      defaultValue: '5',
      type: 'int',
      origin: 'override',
    });
    expect(row(v, 'remote_control').value).toBe('on');
    expect(row(v, 'discover_exclude_dirs').value).toBe('[".claude-mem","node_modules"]');
    expect(row(v, 'wt_profile').value).toBe('');
    expect(row(v, 'context_tight_fraction').value).toBe('0.7');
  });

  // test_installer_and_fixed_rows_read_only_with_notes
  it('windows-installer settings are read-only and name the command that applies them', () => {
    const v = view();
    const harden = row(v, 'harden_active_hours_start');
    expect(harden.editable).toBe(false);
    expect(harden.note).toContain('crr harden --apply');
    const boot = row(v, 'boot_holder_rearm_minutes');
    expect(boot.editable).toBe(false);
    expect(boot.note).toContain('crr reachable-at-boot --install');
    // A harden_ or boot_ prefix alone does not make a key an installer key.
    expect(row(v, 'harden_restart_lookback_days').editable).toBe(true);
    expect(row(v, 'boot_headless_window_seconds').editable).toBe(true);
  });

  it("fixed settings are read-only and say crr doesn't read them", () => {
    const fixed = row(view(), 'context_bytes_per_token');
    expect(fixed.editable).toBe(false);
    expect(fixed.resettable).toBe(false);
    expect(fixed.note).toBe("Read-only: crr doesn't read this from settings.");
  });

  it('says what a change will need, before the user makes it', () => {
    const v = view();
    expect(row(v, 'power_block').note).toBeUndefined(); // live
    expect(row(v, 'zombie_strikes').note).toBe('A change needs a dashboard restart.');
    expect(row(v, 'power_block_max_hours').note).toBe('A change needs a keep-awake restart.');
    expect(row(v, 'dashboard_port').note).toBe("A change needs crr's units reinstalled.");
    // The wsl-repair units are root's: only crr's own installer can rewrite them.
    expect(row(v, 'wsl_repair_interval_seconds').note).toContain('crr wsl-repair --install');
  });

  // test_reset_only_for_overrides
  it('offers Reset only for a value changed through crr (an override)', () => {
    const v = view();
    expect(row(v, 'zombie_strikes').resettable).toBe(true); // override
    expect(row(v, 'dashboard_poll_seconds').resettable).toBe(false); // from config.toml
    expect(row(v, 'dashboard_port').resettable).toBe(false); // default
  });

  it('never offers Reset on a read-only row, even if it is overridden', () => {
    const p = payload();
    p.keys.boot_holder_rearm_minutes.origin = 'override';
    expect(row(view({ payload: ok(p) }), 'boot_holder_rearm_minutes').resettable).toBe(false);
  });

  // test_degraded_payload_shows_banner
  it('says when a settings file could not be read', () => {
    const p = payload();
    p.degraded = true;
    const v = view({ payload: ok(p) });
    expect(v.banner).toBe(DEGRADED_BANNER);
    expect(DEGRADED_BANNER).toBe(
      "Some settings files couldn't be read; crr won't save changes to them until they're fixed.",
    );
    expect(v.groups.length).toBeGreaterThan(0);
    expect(view().banner).toBeUndefined();
  });

  it("a failed load shows crr's error and no rows", () => {
    const v = view({ payload: { ok: false, error: 'exit 3', exit: 3, mismatch: false } });
    expect(v.banner).toBe('Settings could not be read: exit 3');
    expect(v.groups).toEqual([]);
    expect(v.placeholder).toBeUndefined();
  });

  it('a contract mismatch says to update, not the raw parser message', () => {
    const v = view({
      payload: { ok: false, error: "config 'contract' is 3", exit: 0, mismatch: true },
    });
    expect(v.banner).toBe(
      'This crr and this tray app disagree about the settings format — update crr or the tray app.',
    );
  });

  it('before the first load there is a placeholder and no banner', () => {
    const v = view({ payload: undefined });
    expect(v).toMatchObject({ groups: [], placeholder: 'Loading settings…' });
    expect(v.banner).toBeUndefined();
  });

  it('a load refused so as not to wake WSL says why, and keeps the rows it last read', () => {
    const never = view({ payload: undefined, blocked: 'WSL is stopped' });
    expect(never.banner).toBe("Settings can't be read right now: WSL is stopped");
    expect(never.placeholder).toBeUndefined();
    const stale = view({ blocked: 'WSL is stopped' });
    expect(stale.banner).toBe('Not refreshed: WSL is stopped. These are the settings as last read.');
    expect(stale.groups.length).toBeGreaterThan(0);
  });

  it("a refused apply's message outranks everything else in the banner", () => {
    const p = payload();
    p.degraded = true;
    const v = view({ payload: ok(p), applyError: 'crr service restart: NOT restarting', blocked: 'x' });
    expect(v.banner).toBe('crr service restart: NOT restarting');
  });

  it("puts crr's refusal on the row it is about", () => {
    const v = view({ errors: { dashboard_port: "crr config: config 'dashboard_port' must be int" } });
    expect(row(v, 'dashboard_port').error).toBe("crr config: config 'dashboard_port' must be int");
    expect(row(v, 'zombie_strikes').error).toBeUndefined();
  });

  it('lists the apply buttons for what is pending, in a fixed order', () => {
    const pending = new Set<PendingKind>(['restart-awake', 'restart-web', 'reinstall']);
    expect(view({ pending }).pending).toEqual([
      { kind: 'reinstall', label: 'Reinstall and restart to apply' },
      { kind: 'restart-web', label: 'Restart dashboard to apply' },
      { kind: 'restart-awake', label: 'Restart keep-awake to apply' },
    ]);
    expect(view().pending).toEqual([]);
    expect(PENDING_LABELS['restart-web']).toBe('Restart dashboard to apply');
  });

  it('carries the notice and the busy flag through', () => {
    expect(view({ notice: 'restarted crr-web.service', busy: true })).toMatchObject({
      notice: 'restarted crr-web.service',
      busy: true,
    });
    expect(view().busy).toBe(false);
    expect(view().notice).toBeUndefined();
  });

  it("carries crr's range onto a numeric row, and leaves it off the rest", () => {
    const v = view();
    expect(row(v, 'dashboard_port').range).toEqual({ min: 1, max: 65535, zero_ok: false });
    expect(row(v, 'archive_retention_days').range).toEqual({
      min: 1,
      max: 36500,
      zero_ok: true,
    });
    expect('range' in row(v, 'terminal')).toBe(false);
    expect('range' in row(v, 'remote_control')).toBe(false);
  });

  it('has no range on any row from a crr that serves contract 1', () => {
    const v = view({ payload: ok(payloadV1()) });
    expect('range' in row(v, 'dashboard_port')).toBe(false);
    expect(row(v, 'dashboard_port').editable).toBe(true);
  });
});

describe('displayValue', () => {
  it('formats by type', () => {
    expect(displayValue(true, 'bool')).toBe('on');
    expect(displayValue(false, 'bool')).toBe('off');
    expect(displayValue(8377, 'int')).toBe('8377');
    expect(displayValue(1, 'float')).toBe('1');
    expect(displayValue('auto', 'str')).toBe('auto');
    expect(displayValue(['a', 'b'], 'list')).toBe('["a","b"]');
    expect(displayValue([], 'list')).toBe('[]');
  });
});

describe('validateInput', () => {
  const key = (type: ConfigKey['type'], range?: ConfigRange): ConfigKey => ({
    value: null,
    default: null,
    origin: 'default',
    type,
    apply: 'live',
    ...(range ? { range } : {}),
  });

  // test_validate_input_table
  it.each([
    ['int', '5', undefined],
    ['int', ' 5 ', undefined],
    ['int', '-3', undefined],
    ['int', '', 'Enter a whole number.'],
    ['int', 'abc', 'Enter a whole number.'],
    ['int', '5.5', 'Enter a whole number.'],
    ['int', '5.0', 'Enter a whole number.'],
    ['int', '1e3', 'Enter a whole number.'],
    ['float', '0.7', undefined],
    ['float', '1', undefined],
    ['float', '-2.5', undefined],
    ['float', '', 'Enter a number.'],
    ['float', 'abc', 'Enter a number.'],
    ['float', 'NaN', 'Enter a number.'],
    ['float', 'Infinity', 'Enter a number.'],
    ['bool', 'on', undefined],
    ['bool', 'off', undefined],
    ['bool', 'True', undefined],
    ['bool', 'maybe', 'Choose on or off.'],
    ['str', '', undefined],
    ['str', 'anything at all', undefined],
    ['list', '[]', undefined],
    ['list', '["a", "b"]', undefined],
    ['list', 'a, b', 'Enter a JSON list of strings, like ["a", "b"].'],
    ['list', '{"a": 1}', 'Enter a JSON list of strings, like ["a", "b"].'],
    ['list', '["a", 1]', 'Enter a JSON list of strings, like ["a", "b"].'],
    ['list', '"a"', 'Enter a JSON list of strings, like ["a", "b"].'],
  ] as const)('%s %j', (type, raw, want) => {
    expect(validateInput(key(type), raw)).toBe(want);
  });

  // test_validate_input_range
  it('checks a numeric value against the range crr publishes', () => {
    const port = key('int', { min: 1024, max: 65535, zero_ok: false });
    expect(validateInput(port, '8377')).toBeUndefined();
    expect(validateInput(port, '1024')).toBeUndefined();
    expect(validateInput(port, '65535')).toBeUndefined();
    expect(validateInput(port, '80')).toBe('Enter a value from 1024 to 65535.');
    expect(validateInput(port, '70000')).toBe('Enter a value from 1024 to 65535.');
    expect(validateInput(port, '0')).toBe('Enter a value from 1024 to 65535.');
    expect(validateInput(port, '-1')).toBe('Enter a value from 1024 to 65535.');
    const fraction = key('float', { min: 0.01, max: 100, zero_ok: false });
    expect(validateInput(fraction, '100.5')).toBe('Enter a value from 0.01 to 100.');
    expect(validateInput(fraction, '0.001')).toBe('Enter a value from 0.01 to 100.');
    expect(validateInput(fraction, '0')).toBe('Enter a value from 0.01 to 100.');
    expect(validateInput(fraction, '0.5')).toBeUndefined();
  });

  // test_validate_input_zero_ok
  it('lets 0 through when the range says 0 is allowed, and says so in the message', () => {
    const days = key('int', { min: 1, max: 36500, zero_ok: true });
    expect(validateInput(days, '0')).toBeUndefined();
    expect(validateInput(days, '1')).toBeUndefined();
    expect(validateInput(days, '36500')).toBeUndefined();
    expect(validateInput(days, '36501')).toBe('Enter a value from 1 to 36500, or 0.');
    expect(validateInput(days, '-1')).toBe('Enter a value from 1 to 36500, or 0.');
    const settle = key('float', { min: 0.01, max: 2147483, zero_ok: true });
    expect(validateInput(settle, '0')).toBeUndefined();
    expect(validateInput(settle, '0.0')).toBeUndefined();
    expect(validateInput(settle, '0.005')).toBe('Enter a value from 0.01 to 2147483, or 0.');
  });

  it('leaves the range to crr when none is published (contract 1)', () => {
    expect(validateInput(key('int'), '70000')).toBeUndefined();
    expect(validateInput({ ...key('int'), range: null }, '70000')).toBeUndefined();
  });

  it('agrees with the real ranges in crr\'s own output', () => {
    const keys = payload().keys;
    expect(validateInput(keys.archive_retention_days, '0')).toBeUndefined();
    expect(validateInput(keys.watchdog_interval_seconds, '0')).toBe(
      'Enter a value from 1 to 2147483.',
    );
    expect(validateInput(keys.watchdog_interval_seconds, '2147484')).toBe(
      'Enter a value from 1 to 2147483.',
    );
    expect(validateInput(keys.dashboard_port, '65536')).toBe('Enter a value from 1 to 65535.');
  });
});

describe('pendingFor', () => {
  // test_pending_for
  it('maps an apply rule to the button that applies it', () => {
    expect(pendingFor('power_block', 'live')).toBeUndefined();
    expect(pendingFor('zombie_strikes', 'restart-web')).toBe('restart-web');
    expect(pendingFor('power_block_max_hours', 'restart-awake')).toBe('restart-awake');
    expect(pendingFor('dashboard_port', 'reinstall')).toBe('reinstall');
    expect(pendingFor('watchdog_interval_seconds', 'reinstall')).toBe('reinstall');
    expect(pendingFor('harden_active_hours_start', 'windows-installer')).toBeUndefined();
    expect(pendingFor('context_bytes_per_token', 'fixed')).toBeUndefined();
  });

  it('offers no button for the wsl-repair keys: crr systemd --install does not rewrite those units', () => {
    expect(pendingFor('wsl_repair_interval_seconds', 'reinstall')).toBeUndefined();
    expect(pendingFor('wsl_repair_run_timeout_seconds', 'reinstall')).toBeUndefined();
  });
});
