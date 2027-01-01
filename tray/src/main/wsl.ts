/**
 * @license
 * Copyright 2025 Qwen Team
 * SPDX-License-Identifier: Apache-2.0
 * Modified for Claude-Remote-Rescue (crr), 2026.
 */
import { execFile } from 'node:child_process';

export interface CommandResult {
  code: number;
  stdout: string;
  stderr: string;
}

/**
 * Run an argv inside the WSL distro. `argv` is the crr path followed by its
 * arguments; it is never a shell string.
 */
export type RunArgv = (argv: readonly string[]) => Promise<CommandResult>;

/**
 * The subset of `child_process.execFile` this module uses, injectable for tests.
 * Always raw bytes: wsl.exe's own messages are UTF-16LE while the commands it
 * runs print UTF-8, so only `decodeWslOutput` can tell which a stream holds.
 */
export type ExecFile = (
  file: string,
  args: readonly string[],
  opts: {
    encoding: 'buffer';
    timeout: number;
    maxBuffer: number;
    /** Required: a GUI process spawning console wsl.exe must not flash a window. */
    windowsHide: boolean;
    /** Required: `wslEnv()`, so wsl.exe writes its own messages as UTF-8. */
    env: NodeJS.ProcessEnv;
  },
  cb: (err: Error | null, stdout: Buffer | string, stderr: Buffer | string) => void,
) => void;

/** One stream from `ExecFile`, decoded. */
function decodeStream(raw: Buffer | string): string {
  return Buffer.isBuffer(raw) ? decodeWslOutput(raw) : raw;
}

/**
 * The environment for every wsl.exe call: the app's own, plus `WSL_UTF8=1`.
 *
 * wsl.exe writes its own messages (a warning, an unknown distro) as UTF-16LE,
 * while the command it runs writes UTF-8. When both land on one stream, for
 * example a wsl.exe warning ahead of crr's error, no single decoding reads all
 * of it, and crr's part came out garbled. `WSL_UTF8=1` makes wsl.exe write
 * UTF-8 as well, so a stream has one encoding. It is a Windows-side variable
 * only: it is not passed into the distro. A wsl.exe too old to know it
 * ignores it, and `decodeWslOutput` still reads that one's UTF-16LE.
 */
export function wslEnv(base: NodeJS.ProcessEnv = process.env): NodeJS.ProcessEnv {
  return { ...base, WSL_UTF8: '1' };
}

/** Upper bound on any single wsl.exe call (measured ~1.4 s; allow headroom). */
export const WSL_TIMEOUT_MS = 20_000;

const defaultExec = execFile as unknown as ExecFile;

/**
 * Real impl. Runs `wsl.exe -d <distro> -e <argv...>` with no shell, so a distro
 * name or crr path can never be interpreted. Never rejects: a missing wsl.exe
 * resolves code -1, a timeout resolves code -1 with stderr 'timed out', and any
 * other failure resolves its exit code (1 when none is available).
 *
 * Both streams are decoded with `decodeWslOutput`: crr prints UTF-8, but when
 * wsl.exe itself fails (an unknown distro, a broken service) it prints its
 * message in UTF-16LE, on stdout, and exits 255. Read as UTF-8 that message
 * is NUL-laced and the status line would show nothing useful.
 */
export function realRunInDistro(
  distro: string,
  exec: ExecFile = defaultExec,
): RunArgv {
  return (argv) =>
    new Promise((resolve) => {
      exec(
        'wsl.exe',
        ['-d', distro, '-e', ...argv],
        {
          encoding: 'buffer',
          timeout: WSL_TIMEOUT_MS,
          maxBuffer: 16 * 1024 * 1024,
          windowsHide: true,
          env: wslEnv(),
        },
        (err, stdout, stderr) => {
          const out = decodeStream(stdout ?? '');
          const errText = decodeStream(stderr ?? '');
          if (!err) {
            resolve({ code: 0, stdout: out, stderr: errText });
            return;
          }
          const e = err as { code?: unknown; killed?: unknown };
          if (e.code === 'ENOENT') {
            resolve({ code: -1, stdout: '', stderr: 'wsl.exe not found' });
            return;
          }
          if (e.killed === true) {
            resolve({ code: -1, stdout: out, stderr: 'timed out' });
            return;
          }
          const code = typeof e.code === 'number' ? e.code : 1;
          resolve({ code, stdout: out, stderr: errText });
        },
      );
    });
}

/**
 * Decode raw `wsl.exe` output. With `WSL_UTF8=1` (see `wslEnv`) everything is
 * UTF-8. A wsl.exe that ignores the variable writes its own listings and
 * errors as UTF-16LE, so a NUL byte marks that encoding; anything else is
 * read as UTF-8.
 */
export function decodeWslOutput(buf: Buffer): string {
  return buf.includes(0) ? buf.toString('utf16le') : buf.toString('utf8');
}

/** Parse decoded `wsl.exe -l -q` output into a list of distro names. */
export function parseDistroList(raw: string): string[] {
  return raw
    .split('\n')
    .map((l) =>
      l
        .replace(/\r/g, '')
        .replace(/\s*\(Default\)\s*$/i, '')
        .trim(),
    )
    .filter((l) => l.length > 0);
}

/** Return the distro that `wsl.exe -l` marks `(Default)`, if any. */
export function parseDefaultDistro(raw: string): string | undefined {
  for (const line of raw.split('\n')) {
    const m = line.replace(/\r/g, '').match(/^(.*?)\s*\(Default\)\s*$/i);
    if (m && m[1].trim().length > 0) return m[1].trim();
  }
  return undefined;
}

/** Run a wsl.exe listing and return its decoded stdout (empty on failure). */
function runListing(
  args: readonly string[],
  exec: ExecFile,
): Promise<{ err: Error | null; text: string }> {
  return new Promise((resolve) => {
    exec(
      'wsl.exe',
      args,
      {
        encoding: 'buffer',
        timeout: WSL_TIMEOUT_MS,
        maxBuffer: 1024 * 1024,
        windowsHide: true,
        env: wslEnv(),
      },
      (err, stdout) => {
        resolve({ err, text: decodeStream(stdout ?? '') });
      },
    );
  });
}

/** Enumerate installed WSL distros (`wsl.exe -l -q`). */
export async function listDistros(exec: ExecFile = defaultExec): Promise<string[]> {
  const { text } = await runListing(['-l', '-q'], exec);
  return parseDistroList(text);
}

/** The distro marked `(Default)` in `wsl.exe -l`, if wsl.exe can be run. */
export async function defaultDistro(
  exec: ExecFile = defaultExec,
): Promise<string | undefined> {
  const { err, text } = await runListing(['-l'], exec);
  if (err) return undefined;
  return parseDefaultDistro(text);
}

/**
 * Running distros (`wsl.exe -l --running -q`). Returns undefined only when
 * wsl.exe cannot be run at all. A non-zero exit ("There are no running
 * distributions") and any other failure return [].
 */
export async function runningDistros(
  exec: ExecFile = defaultExec,
): Promise<string[] | undefined> {
  const { err, text } = await runListing(['-l', '--running', '-q'], exec);
  if (err) {
    return (err as { code?: unknown }).code === 'ENOENT' ? undefined : [];
  }
  return parseDistroList(text);
}
