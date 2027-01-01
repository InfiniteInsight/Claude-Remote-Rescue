import { execFile } from 'node:child_process';
import { HANDOFF_LAUNCH_TIMEOUT_MS } from './handoff.js';
import type { LaunchOutcome } from './handoffController.js';
import { summarizeError } from './summarizeError.js';

/**
 * Starting `wt.exe` for a tab request (#161, step 4). The arguments come from
 * `decide` in handoff.ts and are passed as an argv array to `execFile`, which
 * starts the program directly: there is no shell and no command string.
 */

/** The subset of `child_process.execFile` this module uses, injectable for tests. */
export type WtExecFile = (
  file: string,
  args: readonly string[],
  opts: {
    /** Always false: the argv is never handed to cmd.exe. */
    shell: false;
    /**
     * Always false. wt.exe is the terminal itself, and it honours the show
     * state it is started with: started hidden, a tab that lands in a new
     * window could come up with nothing to see.
     */
    windowsHide: false;
    timeout: number;
    maxBuffer: number;
    encoding: 'utf8';
  },
  cb: (err: Error | null, stdout: string, stderr: string) => void,
) => void;

const defaultExec = execFile as unknown as WtExecFile;

/**
 * A launcher for `HandoffController`. Never rejects.
 *
 * What each ending means follows crr's own `wt` tier
 * (crr/adapters/tab_spawn_windows.py): exit 0 is the tab handed to Windows
 * Terminal; a process that could not be started, or a non-zero exit, opened
 * nothing; a wt.exe that outran its time limit may still open the tab (a cold
 * Windows Terminal is slow), so that is "cannot tell", never a failure.
 */
export function wtLauncher(
  exec: WtExecFile = defaultExec,
): (args: readonly string[]) => Promise<LaunchOutcome> {
  return (args) =>
    new Promise((resolve) => {
      try {
        exec(
          'wt.exe',
          args,
          {
            shell: false,
            windowsHide: false,
            timeout: HANDOFF_LAUNCH_TIMEOUT_MS,
            maxBuffer: 1024 * 1024,
            encoding: 'utf8',
          },
          (err, _stdout, stderr) => {
            if (!err) {
              resolve({ kind: 'opened' });
              return;
            }
            const e = err as { code?: unknown; killed?: unknown; syscall?: unknown };
            if (e.killed === true) {
              resolve({
                kind: 'unknown',
                detail: `wt.exe did not finish within ${HANDOFF_LAUNCH_TIMEOUT_MS / 1000}s`,
              });
              return;
            }
            const neverStarted =
              typeof e.code === 'string' &&
              typeof e.syscall === 'string' &&
              e.syscall.startsWith('spawn');
            if (neverStarted) {
              resolve({
                kind: 'failed',
                detail:
                  e.code === 'ENOENT'
                    ? 'wt.exe was not found (Windows Terminal is not installed, or its app execution alias is off)'
                    : `wt.exe could not be started: ${err.message}`,
              });
              return;
            }
            if (typeof e.code === 'number') {
              const said = summarizeError(String(stderr ?? ''));
              resolve({
                kind: 'failed',
                detail: `wt.exe exited with code ${e.code}${said === '' ? '' : `: ${said}`}`,
              });
              return;
            }
            resolve({ kind: 'unknown', detail: err.message });
          },
        );
      } catch (e) {
        resolve({ kind: 'unknown', detail: e instanceof Error ? e.message : String(e) });
      }
    });
}
