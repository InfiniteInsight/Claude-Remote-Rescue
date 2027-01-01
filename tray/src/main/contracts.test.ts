import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import {
  ContractError,
  claimedRequestIds,
  parseConfig,
  parseQr,
  parseServiceStatus,
  parseSessionCounts,
  parseTrayPoll,
} from './contracts';

const fixture = (name: string): string =>
  readFileSync(new URL(`./fixtures/${name}.json`, import.meta.url), 'utf8');
const edited = (name: string, edit: (o: any) => void): string => {
  const o = JSON.parse(fixture(name));
  edit(o);
  return JSON.stringify(o);
};

describe('parseServiceStatus', () => {
  it('test_parse_service_status_fixture', () => {
    const s = parseServiceStatus(fixture('service'));
    expect(s.state).toBe('running');
    expect(s.services.map((u) => u.name)).toEqual([
      'watchdog',
      'dashboard',
      'keep-awake',
    ]);
    expect(s.dashboard_url).toBe('http://127.0.0.1:8377/');
  });

  it('rejects another contract version', () => {
    expect(() =>
      parseServiceStatus(edited('service', (o) => (o.contract = 2))),
    ).toThrow(ContractError);
  });

  it('rejects a boolean contract, as crr does', () => {
    expect(() =>
      parseServiceStatus(edited('service', (o) => (o.contract = true))),
    ).toThrow(ContractError);
  });

  it('rejects missing and unknown keys', () => {
    expect(() =>
      parseServiceStatus(edited('service', (o) => delete o.reason)),
    ).toThrow(/missing/);
    expect(() =>
      parseServiceStatus(edited('service', (o) => (o.extra = 1))),
    ).toThrow(/unknown/);
    expect(() =>
      parseServiceStatus(
        edited('service', (o) => (o.services[0].extra = 1)),
      ),
    ).toThrow(ContractError);
  });

  it('rejects bad enums and types', () => {
    expect(() =>
      parseServiceStatus(edited('service', (o) => (o.state = 'weird'))),
    ).toThrow(ContractError);
    expect(() =>
      parseServiceStatus(edited('service', (o) => (o.backend = 'launchd'))),
    ).toThrow(ContractError);
    expect(() =>
      parseServiceStatus(edited('service', (o) => (o.dashboard_login = 1))),
    ).toThrow(ContractError);
    expect(() =>
      parseServiceStatus(edited('service', (o) => (o.services = {}))),
    ).toThrow(ContractError);
    expect(() =>
      parseServiceStatus(
        edited('service', (o) => (o.services[1].active = 'yes')),
      ),
    ).toThrow(ContractError);
    expect(() =>
      parseServiceStatus(edited('service', (o) => (o.services[1] = null))),
    ).toThrow(ContractError);
  });

  it('rejects non-JSON and non-objects with a ContractError', () => {
    expect(() => parseServiceStatus('Traceback (most recent call last)')).toThrow(
      ContractError,
    );
    expect(() => parseServiceStatus('[]')).toThrow(ContractError);
    expect(() => parseServiceStatus('null')).toThrow(ContractError);
    expect(() => parseServiceStatus('')).toThrow(ContractError);
  });
});

describe('parseQr', () => {
  it('parses the fixture', () => {
    const q = parseQr(fixture('qr'));
    expect(q.provider).toBe('tailscale');
    expect(q.url).toBe('https://example-host.tailnet.ts.net/');
    expect(q.loopback_url).toBe('http://127.0.0.1:8377/');
  });

  it('accepts null provider, url and hint', () => {
    const q = parseQr(
      edited('qr', (o) => {
        o.provider = null;
        o.url = null;
        o.hint = null;
      }),
    );
    expect(q.url).toBeNull();
  });

  it('rejects wrong contract, keys and types', () => {
    expect(() => parseQr(edited('qr', (o) => (o.contract = 2)))).toThrow(
      ContractError,
    );
    expect(() => parseQr(edited('qr', (o) => delete o.hint))).toThrow(
      ContractError,
    );
    expect(() => parseQr(edited('qr', (o) => (o.extra = 1)))).toThrow(
      ContractError,
    );
    expect(() => parseQr(edited('qr', (o) => (o.url = 5)))).toThrow(
      ContractError,
    );
    expect(() => parseQr(edited('qr', (o) => (o.loopback_url = null)))).toThrow(
      ContractError,
    );
    expect(() => parseQr(edited('qr', (o) => (o.degraded = 'no')))).toThrow(
      ContractError,
    );
    expect(() => parseQr('not json')).toThrow(ContractError);
  });
});

describe('parseSessionCounts', () => {
  it('test_session_counts', () => {
    const fx = JSON.parse(fixture('status'));
    const count = (st: string) =>
      fx.sessions.filter((s: any) => s.state === st).length;
    const c = parseSessionCounts(fixture('status'));
    expect(c).toEqual({
      total: fx.sessions.length,
      live: count('live'),
      parked: count('parked'),
      crashed: 0,
      ghost: 0,
      attention: 0,
    });
    const elsewhere = parseSessionCounts(
      edited('status', (o) => (o.sessions[0].running_elsewhere = true)),
    );
    expect(elsewhere.attention).toBe(1);
  });

  it('counts crashed, ghost and conflict', () => {
    const c = parseSessionCounts(
      edited('status', (o) => {
        o.sessions[0].state = 'crashed';
        o.sessions[1].state = 'ghost';
        o.sessions[2].conflict = true;
      }),
    );
    expect(c.crashed).toBe(1);
    expect(c.ghost).toBe(1);
    expect(c.attention).toBe(2);
  });

  it('test_future_sessions_contract_with_extra_fields_parses', () => {
    const base = parseSessionCounts(fixture('status'));
    const c = parseSessionCounts(
      edited('status', (o) => {
        o.contract = 25;
        o.new_thing = { a: 1 };
        o.sessions[0].title = 'x';
      }),
    );
    expect(c).toEqual(base);
  });

  it('test_unknown_session_state_counts_in_total_only', () => {
    const base = parseSessionCounts(fixture('status'));
    const c = parseSessionCounts(
      edited('status', (o) => {
        o.sessions[0].state = 'hibernating';
        o.sessions[0].conflict = true;
      }),
    );
    expect(c.total).toBe(base.total);
    const named = (x: typeof c) => x.live + x.parked + x.crashed + x.ghost;
    expect(named(c)).toBe(named(base) - 1);
    expect(c.attention).toBe(1);
  });

  it('rejects an old or malformed payload', () => {
    expect(() =>
      parseSessionCounts(edited('status', (o) => (o.contract = 18))),
    ).toThrow(ContractError);
    expect(() =>
      parseSessionCounts(edited('status', (o) => (o.contract = 19.5))),
    ).toThrow(ContractError);
    expect(() =>
      parseSessionCounts(edited('status', (o) => (o.contract = true))),
    ).toThrow(ContractError);
    expect(() =>
      parseSessionCounts(edited('status', (o) => (o.sessions = {}))),
    ).toThrow(ContractError);
    expect(() =>
      parseSessionCounts(edited('status', (o) => (o.sessions[0].state = 5))),
    ).toThrow(ContractError);
    expect(() =>
      parseSessionCounts(
        edited('status', (o) => (o.sessions[0].conflict = 'no')),
      ),
    ).toThrow(ContractError);
    expect(() =>
      parseSessionCounts(
        edited('status', (o) => delete o.sessions[0].running_elsewhere),
      ),
    ).toThrow(ContractError);
    expect(() =>
      parseSessionCounts(edited('status', (o) => (o.sessions[0] = 3))),
    ).toThrow(ContractError);
    expect(() => parseSessionCounts('')).toThrow(ContractError);
  });
});

describe('parseConfig', () => {
  // test_parse_config_fixture
  it('reads crr config --effective --json as crr prints it (contract 2)', () => {
    const c = parseConfig(fixture('config'));
    expect(c.contract).toBe(2);
    expect(c.degraded).toBe(false);
    expect(c.keys.zombie_strikes).toEqual({
      value: 7,
      default: 5,
      origin: 'override',
      type: 'int',
      apply: 'restart-web',
      range: { min: 1, max: 2147483647, zero_ok: false },
    });
    expect(c.keys.dashboard_poll_seconds.origin).toBe('configured');
    expect(c.keys.discover_exclude_dirs.value).toEqual(['.claude-mem', 'node_modules']);
    expect(c.keys.dashboard_port.apply).toBe('reinstall');
  });

  // test_config_ranges_as_crr_serves_them: the fixture is crr's own output, untouched.
  it('reads the range crr serves: {min, max, zero_ok} for a number, null for the rest', () => {
    const c = parseConfig(fixture('config'));
    expect(c.keys.archive_retention_days.range).toEqual({ min: 1, max: 36500, zero_ok: true });
    expect(c.keys.watchdog_interval_seconds.range).toEqual({
      min: 1,
      max: 2147483,
      zero_ok: false,
    });
    expect(c.keys.context_tight_fraction.range).toEqual({ min: 0.01, max: 100, zero_ok: false });
    expect(c.keys.tunnel_provider.range).toBeNull();
    expect(c.keys.remote_control.range).toBeNull();
    expect(c.keys.discover_exclude_dirs.range).toBeNull();
    for (const [name, k] of Object.entries(c.keys)) {
      const numeric = k.type === 'int' || k.type === 'float';
      expect(k.range === null, name).toBe(!numeric);
    }
  });

  it('rejects a contract version it does not know', () => {
    expect(() => parseConfig(edited('config', (o) => (o.contract = 3)))).toThrow(ContractError);
    expect(() => parseConfig(edited('config', (o) => (o.contract = 0)))).toThrow(ContractError);
    expect(() => parseConfig(edited('config', (o) => (o.contract = true)))).toThrow(ContractError);
  });

  it('rejects missing and unknown keys, top level and per setting', () => {
    expect(() => parseConfig(edited('config', (o) => delete o.degraded))).toThrow(/missing/);
    expect(() => parseConfig(edited('config', (o) => (o.extra = 1)))).toThrow(/unknown/);
    expect(() =>
      parseConfig(edited('config', (o) => delete o.keys.zombie_strikes.apply)),
    ).toThrow(/missing/);
    expect(() =>
      parseConfig(edited('config', (o) => (o.keys.zombie_strikes.extra = 1))),
    ).toThrow(/unknown/);
  });

  it('rejects bad enums and types', () => {
    const bad: Array<(o: any) => void> = [
      (o) => (o.keys.zombie_strikes.origin = 'guessed'),
      (o) => (o.keys.zombie_strikes.type = 'dict'),
      (o) => (o.keys.zombie_strikes.apply = 'reboot'),
      (o) => (o.degraded = 'no'),
      (o) => (o.defaults_version = '32'),
      (o) => (o.keys = []),
      (o) => (o.keys.zombie_strikes = 7),
    ];
    for (const edit of bad) {
      expect(() => parseConfig(edited('config', edit))).toThrow(ContractError);
    }
  });

  it("requires each value and default to have the key's declared type, as crr does", () => {
    const bad: Array<(o: any) => void> = [
      (o) => (o.keys.zombie_strikes.value = '7'),
      (o) => (o.keys.zombie_strikes.value = 7.5),
      (o) => (o.keys.zombie_strikes.default = true),
      (o) => (o.keys.remote_control.value = 1),
      (o) => (o.keys.context_tight_fraction.value = '0.7'),
      (o) => (o.keys.terminal.value = null),
      (o) => (o.keys.discover_exclude_dirs.value = 'a'),
      (o) => (o.keys.discover_exclude_dirs.value = ['a', 1]),
    ];
    for (const edit of bad) {
      expect(() => parseConfig(edited('config', edit))).toThrow(ContractError);
    }
    // A float key may hold a whole number: crr prints 1.0, which JSON reads as 1.
    expect(
      parseConfig(edited('config', (o) => (o.keys.context_tight_fraction.value = 1))).keys
        .context_tight_fraction.value,
    ).toBe(1);
  });

  describe('range (contract 2, as crr/core/contracts.py validates it)', () => {
    const withRange = (key: string, range: unknown): string =>
      edited('config', (o) => (o.keys[key].range = range));

    it('rejects a payload where a setting has no range', () => {
      expect(() =>
        parseConfig(edited('config', (o) => delete o.keys.dashboard_port.range)),
      ).toThrow(/missing/);
    });

    it('rejects a number without a range, and anything else with one', () => {
      expect(() => parseConfig(withRange('dashboard_port', null))).toThrow(ContractError);
      for (const key of ['tunnel_provider', 'remote_control', 'discover_exclude_dirs']) {
        expect(
          () => parseConfig(withRange(key, { min: 1, max: 2, zero_ok: false })),
          key,
        ).toThrow(/must be null/);
      }
    });

    // test_malformed_range_is_a_contract_error
    it.each([
      ['the [min, max] list the plan assumed', [1, 65535]],
      ['a number', 5],
      ['a string', '1-65535'],
      ['no min', { max: 65535, zero_ok: false }],
      ['no max', { min: 1, zero_ok: false }],
      ['no zero_ok', { min: 1, max: 65535 }],
      ['an extra key', { min: 1, max: 65535, zero_ok: false, step: 1 }],
      ['a string min', { min: '1', max: 65535, zero_ok: false }],
      ['a null max', { min: 1, max: null, zero_ok: false }],
      ['a boolean min', { min: true, max: 65535, zero_ok: false }],
      ['a fractional bound on a whole-number setting', { min: 1.5, max: 65535, zero_ok: false }],
      ['zero_ok as a number', { min: 1, max: 65535, zero_ok: 0 }],
      ['zero_ok as a string', { min: 1, max: 65535, zero_ok: 'false' }],
      ['min above max', { min: 65535, max: 1, zero_ok: false }],
      ['min of 0 (0 is zero_ok, never min)', { min: 0, max: 65535, zero_ok: false }],
      ['a negative min', { min: -5, max: 65535, zero_ok: false }],
    ])('rejects %s', (_name, range) => {
      expect(() => parseConfig(withRange('dashboard_port', range))).toThrow(ContractError);
    });

    it('takes a fractional bound on a float setting, and min equal to max', () => {
      const f = parseConfig(
        withRange('context_tight_fraction', { min: 0.5, max: 0.75, zero_ok: false }),
      );
      expect(f.keys.context_tight_fraction.range).toEqual({ min: 0.5, max: 0.75, zero_ok: false });
      const one = parseConfig(withRange('dashboard_port', { min: 8377, max: 8377, zero_ok: false }));
      expect(one.keys.dashboard_port.range).toEqual({ min: 8377, max: 8377, zero_ok: false });
    });

    it('rejects a value or default outside its own range, as crr does', () => {
      const port = (edit: (k: any) => void) =>
        edited('config', (o) => edit(o.keys.dashboard_port));
      expect(() => parseConfig(port((k) => (k.value = 70000)))).toThrow(/outside its range/);
      expect(() => parseConfig(port((k) => (k.default = 70000)))).toThrow(/outside its range/);
      expect(() => parseConfig(port((k) => (k.value = 0)))).toThrow(/outside its range/);
      // 0 is inside when zero_ok says so.
      const zero = parseConfig(
        edited('config', (o) => (o.keys.archive_retention_days.value = 0)),
      );
      expect(zero.keys.archive_retention_days.value).toBe(0);
    });
  });

  describe('contract 1 (a crr from before the range checks)', () => {
    // The fixture is that crr's own output.
    it('still reads it: no setting has a range', () => {
      const c = parseConfig(fixture('config-v1'));
      expect(c.contract).toBe(1);
      expect(c.keys.zombie_strikes).toEqual({
        value: 7,
        default: 5,
        origin: 'override',
        type: 'int',
        apply: 'restart-web',
      });
      for (const k of Object.values(c.keys)) expect('range' in k).toBe(false);
    });

    it('rejects a contract 1 payload with a range, and a contract 2 one without', () => {
      expect(() =>
        parseConfig(
          edited('config-v1', (o) => (o.keys.dashboard_port.range = { min: 1, max: 2, zero_ok: false })),
        ),
      ).toThrow(/unknown/);
      expect(() => parseConfig(edited('config-v1', (o) => (o.contract = 2)))).toThrow(/missing/);
      expect(() => parseConfig(edited('config', (o) => (o.contract = 1)))).toThrow(/unknown/);
    });
  });
});

describe('parseTrayPoll', () => {
  const ID1 = '00000000000000000000000000000001';
  const ID2 = '00000000000000000000000000000002';

  it('reads what crr tray poll --json prints', () => {
    // The fixture is real output of `crr tray poll --json`.
    const p = parseTrayPoll(fixture('tray-poll'));
    expect(p.poll_interval_seconds).toBe(2);
    expect(p.requests.map((r) => r.id)).toEqual([ID1, ID2]);
    expect(p.requests[0]).toMatchObject({
      argv: ['tmux', 'attach', '-t', 'crr-8a1b2c3d'],
      cwd: null,
      title: '',
      distro: 'Ubuntu-24.04',
      profile: '',
    });
    expect(p.requests[1].cwd).toBe('/home/u/my project');
    expect(p.requests[1].profile).toBe('Ubuntu (crr)');
  });

  it('reads an empty poll', () => {
    const p = parseTrayPoll('{"contract": 1, "poll_interval_seconds": 2.0, "requests": []}');
    expect(p.requests).toEqual([]);
  });

  it('rejects another contract version', () => {
    expect(() => parseTrayPoll(edited('tray-poll', (o) => (o.contract = 2)))).toThrow(
      ContractError,
    );
    expect(() => parseTrayPoll(edited('tray-poll', (o) => (o.contract = true)))).toThrow(
      ContractError,
    );
  });

  it('rejects missing and unknown keys, in the payload and in a request', () => {
    expect(() => parseTrayPoll(edited('tray-poll', (o) => delete o.requests))).toThrow(/missing/);
    expect(() => parseTrayPoll(edited('tray-poll', (o) => (o.extra = 1)))).toThrow(/unknown/);
    expect(() =>
      parseTrayPoll(edited('tray-poll', (o) => delete o.requests[0].profile)),
    ).toThrow(/missing/);
    expect(() =>
      parseTrayPoll(edited('tray-poll', (o) => delete o.requests[1].distro)),
    ).toThrow(/missing/);
    // A stored request's own fields are not part of what is served.
    expect(() =>
      parseTrayPoll(edited('tray-poll', (o) => (o.requests[0].state = 'claimed'))),
    ).toThrow(/unknown/);
  });

  it.each([
    ['an id that is not 32 lowercase hex digits', (r: any) => (r.id = 'ABC')],
    ['an id that is not a string', (r: any) => (r.id = 7)],
    ['argv that is not a list', (r: any) => (r.argv = 'tmux attach')],
    ['an empty argv', (r: any) => (r.argv = [])],
    ['a non-string argument', (r: any) => (r.argv = ['tmux', 1])],
    ['an argument with a NUL', (r: any) => (r.argv = ['tmux', 'a\u0000b'])],
    ['an empty program name', (r: any) => (r.argv = ['', 'x'])],
    ['an empty cwd (null means none)', (r: any) => (r.cwd = '')],
    ['a cwd of the wrong type', (r: any) => (r.cwd = 5)],
    ['a null title', (r: any) => (r.title = null)],
    ['a null profile', (r: any) => (r.profile = null)],
    ['an empty distro', (r: any) => (r.distro = '')],
    ['a null distro', (r: any) => (r.distro = null)],
    ['a created_at that is not a number', (r: any) => (r.created_at = '2027-01-01')],
    ['a boolean created_at', (r: any) => (r.created_at = true)],
    ['a request that is not a mapping', (_r: any, o: any) => (o.requests[0] = ['x'])],
  ])('rejects %s', (_what, edit) => {
    expect(() =>
      parseTrayPoll(edited('tray-poll', (o) => edit(o.requests[0], o))),
    ).toThrow(ContractError);
  });

  it.each([0, -1, '2', null, true])('rejects a poll interval of %j', (interval) => {
    expect(() =>
      parseTrayPoll(edited('tray-poll', (o) => (o.poll_interval_seconds = interval))),
    ).toThrow(ContractError);
  });

  it('rejects requests that are not a list, and output that is not JSON', () => {
    expect(() => parseTrayPoll(edited('tray-poll', (o) => (o.requests = {})))).toThrow(
      ContractError,
    );
    expect(() => parseTrayPoll('Traceback (most recent call last):')).toThrow(ContractError);
    expect(() => parseTrayPoll('')).toThrow(ContractError);
  });

  describe('claimedRequestIds', () => {
    // crr claimed every request it printed. When the app cannot read the
    // answer, these are the ids it still owes crr a refusal for.
    it('finds the ids in an answer of another contract version', () => {
      expect(claimedRequestIds(edited('tray-poll', (o) => (o.contract = 2)))).toEqual([ID1, ID2]);
    });

    it('finds the ids when one request is malformed', () => {
      expect(
        claimedRequestIds(edited('tray-poll', (o) => (o.requests[0].argv = 'tmux attach'))),
      ).toEqual([ID1, ID2]);
      expect(
        claimedRequestIds(edited('tray-poll', (o) => (o.requests[1].surprise = 1))),
      ).toEqual([ID1, ID2]);
    });

    it('skips what has no usable id, and never throws', () => {
      expect(
        claimedRequestIds(
          edited('tray-poll', (o) => {
            o.requests[0].id = '--ok';
            o.requests.push('x', null, { id: 7 }, { id: ID1 });
          }),
        ),
      ).toEqual([ID2, ID1]);
      expect(claimedRequestIds('not json')).toEqual([]);
      expect(claimedRequestIds('null')).toEqual([]);
      expect(claimedRequestIds('{"requests": 5}')).toEqual([]);
      expect(claimedRequestIds('[]')).toEqual([]);
    });

    it('lists an id once', () => {
      expect(
        claimedRequestIds(edited('tray-poll', (o) => o.requests.push({ ...o.requests[0] }))),
      ).toEqual([ID1, ID2]);
    });
  });
});
