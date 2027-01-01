import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import {
  ContractError,
  parseConfig,
  parseQr,
  parseServiceStatus,
  parseSessionCounts,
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
  it('reads crr config --effective --json as this branch prints it', () => {
    const c = parseConfig(fixture('config'));
    expect(c.contract).toBe(1);
    expect(c.degraded).toBe(false);
    expect(c.keys.zombie_strikes).toEqual({
      value: 7,
      default: 5,
      origin: 'override',
      type: 'int',
      apply: 'restart-web',
    });
    expect(c.keys.dashboard_poll_seconds.origin).toBe('configured');
    expect(c.keys.discover_exclude_dirs.value).toEqual(['.claude-mem', 'node_modules']);
    expect(c.keys.dashboard_port.apply).toBe('reinstall');
  });

  // test_config_v1_is_the_contract_crr_serves (the plan expected v2; crr is on v1)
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

  describe('contract v2 (planned with #183: each setting gains a range)', () => {
    const v2 = (edit: (o: any) => void = () => {}): string =>
      edited('config', (o) => {
        o.contract = 2;
        for (const k of Object.values<any>(o.keys)) {
          k.range = k.type === 'int' || k.type === 'float' ? [0, 100000] : null;
        }
        edit(o);
      });

    it('reads a [min, max] range per numeric setting and null for the rest', () => {
      const c = parseConfig(v2((o) => (o.keys.dashboard_port.range = [1024, 65535])));
      expect(c.contract).toBe(2);
      expect(c.keys.dashboard_port.range).toEqual([1024, 65535]);
      expect(c.keys.terminal.range).toBeNull();
    });

    it('rejects a v2 payload without ranges, and a v1 payload with them', () => {
      expect(() => parseConfig(v2((o) => delete o.keys.dashboard_port.range))).toThrow(/missing/);
      expect(() =>
        parseConfig(edited('config', (o) => (o.keys.dashboard_port.range = [1, 2]))),
      ).toThrow(/unknown/);
    });

    it('rejects a malformed range', () => {
      for (const range of [[1], [1, 2, 3], ['1', '2'], 5, [2, 1], [null, 5]]) {
        expect(() => parseConfig(v2((o) => (o.keys.dashboard_port.range = range))), JSON.stringify(range)).toThrow(
          ContractError,
        );
      }
    });
  });
});
