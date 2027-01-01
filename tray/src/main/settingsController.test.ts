import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import { parseConfig, type ConfigPayload } from './contracts.js';
import type { CrrResult, RestartService } from './crrClient.js';
import {
  SettingsController,
  TOO_OLD,
  type SettingsClient,
  type SettingsDeps,
} from './settingsController.js';
import type { SettingRow, SettingsView } from './settingsView.js';

const fixture = (): ConfigPayload =>
  parseConfig(readFileSync(new URL('./fixtures/config.json', import.meta.url), 'utf8'));
const ok = <T>(value: T, note?: string): CrrResult<T> =>
  note === undefined ? { ok: true, value } : { ok: true, value, note };
const refused = (error: string, exit = 2, mismatch = false): CrrResult<never> => ({
  ok: false,
  error,
  exit,
  mismatch,
});

const RESTART_HINT = 'crr config: run `crr service restart --service web` for this to take effect';

/**
 * A stand-in for crr: it holds a config payload and applies `set` and `unset`
 * to it the way crr would (a set makes the key an override), unless a test
 * scripts a refusal.
 */
function fakeCrr(
  opts: {
    set?: (key: string, value: string) => CrrResult<string> | undefined;
    unset?: (key: string) => CrrResult<string> | undefined;
    restart?: (service: RestartService) => CrrResult<string>;
    repair?: () => CrrResult<string>;
    effective?: () => CrrResult<ConfigPayload> | undefined;
  } = {},
) {
  const config = fixture();
  const calls: string[][] = [];
  const client: SettingsClient = {
    configEffective: async () => {
      calls.push(['effective']);
      return opts.effective?.() ?? ok(structuredClone(config));
    },
    configSet: async (key, value) => {
      calls.push(['set', key, value]);
      const scripted = opts.set?.(key, value);
      if (scripted !== undefined) return scripted;
      const k = config.keys[key];
      k.value = k.type === 'int' || k.type === 'float' ? Number(value) : value;
      k.origin = 'override';
      return ok(`set ${key} = ${value} (takes effect: ${k.apply})`, k.apply === 'live' ? undefined : RESTART_HINT);
    },
    configUnset: async (key) => {
      calls.push(['unset', key]);
      const scripted = opts.unset?.(key);
      if (scripted !== undefined) return scripted;
      const k = config.keys[key];
      k.value = k.default;
      k.origin = 'default';
      return ok(`unset ${key} (takes effect: ${k.apply})`, k.apply === 'live' ? undefined : RESTART_HINT);
    },
    restart: async (service) => {
      calls.push(['restart', service]);
      return opts.restart?.(service) ?? ok(`restarted crr-${service}.service`);
    },
    repair: async () => {
      calls.push(['repair']);
      return opts.repair?.() ?? ok('installed');
    },
  };
  return { client, calls, config };
}

function setup(
  crr: ReturnType<typeof fakeCrr> = fakeCrr(),
  over: Partial<SettingsDeps> = {},
) {
  let changes = 0;
  let applied = 0;
  let clientCalls = 0;
  const deps: SettingsDeps = {
    gate: async () => undefined,
    client: async () => {
      clientCalls += 1;
      return crr.client;
    },
    serviceActive: () => true,
    onChange: () => {
      changes += 1;
    },
    onApplied: () => {
      applied += 1;
    },
    ...over,
  };
  const controller = new SettingsController(deps);
  return {
    controller,
    crr,
    changes: () => changes,
    applied: () => applied,
    clientCalls: () => clientCalls,
  };
}

function row(view: SettingsView, key: string): SettingRow {
  for (const group of view.groups) {
    const found = group.rows.find((r) => r.key === key);
    if (found) return found;
  }
  throw new Error(`no row for ${key}`);
}

const kinds = (view: SettingsView): string[] => view.pending.map((p) => p.kind);

describe('SettingsController: loading', () => {
  it('loads the settings through the gate and shows them', async () => {
    const s = setup();
    expect(s.controller.view().placeholder).toBe('Loading settings…');
    await s.controller.load();
    expect(row(s.controller.view(), 'zombie_strikes').value).toBe('7');
    expect(s.crr.calls).toEqual([['effective']]);
    expect(s.changes()).toBeGreaterThan(0);
  });

  // Never wake WSL: a refused gate means no wsl.exe -d call at all, not even the crr path lookup.
  it('test_settings_load_refused_makes_no_call', async () => {
    const s = setup(fakeCrr(), { gate: async () => 'WSL is stopped' });
    await s.controller.load();
    expect(s.clientCalls()).toBe(0);
    expect(s.crr.calls).toEqual([]);
    expect(s.controller.view().banner).toBe("Settings can't be read right now: WSL is stopped");
  });

  it('a later refused load keeps the rows already read, and says they are not fresh', async () => {
    let refusal: string | undefined;
    const s = setup(fakeCrr(), { gate: async () => refusal });
    await s.controller.load();
    refusal = 'crr holder is holding WSL down — not checking crr';
    await s.controller.load();
    expect(s.crr.calls).toEqual([['effective']]);
    const view = s.controller.view();
    expect(view.banner).toContain('Not refreshed: crr holder is holding WSL down');
    expect(row(view, 'zombie_strikes').value).toBe('7');
  });

  it('a load that is allowed again clears the refusal', async () => {
    let refusal: string | undefined = 'WSL is stopped';
    const s = setup(fakeCrr(), { gate: async () => refusal });
    await s.controller.load();
    refusal = undefined;
    await s.controller.load();
    expect(s.controller.view().banner).toBeUndefined();
  });

  it('reports a missing crr as a failed load', async () => {
    const s = setup(fakeCrr(), { client: async () => ({ error: 'could not locate crr: exit 1' }) });
    await s.controller.load();
    expect(s.controller.view().banner).toBe(
      'Settings could not be read: could not locate crr: exit 1',
    );
  });

  it('a gate or a client that throws is a refusal or an error, never a crash', async () => {
    const gate = setup(fakeCrr(), {
      gate: async () => {
        throw new Error('listing failed');
      },
    });
    await gate.controller.load();
    expect(gate.crr.calls).toEqual([]);
    expect(gate.controller.view().banner).toContain('listing failed');
    const client = setup(fakeCrr(), {
      client: async () => {
        throw new Error('boom');
      },
    });
    await client.controller.load();
    expect(client.controller.view().banner).toBe('Settings could not be read: boom');
  });

  // The tab can be opened before the first poll lands, or while WSL is down:
  // the poll retries the load (still gated) until the settings have been read.
  it('wants a load until one has succeeded', async () => {
    let refusal: string | undefined = 'Checking crr…';
    let fail = true;
    const s = setup(
      fakeCrr({ effective: () => (fail ? refused('exit 3', 3) : undefined) }),
      { gate: async () => refusal },
    );
    expect(s.controller.wantsLoad()).toBe(true);
    await s.controller.load();
    expect(s.controller.wantsLoad()).toBe(true); // refused
    refusal = undefined;
    await s.controller.load();
    expect(s.controller.wantsLoad()).toBe(true); // failed
    fail = false;
    await s.controller.load();
    expect(s.controller.wantsLoad()).toBe(false);
    refusal = 'WSL is stopped';
    await s.controller.load();
    // Refused again, but the rows are on screen: a tab click refreshes them, a poll does not.
    expect(s.controller.wantsLoad()).toBe(false);
    s.controller.forget();
    expect(s.controller.wantsLoad()).toBe(true);
  });

  it('two loads at once share one call', async () => {
    const s = setup();
    await Promise.all([s.controller.load(), s.controller.load()]);
    expect(s.crr.calls).toEqual([['effective']]);
  });

  it('forget() drops everything, including the answer of a load still under way', async () => {
    let release!: () => void;
    const held = new Promise<void>((r) => {
      release = r;
    });
    const crr = fakeCrr();
    const effective = crr.client.configEffective;
    crr.client.configEffective = async () => {
      await held;
      return effective();
    };
    const s = setup(crr);
    const loading = s.controller.load();
    s.controller.forget(); // the user picked another distro
    release();
    await loading;
    expect(s.controller.view().groups).toEqual([]);
    expect(s.controller.knows('zombie_strikes')).toBe(false);
  });
});

describe('SettingsController: saving', () => {
  it('saves through crr, reloads, and marks what the change needs', async () => {
    const s = setup();
    await s.controller.load();
    await s.controller.save('close_grace_seconds', '9');
    expect(s.crr.calls).toEqual([['effective'], ['set', 'close_grace_seconds', '9'], ['effective']]);
    const view = s.controller.view();
    expect(row(view, 'close_grace_seconds')).toMatchObject({ value: '9', origin: 'override' });
    expect(row(view, 'close_grace_seconds').error).toBeUndefined();
    expect(kinds(view)).toEqual(['restart-web']);
    expect(view.notice).toBe(RESTART_HINT);
    expect(view.busy).toBe(false);
  });

  it('a live setting needs nothing afterwards', async () => {
    const s = setup();
    await s.controller.load();
    await s.controller.save('power_poll_seconds', '60');
    const view = s.controller.view();
    expect(row(view, 'power_poll_seconds').value).toBe('60');
    expect(view.pending).toEqual([]);
    expect(view.notice).toBeUndefined();
  });

  it('sends a trimmed number, and a string exactly as typed', async () => {
    const s = setup();
    await s.controller.load();
    await s.controller.save('close_grace_seconds', ' 9 ');
    await s.controller.save('wt_profile', ' My Profile ');
    expect(s.crr.calls.filter((c) => c[0] === 'set')).toEqual([
      ['set', 'close_grace_seconds', '9'],
      ['set', 'wt_profile', ' My Profile '],
    ]);
  });

  // test_rejected_set_shows_crrs_message
  it("shows crr's refusal on the field and changes nothing else", async () => {
    const message = "crr config: config 'dashboard_port' must be between 1024 and 65535, got 80";
    const s = setup(fakeCrr({ set: () => refused(message) }));
    await s.controller.load();
    await s.controller.save('dashboard_port', '80');
    const view = s.controller.view();
    expect(row(view, 'dashboard_port')).toMatchObject({ value: '8377', error: message });
    expect(view.pending).toEqual([]);
    expect(view.notice).toBeUndefined();
    expect(view.banner).toBeUndefined();
    // Sent once, and not reloaded: nothing changed.
    expect(s.crr.calls).toEqual([['effective'], ['set', 'dashboard_port', '80']]);
  });

  it('catches an obvious mistake before anything is sent', async () => {
    const s = setup();
    await s.controller.load();
    await s.controller.save('dashboard_port', 'eighty');
    expect(row(s.controller.view(), 'dashboard_port').error).toBe('Enter a whole number.');
    await s.controller.save('discover_exclude_dirs', 'a, b');
    expect(row(s.controller.view(), 'discover_exclude_dirs').error).toContain('JSON list');
    expect(s.crr.calls).toEqual([['effective']]);
  });

  // test_out_of_range_is_caught_before_crr
  it("catches a number outside crr's published range before anything is sent, and lets an allowed 0 through", async () => {
    const s = setup();
    await s.controller.load();
    await s.controller.save('dashboard_port', '70000');
    expect(row(s.controller.view(), 'dashboard_port').error).toBe('Enter a value from 1 to 65535.');
    await s.controller.save('watchdog_interval_seconds', '0');
    expect(row(s.controller.view(), 'watchdog_interval_seconds').error).toBe(
      'Enter a value from 1 to 2147483.',
    );
    expect(s.crr.calls).toEqual([['effective']]);
    // archive_retention_days: {min: 1, max: 36500, zero_ok: true}.
    await s.controller.save('archive_retention_days', '0');
    expect(s.crr.calls).toEqual([
      ['effective'],
      ['set', 'archive_retention_days', '0'],
      ['effective'],
    ]);
    expect(row(s.controller.view(), 'archive_retention_days')).toMatchObject({ value: '0' });
    expect(row(s.controller.view(), 'archive_retention_days').error).toBeUndefined();
  });

  // test_refused_write_keeps_old_value
  it('a write crr refuses (an unreadable store, exit 1) keeps the old value and says so', async () => {
    const message =
      'crr config: /home/u/.local/state/crr/config_overrides.json cannot be read; fix or remove it before changing settings';
    const s = setup(fakeCrr({ set: () => refused(message, 1), unset: () => refused(message, 1) }));
    await s.controller.load();
    await s.controller.save('close_grace_seconds', '9');
    let view = s.controller.view();
    expect(row(view, 'close_grace_seconds')).toMatchObject({ value: '5', origin: 'default', error: message });
    expect(view.pending).toEqual([]);
    await s.controller.reset('zombie_strikes');
    view = s.controller.view();
    expect(row(view, 'zombie_strikes')).toMatchObject({ value: '7', origin: 'override', error: message });
    expect(view.pending).toEqual([]);
  });

  it('a later successful save clears the old error on that field', async () => {
    let refuse = true;
    const s = setup(fakeCrr({ set: () => (refuse ? refused('crr config: no') : undefined) }));
    await s.controller.load();
    await s.controller.save('close_grace_seconds', '9');
    expect(row(s.controller.view(), 'close_grace_seconds').error).toBe('crr config: no');
    refuse = false;
    await s.controller.save('close_grace_seconds', '9');
    expect(row(s.controller.view(), 'close_grace_seconds').error).toBeUndefined();
  });

  it('saving the value a setting already has needs no restart', async () => {
    const s = setup();
    await s.controller.load();
    await s.controller.save('close_grace_seconds', '5');
    const view = s.controller.view();
    expect(view.pending).toEqual([]);
    expect(view.notice).toBeUndefined();
  });

  it('if the reload after a save fails, the restart is still offered: the change was made', async () => {
    let fail = false;
    const s = setup(fakeCrr({ effective: () => (fail ? refused('exit 3', 3) : undefined) }));
    await s.controller.load();
    fail = true;
    await s.controller.save('close_grace_seconds', '9');
    const view = s.controller.view();
    expect(kinds(view)).toEqual(['restart-web']);
    expect(view.banner).toBe('Settings could not be read: exit 3');
  });

  it('an older crr without config set is told apart from a refusal', async () => {
    const s = setup(fakeCrr({ set: () => refused("invalid choice: 'set'", 2, true) }));
    await s.controller.load();
    await s.controller.save('close_grace_seconds', '9');
    expect(row(s.controller.view(), 'close_grace_seconds').error).toBe(TOO_OLD);
  });

  it('ignores a key crr did not report, a read-only key, and any save before the first load', async () => {
    const s = setup();
    await s.controller.save('close_grace_seconds', '9');
    await s.controller.load();
    await s.controller.save('no_such_key', '1');
    await s.controller.save('context_bytes_per_token', '5'); // fixed
    await s.controller.save('harden_active_hours_start', '9'); // windows-installer
    await s.controller.reset('no_such_key');
    await s.controller.reset('harden_active_hours_start');
    expect(s.crr.calls).toEqual([['effective']]);
    expect(s.controller.knows('close_grace_seconds')).toBe(true);
    expect(s.controller.knows('no_such_key')).toBe(false);
    expect(s.controller.knows('__proto__')).toBe(false);
  });

  it('reports a crr that cannot be found on the field being saved', async () => {
    const crr = fakeCrr();
    let missing = false;
    const s = setup(crr, {
      client: async () => (missing ? { error: 'could not locate crr: exit 1' } : crr.client),
    });
    await s.controller.load();
    missing = true;
    await s.controller.save('close_grace_seconds', '9');
    expect(row(s.controller.view(), 'close_grace_seconds').error).toBe(
      'crr not found: could not locate crr: exit 1',
    );
  });

  it('does one thing at a time: a second change while one is running is ignored', async () => {
    let release!: () => void;
    const held = new Promise<void>((r) => {
      release = r;
    });
    const crr = fakeCrr();
    const set = crr.client.configSet;
    crr.client.configSet = async (key, value) => {
      await held;
      return set(key, value);
    };
    const s = setup(crr);
    await s.controller.load();
    const first = s.controller.save('close_grace_seconds', '9');
    expect(s.controller.view().busy).toBe(true);
    await s.controller.save('notice_seconds', '9');
    await s.controller.reset('zombie_strikes');
    await s.controller.apply('restart-web');
    release();
    await first;
    expect(s.crr.calls.filter((c) => c[0] !== 'effective')).toEqual([
      ['set', 'close_grace_seconds', '9'],
    ]);
    expect(s.controller.view().busy).toBe(false);
  });
});

describe('SettingsController: resetting', () => {
  it('drops the override through crr and marks what that needs', async () => {
    const s = setup();
    await s.controller.load();
    await s.controller.reset('zombie_strikes');
    expect(s.crr.calls).toEqual([['effective'], ['unset', 'zombie_strikes'], ['effective']]);
    const view = s.controller.view();
    expect(row(view, 'zombie_strikes')).toMatchObject({ value: '5', origin: 'default', resettable: false });
    expect(kinds(view)).toEqual(['restart-web']);
  });

  it('ignores a row with nothing to reset', async () => {
    const s = setup();
    await s.controller.load();
    await s.controller.reset('close_grace_seconds'); // default
    await s.controller.reset('dashboard_poll_seconds'); // from config.toml
    expect(s.crr.calls).toEqual([['effective']]);
  });
});

describe('SettingsController: applying', () => {
  async function pendingWeb(crr = fakeCrr(), over: Partial<SettingsDeps> = {}) {
    const s = setup(crr, over);
    await s.controller.load();
    await s.controller.save('close_grace_seconds', '9');
    s.crr.calls.length = 0;
    return s;
  }

  // test_apply_clears_only_on_success
  it('a restart that works clears its button, reloads and asks for a poll', async () => {
    const s = await pendingWeb();
    await s.controller.apply('restart-web');
    expect(s.crr.calls).toEqual([['restart', 'web'], ['effective']]);
    const view = s.controller.view();
    expect(view.pending).toEqual([]);
    expect(view.notice).toBe('restarted crr-web.service');
    expect(s.applied()).toBe(1);
  });

  it("a restart crr refuses stays pending, with crr's message in the banner", async () => {
    const message =
      'crr service restart: NOT restarting crr-web.service — its installed unit predates KillMode=process, so a restart would kill sessions restored from the dashboard. Run `crr systemd --install` (rewrites the units; restarts nothing), then `crr service restart --service web`.';
    const s = await pendingWeb(fakeCrr({ restart: () => refused(message, 1) }));
    await s.controller.apply('restart-web');
    const view = s.controller.view();
    expect(kinds(view)).toEqual(['restart-web']);
    expect(view.banner).toBe(message);
    expect(s.applied()).toBe(1);
    // The next action clears the old refusal.
    await s.controller.save('notice_seconds', '9');
    expect(s.controller.view().banner).toBeUndefined();
  });

  it('keep-awake restarts keep-awake', async () => {
    const s = setup();
    await s.controller.load();
    await s.controller.save('power_block_max_hours', '6');
    expect(kinds(s.controller.view())).toEqual(['restart-awake']);
    await s.controller.apply('restart-awake');
    expect(s.crr.calls.slice(-2)).toEqual([['restart', 'awake'], ['effective']]);
    expect(s.controller.view().pending).toEqual([]);
  });

  it('does not start a service the user stopped: nothing to restart, and it reads the new value when it starts', async () => {
    const s = await pendingWeb(fakeCrr(), { serviceActive: () => false });
    await s.controller.apply('restart-web');
    expect(s.crr.calls.filter((c) => c[0] === 'restart')).toEqual([]);
    const view = s.controller.view();
    expect(view.pending).toEqual([]);
    expect(view.notice).toBe(
      'The dashboard is stopped, so there was nothing to restart. It reads the new settings when it starts.',
    );
  });

  it('restarts when the poll cannot say whether the service is running', async () => {
    const s = await pendingWeb(fakeCrr(), { serviceActive: () => undefined });
    await s.controller.apply('restart-web');
    expect(s.crr.calls[0]).toEqual(['restart', 'web']);
  });

  it('reinstall runs crr systemd --install, then restarts the dashboard, and clears a pending restart too', async () => {
    const s = await pendingWeb();
    await s.controller.save('dashboard_port', '9000');
    expect(kinds(s.controller.view())).toEqual(['reinstall', 'restart-web']);
    s.crr.calls.length = 0;
    await s.controller.apply('reinstall');
    expect(s.crr.calls).toEqual([['repair'], ['restart', 'web'], ['effective']]);
    expect(s.controller.view().pending).toEqual([]);
    expect(s.controller.view().notice).toBe("Reinstalled crr's units and restarted the dashboard.");
  });

  it('a failed reinstall restarts nothing and stays pending', async () => {
    const s = setup(fakeCrr({ repair: () => refused('could not write the units', 1) }));
    await s.controller.load();
    await s.controller.save('dashboard_port', '9000');
    s.crr.calls.length = 0;
    await s.controller.apply('reinstall');
    expect(s.crr.calls.filter((c) => c[0] !== 'effective')).toEqual([['repair']]);
    const view = s.controller.view();
    expect(kinds(view)).toEqual(['reinstall']);
    expect(view.banner).toBe('could not write the units');
  });

  it('a reinstall that worked but whose restart was refused leaves only the restart to do', async () => {
    const s = setup(fakeCrr({ restart: () => refused('crr service restart: systemctl did not answer', 1) }));
    await s.controller.load();
    await s.controller.save('dashboard_port', '9000');
    await s.controller.apply('reinstall');
    const view = s.controller.view();
    expect(kinds(view)).toEqual(['restart-web']);
    expect(view.banner).toBe('crr service restart: systemctl did not answer');
  });

  it('an older crr without service restart says so', async () => {
    const s = await pendingWeb(fakeCrr({ restart: () => refused("invalid choice: 'restart'", 2, true) }));
    await s.controller.apply('restart-web');
    expect(s.controller.view().banner).toBe(TOO_OLD);
    expect(kinds(s.controller.view())).toEqual(['restart-web']);
  });

  it('ignores a kind that is not pending', async () => {
    const s = setup();
    await s.controller.load();
    await s.controller.apply('restart-web');
    await s.controller.apply('reinstall');
    expect(s.crr.calls).toEqual([['effective']]);
    expect(s.applied()).toBe(0);
  });
});
