import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ServiceStatus } from './contracts.js';
import type { CrrResult } from './crrClient.js';
import type { PollState } from './poll.js';
import {
  dashboardActive,
  freshWslGate,
  inFlightByKey,
  qrGate,
  qrStateAllows,
  safeExternalUrl,
  shouldForgetCrrPath,
  SleepTracker,
  unitActive,
  wslCallGate,
  wslCallRefusal,
  type FreshGateDeps,
  type QrGateInput,
} from './appGates.js';

function service(dashboard: boolean): ServiceStatus {
  return {
    contract: 1,
    backend: 'systemd',
    reason: '',
    state: 'running',
    services: [
      { name: 'watchdog', unit: 'w', installed: true, enabled: true, active: true },
      { name: 'dashboard', unit: 'd', installed: true, enabled: true, active: dashboard },
    ],
    dashboard_url: 'http://127.0.0.1:8377/',
    dashboard_login: true,
  };
}

const RUNNING: PollState = { icon: 'running', statusLine: 'CRR running', service: service(true), wsl: 'running' };
const DISTRO = 'Ubuntu-24.04';

/** Everything qrGate needs, all saying yes; each test changes one input. */
const OPEN: QrGateInput = {
  running: [DISTRO],
  distro: DISTRO,
  held: false,
  state: RUNNING,
  suspended: false,
};

describe('qrGate', () => {
  // test_qr_gate
  it('is true only for a freshly listed distro, no live hold, a running state with the dashboard up, awake', () => {
    expect(qrGate(OPEN)).toBe(true);
  });

  it('refuses when the last poll says running but a fresh listing no longer shows the distro (wsl --shutdown)', () => {
    expect(qrGate({ ...OPEN, running: [] })).toBe(false);
    expect(qrGate({ ...OPEN, running: ['docker-desktop'] })).toBe(false);
  });

  it('refuses when wsl.exe could not list running distros', () => {
    expect(qrGate({ ...OPEN, running: undefined })).toBe(false);
  });

  it('refuses with no distro chosen, even if something is running', () => {
    expect(qrGate({ ...OPEN, distro: undefined })).toBe(false);
  });

  it('refuses while a live read finds a hold, whatever the last poll said', () => {
    expect(qrGate({ ...OPEN, held: true })).toBe(false);
  });

  it('refuses with no state (before the first poll, or cleared on suspend)', () => {
    expect(qrGate({ ...OPEN, state: undefined })).toBe(false);
  });

  it('refuses while suspended, even with a pre-sleep state that says running', () => {
    expect(qrGate({ ...OPEN, suspended: true })).toBe(false);
  });

  it('refuses unless the last poll says wsl is running', () => {
    for (const wsl of ['missing', 'stopped', 'held'] as const) {
      expect(qrGate({ ...OPEN, state: { ...RUNNING, wsl } }), wsl).toBe(false);
    }
  });

  it('refuses when the dashboard unit is off or the service is unknown', () => {
    expect(qrGate({ ...OPEN, state: { ...RUNNING, service: service(false) } })).toBe(false);
    expect(qrGate({ ...OPEN, state: { ...RUNNING, service: undefined } })).toBe(false);
  });
});

describe('wslCallGate', () => {
  // test_wsl_call_gate_table: qrGate without the dashboard condition. The
  // Logs and Settings tabs read crr while the dashboard is stopped too.
  it('allows a freshly listed distro, no live hold, a running state, awake', () => {
    expect(wslCallGate(OPEN)).toBe(true);
    expect(wslCallRefusal(OPEN)).toBeUndefined();
  });

  it('does not need the dashboard up, unlike qrGate', () => {
    const stopped = { ...OPEN, state: { ...RUNNING, service: service(false) } };
    expect(wslCallGate(stopped)).toBe(true);
    expect(qrGate(stopped)).toBe(false);
    expect(wslCallGate({ ...OPEN, state: { ...RUNNING, service: undefined } })).toBe(true);
  });

  it('refuses each way WSL could be woken, and says why', () => {
    const table: Array<[string, QrGateInput, string]> = [
      ['the distro is no longer listed (wsl --shutdown)', { ...OPEN, running: [] }, 'WSL is stopped'],
      ['another distro is running', { ...OPEN, running: ['docker-desktop'] }, 'WSL is stopped'],
      ['wsl.exe could not list', { ...OPEN, running: undefined }, 'WSL is not available'],
      ['no distro chosen', { ...OPEN, distro: undefined }, 'WSL is stopped'],
      ['a live hold', { ...OPEN, held: true }, 'crr holder is holding WSL down — not checking crr'],
      ['no poll yet', { ...OPEN, state: undefined }, 'Checking crr…'],
      ['asleep or just woken', { ...OPEN, suspended: true }, 'Waiting for a fresh check of WSL after sleep…'],
    ];
    for (const [name, input, why] of table) {
      expect(wslCallGate(input), name).toBe(false);
      expect(wslCallRefusal(input), name).toBe(why);
    }
  });

  it("refuses unless the last poll says wsl is running, with that poll's status line as the reason", () => {
    for (const wsl of ['missing', 'stopped', 'held'] as const) {
      const state = { ...RUNNING, wsl, statusLine: `poll said ${wsl}` };
      expect(wslCallGate({ ...OPEN, state }), wsl).toBe(false);
      expect(wslCallRefusal({ ...OPEN, state }), wsl).toBe(`poll said ${wsl}`);
    }
  });
});

describe('freshWslGate', () => {
  function deps(over: Partial<FreshGateDeps> = {}): { deps: FreshGateDeps; order: string[] } {
    const order: string[] = [];
    const d: FreshGateDeps = {
      runningDistros: async () => {
        order.push('list');
        return [DISTRO];
      },
      distro: () => DISTRO,
      held: () => {
        order.push('held');
        return false;
      },
      state: () => RUNNING,
      suspended: () => false,
      ...over,
    };
    return { deps: d, order };
  }

  // test_fresh_gate_order (#188: the QR refresh's gate order had no test)
  it('lists the running distros first, then reads the hold, and allows', async () => {
    const f = deps();
    expect(await freshWslGate(f.deps)).toBeUndefined();
    expect(f.order).toEqual(['list', 'held']);
  });

  it('does not even list when the last poll already refuses', async () => {
    for (const over of [
      { state: () => undefined },
      { state: () => ({ ...RUNNING, wsl: 'stopped' as const }) },
      { suspended: () => true },
    ]) {
      const f = deps(over);
      expect(await freshWslGate(f.deps)).not.toBeUndefined();
      expect(f.order).toEqual([]);
    }
  });

  // test_logs_refresh_refused_when_distro_not_running
  it('refuses when the fresh listing no longer shows the distro, whatever the last poll said', async () => {
    const f = deps({ runningDistros: async () => [] });
    expect(await freshWslGate(f.deps)).toBe('WSL is stopped');
  });

  // test_logs_refresh_refused_when_held
  it('refuses when a hold landed after the last poll', async () => {
    const f = deps({ held: () => true });
    expect(await freshWslGate(f.deps)).toBe('crr holder is holding WSL down — not checking crr');
  });

  it('reads a hold check that throws as a hold', async () => {
    const f = deps({
      held: () => {
        throw new Error('EACCES');
      },
    });
    expect(await freshWslGate(f.deps)).not.toBeUndefined();
  });

  it('refuses when the listing fails', async () => {
    const f = deps({
      runningDistros: async () => {
        throw new Error('spawn failed');
      },
    });
    expect(await freshWslGate(f.deps)).toBe('WSL is not available');
  });

  it('refuses when the distro changed while listing: the answer would be for the old one', async () => {
    let current = DISTRO;
    const f = deps({
      distro: () => current,
      runningDistros: async () => {
        current = 'Debian';
        return [DISTRO, 'Debian'];
      },
    });
    expect(await freshWslGate(f.deps)).toBe('The WSL distro changed');
  });

  it("with 'dashboard', also needs the dashboard up (the phone link)", async () => {
    const down = { state: () => ({ ...RUNNING, service: service(false) }) };
    expect(await freshWslGate(deps(down).deps)).toBeUndefined();
    const f = deps(down);
    expect(await freshWslGate(f.deps, 'dashboard')).toBe('The dashboard is not running');
    expect(f.order).toEqual([]);
    expect(await freshWslGate(deps().deps, 'dashboard')).toBeUndefined();
  });

  it('reads the state and the sleep flag again after listing', async () => {
    let asleep = false;
    const f = deps({
      suspended: () => asleep,
      runningDistros: async () => {
        asleep = true;
        return [DISTRO];
      },
    });
    expect(await freshWslGate(f.deps)).toBe('Waiting for a fresh check of WSL after sleep…');
  });
});

describe('unitActive', () => {
  it('reads one unit from the poll state; unknown without a service answer', () => {
    expect(unitActive(RUNNING, 'dashboard')).toBe(true);
    expect(unitActive({ ...RUNNING, service: service(false) }, 'dashboard')).toBe(false);
    // Not in crr's answer at all: not running.
    expect(unitActive(RUNNING, 'keep-awake')).toBe(false);
    expect(unitActive({ ...RUNNING, service: undefined }, 'dashboard')).toBeUndefined();
    expect(unitActive(undefined, 'dashboard')).toBeUndefined();
  });
});

describe('inFlightByKey', () => {
  function deferred<T>(): { promise: Promise<T>; resolve: (v: T) => void } {
    let resolve!: (v: T) => void;
    const promise = new Promise<T>((r) => {
      resolve = r;
    });
    return { promise, resolve };
  }

  it('shares one lookup between callers with the same key', async () => {
    const share = inFlightByKey<string>();
    const d = deferred<string>();
    let starts = 0;
    const start = (): Promise<string> => {
      starts += 1;
      return d.promise;
    };
    const a = share('Ubuntu', start);
    const b = share('Ubuntu', start);
    d.resolve('/ubuntu/crr');
    expect(await a).toBe('/ubuntu/crr');
    expect(await b).toBe('/ubuntu/crr');
    expect(starts).toBe(1);
  });

  // #188: the lookup was shared across a distro switch, so the new distro got the old one's crr path.
  it('never hands a caller the lookup started for another key', async () => {
    const share = inFlightByKey<string>();
    const ubuntu = deferred<string>();
    const debian = deferred<string>();
    const a = share('Ubuntu', () => ubuntu.promise);
    const b = share('Debian', () => debian.promise);
    ubuntu.resolve('/ubuntu/crr');
    debian.resolve('/debian/crr');
    expect(await a).toBe('/ubuntu/crr');
    expect(await b).toBe('/debian/crr');
  });

  it('starts afresh once the lookup has finished', async () => {
    const share = inFlightByKey<number>();
    let n = 0;
    const start = async (): Promise<number> => (n += 1);
    expect(await share('k', start)).toBe(1);
    expect(await share('k', start)).toBe(2);
  });

  it('an older lookup finishing does not clear a newer one for another key', async () => {
    const share = inFlightByKey<string>();
    const ubuntu = deferred<string>();
    const debian = deferred<string>();
    let debianStarts = 0;
    const startDebian = (): Promise<string> => {
      debianStarts += 1;
      return debian.promise;
    };
    const a = share('Ubuntu', () => ubuntu.promise);
    const b = share('Debian', startDebian);
    ubuntu.resolve('u');
    await a;
    const c = share('Debian', startDebian);
    debian.resolve('d');
    expect(await b).toBe('d');
    expect(await c).toBe('d');
    expect(debianStarts).toBe(1);
  });
});

describe('qrStateAllows', () => {
  it('is the part of qrGate that needs no wsl.exe call: the last poll and the sleep flag', () => {
    expect(qrStateAllows(RUNNING, false)).toBe(true);
    expect(qrStateAllows(undefined, false)).toBe(false);
    expect(qrStateAllows(RUNNING, true)).toBe(false);
    expect(qrStateAllows({ ...RUNNING, wsl: 'stopped' }, false)).toBe(false);
    expect(qrStateAllows({ ...RUNNING, service: service(false) }, false)).toBe(false);
  });
});

describe('dashboardActive', () => {
  it('reads the dashboard unit', () => {
    expect(dashboardActive(RUNNING)).toBe(true);
    expect(dashboardActive({ ...RUNNING, service: service(false) })).toBe(false);
    expect(dashboardActive(undefined)).toBe(false);
  });
});

describe('SleepTracker', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  // test_sleep_epochs
  it('uses every poll while awake', () => {
    const t = new SleepTracker();
    t.pollStarted();
    expect(t.pollLanded()).toBe('use');
    expect(t.suspended).toBe(false);
  });

  it('drops a poll that lands during sleep, before any resume, and stays suspended', () => {
    const t = new SleepTracker();
    t.pollStarted();
    t.suspend();
    expect(t.suspended).toBe(true);
    expect(t.pollLanded()).toBe('drop');
    expect(t.suspended).toBe(true);
  });

  it('drops a poll that began before the resume and asks for one more; uses the next and wakes', () => {
    const t = new SleepTracker();
    t.pollStarted(); // under way when the machine slept
    t.suspend();
    t.resume();
    expect(t.pollLanded()).toBe('repoll');
    expect(t.suspended).toBe(true);
    t.pollStarted(); // the repoll, after the resume
    expect(t.pollLanded()).toBe('use');
    expect(t.suspended).toBe(false);
  });

  it('asks for at most one repoll per resume', () => {
    const t = new SleepTracker();
    t.pollStarted();
    t.suspend();
    t.resume();
    expect(t.pollLanded()).toBe('repoll');
    t.pollStarted();
    expect(t.pollLanded()).toBe('use');
    // Later polls are ordinary.
    t.pollStarted();
    expect(t.pollLanded()).toBe('use');
  });

  // test_sleep_epochs_ignore_the_clock
  it('a backward clock step after resume cannot make a fresh poll look stale (no back-to-back polls)', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-11-06T12:00:00Z'));
    const t = new SleepTracker();
    t.suspend();
    t.resume();
    vi.setSystemTime(new Date('2026-11-06T11:00:00Z')); // NTP steps the clock back an hour
    t.pollStarted();
    expect(t.pollLanded()).toBe('use');
    expect(t.suspended).toBe(false);
  });

  it('a second sleep before the first fresh poll still drops the older polls', () => {
    const t = new SleepTracker();
    t.suspend();
    t.resume();
    t.pollStarted(); // after the first resume...
    t.suspend(); // ...but the machine slept again before it landed
    t.resume();
    expect(t.pollLanded()).toBe('repoll');
    t.pollStarted();
    expect(t.pollLanded()).toBe('use');
  });

  // test_user_action_stands_in_for_a_missed_resume
  it('treats a user action while still asleep as the resume Windows never sent', () => {
    const t = new SleepTracker();
    t.suspend(); // and no resume ever arrives
    t.pollStarted(); // a poll began before the user acted (pre-sleep state)
    expect(t.userActed()).toBe(true);
    // That poll is still not trusted...
    expect(t.pollLanded()).toBe('repoll');
    // ...but the next one is, and the app is unfrozen.
    t.pollStarted();
    expect(t.pollLanded()).toBe('use');
    expect(t.suspended).toBe(false);
  });

  it('a user action while awake changes nothing', () => {
    const t = new SleepTracker();
    expect(t.userActed()).toBe(false);
    t.pollStarted();
    expect(t.pollLanded()).toBe('use');
  });

  // test_poll_fresh_marks
  it('tells whether the latest poll began after a mark, for a refresh that must see its own effect', () => {
    const t = new SleepTracker();
    t.pollStarted(); // under way when the user clicked
    const mark = t.mark();
    expect(t.polledSince(mark)).toBe(false);
    t.pollStarted();
    expect(t.polledSince(mark)).toBe(true);
  });

  it('a mark does not disturb sleep bookkeeping', () => {
    const t = new SleepTracker();
    t.pollStarted();
    t.suspend();
    t.resume();
    t.mark();
    expect(t.pollLanded()).toBe('repoll');
    t.pollStarted();
    expect(t.pollLanded()).toBe('use');
  });
});

describe('safeExternalUrl', () => {
  // test_safe_external_url
  it('passes http and https through, in canonical form', () => {
    expect(safeExternalUrl('https://claude.ai/oauth?x=1')).toBe('https://claude.ai/oauth?x=1');
    expect(safeExternalUrl('http://127.0.0.1:8377')).toBe('http://127.0.0.1:8377/');
    expect(safeExternalUrl('HTTPS://Example.COM/a b')).toBe('https://example.com/a%20b');
  });

  it('refuses every other scheme, which the shell would hand to a local handler', () => {
    for (const raw of [
      'file:///C:/Windows/System32/calc.exe',
      'javascript:alert(1)',
      'ms-settings:privacy',
      'search-ms:query=x',
      '\\\\server\\share\\x.exe',
      'data:text/html,<b>x</b>',
      'vbscript:msgbox',
    ]) {
      expect(safeExternalUrl(raw), raw).toBeUndefined();
    }
  });

  it('refuses something that is not a URL', () => {
    expect(safeExternalUrl('')).toBeUndefined();
    expect(safeExternalUrl('not a url')).toBeUndefined();
    expect(safeExternalUrl('//example.com/')).toBeUndefined();
  });
});

describe('shouldForgetCrrPath', () => {
  const fail = (error: string, mismatch = false): CrrResult<never> => ({ ok: false, error, exit: 127, mismatch });

  it('forgets the path when the launcher is gone', () => {
    expect(shouldForgetCrrPath(fail('/home/e/.local/state/crr/app/bin/crr: No such file or directory'))).toBe(true);
    expect(shouldForgetCrrPath(fail('crr: command not found'))).toBe(true);
    expect(shouldForgetCrrPath(fail('exec: not found'))).toBe(true);
  });

  it('keeps the path for other failures', () => {
    expect(shouldForgetCrrPath(fail('boom'))).toBe(false);
    expect(shouldForgetCrrPath(fail('timed out'))).toBe(false);
  });

  it('keeps the path for a version mismatch, even one whose text says not found', () => {
    expect(shouldForgetCrrPath(fail('invalid choice: service (not found)', true))).toBe(false);
  });

  it('keeps the path after a success', () => {
    expect(shouldForgetCrrPath({ ok: true, value: 'not found' })).toBe(false);
  });
});
