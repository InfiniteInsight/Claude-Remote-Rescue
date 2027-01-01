import type { CrrResult, LogService } from './crrClient.js';

/**
 * The Logs tab, as data: crr's own service journals, read with `crr logs`.
 *
 * Refresh, don't follow. While the tab is on screen the last `LOGS_LINES`
 * lines are read again `LOGS_POLL_MS` after each answer, and replace the text.
 * There is no `crr logs --follow` child, so nothing can be left running
 * inside WSL, and every single read goes through the never-wake gate.
 */

/** Delay after a refresh finishes (never an interval), so refreshes cannot pile up. */
export const LOGS_POLL_MS = 3_000;

/** How many journal lines each refresh asks for. */
export const LOGS_LINES = 200;

/** `crr logs --service` ids, under the names the Control tab gives the same services. */
export const LOG_SERVICES = [
  { id: 'revive', label: 'Watchdog' },
  { id: 'web', label: 'Dashboard' },
  { id: 'awake', label: 'Keep-awake' },
] as const satisfies ReadonlyArray<{ id: LogService; label: string }>;

export function isLogService(v: unknown): v is LogService {
  return LOG_SERVICES.some((s) => s.id === v);
}

/**
 * May a log refresh run now? Only for a Logs tab that is actually on screen
 * and not paused, and only when the fresh never-wake gate (`freshWslGate`)
 * allowed it: a refresh is a `wsl.exe -d` call, which would boot a stopped
 * distro.
 */
export function logsRefreshAllowed(input: {
  tabVisible: boolean;
  windowVisible: boolean;
  paused: boolean;
  /** The fresh never-wake gate allowed a `wsl.exe -d` call. */
  gate: boolean;
}): boolean {
  return input.tabVisible && input.windowVisible && !input.paused && input.gate;
}

export interface LogsView {
  services: Array<{ id: LogService; label: string }>;
  service: LogService;
  paused: boolean;
  /** The journal text; empty when there is a `status` instead. */
  text: string;
  /** Shown in place of the text: loading, why a refresh was refused, or crr's error. */
  status?: string;
}

export interface LogsViewInput {
  service: LogService;
  paused: boolean;
  /** The last answer for this service. */
  result?: CrrResult<string>;
  /** Why the last refresh was not allowed to run: the poll's status line. */
  refusal?: string;
}

export function logsView(input: LogsViewInput): LogsView {
  const { result, refusal } = input;
  const view: LogsView = {
    services: [...LOG_SERVICES],
    service: input.service,
    paused: input.paused,
    text: '',
  };
  if (refusal !== undefined) {
    view.status = refusal;
  } else if (result === undefined) {
    view.status = 'Loading…';
  } else if (!result.ok) {
    view.status = result.mismatch
      ? 'This crr has no logs command — update crr.'
      : `Logs unavailable: ${result.error}`;
  } else if (result.value === '') {
    view.status = 'No log lines yet.';
  } else {
    view.text = result.value;
  }
  return view;
}
