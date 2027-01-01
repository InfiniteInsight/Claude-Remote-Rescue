import type { CrrResult } from './crrClient.js';
import { reduce, type PollState } from './poll.js';

/**
 * Pure decisions behind main.ts's never-wake gates, its sleep bookkeeping and
 * its recovery from a moved crr, kept out of main.ts so they can be tested
 * without Electron.
 */

/**
 * Whether one of crr's units (by crr's name for it: 'watchdog', 'dashboard',
 * 'keep-awake') is running in this poll state. `undefined` when the state
 * carries no answer from crr, so "unknown" is never read as "stopped".
 */
export function unitActive(state: PollState | undefined, name: string): boolean | undefined {
  const service = state?.service;
  if (service === undefined) return undefined;
  return service.services.some((u) => u.name === name && u.active);
}

/** Whether the dashboard unit is active in this poll state. */
export function dashboardActive(state: PollState | undefined): boolean {
  return unitActive(state, 'dashboard') ?? false;
}

/**
 * The part of `qrGate` that needs no `wsl.exe` call: the latest poll says the
 * distro is running with the dashboard up, and the machine is not asleep or
 * just waking (before a fresh poll has landed). Checked first, so a phone-link
 * refresh that cannot pass never even lists the running distros.
 */
export function qrStateAllows(state: PollState | undefined, suspended: boolean): boolean {
  return state !== undefined && state.wsl === 'running' && dashboardActive(state) && !suspended;
}

/** What `wslCallGate` reads; the phone link's `qrGate` reads the same. */
export type WslGateInput = QrGateInput;

/** Why the last poll alone forbids a `wsl.exe -d` call, or undefined when it does not. */
function stateRefusal(state: PollState | undefined, suspended: boolean): string | undefined {
  if (suspended) return 'Waiting for a fresh check of WSL after sleep…';
  if (state === undefined) return 'Checking crr…';
  if (state.wsl !== 'running') return state.statusLine;
  return undefined;
}

/**
 * Why an automatic `wsl.exe -d` call must not run now, or undefined when it
 * may. The reasons are the poller's own status lines, so a tab that cannot
 * read crr says the same thing as the tray.
 */
export function wslCallRefusal(input: WslGateInput): string | undefined {
  const fromState = stateRefusal(input.state, input.suspended);
  if (fromState !== undefined) return fromState;
  // The poller's never-wake rules, on the fresh listing and the live hold.
  const fresh = reduce({ running: input.running, distro: input.distro, held: input.held });
  return fresh.wsl === 'running' ? undefined : fresh.statusLine;
}

/**
 * May an automatic call (a log refresh, loading the settings) run
 * `wsl.exe -d`? Every such call boots a stopped distro, and the latest poll
 * can be several seconds old: a `wsl --shutdown` since then would be undone by
 * it. So besides what the poll said, a fresh listing taken just before the
 * call must show the distro running and a live read must find no hold.
 * Listing running distros and reading the hold never boot anything.
 */
export function wslCallGate(input: WslGateInput): boolean {
  return wslCallRefusal(input) === undefined;
}

const DASHBOARD_DOWN = 'The dashboard is not running';

export interface FreshGateDeps {
  /** `wsl.exe -l --running -q`: lists without booting anything. */
  runningDistros(): Promise<string[] | undefined>;
  distro(): string | undefined;
  /** crr's hold, read live. */
  held(): boolean;
  /** The latest poll state. */
  state(): PollState | undefined;
  suspended(): boolean;
}

/**
 * Take the fresh readings `wslCallGate` needs, in the one safe order, and
 * answer why the call must not run (undefined: it may). The last poll is
 * checked first, so a call that cannot pass never even lists the distros;
 * then the listing; then the hold, the state and the sleep flag are read
 * after it, since the listing takes a moment. With `needs` 'dashboard' the
 * dashboard unit must be up as well (the phone link asks the dashboard).
 */
export async function freshWslGate(
  deps: FreshGateDeps,
  needs: 'wsl' | 'dashboard' = 'wsl',
): Promise<string | undefined> {
  const state = deps.state();
  const suspended = deps.suspended();
  const before =
    stateRefusal(state, suspended) ??
    (needs === 'dashboard' && !qrStateAllows(state, suspended) ? DASHBOARD_DOWN : undefined);
  if (before !== undefined) return before;
  const distro = deps.distro();
  let running: string[] | undefined;
  try {
    running = await deps.runningDistros();
  } catch {
    running = undefined;
  }
  if (deps.distro() !== distro) return 'The WSL distro changed';
  let held: boolean;
  try {
    held = deps.held();
  } catch {
    // When in doubt, do not touch WSL.
    held = true;
  }
  const input = { running, distro, held, state: deps.state(), suspended: deps.suspended() };
  const refusal = wslCallRefusal(input);
  if (refusal !== undefined) return refusal;
  return needs === 'dashboard' && !qrGate(input) ? DASHBOARD_DOWN : undefined;
}

export interface QrGateInput {
  /** `wsl.exe -l --running -q`, read just before the call; undefined when wsl.exe could not run. */
  running: string[] | undefined;
  distro: string | undefined;
  /** crr's hold, read just before the call. */
  held: boolean;
  /** The latest poll state, which can be several seconds old. */
  state: PollState | undefined;
  suspended: boolean;
}

/**
 * May the phone-link refresh run `crr qr`? That is a `wsl.exe -d` call, and the
 * latest poll can be several seconds old: a `wsl --shutdown` since then would
 * be undone by it. So besides what the poll said, a fresh listing taken just
 * before the call must show the distro running and a live read must find no
 * hold. Listing running distros and reading the hold never boot anything.
 */
export function qrGate(input: QrGateInput): boolean {
  return wslCallGate(input) && dashboardActive(input.state);
}

/**
 * Share one in-flight lookup among callers that ask for the same key, and
 * never across keys. The crr path lookup is keyed by distro: sharing it
 * across a distro switch handed the new distro the old one's path.
 */
export function inFlightByKey<T>(): (key: string, start: () => Promise<T>) => Promise<T> {
  let current: { key: string; promise: Promise<T> } | undefined;
  return (key, start) => {
    if (current !== undefined && current.key === key) return current.promise;
    const mine = { key, promise: start() };
    current = mine;
    const clear = (): void => {
      if (current === mine) current = undefined;
    };
    mine.promise.then(clear, clear);
    return mine.promise;
  };
}

/**
 * Sleep bookkeeping for main.ts, counted rather than timed. Every suspend and
 * resume bumps an epoch, and each poll records the epoch it began under. A
 * clock comparison went wrong when the clock stepped backwards after a resume
 * (an NTP correction on wake): every poll then looked older than the resume,
 * was dropped and re-polled at once, back to back. An epoch only goes up.
 *
 * `suspended` is set by a suspend and stays set until a poll that began at or
 * after the resume lands: nothing may act on what the app knew before the
 * machine slept, since WSL may have shut down meanwhile.
 */
export class SleepTracker {
  private epoch = 0;
  /** The epoch of the resume we are waiting on a fresh poll for. */
  private resumeEpoch: number | undefined;
  /** The epoch the latest poll began under. */
  private pollEpoch = 0;
  private asleep = false;

  /** Asleep, or awake with no poll begun since the resume having landed yet. */
  get suspended(): boolean {
    return this.asleep;
  }

  /** The machine is going to sleep. */
  suspend(): void {
    this.epoch += 1;
    this.asleep = true;
    this.resumeEpoch = undefined;
  }

  /** The machine woke. */
  resume(): void {
    this.epoch += 1;
    if (this.asleep) this.resumeEpoch = this.epoch;
  }

  /**
   * The user did something explicit (Refresh, Start, Stop, Repair, chose a
   * distro, opened the window). Nobody acts on a sleeping machine, so if we
   * still think it is asleep, Windows' resume was missed and the app would
   * stay frozen: count this as the resume. A poll already under way is still
   * not trusted; the next one ends the suspension. Returns whether it counted,
   * so the caller restarts the paused poller.
   */
  userActed(): boolean {
    if (!this.asleep) return false;
    this.resume();
    return true;
  }

  /** A poll is beginning (its first step, the running-distros check). */
  pollStarted(): void {
    this.pollEpoch = this.epoch;
  }

  /**
   * A poll landed. 'use' it (and stop being suspended, if we were); 'drop' it
   * while still asleep; or, for a poll that began before the resume, drop it
   * and 'repoll'. A poll that begins after the resume is always used, so this
   * asks for at most one repoll per resume.
   */
  pollLanded(): 'use' | 'drop' | 'repoll' {
    if (!this.asleep) return 'use';
    if (this.resumeEpoch === undefined) return 'drop';
    if (this.pollEpoch < this.resumeEpoch) return 'repoll';
    this.asleep = false;
    this.resumeEpoch = undefined;
    return 'use';
  }

  /** A mark that every poll beginning after this call reaches (see `polledSince`). */
  mark(): number {
    this.epoch += 1;
    return this.epoch;
  }

  /** Did the latest poll begin after `mark` was taken? */
  polledSince(mark: number): boolean {
    return this.pollEpoch >= mark;
  }
}

/**
 * The URL to hand `shell.openExternal`, or undefined to refuse. Only http and
 * https: the shell would pass any other scheme (`file:`, `ms-settings:`,
 * `search-ms:`, a UNC path) to whatever local handler claims it. Every
 * `shell.openExternal` in the app goes through this, whatever already checked
 * the URL upstream, and gets the re-serialized form, not the raw string.
 */
export function safeExternalUrl(raw: string): string | undefined {
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    return undefined;
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') return undefined;
  return url.href;
}

/**
 * Should a failed `service status` make the app forget its cached crr path?
 * When the launcher has moved or gone, the cached path fails with a not-found
 * error forever; forgetting it lets the next gated poll resolve it again. A
 * version mismatch is a different problem (crr runs, it just disagrees), and the
 * path is fine.
 */
export function shouldForgetCrrPath(result: CrrResult<unknown>): boolean {
  if (result.ok || result.mismatch) return false;
  return /no such file or directory|not found/i.test(result.error);
}
