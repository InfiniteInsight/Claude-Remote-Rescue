import { describe, expect, it } from 'vitest';
import { HANDOFF_LAUNCH_TIMEOUT_MS } from './handoff.js';
import { wtLauncher, type WtExecFile } from './wtLaunch.js';

type Reply = {
  err: (Error & { code?: unknown; killed?: unknown; syscall?: unknown }) | null;
  stderr?: string;
};

function fake(reply: Reply) {
  const calls: Array<{ file: string; args: string[]; opts: Parameters<WtExecFile>[2] }> = [];
  const exec: WtExecFile = (file, args, opts, cb) => {
    calls.push({ file, args: [...args], opts });
    cb(reply.err, '', reply.stderr ?? '');
  };
  return { exec, calls };
}

const failure = (
  fields: { code?: unknown; killed?: unknown; syscall?: unknown },
  message = 'Command failed',
) =>
  Object.assign(new Error(message), fields);

const ARGS = ['new-tab', 'wsl.exe', '-d', 'Ubuntu', '-e', 'tmux', 'attach', '-t', 'crr-1'];

describe('wtLauncher', () => {
  it('runs wt.exe with the argv as it is, and no shell', async () => {
    const { exec, calls } = fake({ err: null });
    expect(await wtLauncher(exec)(ARGS)).toEqual({ kind: 'opened' });
    expect(calls).toHaveLength(1);
    expect(calls[0].file).toBe('wt.exe');
    expect(calls[0].args).toEqual(ARGS);
    expect(calls[0].opts.shell).toBe(false);
    expect(calls[0].opts.timeout).toBe(HANDOFF_LAUNCH_TIMEOUT_MS);
  });

  it('never asks Windows to hide the window it starts', async () => {
    // wt.exe is the terminal itself: started hidden, a tab in a new window
    // could come up with no window to see.
    const { exec, calls } = fake({ err: null });
    await wtLauncher(exec)(ARGS);
    expect(calls[0].opts.windowsHide).toBe(false);
  });

  it('a missing wt.exe certainly opened nothing', async () => {
    const { exec } = fake({
      err: failure({ code: 'ENOENT', syscall: 'spawn wt.exe' }, 'spawn wt.exe ENOENT'),
    });
    const outcome = await wtLauncher(exec)(ARGS);
    expect(outcome).toMatchObject({ kind: 'failed' });
    expect(outcome.kind === 'failed' && outcome.detail).toMatch(/wt\.exe was not found/);
  });

  it('a process that could not be started certainly opened nothing', async () => {
    const { exec } = fake({
      err: failure({ code: 'EACCES', syscall: 'spawn wt.exe' }, 'spawn wt.exe EACCES'),
    });
    const outcome = await wtLauncher(exec)(ARGS);
    expect(outcome).toEqual({ kind: 'failed', detail: 'wt.exe could not be started: spawn wt.exe EACCES' });
  });

  it('a non-zero exit is a failure, with what wt.exe said', async () => {
    const { exec } = fake({ err: failure({ code: 3 }), stderr: 'bad option\r\n' });
    expect(await wtLauncher(exec)(ARGS)).toEqual({
      kind: 'failed',
      detail: 'wt.exe exited with code 3: bad option',
    });
  });

  it('a non-zero exit with nothing said is still a failure', async () => {
    const { exec } = fake({ err: failure({ code: 1 }) });
    expect(await wtLauncher(exec)(ARGS)).toEqual({ kind: 'failed', detail: 'wt.exe exited with code 1' });
  });

  it('a wt.exe that outran its time limit is unknown, never a failure', async () => {
    // A cold Windows Terminal can be slow and still open the tab.
    const { exec } = fake({ err: failure({ killed: true, code: null }) });
    const outcome = await wtLauncher(exec)(ARGS);
    expect(outcome.kind).toBe('unknown');
    expect(outcome.kind === 'unknown' && outcome.detail).toMatch(/15s/);
  });

  it('an ending it cannot classify is unknown', async () => {
    const { exec } = fake({ err: failure({ code: null }, 'killed by a signal') });
    expect((await wtLauncher(exec)(ARGS)).kind).toBe('unknown');
    // A string code that is not a failure to start: the process did run.
    const ran = fake({ err: failure({ code: 'ERR_CHILD_PROCESS_STDIO_MAXBUFFER' }) });
    expect((await wtLauncher(ran.exec)(ARGS)).kind).toBe('unknown');
  });

  it('an exec that throws is unknown, and never rejects', async () => {
    const exec: WtExecFile = () => {
      throw new Error('boom');
    };
    expect(await wtLauncher(exec)(ARGS)).toEqual({ kind: 'unknown', detail: 'boom' });
  });
});
