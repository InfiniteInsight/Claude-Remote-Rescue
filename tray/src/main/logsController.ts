import type { CrrResult, LogService } from './crrClient.js';
import {
  LOGS_LINES,
  LOGS_POLL_MS,
  logsRefreshAllowed,
  logsView,
  type LogsView,
} from './logsView.js';

/**
 * The Logs tab's refresh loop, without Electron.
 *
 * One refresh at a time: the next is scheduled `LOGS_POLL_MS` after the
 * previous one finishes, and only while the tab is on screen and not paused.
 * Each refresh takes the never-wake gate afresh before it touches `wsl.exe -d`
 * (including the crr path lookup), so a Logs tab left open can never boot WSL
 * or undo a hold.
 */

/** The one crr call the tab makes; `CrrClient` has it. */
export interface LogsClient {
  logs(service: LogService, lines: number): Promise<CrrResult<string>>;
}

export interface LogsDeps {
  /** Whether the Logs tab is the one showing, and whether the window is visible (not hidden or minimized). */
  onScreen(): { tabVisible: boolean; windowVisible: boolean };
  /** The fresh never-wake check: undefined when a `wsl.exe -d` call may run, else why not. */
  gate(): Promise<string | undefined>;
  /** Resolving the crr path is itself a `wsl.exe -d` call: asked for only after the gate. */
  client(): Promise<LogsClient | { error: string }>;
  schedule(fn: () => void, ms: number): () => void;
  /** What the tab shows changed: push a fresh view. */
  onChange(): void;
}

function message(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

function failed(error: string): CrrResult<never> {
  return { ok: false, error, exit: -1, mismatch: false };
}

export class LogsController {
  private service: LogService = 'revive';
  private paused = false;
  private result: CrrResult<string> | undefined;
  private refusal: string | undefined;
  private inFlight = false;
  /** Set when the service (or distro) changed mid-refresh: refresh again as soon as it ends. */
  private again = false;
  private cancelNext: (() => void) | undefined;
  /** Bumped by `forget()`, so an answer asked of the old distro is dropped. */
  private generation = 0;

  constructor(private readonly deps: LogsDeps) {}

  view(): LogsView {
    return logsView({
      service: this.service,
      paused: this.paused,
      result: this.result,
      refusal: this.refusal,
    });
  }

  /**
   * The tab or the window was shown or hidden. Shown: refresh now. Hidden:
   * stop. A refresh already under way is left to finish and schedule (or not).
   */
  wake(): void {
    if (this.inFlight) return;
    this.refreshNow();
  }

  setService(service: LogService): void {
    if (service === this.service) return;
    this.service = service;
    this.restart();
  }

  /** Pause holds the text as it is; Resume refreshes at once. */
  setPaused(paused: boolean): void {
    if (paused === this.paused) return;
    this.paused = paused;
    this.clearNext();
    this.deps.onChange();
    if (!paused && !this.inFlight) this.refreshNow();
  }

  /** The distro changed: the text on screen is another machine's. */
  forget(): void {
    this.generation += 1;
    this.restart();
  }

  /** Drop what is shown and read afresh, once. */
  private restart(): void {
    this.result = undefined;
    this.refusal = undefined;
    this.deps.onChange();
    if (this.inFlight) this.again = true;
    else this.refreshNow();
  }

  private refreshNow(): void {
    this.clearNext();
    void this.refresh();
  }

  private clearNext(): void {
    const cancel = this.cancelNext;
    this.cancelNext = undefined;
    cancel?.();
  }

  /** The part of `logsRefreshAllowed` that needs no `wsl.exe` call. */
  private wanted(): boolean {
    return logsRefreshAllowed({ ...this.deps.onScreen(), paused: this.paused, gate: true });
  }

  private async read(service: LogService): Promise<CrrResult<string>> {
    try {
      const client = await this.deps.client();
      if ('error' in client) return failed(`crr not found: ${client.error}`);
      return await client.logs(service, LOGS_LINES);
    } catch (e) {
      return failed(message(e));
    }
  }

  private async refresh(): Promise<void> {
    if (this.inFlight || !this.wanted()) return;
    this.inFlight = true;
    const service = this.service;
    const generation = this.generation;
    const current = (): boolean => service === this.service && generation === this.generation;
    let refusal: string | undefined;
    let result: CrrResult<string> | undefined;
    try {
      try {
        refusal = await this.deps.gate();
      } catch (e) {
        // A gate that cannot answer has not said yes.
        refusal = message(e);
      }
      // Read again what could have changed while the gate was being taken.
      const allowed = logsRefreshAllowed({
        ...this.deps.onScreen(),
        paused: this.paused,
        gate: refusal === undefined,
      });
      if (allowed && current()) result = await this.read(service);
    } finally {
      this.inFlight = false;
    }
    // An answer for a service no longer chosen, or one that lands after
    // Pause, is dropped: Pause holds the text.
    if (current() && !this.paused) {
      if (refusal !== undefined) {
        this.refusal = refusal;
        this.deps.onChange();
      } else if (result !== undefined) {
        this.refusal = undefined;
        this.result = result;
        this.deps.onChange();
      }
    }
    if (this.again) {
      this.again = false;
      this.refreshNow();
      return;
    }
    if (this.wanted()) {
      this.clearNext();
      this.cancelNext = this.deps.schedule(() => {
        this.cancelNext = undefined;
        void this.refresh();
      }, LOGS_POLL_MS);
    }
  }
}
