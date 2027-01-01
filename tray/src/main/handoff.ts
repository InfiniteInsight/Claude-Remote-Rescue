import type { TabRequest } from './contracts.js';

/**
 * The tab handoff's decisions, without Electron (#161, step 4).
 *
 * crr, inside WSL, cannot reliably open a Windows Terminal tab from a systemd
 * service, so it queues a request and this app, which lives in the user's
 * interactive Windows session, opens the tab. That makes the app something
 * that starts programs because a file in the distro said so, so what it will
 * start is fixed here and nowhere else:
 *
 *  - only `tmux attach …`, `crr …`, or a shell crr launches (fish, bash, zsh),
 *    named bare, never by a path;
 *  - only in the distro the request names, which must be the one the app
 *    polled: a request cannot send a tab into another distro;
 *  - every argument has Windows Terminal's `;` command separator escaped;
 *  - nothing Windows Terminal would pass on changed (see `unsafeText`).
 *
 * Anything else is refused with a reason, and the caller reports that reason
 * to crr: a refusal is never a silent drop.
 */

/** How often to ask crr for tab requests until crr names its own interval. */
export const HANDOFF_POLL_MS = 2_000;
/** The fastest and slowest the app follows an interval crr serves. */
export const HANDOFF_MIN_POLL_MS = 500;
export const HANDOFF_MAX_POLL_MS = 60_000;
/**
 * After a request was handled, ask again this soon, this many times: crr
 * opens tabs one after another (a revival pass), each queued only when the
 * one before it was answered.
 */
export const HANDOFF_BURST_MS = 500;
export const HANDOFF_BURST_POLLS = 4;
/**
 * The pace while polling cannot work at all: crr was not found in the
 * distro, or it is a crr from before `crr tray`.
 */
export const HANDOFF_SLOW_POLL_MS = 30_000;
/**
 * How long `wt.exe` gets to hand the tab over and exit. crr waits
 * `tray_result_timeout_seconds` (30 by default) for the answer, so this
 * leaves room for the report itself.
 */
export const HANDOFF_LAUNCH_TIMEOUT_MS = 15_000;
/** An answer that could not be delivered is retried for this long, then dropped: crr has stopped waiting. */
export const HANDOFF_ANSWER_KEEP_MS = 60_000;
/** The longest reason sent to `crr tray done`; crr keeps 500 characters. */
export const ANSWER_TEXT_MAX = 300;

/** The shells crr launches a tab with (`tracked_resume_argv` in crr/core/ops.py). */
const SHELLS = ['fish', 'bash', 'zsh'] as const;
const ALLOWED_WORDS = 'tmux attach, crr, fish, bash and zsh';

export type Decision =
  | { run: true; /** `wt.exe`'s arguments, as an argv array. */ args: string[] }
  | { run: false; /** One line for `crr tray done --error`. */ reason: string };

/**
 * Escape Windows Terminal's command separator. The same rule, on purpose, as
 * `_wt_escape` in crr/adapters/tab_spawn_windows.py (#203): wt.exe splits its
 * command line at every `;`, even inside a quoted argument, and `\;` is a
 * literal one.
 */
export function wtEscape(value: string): string {
  return value.replaceAll(';', '\\;');
}

/** One line, no control characters, capped: what goes to `crr tray done`. */
export function answerText(raw: string): string {
  const line = raw.replace(/[\u0000-\u001f\u007f\s]+/g, ' ').trim();
  return line.length > ANSWER_TEXT_MAX ? `${line.slice(0, ANSWER_TEXT_MAX - 1)}…` : line;
}

/** A value quoted for a refusal: short, and on one line. */
function show(value: string): string {
  const flat = value.replace(/[\u0000-\u001f\u007f]/g, '?');
  return `'${flat.length > 40 ? `${flat.slice(0, 39)}…` : flat}'`;
}

const CONTROL = /[\u0000-\u001f\u007f]/;

/**
 * Why Windows Terminal would not hand this text on as the one argument it is,
 * or undefined when it would.
 *
 * Windows Terminal rebuilds the tab's command line itself: it joins the
 * arguments with spaces and wraps one that contains a space in plain double
 * quotes, escaping nothing. So a double quote inside an argument ends that
 * argument early (in a working directory, the rest would be read as wsl.exe
 * options), a backslash at the end of a spaced argument swallows the closing
 * quote, an empty argument vanishes, and a tab or newline splits an argument
 * that has no space. crr sends none of these; a request that has one is
 * refused, not repaired.
 */
function unsafeText(what: string, value: string): string | undefined {
  if (CONTROL.test(value)) return `${what} contains a control character`;
  if (value.includes('"')) {
    return `${what} contains a double quote, which Windows Terminal would not pass on intact`;
  }
  if (value.includes(' ') && value.endsWith('\\')) {
    return `${what} has a space and ends with a backslash, which Windows Terminal would not pass on intact`;
  }
  return undefined;
}

/** Why the program is not one the app runs, or undefined when it is. */
function programRefusal(argv: readonly string[]): string | undefined {
  const program = argv[0];
  if (program === undefined) return 'the request names no program';
  if (program === 'tmux') {
    if (argv[1] === 'attach') return undefined;
    const got = argv[1] === undefined ? 'tmux' : `tmux ${argv[1]}`;
    return `the tray app runs tmux only as 'tmux attach', not ${show(got)}`;
  }
  if (program === 'crr' || (SHELLS as readonly string[]).includes(program)) return undefined;
  return `the tray app does not run ${show(program)} (only ${ALLOWED_WORDS})`;
}

function refusal(request: TabRequest, polledDistro: string): string | undefined {
  if (polledDistro === '') return 'the tray app has no WSL distro selected';
  if (request.distro === '' || request.distro.toLowerCase() !== polledDistro.toLowerCase()) {
    return (
      `the request is for the WSL distro ${show(request.distro)}, ` +
      `and the tray app asked ${show(polledDistro)}`
    );
  }
  const distro = unsafeText('the distro name', request.distro);
  if (distro !== undefined) return distro;
  // It follows `-d` on wsl.exe's command line.
  if (request.distro.startsWith('-')) {
    return `the distro name ${show(request.distro)} starts like an option`;
  }
  const program = programRefusal(request.argv);
  if (program !== undefined) return program;
  for (const arg of request.argv) {
    if (arg === '') return 'the request has an empty argument, which Windows Terminal would drop';
    const bad = unsafeText('an argument', arg);
    if (bad !== undefined) return bad;
  }
  if (request.cwd !== null) {
    const bad = unsafeText('the working directory', request.cwd);
    if (bad !== undefined) return bad;
    if (!request.cwd.startsWith('/')) {
      return `the working directory must be an absolute Linux path, not ${show(request.cwd)}`;
    }
  }
  for (const [what, value] of [
    ['the Windows Terminal profile', request.profile],
    ['the tab title', request.title],
  ] as const) {
    const bad = unsafeText(what, value);
    if (bad !== undefined) return bad;
    // It follows `-p` or `--title` on wt.exe's command line, and must not be
    // able to pass for an option of its own there.
    if (value.startsWith('-') || value.startsWith('/')) {
      return `${what} ${show(value)} starts like an option`;
    }
  }
  return undefined;
}

/**
 * What to do with one tab request that crr served to a poll of
 * `polledDistro`: the `wt.exe` arguments to run, or why not. The distro and
 * the profile used are the request's own, not the app's picker; the picker
 * only decides which distro's requests the app sees at all.
 *
 * The arguments are `new-tab [-p profile] [--title title] wsl.exe -d <distro>
 * [--cd cwd] -e <argv…>`: an argv array for `spawn`, never a shell string.
 * `wsl.exe -e` runs the program directly, with no shell in between.
 */
export function decide(request: TabRequest, polledDistro: string): Decision {
  const why = refusal(request, polledDistro);
  if (why !== undefined) return { run: false, reason: answerText(`refused: ${why}`) };
  const tail = [
    ...(request.profile !== '' ? ['-p', request.profile] : []),
    ...(request.title !== '' ? ['--title', request.title] : []),
    'wsl.exe',
    '-d',
    request.distro,
    ...(request.cwd !== null ? ['--cd', request.cwd] : []),
    '-e',
    ...request.argv,
  ];
  // Every argument after `new-tab`, whoever wrote it: a `;` in any of them
  // would start a second wt.exe command.
  return { run: true, args: ['new-tab', ...tail.map(wtEscape)] };
}

/**
 * How long to wait before the next poll. `served` is crr's own
 * `poll_interval_seconds` (crr judges the app alive by it), kept inside sane
 * bounds; `burstLeft` counts the quick polls still owed after a request.
 */
export function pollDelayMs(input: { served: number | undefined; burstLeft: number }): number {
  const { served } = input;
  const base =
    served !== undefined && Number.isFinite(served) && served > 0
      ? Math.min(HANDOFF_MAX_POLL_MS, Math.max(HANDOFF_MIN_POLL_MS, Math.round(served * 1000)))
      : HANDOFF_POLL_MS;
  return input.burstLeft > 0 ? Math.min(base, HANDOFF_BURST_MS) : base;
}
