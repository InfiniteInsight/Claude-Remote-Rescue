import { describe, expect, it, vi } from 'vitest';
import type { TabRequest, TrayPoll } from './contracts.js';
import type { CrrResult, TrayAnswer, TrayPollResult } from './crrClient.js';
import {
  HANDOFF_ANSWER_KEEP_MS,
  HANDOFF_BURST_MS,
  HANDOFF_BURST_POLLS,
  HANDOFF_POLL_MS,
  HANDOFF_SLOW_POLL_MS,
} from './handoff.js';
import {
  HandoffController,
  type HandoffDeps,
  type LaunchOutcome,
} from './handoffController.js';

const DISTRO = 'Ubuntu-24.04';
const ID1 = '00000000000000000000000000000001';
const ID2 = '00000000000000000000000000000002';

function request(over: Partial<TabRequest> = {}): TabRequest {
  return {
    id: ID1,
    argv: ['tmux', 'attach', '-t', 'crr-8a1b2c3d'],
    cwd: null,
    title: '',
    created_at: 1798788051.08,
    distro: DISTRO,
    profile: '',
    ...over,
  };
}

const served = (requests: TabRequest[] = [], interval = 2): TrayPollResult => ({
  ok: true,
  value: { contract: 1, poll_interval_seconds: interval, requests } satisfies TrayPoll,
});
const recorded: CrrResult<string> = { ok: true, value: 'recorded' };
const failed = (exit: number, error = 'failed'): CrrResult<string> => ({
  ok: false, error, exit, mismatch: false,
});

/** Let every already-resolved promise in the controller's chain run. */
async function settle(): Promise<void> {
  for (let i = 0; i < 60; i += 1) await Promise.resolve();
}

function setup(
  opts: {
    polls?: TrayPollResult[];
    gate?: () => Promise<string | undefined>;
    launch?: (args: readonly string[]) => Promise<LaunchOutcome>;
    done?: (id: string, answer: TrayAnswer) => Promise<CrrResult<string>>;
    client?: HandoffDeps['client'];
  } = {},
) {
  /** Every step that touches Windows or WSL, in the order it happened. */
  const steps: string[] = [];
  const polls = [...(opts.polls ?? [])];
  const pollArgs: Array<[string, number]> = [];
  const launches: string[][] = [];
  const answers: Array<[string, TrayAnswer]> = [];
  const scheduled: Array<{ fn: () => void; ms: number; cancel: ReturnType<typeof vi.fn>; fired: boolean }> = [];
  const world = { distro: DISTRO as string | undefined, now: 1_000_000 };
  const client = {
    trayPoll: async (appVersion: string, pid: number) => {
      steps.push('poll');
      pollArgs.push([appVersion, pid]);
      return polls.shift() ?? served();
    },
    trayDone: async (id: string, answer: TrayAnswer) => {
      steps.push('done');
      answers.push([id, answer]);
      return (opts.done ?? (async () => recorded))(id, answer);
    },
  };
  const deps: HandoffDeps = {
    appVersion: () => '0.1.0',
    pid: 4242,
    distro: () => world.distro,
    gate: () => {
      steps.push('gate');
      return (opts.gate ?? (async () => undefined))();
    },
    client:
      opts.client ??
      (async () => {
        steps.push('client');
        return client;
      }),
    launch: (args) => {
      steps.push('launch');
      launches.push([...args]);
      return (opts.launch ?? (async () => ({ kind: 'opened' }) as LaunchOutcome))(args);
    },
    schedule: (fn, ms) => {
      const cancel = vi.fn();
      scheduled.push({ fn, ms, cancel, fired: false });
      return cancel;
    },
    now: () => world.now,
  };
  const live = () => scheduled.filter((s) => !s.fired && s.cancel.mock.calls.length === 0);
  return {
    controller: new HandoffController(deps),
    world,
    steps,
    pollArgs,
    launches,
    answers,
    scheduled,
    live,
    /** Let the one waiting timer fire, and the tick it starts run. */
    tick: async () => {
      const waiting = live();
      expect(waiting).toHaveLength(1);
      waiting[0].fired = true;
      waiting[0].fn();
      await settle();
    },
  };
}

describe('HandoffController', () => {
  it('does nothing until started', async () => {
    const s = setup();
    await settle();
    expect(s.steps).toEqual([]);
    expect(s.scheduled).toEqual([]);
  });

  it('polls crr with the app version and pid, then again two seconds later', async () => {
    const s = setup();
    s.controller.start();
    await settle();
    expect(s.steps).toEqual(['gate', 'client', 'poll']);
    expect(s.pollArgs).toEqual([['0.1.0', 4242]]);
    expect(s.live().map((t) => t.ms)).toEqual([HANDOFF_POLL_MS]);
    await s.tick();
    expect(s.steps).toEqual(['gate', 'client', 'poll', 'gate', 'client', 'poll']);
    expect(s.live()).toHaveLength(1);
  });

  it('follows the interval crr serves', async () => {
    const s = setup({ polls: [served([], 5)] });
    s.controller.start();
    await settle();
    expect(s.live().map((t) => t.ms)).toEqual([5_000]);
  });

  it('starting twice still runs one loop', async () => {
    const s = setup();
    s.controller.start();
    s.controller.start();
    await settle();
    expect(s.steps.filter((x) => x === 'poll')).toHaveLength(1);
    expect(s.live()).toHaveLength(1);
  });

  // The never-wake rule: a poll is a `wsl.exe -d` call, which boots a stopped distro.
  it('never touches WSL while the gate refuses', async () => {
    const s = setup({ gate: async () => 'WSL is stopped' });
    s.controller.start();
    await settle();
    await s.tick();
    await s.tick();
    expect(s.steps).toEqual(['gate', 'gate', 'gate']);
    expect(s.live().map((t) => t.ms)).toEqual([HANDOFF_POLL_MS]);
  });

  it('a gate that cannot answer has not said yes', async () => {
    const s = setup({
      gate: async () => {
        throw new Error('wsl.exe broke');
      },
    });
    s.controller.start();
    await settle();
    expect(s.steps).toEqual(['gate']);
    expect(s.live()).toHaveLength(1);
  });

  it('does not even take the gate with no distro selected', async () => {
    const s = setup();
    s.world.distro = undefined;
    s.controller.start();
    await settle();
    expect(s.steps).toEqual([]);
    expect(s.live().map((t) => t.ms)).toEqual([HANDOFF_POLL_MS]);
  });

  it('does not poll a distro that was switched away from while the gate was taken', async () => {
    const s = setup({
      gate: async () => {
        s.world.distro = 'Debian';
        return undefined;
      },
    });
    s.controller.start();
    await settle();
    expect(s.steps).toEqual(['gate']);
  });

  it('slows down while crr cannot be found', async () => {
    const s = setup({ client: async () => ({ error: 'could not locate crr' }) });
    s.controller.start();
    await settle();
    expect(s.steps).toEqual(['gate']);
    expect(s.live().map((t) => t.ms)).toEqual([HANDOFF_SLOW_POLL_MS]);
  });

  it('slows down against a crr from before `crr tray`', async () => {
    const s = setup({
      polls: [{ ok: false, error: 'invalid choice', exit: 2, mismatch: true, unread: [] }],
    });
    s.controller.start();
    await settle();
    expect(s.live().map((t) => t.ms)).toEqual([HANDOFF_SLOW_POLL_MS]);
    // And picks the pace back up once crr answers.
    await s.tick();
    expect(s.live().map((t) => t.ms)).toEqual([HANDOFF_POLL_MS]);
  });

  it('keeps its pace through a poll that merely failed', async () => {
    const s = setup({
      polls: [{ ok: false, error: 'timed out', exit: -1, mismatch: false, unread: [] }],
    });
    s.controller.start();
    await settle();
    expect(s.launches).toEqual([]);
    expect(s.live().map((t) => t.ms)).toEqual([HANDOFF_POLL_MS]);
  });

  it('opens the tab and tells crr it did', async () => {
    const s = setup({ polls: [served([request()])] });
    s.controller.start();
    await settle();
    expect(s.launches).toEqual([
      ['new-tab', 'wsl.exe', '-d', DISTRO, '-e', 'tmux', 'attach', '-t', 'crr-8a1b2c3d'],
    ]);
    expect(s.answers).toEqual([[ID1, { ok: true }]]);
    // The gate is taken afresh before every step that could boot the distro.
    expect(s.steps).toEqual(['gate', 'client', 'poll', 'gate', 'launch', 'gate', 'done']);
  });

  it('reports a launch that failed as an error, so crr uses its own launcher', async () => {
    const s = setup({
      polls: [served([request()])],
      launch: async () => ({ kind: 'failed', detail: 'wt.exe was not found' }),
    });
    s.controller.start();
    await settle();
    expect(s.answers).toEqual([[ID1, { ok: false, error: 'wt.exe was not found' }]]);
  });

  it('reports a launch it cannot vouch for as unconfirmed, never as an error', async () => {
    const s = setup({
      polls: [served([request()])],
      launch: async () => ({ kind: 'unknown', detail: 'wt.exe did not finish within 15s' }),
    });
    s.controller.start();
    await settle();
    expect(s.answers).toEqual([
      [ID1, { ok: null, unconfirmed: 'wt.exe did not finish within 15s' }],
    ]);
  });

  it('a launcher that throws is unconfirmed too', async () => {
    const s = setup({
      polls: [served([request()])],
      launch: async () => {
        throw new Error('boom');
      },
    });
    s.controller.start();
    await settle();
    expect(s.answers).toEqual([[ID1, { ok: null, unconfirmed: 'boom' }]]);
  });

  it.each([
    ['a program off the allowlist', { argv: ['sh', '-c', 'id'] }, /does not run/],
    ['tmux with another subcommand', { argv: ['tmux', 'kill-server'] }, /tmux attach/],
    ['another distro', { distro: 'Debian' }, /distro/],
    ['a quote in the working directory', { cwd: '/home/u/a" -u root "' }, /double quote/],
  ])('refuses %s: nothing runs and crr is told why', async (_what, over, reason) => {
    const s = setup({ polls: [served([request(over)])] });
    s.controller.start();
    await settle();
    expect(s.launches).toEqual([]);
    expect(s.answers).toHaveLength(1);
    const [id, answer] = s.answers[0];
    expect(id).toBe(ID1);
    expect(answer.ok).toBe(false);
    expect(answer.ok === false && answer.error).toMatch(/^refused: /);
    expect(answer.ok === false && answer.error).toMatch(reason);
  });

  it('a refusal does not stop the request after it', async () => {
    const s = setup({
      polls: [served([request({ argv: ['cmd.exe'] }), request({ id: ID2 })])],
    });
    s.controller.start();
    await settle();
    expect(s.launches).toHaveLength(1);
    expect(s.answers.map(([id, a]) => [id, a.ok])).toEqual([
      [ID1, false],
      [ID2, true],
    ]);
  });

  it('refuses, by id, the requests in a poll answer it could not read', async () => {
    const s = setup({
      polls: [
        {
          ok: false,
          error: "tray poll 'contract' is 2, this app reads 1",
          exit: 0,
          mismatch: true,
          unread: [ID1, ID2],
        },
      ],
    });
    s.controller.start();
    await settle();
    expect(s.launches).toEqual([]);
    expect(s.answers.map(([id]) => id)).toEqual([ID1, ID2]);
    for (const [, answer] of s.answers) {
      expect(answer.ok).toBe(false);
      expect(answer.ok === false && answer.error).toMatch(/^refused: .*could not read.*contract/);
    }
  });

  it('polls sooner after a request, a few times, then returns to its pace', async () => {
    const s = setup({ polls: [served([request()])] });
    s.controller.start();
    await settle();
    for (let i = 0; i < HANDOFF_BURST_POLLS; i += 1) {
      expect(s.live().map((t) => t.ms)).toEqual([HANDOFF_BURST_MS]);
      await s.tick();
    }
    expect(s.live().map((t) => t.ms)).toEqual([HANDOFF_POLL_MS]);
  });

  it('does not open a tab when WSL stopped after the poll, and owes crr the answer', async () => {
    let gates = 0;
    const s = setup({
      polls: [served([request()])],
      // Passes for the poll, then refuses: `wsl --shutdown` landed in between.
      gate: async () => ((gates += 1) === 1 ? undefined : 'WSL is stopped'),
    });
    s.controller.start();
    await settle();
    expect(s.launches).toEqual([]);
    expect(s.answers).toEqual([]);
    expect(s.steps).toEqual(['gate', 'client', 'poll', 'gate', 'gate']);
  });

  it('delivers an owed answer once the gate passes again, before it polls', async () => {
    let refuse = false;
    const s = setup({
      polls: [served([request()])],
      gate: async () => (refuse ? 'WSL is held' : undefined),
      launch: async () => {
        refuse = true;
        return { kind: 'opened' };
      },
    });
    s.controller.start();
    await settle();
    expect(s.answers).toEqual([]);
    await s.tick();
    expect(s.answers).toEqual([]);
    refuse = false;
    s.steps.length = 0;
    await s.tick();
    expect(s.answers).toEqual([[ID1, { ok: true }]]);
    expect(s.steps).toEqual(['gate', 'client', 'done', 'poll']);
    // Delivered once.
    await s.tick();
    expect(s.answers).toHaveLength(1);
  });

  it('tries again an answer wsl.exe failed to deliver', async () => {
    const replies = [failed(-1, 'timed out'), recorded];
    const s = setup({
      polls: [served([request()])],
      done: async () => replies.shift() ?? recorded,
    });
    s.controller.start();
    await settle();
    expect(s.answers).toHaveLength(1);
    await s.tick();
    expect(s.answers).toEqual([
      [ID1, { ok: true }],
      [ID1, { ok: true }],
    ]);
    await s.tick();
    expect(s.answers).toHaveLength(2);
  });

  it.each([1, 2])('does not repeat an answer crr itself turned down (exit %i)', async (exit) => {
    const s = setup({
      polls: [served([request()])],
      done: async () => failed(exit, 'crr tray done: withdrawn'),
    });
    s.controller.start();
    await settle();
    await s.tick();
    await s.tick();
    expect(s.answers).toHaveLength(1);
  });

  it('drops an owed answer crr has stopped waiting for', async () => {
    const s = setup({
      polls: [served([request()])],
      done: async () => failed(-1, 'timed out'),
    });
    s.controller.start();
    await settle();
    expect(s.answers).toHaveLength(1);
    s.world.now += HANDOFF_ANSWER_KEEP_MS + 1;
    await s.tick();
    expect(s.answers).toHaveLength(1);
  });

  it('forgets what it owed and the served pace when the distro changes', async () => {
    const s = setup({
      polls: [served([request()], 7)],
      done: async () => failed(-1, 'timed out'),
    });
    s.controller.start();
    await settle();
    s.world.distro = 'Debian';
    s.controller.forget();
    await s.tick();
    // Nothing owed to the old distro is sent to the new one.
    expect(s.answers).toHaveLength(1);
  });

  it('stops: no timer left, and a tick under way schedules nothing', async () => {
    let release!: (r: TrayPollResult) => void;
    const s = setup();
    const pending = new Promise<TrayPollResult>((r) => {
      release = r;
    });
    const told: Array<[string, TrayAnswer]> = [];
    const slow = setup({
      client: async () => ({
        trayPoll: () => pending,
        trayDone: async (id: string, answer: TrayAnswer) => {
          told.push([id, answer]);
          return recorded;
        },
      }),
    });
    s.controller.start();
    await settle();
    s.controller.stop();
    expect(s.live()).toEqual([]);

    slow.controller.start();
    await settle();
    slow.controller.stop();
    release(served([request()]));
    await settle();
    expect(slow.live()).toEqual([]);
    // crr claimed it for the poll that was under way. A loop that was told
    // to stop launches nothing, and still says so instead of going quiet.
    expect(slow.launches).toEqual([]);
    expect(told).toEqual([[ID1, { ok: false, error: 'the tray app is stopping' }]]);
  });

  it('can be started again after a stop', async () => {
    const s = setup();
    s.controller.start();
    await settle();
    s.controller.stop();
    s.controller.start();
    await settle();
    expect(s.steps.filter((x) => x === 'poll')).toHaveLength(2);
    expect(s.live()).toHaveLength(1);
  });
});
