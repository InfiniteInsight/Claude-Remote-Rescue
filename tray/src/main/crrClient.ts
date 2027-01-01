import {
  ContractError,
  NotJsonError,
  parseConfig,
  parseQr,
  parseServiceStatus,
  parseSessionCounts,
  type ConfigPayload,
  type QrInfo,
  type ServiceStatus,
  type SessionCounts,
} from './contracts';
import { fullError, summarizeError } from './summarizeError';
import type { CommandResult, RunArgv } from './wsl';

/**
 * Prints where crr's deployed launcher lives. A fixed constant, never
 * interpolated: it is the one `sh -c` the app runs, because `wsl.exe -e` has no
 * PATH and no shell to expand $HOME.
 */
export const CRR_PATH_SCRIPT =
  'printf "%s" "${XDG_STATE_HOME:-$HOME/.local/state}/crr/app/bin/crr"';

export type CrrResult<T> =
  /** `note`: what crr said on stderr beside a success, such as what to run for a change to take effect. */
  | { ok: true; value: T; note?: string }
  | { ok: false; error: string; exit: number; mismatch: boolean };

/** The services `crr logs --service` reads. */
export type LogService = 'revive' | 'web' | 'awake';
/** The services `crr service restart --service` restarts. */
export type RestartService = 'web' | 'awake';

/**
 * argparse's own two complaints about a subcommand or flag it does not know.
 * Matched with argparse's `error: ` framing, not the bare words: crr's
 * refusal of a setting echoes what the user typed, which could be those words.
 */
const USAGE_ERROR = /error: (argument [^\n]*: invalid choice|unrecognized arguments)/;

/** An older crr rejecting a subcommand or flag this app uses. */
function isUsageError(r: CommandResult): boolean {
  return r.code === 2 && USAGE_ERROR.test(r.stderr);
}

async function runSafely(run: RunArgv, argv: readonly string[]): Promise<CommandResult> {
  try {
    return await run(argv);
  } catch (e) {
    // A RunArgv should never reject; if one does, report it like a wsl.exe failure.
    return { code: -1, stdout: '', stderr: e instanceof Error ? e.message : String(e) };
  }
}

export async function resolveCrrPath(
  run: RunArgv,
): Promise<{ ok: true; path: string } | { ok: false; error: string }> {
  const found = await runSafely(run, ['sh', '-c', CRR_PATH_SCRIPT]);
  const path = found.stdout.trim();
  if (found.code !== 0 || path === '') {
    const why = summarizeError(found.stderr || found.stdout) || `exit ${found.code}`;
    return { ok: false, error: `could not locate crr: ${why}` };
  }
  const version = await runSafely(run, [path, '--version']);
  if (version.code !== 0 || !version.stdout.startsWith('crr ')) {
    const why =
      version.code !== 0
        ? summarizeError(version.stderr || version.stdout) || `exit ${version.code}`
        : 'unexpected --version output';
    return { ok: false, error: `crr is not runnable at ${path}: ${why}` };
  }
  return { ok: true, path };
}

export class CrrClient {
  constructor(
    private readonly run: RunArgv,
    private readonly crrPath: string,
  ) {}

  serviceStatus(): Promise<CrrResult<ServiceStatus>> {
    return this.json(['service', 'status', '--json'], parseServiceStatus);
  }

  sessionCounts(): Promise<CrrResult<SessionCounts>> {
    return this.json(['status', '--json'], parseSessionCounts);
  }

  qr(): Promise<CrrResult<QrInfo>> {
    return this.json(['qr', '--json'], parseQr);
  }

  start(): Promise<CrrResult<string>> {
    return this.message(['service', 'start']);
  }

  stop(): Promise<CrrResult<string>> {
    return this.message(['service', 'stop']);
  }

  /** Re-install the units; this is also what the refusal messages point to. */
  repair(): Promise<CrrResult<string>> {
    return this.message(['systemd', '--install']);
  }

  /** Every setting with its value, origin, type and apply rule. */
  configEffective(): Promise<CrrResult<ConfigPayload>> {
    return this.json(['config', '--effective', '--json'], parseConfig);
  }

  /**
   * Change a setting. crr validates the value and writes its own store; a
   * refusal comes back as crr's whole message. `--` keeps a key or value that
   * starts with `-` from being read as an option.
   */
  configSet(key: string, value: string): Promise<CrrResult<string>> {
    return this.message(['config', 'set', '--', key, value], 'full');
  }

  /** Drop a change made with `configSet`, so the key falls back to config.toml or its default. */
  configUnset(key: string): Promise<CrrResult<string>> {
    return this.message(['config', 'unset', '--', key], 'full');
  }

  /** The last `lines` journal lines of one of crr's services. Never `--follow`: nothing is left running in WSL. */
  async logs(service: LogService, lines: number): Promise<CrrResult<string>> {
    const r = await runSafely(this.run, [
      this.crrPath, 'logs', '--service', service, '--lines', String(lines),
    ]);
    if (r.code !== 0) return this.failure(r);
    // Only the end is trimmed: a continuation line's indent is part of the log.
    return { ok: true, value: r.stdout.replace(/\s+$/, '') };
  }

  /** Restart the dashboard or keep-awake. crr refuses a dashboard restart that would end sessions. */
  restart(service: RestartService): Promise<CrrResult<string>> {
    return this.message(['service', 'restart', '--service', service], 'full');
  }

  private failure(r: CommandResult, detail: 'short' | 'full' = 'short'): CrrResult<never> {
    // wsl.exe's own errors arrive on stdout with stderr empty.
    const raw = r.stderr || r.stdout;
    return {
      ok: false,
      error: (detail === 'full' ? fullError(raw) : summarizeError(raw)) || `exit ${r.code}`,
      exit: r.code,
      mismatch: isUsageError(r),
    };
  }

  private async json<T>(
    args: readonly string[],
    parse: (stdout: string) => T,
  ): Promise<CrrResult<T>> {
    const r = await runSafely(this.run, [this.crrPath, ...args]);
    if (r.code !== 0) return this.failure(r);
    try {
      return { ok: true, value: parse(r.stdout) };
    } catch (e) {
      // A parser only throws ContractError; anything else would be our own bug,
      // and still must not crash the poller.
      const message = e instanceof Error ? e.message : String(e);
      return {
        ok: false,
        error: summarizeError(message),
        exit: r.code,
        mismatch: e instanceof ContractError && !(e instanceof NotJsonError),
      };
    }
  }

  /**
   * A command whose answer is a line of text. With `detail` 'full', a refusal
   * keeps crr's whole message and a success keeps crr's stderr as `note`.
   */
  private async message(
    args: readonly string[],
    detail: 'short' | 'full' = 'short',
  ): Promise<CrrResult<string>> {
    const r = await runSafely(this.run, [this.crrPath, ...args]);
    if (r.code !== 0) return this.failure(r, detail);
    const note = detail === 'full' ? fullError(r.stderr) : '';
    return note === ''
      ? { ok: true, value: r.stdout.trim() }
      : { ok: true, value: r.stdout.trim(), note };
  }
}
