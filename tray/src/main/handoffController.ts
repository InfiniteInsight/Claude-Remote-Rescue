import type { TabRequest } from './contracts.js';
import type { CrrResult, TrayAnswer, TrayPollResult } from './crrClient.js';
import {
  HANDOFF_ANSWER_KEEP_MS,
  HANDOFF_BURST_POLLS,
  HANDOFF_SLOW_POLL_MS,
  answerText,
  decide,
  pollDelayMs,
} from './handoff.js';

/**
 * The tab handoff loop, without Electron (#161, step 4).
 *
 * About every two seconds the app asks crr, inside WSL, for tabs it wants
 * opened (`crr tray poll`, which is also the heartbeat crr judges the app
 * alive by), opens each one it is willing to (`decide` in handoff.ts) with
 * `wt.exe`, and tells crr what happened (`crr tray done`).
 *
 * Two rules hold throughout:
 *
 *  - Never wake WSL. A poll, a report and the tab itself are all
 *    `wsl.exe -d` calls, which boot a stopped distro. So the fresh never-wake
 *    gate is taken before each pass, before each launch and before each
 *    report made after one. While it refuses, nothing is run.
 *  - Never drop a request silently. crr marks a request claimed the moment it
 *    serves it, and then waits for an answer. Every request crr served gets
 *    one: opened, refused (with the reason), failed, or "cannot tell". An
 *    answer that could not be delivered is kept and tried again for a while.
 */

/** What became of one `wt.exe` launch. */
export type LaunchOutcome =
  | { kind: 'opened' }
  /** Certainly no tab: crr may use its own launchers. */
  | { kind: 'failed'; detail: string }
  /** A tab may or may not have opened: crr must not open another. */
  | { kind: 'unknown'; detail: string };

/** The two crr calls the loop makes; `CrrClient` has them. */
export interface HandoffClient {
  trayPoll(appVersion: string, pid: number): Promise<TrayPollResult>;
  trayDone(id: string, answer: TrayAnswer): Promise<CrrResult<string>>;
}

export interface HandoffDeps {
  /** Reported with every poll; `crr doctor` shows them. */
  appVersion(): string;
  pid: number;
  distro(): string | undefined;
  /** The fresh never-wake check: undefined when a `wsl.exe -d` call may run, else why not. */
  gate(): Promise<string | undefined>;
  /** Resolving the crr path is itself a `wsl.exe -d` call: asked for only after the gate. */
  client(): Promise<HandoffClient | { error: string }>;
  /** Run `wt.exe` with these arguments (an argv array, never a shell string). */
  launch(args: readonly string[]): Promise<LaunchOutcome>;
  schedule(fn: () => void, ms: number): () => void;
  /** Milliseconds; only used to age out answers nobody is waiting for. */
  now(): number;
}

/** An answer crr has not received yet. */
interface Owed {
  id: string;
  answer: TrayAnswer;
  /** The distro whose crr asked. */
  distro: string;
  since: number;
}

function message(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

export class HandoffController {
  private started = false;
  private inFlight = false;
  private cancelNext: (() => void) | undefined;
  /** crr's own `poll_interval_seconds`, once it has answered. */
  private served: number | undefined;
  /** Quick polls still owed after a request was handled. */
  private burstLeft = 0;
  private owed: Owed[] = [];
  /** Bumped by `forget()`, so nothing learnt from the old distro is kept. */
  private generation = 0;

  constructor(private readonly deps: HandoffDeps) {}

  start(): void {
    if (this.started) return;
    this.started = true;
    void this.tick();
  }

  /** Stop polling. A pass already under way finishes what crr has claimed for it, launching nothing more. */
  stop(): void {
    this.started = false;
    this.clearNext();
  }

  /** The distro changed: what was owed, and the pace, belonged to the other one. */
  forget(): void {
    this.generation += 1;
    this.owed = [];
    this.served = undefined;
    this.burstLeft = 0;
  }

  private clearNext(): void {
    const cancel = this.cancelNext;
    this.cancelNext = undefined;
    cancel?.();
  }

  private async tick(): Promise<void> {
    if (this.inFlight || !this.started) return;
    this.inFlight = true;
    let delay: number;
    try {
      delay = await this.pass();
    } catch {
      // Nothing in a pass should throw; if something does, the loop lives on.
      delay = this.pace();
    } finally {
      this.inFlight = false;
    }
    if (!this.started) return;
    this.clearNext();
    this.cancelNext = this.deps.schedule(() => {
      this.cancelNext = undefined;
      void this.tick();
    }, delay);
  }

  /** The delay before the next pass; uses up one quick poll if any are owed. */
  private pace(): number {
    const delay = pollDelayMs({ served: this.served, burstLeft: this.burstLeft });
    if (this.burstLeft > 0) this.burstLeft -= 1;
    return delay;
  }

  /** The gate's refusal, or undefined when a `wsl.exe -d` call may run now. */
  private async refusal(): Promise<string | undefined> {
    try {
      return await this.deps.gate();
    } catch (e) {
      // A gate that cannot answer has not said yes.
      return message(e) || 'the never-wake check failed';
    }
  }

  /** One pass: deliver what is owed, poll, handle what crr served. Returns the delay before the next. */
  private async pass(): Promise<number> {
    const distro = this.deps.distro();
    if (distro === undefined) return this.pace();
    const generation = this.generation;
    const stale = (): boolean =>
      this.deps.distro() !== distro || generation !== this.generation;

    if ((await this.refusal()) !== undefined || stale()) return this.pace();
    let client: HandoffClient | { error: string };
    try {
      client = await this.deps.client();
    } catch (e) {
      client = { error: message(e) };
    }
    if ('error' in client) return HANDOFF_SLOW_POLL_MS;
    // The client is the distro's that was current when it was asked for.
    if (stale()) return this.pace();

    await this.flush(client, distro);

    let poll: TrayPollResult;
    try {
      poll = await client.trayPoll(this.deps.appVersion(), this.deps.pid);
    } catch (e) {
      poll = { ok: false, error: message(e), exit: -1, mismatch: false, unread: [] };
    }
    if (!poll.ok) {
      // crr claimed these for this poll, and the app opened nothing for them.
      for (const id of poll.unread) {
        await this.answer(client, distro, id, {
          ok: false,
          error: answerText(`refused: the tray app could not read this request (${poll.error})`),
        });
      }
      // A crr this app cannot talk to: from before `crr tray`, or past it.
      return poll.mismatch ? HANDOFF_SLOW_POLL_MS : this.pace();
    }
    if (!stale()) this.served = poll.value.poll_interval_seconds;
    for (const request of poll.value.requests) {
      await this.handle(client, distro, request);
    }
    if (poll.value.requests.length > 0) this.burstLeft = HANDOFF_BURST_POLLS;
    return this.pace();
  }

  /** Decide on one request crr served to a poll of `distro`, act, and answer. */
  private async handle(client: HandoffClient, distro: string, request: TabRequest): Promise<void> {
    const decision = decide(request, distro);
    if (!decision.run) {
      await this.answer(client, distro, request.id, { ok: false, error: decision.reason });
      return;
    }
    if (!this.started) {
      await this.answer(client, distro, request.id, {
        ok: false,
        error: 'the tray app is stopping',
      });
      return;
    }
    // The tab runs `wsl.exe -d`, which would boot a distro stopped since the poll.
    const refusal = await this.refusal();
    if (refusal !== undefined) {
      await this.answer(client, distro, request.id, {
        ok: false,
        error: answerText(`the tray app may not touch WSL now: ${refusal}`),
      });
      return;
    }
    let outcome: LaunchOutcome;
    try {
      outcome = await this.deps.launch(decision.args);
    } catch (e) {
      // It may have run: only "cannot tell" is honest.
      outcome = { kind: 'unknown', detail: message(e) };
    }
    const answer: TrayAnswer =
      outcome.kind === 'opened'
        ? { ok: true }
        : outcome.kind === 'failed'
          ? { ok: false, error: answerText(outcome.detail) }
          : { ok: null, unconfirmed: answerText(outcome.detail) };
    await this.answer(client, distro, request.id, answer);
  }

  /** Tell crr, through the gate; an answer that cannot go now is owed. */
  private async answer(
    client: HandoffClient,
    distro: string,
    id: string,
    answer: TrayAnswer,
  ): Promise<void> {
    const owed: Owed = { id, answer, distro, since: this.deps.now() };
    if ((await this.refusal()) !== undefined) {
      this.keep(owed);
      return;
    }
    await this.deliver(client, owed);
  }

  private keep(owed: Owed): void {
    // After a distro change nothing is owed to the old one any more.
    if (this.deps.distro() === owed.distro) this.owed.push(owed);
  }

  private async deliver(client: HandoffClient, owed: Owed): Promise<void> {
    let result: CrrResult<string>;
    try {
      result = await client.trayDone(owed.id, owed.answer);
    } catch (e) {
      result = { ok: false, error: message(e), exit: -1, mismatch: false };
    }
    // Exit 1 and 2 are crr's own answer (withdrawn, already answered, not a
    // request): final. Anything else never reached crr, so try again later.
    if (!result.ok && result.exit !== 1 && result.exit !== 2) this.keep(owed);
  }

  /** Deliver what is owed to this distro's crr; drop what crr stopped waiting for. */
  private async flush(client: HandoffClient, distro: string): Promise<void> {
    const owed = this.owed;
    this.owed = [];
    for (const one of owed) {
      if (this.deps.now() - one.since > HANDOFF_ANSWER_KEEP_MS) continue;
      if (one.distro !== distro) {
        this.owed.push(one);
        continue;
      }
      await this.deliver(client, one);
    }
  }
}
