import { describe, expect, it, vi } from 'vitest';
import type { CrrResult, LogService } from './crrClient.js';
import { LogsController, type LogsDeps } from './logsController.js';
import { LOGS_LINES, LOGS_POLL_MS } from './logsView.js';

const ok = (value: string): CrrResult<string> => ({ ok: true, value });

function deferred<T>(): { promise: Promise<T>; resolve: (v: T) => void } {
  let resolve!: (v: T) => void;
  const promise = new Promise<T>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

/** Let every already-resolved promise in the controller's chain run. */
async function settle(): Promise<void> {
  for (let i = 0; i < 20; i += 1) await Promise.resolve();
}

function setup(
  opts: {
    logs?: (service: LogService, lines: number) => Promise<CrrResult<string>>;
    gate?: () => Promise<string | undefined>;
    client?: LogsDeps['client'];
  } = {},
) {
  const screen = { tabVisible: true, windowVisible: true };
  const calls: Array<[LogService, number]> = [];
  const scheduled: Array<{
    fn: () => void;
    ms: number;
    cancel: ReturnType<typeof vi.fn>;
    fired: boolean;
  }> = [];
  let clientCalls = 0;
  let gateCalls = 0;
  let changes = 0;
  const client = {
    logs: (service: LogService, lines: number) => {
      calls.push([service, lines]);
      return (opts.logs ?? (async (s) => ok(`${s} log`)))(service, lines);
    },
  };
  const deps: LogsDeps = {
    onScreen: () => ({ ...screen }),
    gate: () => {
      gateCalls += 1;
      return (opts.gate ?? (async () => undefined))();
    },
    client:
      opts.client ??
      (async () => {
        clientCalls += 1;
        return client;
      }),
    schedule: (fn, ms) => {
      const cancel = vi.fn();
      scheduled.push({ fn, ms, cancel, fired: false });
      return cancel;
    },
    onChange: () => {
      changes += 1;
    },
  };
  return {
    controller: new LogsController(deps),
    screen,
    calls,
    scheduled,
    clientCalls: () => clientCalls,
    gateCalls: () => gateCalls,
    changes: () => changes,
    /** Let timer `i` fire. */
    fire: (i: number) => {
      scheduled[i].fired = true;
      scheduled[i].fn();
    },
    /** The timers still waiting: neither fired nor cancelled. */
    live: () => scheduled.filter((s) => !s.fired && s.cancel.mock.calls.length === 0),
  };
}

describe('LogsController', () => {
  it('starts on the watchdog and reads nothing until the tab is shown', async () => {
    const s = setup();
    s.screen.tabVisible = false;
    s.controller.wake();
    await settle();
    expect(s.controller.view()).toMatchObject({ service: 'revive', text: '', status: 'Loading…' });
    expect(s.gateCalls()).toBe(0);
    expect(s.calls).toEqual([]);
    expect(s.scheduled).toEqual([]);
  });

  it('reads the last 200 lines when the tab is shown, then again 3 s after each answer', async () => {
    const s = setup();
    s.controller.wake();
    await settle();
    expect(s.calls).toEqual([['revive', LOGS_LINES]]);
    expect(s.controller.view()).toMatchObject({ text: 'revive log' });
    expect(s.controller.view().status).toBeUndefined();
    expect(s.scheduled.map((t) => t.ms)).toEqual([LOGS_POLL_MS]);
    s.fire(0);
    await settle();
    expect(s.calls).toHaveLength(2);
    expect(s.scheduled).toHaveLength(2);
  });

  // test_logs_refresh_refused_when_distro_not_running
  it('makes no wsl.exe -d call when the gate says the distro is not running', async () => {
    const s = setup({ gate: async () => 'WSL is stopped' });
    s.controller.wake();
    await settle();
    expect(s.clientCalls()).toBe(0);
    expect(s.calls).toEqual([]);
    expect(s.controller.view()).toMatchObject({ text: '', status: 'WSL is stopped' });
    // It keeps checking, so the log comes back by itself when WSL does.
    expect(s.scheduled.map((t) => t.ms)).toEqual([LOGS_POLL_MS]);
  });

  // test_logs_refresh_refused_when_held
  it('makes no wsl.exe -d call while a hold is in place, and takes the gate afresh each time', async () => {
    let refusal: string | undefined;
    const s = setup({ gate: async () => refusal });
    s.controller.wake();
    await settle();
    expect(s.calls).toHaveLength(1);
    refusal = 'crr holder is holding WSL down — not checking crr'; // `crr holder pause` with the tab open
    s.fire(0);
    await settle();
    expect(s.gateCalls()).toBe(2);
    expect(s.calls).toHaveLength(1);
    expect(s.clientCalls()).toBe(1);
    expect(s.controller.view()).toMatchObject({
      text: '',
      status: 'crr holder is holding WSL down — not checking crr',
    });
    refusal = undefined;
    s.fire(1);
    await settle();
    expect(s.calls).toHaveLength(2);
    expect(s.controller.view().text).toBe('revive log');
  });

  it('a gate that throws is a refusal', async () => {
    const s = setup({
      gate: async () => {
        throw new Error('listing failed');
      },
    });
    s.controller.wake();
    await settle();
    expect(s.calls).toEqual([]);
    expect(s.controller.view().status).toBe('listing failed');
  });

  // test_logs_refreshes_never_overlap
  it('never runs two refreshes at once, and schedules only after the answer', async () => {
    const pending = deferred<CrrResult<string>>();
    const s = setup({ logs: () => pending.promise });
    s.controller.wake();
    await settle();
    s.controller.wake();
    s.controller.wake();
    await settle();
    expect(s.calls).toHaveLength(1);
    expect(s.scheduled).toEqual([]);
    pending.resolve(ok('lines'));
    await settle();
    expect(s.calls).toHaveLength(1);
    expect(s.live()).toHaveLength(1);
  });

  // test_switching_service_refreshes_once
  it('switching service while idle cancels the timer and refreshes once', async () => {
    const s = setup();
    s.controller.wake();
    await settle();
    s.controller.setService('web');
    expect(s.controller.view()).toMatchObject({ service: 'web', text: '', status: 'Loading…' });
    await settle();
    expect(s.scheduled[0].cancel).toHaveBeenCalledTimes(1);
    expect(s.calls).toEqual([
      ['revive', LOGS_LINES],
      ['web', LOGS_LINES],
    ]);
    expect(s.controller.view().text).toBe('web log');
    expect(s.live()).toHaveLength(1);
  });

  it('switching service during a refresh drops that answer and refreshes once for the new service', async () => {
    const first = deferred<CrrResult<string>>();
    let n = 0;
    const s = setup({
      logs: async (service) => {
        n += 1;
        return n === 1 ? first.promise : ok(`${service} log`);
      },
    });
    s.controller.wake();
    await settle();
    s.controller.setService('awake');
    s.controller.setService('web');
    first.resolve(ok('revive lines, too late'));
    await settle();
    expect(s.calls).toEqual([
      ['revive', LOGS_LINES],
      ['web', LOGS_LINES],
    ]);
    expect(s.controller.view()).toMatchObject({ service: 'web', text: 'web log' });
    expect(s.live()).toHaveLength(1);
  });

  it('choosing the service already showing does nothing', async () => {
    const s = setup();
    s.controller.wake();
    await settle();
    s.controller.setService('revive');
    await settle();
    expect(s.calls).toHaveLength(1);
    expect(s.scheduled[0].cancel).not.toHaveBeenCalled();
  });

  it('Pause stops refreshing and holds the text; Resume refreshes at once', async () => {
    const s = setup();
    s.controller.wake();
    await settle();
    s.controller.setPaused(true);
    expect(s.scheduled[0].cancel).toHaveBeenCalledTimes(1);
    expect(s.controller.view()).toMatchObject({ paused: true, text: 'revive log' });
    s.controller.wake(); // the window came back: still paused
    await settle();
    expect(s.calls).toHaveLength(1);
    expect(s.live()).toEqual([]);
    s.controller.setPaused(false);
    await settle();
    expect(s.calls).toHaveLength(2);
    expect(s.controller.view().paused).toBe(false);
    expect(s.live()).toHaveLength(1);
  });

  it('an answer that lands after Pause does not replace the held text', async () => {
    const answers = [deferred<CrrResult<string>>(), deferred<CrrResult<string>>()];
    let n = 0;
    const s = setup({ logs: () => answers[n++].promise });
    s.controller.wake();
    await settle();
    answers[0].resolve(ok('held text'));
    await settle();
    s.fire(0);
    await settle();
    s.controller.setPaused(true);
    answers[1].resolve(ok('newer text'));
    await settle();
    expect(s.controller.view().text).toBe('held text');
    expect(s.live()).toEqual([]);
  });

  it('stops when the tab or the window goes away, and starts again when it is back', async () => {
    const s = setup();
    s.controller.wake();
    await settle();
    s.screen.windowVisible = false;
    s.controller.wake();
    await settle();
    expect(s.live()).toEqual([]);
    expect(s.calls).toHaveLength(1);
    // A timer that fires anyway (already queued) reads nothing.
    s.fire(0);
    await settle();
    expect(s.calls).toHaveLength(1);
    expect(s.gateCalls()).toBe(1);
    s.screen.windowVisible = true;
    s.controller.wake();
    await settle();
    expect(s.calls).toHaveLength(2);
  });

  it('makes no call if the window went away while the gate was being taken', async () => {
    const gate = deferred<string | undefined>();
    const s = setup({ gate: () => gate.promise });
    s.controller.wake();
    await settle();
    s.screen.tabVisible = false;
    gate.resolve(undefined);
    await settle();
    expect(s.calls).toEqual([]);
    expect(s.clientCalls()).toBe(0);
  });

  it("shows crr's error, a missing crr, and a call that throws, and keeps refreshing", async () => {
    const failing = setup({
      logs: async () => ({ ok: false, error: 'crr logs: could not run journalctl', exit: 1, mismatch: false }),
    });
    failing.controller.wake();
    await settle();
    expect(failing.controller.view().status).toBe('Logs unavailable: crr logs: could not run journalctl');
    expect(failing.live()).toHaveLength(1);

    const missing = setup({ client: async () => ({ error: 'could not locate crr' }) });
    missing.controller.wake();
    await settle();
    expect(missing.controller.view().status).toBe('Logs unavailable: crr not found: could not locate crr');

    const throwing = setup({
      logs: async () => {
        throw new Error('boom');
      },
    });
    throwing.controller.wake();
    await settle();
    expect(throwing.controller.view().status).toBe('Logs unavailable: boom');
    expect(throwing.live()).toHaveLength(1);
  });

  it('forget() clears the text and drops an answer asked of the old distro', async () => {
    const first = deferred<CrrResult<string>>();
    let n = 0;
    const s = setup({
      logs: async () => {
        n += 1;
        return n === 1 ? first.promise : ok('new distro log');
      },
    });
    s.controller.wake();
    await settle();
    s.controller.forget();
    expect(s.controller.view()).toMatchObject({ text: '', status: 'Loading…' });
    first.resolve(ok('old distro log'));
    await settle();
    expect(s.controller.view().text).toBe('new distro log');
    expect(s.calls).toHaveLength(2);
  });

  it('tells the window whenever what it shows changes', async () => {
    const s = setup();
    s.controller.wake();
    await settle();
    const after = s.changes();
    expect(after).toBeGreaterThan(0);
    s.controller.setPaused(true);
    expect(s.changes()).toBeGreaterThan(after);
  });
});
