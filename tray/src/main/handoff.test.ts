import { describe, expect, it } from 'vitest';
import type { TabRequest } from './contracts.js';
import {
  ANSWER_TEXT_MAX,
  HANDOFF_BURST_MS,
  HANDOFF_MAX_POLL_MS,
  HANDOFF_MIN_POLL_MS,
  HANDOFF_POLL_MS,
  answerText,
  decide,
  pollDelayMs,
  wtEscape,
} from './handoff.js';

const DISTRO = 'Ubuntu-24.04';

function request(over: Partial<TabRequest> = {}): TabRequest {
  return {
    id: '0123456789abcdef0123456789abcdef',
    argv: ['tmux', 'attach', '-t', 'crr-8a1b2c3d'],
    cwd: null,
    title: '',
    created_at: 1798788051.08,
    distro: DISTRO,
    profile: '',
    ...over,
  };
}

/** The args of a request that must run. */
function run(over: Partial<TabRequest> = {}, polled = DISTRO): string[] {
  const decision = decide(request(over), polled);
  if (!decision.run) throw new Error(`refused: ${decision.reason}`);
  return decision.args;
}

/** The reason of a request that must be refused. */
function refused(over: Partial<TabRequest> = {}, polled = DISTRO): string {
  const decision = decide(request(over), polled);
  if (decision.run) throw new Error(`ran: ${JSON.stringify(decision.args)}`);
  return decision.reason;
}

describe('wtEscape', () => {
  it("escapes Windows Terminal's command separator the way crr does", () => {
    // crr/adapters/tab_spawn_windows.py `_wt_escape` (#203): every `;`
    // becomes `\;`, and nothing else changes.
    expect(wtEscape('status job-control full; claude --resume x')).toBe(
      'status job-control full\\; claude --resume x',
    );
    expect(wtEscape(';;')).toBe('\\;\\;');
    expect(wtEscape('no separator')).toBe('no separator');
    expect(wtEscape('a\\b')).toBe('a\\b');
  });
});

describe('decide: what the app will run', () => {
  it('runs tmux attach in the request’s own distro', () => {
    expect(run()).toEqual([
      'new-tab', 'wsl.exe', '-d', DISTRO, '-e', 'tmux', 'attach', '-t', 'crr-8a1b2c3d',
    ]);
  });

  it('passes the profile and the working directory the request carries', () => {
    expect(run({ profile: 'Ubuntu (crr)', cwd: '/home/u/my project' })).toEqual([
      'new-tab', '-p', 'Ubuntu (crr)', 'wsl.exe', '-d', DISTRO, '--cd', '/home/u/my project',
      '-e', 'tmux', 'attach', '-t', 'crr-8a1b2c3d',
    ]);
  });

  it('passes a title when the request has one', () => {
    expect(run({ title: 'my project' })).toEqual([
      'new-tab', '--title', 'my project', 'wsl.exe', '-d', DISTRO,
      '-e', 'tmux', 'attach', '-t', 'crr-8a1b2c3d',
    ]);
  });

  it.each([
    ['crr', ['crr', 'status']],
    ['fish', ['fish', '-i', '-C', 'claude --resume x']],
    ['bash', ['bash', '-i', '-c', 'claude --resume x']],
    ['zsh', ['zsh', '-i', '-c', 'claude --resume x']],
  ])('runs %s', (_name, argv) => {
    const args = run({ argv });
    expect(args.slice(args.indexOf('-e') + 1)).toEqual(argv);
  });

  it('escapes ; in an argument, so it cannot start a second wt.exe command', () => {
    // What crr's Un-tmux of a fish session really sends (FISH_OWN_JOB_GROUP).
    const argv = ['fish', '-i', '-C', 'status job-control full; claude --resume 8a1b2c3d'];
    const args = run({ argv });
    expect(args.slice(args.indexOf('-e') + 1)).toEqual([
      'fish', '-i', '-C', 'status job-control full\\; claude --resume 8a1b2c3d',
    ]);
    expect(args.some((a) => /(^|[^\\]);/.test(a))).toBe(false);
  });

  it('escapes ; in every argument, hostile ones included', () => {
    const args = run({
      argv: ['bash', '-c', 'true', ';', 'new-tab', 'cmd.exe', '; new-tab ;powershell.exe'],
      cwd: '/home/u/a;new-tab cmd.exe',
      profile: 'x; new-tab cmd.exe',
      title: 't;new-tab cmd.exe',
    });
    expect(args).toEqual([
      'new-tab', '-p', 'x\\; new-tab cmd.exe', '--title', 't\\;new-tab cmd.exe',
      'wsl.exe', '-d', DISTRO, '--cd', '/home/u/a\\;new-tab cmd.exe',
      '-e', 'bash', '-c', 'true', '\\;', 'new-tab', 'cmd.exe', '\\; new-tab \\;powershell.exe',
    ]);
    // No argument holds a `;` that Windows Terminal would split at.
    for (const a of args) expect(/(^|[^\\]);/.test(a)).toBe(false);
  });

  it.each([
    [['sh', '-c', 'id']],
    [['cmd.exe', '/c', 'calc.exe']],
    [['powershell.exe']],
    [['wsl.exe', '-u', 'root']],
    [['claude', '--resume', 'x']],
    [['/usr/bin/bash', '-c', 'id']],
    [['./bash']],
    [['BASH']],
    [['bash ']],
    [['tmux-evil']],
    [['-e']],
  ])('refuses argv %j: not on the allowlist', (argv) => {
    expect(refused({ argv })).toMatch(/^refused: .*does not run/);
  });

  it.each([
    [['tmux']],
    [['tmux', 'new-session', '-d', 'evil']],
    [['tmux', 'kill-server']],
    [['tmux', 'run-shell', 'id']],
    [['tmux', '-L', 'other', 'attach']],
    [['tmux', 'attach-session', '-t', 'x']],
    [['tmux', 'ATTACH']],
  ])('refuses %j: tmux is allowed only as `tmux attach`', (argv) => {
    expect(refused({ argv })).toMatch(/^refused: .*tmux attach/);
  });

  it('refuses a request from another distro', () => {
    expect(refused({ distro: 'Debian' })).toMatch(/distro/);
    expect(refused({ distro: 'Ubuntu-24.04 --system' })).toMatch(/distro/);
    expect(refused({ distro: '' })).toMatch(/distro/);
  });

  it('runs the tab in the distro the request names, once it is the one polled', () => {
    // wsl.exe matches distro names without regard to case, so the app does
    // too. The name on the command line is the request's own.
    const args = run({ distro: 'ubuntu-24.04' });
    expect(args.slice(0, 4)).toEqual(['new-tab', 'wsl.exe', '-d', 'ubuntu-24.04']);
  });

  it('refuses a distro name Windows Terminal would not pass on intact', () => {
    expect(refused({ distro: 'My "Distro"' }, 'My "Distro"')).toMatch(/double quote/);
    expect(refused({ distro: '-u' }, '-u')).toMatch(/option/);
  });

  it('refuses everything while the app has no distro of its own', () => {
    expect(refused({}, '')).toMatch(/distro/);
  });

  it.each([
    ['an argument', { argv: ['bash', '-c', 'echo "hi"'] }],
    ['the working directory', { cwd: '/home/u/a" -u root -e bash "' }],
    ['the profile', { profile: 'x" ; new-tab cmd.exe "' }],
    ['the title', { title: 'a"b' }],
  ])('refuses a double quote in %s', (_what, over) => {
    // Windows Terminal re-quotes an argument without escaping a quote inside
    // it, so a quote could end the argument early and add wsl.exe options.
    expect(refused(over)).toMatch(/double quote/);
  });

  it.each([
    ['a newline', 'a\nb'],
    ['a tab', 'a\tb'],
    ['a NUL', 'a\u0000b'],
    ['an escape', 'a\u001bb'],
    ['a carriage return', 'a\rb'],
  ])('refuses %s anywhere', (_what, text) => {
    expect(refused({ argv: ['bash', '-c', text] })).toMatch(/control character/);
    expect(refused({ cwd: `/home/u/${text}` })).toMatch(/control character/);
    expect(refused({ profile: text })).toMatch(/control character/);
    expect(refused({ title: text })).toMatch(/control character/);
  });

  it('refuses an empty argument, which Windows Terminal would drop', () => {
    expect(refused({ argv: ['bash', '-c', '', 'x'] })).toMatch(/empty argument/);
  });

  it('refuses a spaced argument that ends with a backslash', () => {
    // The backslash would escape the quote Windows Terminal closes it with.
    expect(refused({ argv: ['bash', '-c', 'echo a \\'] })).toMatch(/backslash/);
    expect(refused({ cwd: '/home/u/my dir\\' })).toMatch(/backslash/);
    // Without a space nothing quotes it, so it is passed as it is.
    expect(run({ argv: ['bash', '-c', 'a\\'] }).at(-1)).toBe('a\\');
  });

  it.each([
    ['relative', 'proj'],
    ['home-relative', '~/proj'],
    ['an option', '--cd'],
    ['a Windows path', 'C:\\Users\\u'],
    ['a UNC path', '\\\\wsl.localhost\\Ubuntu\\home'],
    ['empty', ''],
  ])('refuses a %s working directory', (_what, cwd) => {
    expect(refused({ cwd })).toMatch(/working directory/);
  });

  it.each([
    ['-w'],
    ['--window'],
    ['/?'],
  ])('refuses a profile or title that wt.exe could read as an option: %s', (text) => {
    expect(refused({ profile: text })).toMatch(/profile/);
    expect(refused({ title: text })).toMatch(/title/);
  });

  it('refuses an empty argv without throwing', () => {
    expect(refused({ argv: [] })).toMatch(/^refused: /);
  });

  it('every refusal is one short line', () => {
    const reason = refused({ argv: ['x'.repeat(5000), 'y\nz'] });
    expect(reason).not.toMatch(/[\r\n]/);
    expect(reason.length).toBeLessThanOrEqual(ANSWER_TEXT_MAX);
  });
});

describe('answerText', () => {
  it('makes one capped line with no control characters', () => {
    expect(answerText('spawn wt.exe ENOENT\n  at foo\r\n\tbar\u0000')).toBe(
      'spawn wt.exe ENOENT at foo bar',
    );
    expect(answerText('x'.repeat(1000))).toHaveLength(ANSWER_TEXT_MAX);
    expect(answerText('x'.repeat(1000)).endsWith('…')).toBe(true);
    expect(answerText('   ')).toBe('');
  });
});

describe('pollDelayMs', () => {
  it('is about two seconds until crr says otherwise', () => {
    expect(HANDOFF_POLL_MS).toBe(2_000);
    expect(pollDelayMs({ served: undefined, burstLeft: 0 })).toBe(HANDOFF_POLL_MS);
  });

  it('follows the interval crr serves, so crr’s idea of a fresh heartbeat holds', () => {
    expect(pollDelayMs({ served: 3.5, burstLeft: 0 })).toBe(3_500);
  });

  it('keeps a served interval inside sane bounds', () => {
    expect(pollDelayMs({ served: 0.01, burstLeft: 0 })).toBe(HANDOFF_MIN_POLL_MS);
    expect(pollDelayMs({ served: 1e9, burstLeft: 0 })).toBe(HANDOFF_MAX_POLL_MS);
    expect(pollDelayMs({ served: Number.NaN, burstLeft: 0 })).toBe(HANDOFF_POLL_MS);
    expect(pollDelayMs({ served: -5, burstLeft: 0 })).toBe(HANDOFF_POLL_MS);
  });

  it('polls sooner right after a tab, since crr opens several in a row', () => {
    expect(pollDelayMs({ served: 2, burstLeft: 2 })).toBe(HANDOFF_BURST_MS);
    expect(HANDOFF_BURST_MS).toBeLessThan(HANDOFF_MIN_POLL_MS + 1);
    // Never slower than the ordinary pace.
    expect(pollDelayMs({ served: 0.1, burstLeft: 1 })).toBe(HANDOFF_BURST_MS);
  });
});
