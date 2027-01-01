import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import { CRR_PATH_SCRIPT, CrrClient, resolveCrrPath } from './crrClient';
import { realRunInDistro, type CommandResult, type RunArgv } from './wsl';

const PATH = '/home/u/.local/state/crr/app/bin/crr';
const fixture = (name: string): string =>
  readFileSync(new URL(`./fixtures/${name}.json`, import.meta.url), 'utf8');
const ok = (stdout: string): CommandResult => ({ code: 0, stdout, stderr: '' });

function fake(reply: (argv: readonly string[]) => CommandResult) {
  const calls: string[][] = [];
  const run: RunArgv = async (argv) => {
    calls.push([...argv]);
    return reply(argv);
  };
  return { run, calls };
}

describe('CrrClient', () => {
  it('test_client_argv', async () => {
    const { run, calls } = fake((argv) =>
      ok(
        argv.includes('--json')
          ? fixture(
              argv[1] === 'service' ? 'service' : argv[1] === 'qr' ? 'qr' : 'status',
            )
          : 'done\n',
      ),
    );
    const c = new CrrClient(run, PATH);
    await c.serviceStatus();
    await c.sessionCounts();
    await c.qr();
    await c.start();
    await c.stop();
    await c.repair();
    expect(calls).toEqual([
      [PATH, 'service', 'status', '--json'],
      [PATH, 'status', '--json'],
      [PATH, 'qr', '--json'],
      [PATH, 'service', 'start'],
      [PATH, 'service', 'stop'],
      [PATH, 'systemd', '--install'],
    ]);
  });

  it('returns parsed values on success', async () => {
    const c = new CrrClient(async () => ok(fixture('service')), PATH);
    const r = await c.serviceStatus();
    expect(r.ok && r.value.state).toBe('running');
  });

  it('start, stop and repair return the trimmed stdout on exit 0', async () => {
    const c = new CrrClient(async () => ok('crr services started\n'), PATH);
    expect(await c.start()).toEqual({ ok: true, value: 'crr services started' });
    expect(await c.repair()).toEqual({ ok: true, value: 'crr services started' });
  });

  it('test_unknown_contract_version_is_a_mismatch_not_a_crash', async () => {
    const o = JSON.parse(fixture('service'));
    o.contract = 2;
    const c = new CrrClient(async () => ok(JSON.stringify(o)), PATH);
    const r = await c.serviceStatus();
    expect(r).toMatchObject({ ok: false, mismatch: true });
  });

  it('a too-old status contract is a mismatch', async () => {
    const o = JSON.parse(fixture('status'));
    o.contract = 3;
    const c = new CrrClient(async () => ok(JSON.stringify(o)), PATH);
    expect(await c.sessionCounts()).toMatchObject({ ok: false, mismatch: true });
  });

  it('test_non_json_stdout_is_an_error', async () => {
    const c = new CrrClient(async () => ok('Traceback (most recent call last)'), PATH);
    for (const call of [() => c.serviceStatus(), () => c.sessionCounts(), () => c.qr()]) {
      const r = await call();
      expect(r).toMatchObject({ ok: false, mismatch: false });
    }
  });

  it('test_stop_refusal_surfaces_crrs_message', async () => {
    const msg = 'crr: the installed unit is old; run crr systemd --install first';
    const c = new CrrClient(
      async () => ({ code: 1, stdout: '', stderr: `warning: x\n${msg}\n` }),
      PATH,
    );
    expect(await c.stop()).toEqual({ ok: false, error: msg, exit: 1, mismatch: false });
  });

  it('falls back to stdout when stderr is empty', async () => {
    const c = new CrrClient(
      async () => ({ code: 1, stdout: 'not running\n', stderr: '' }),
      PATH,
    );
    expect(await c.start()).toMatchObject({ ok: false, error: 'not running', exit: 1 });
  });

  it('test_old_crr_is_a_mismatch', async () => {
    const c = new CrrClient(
      async () => ({
        code: 2,
        stdout: '',
        stderr: "usage: crr ...\ncrr: error: argument cmd: invalid choice: 'service'",
      }),
      PATH,
    );
    expect(await c.serviceStatus()).toMatchObject({ ok: false, mismatch: true, exit: 2 });
    expect(await c.start()).toMatchObject({ ok: false, mismatch: true });
    const u = new CrrClient(
      async () => ({ code: 2, stdout: '', stderr: 'crr: error: unrecognized arguments: --json' }),
      PATH,
    );
    expect(await u.qr()).toMatchObject({ ok: false, mismatch: true });
  });

  it('other failures are not mismatches', async () => {
    const other = new CrrClient(
      async () => ({ code: 2, stdout: '', stderr: 'something else' }),
      PATH,
    );
    expect(await other.qr()).toMatchObject({ ok: false, mismatch: false });
    const noWsl = new CrrClient(
      async () => ({ code: -1, stdout: '', stderr: 'spawn wsl.exe ENOENT' }),
      PATH,
    );
    expect(await noWsl.serviceStatus()).toMatchObject({
      ok: false,
      mismatch: false,
      exit: -1,
    });
    expect(await noWsl.stop()).toMatchObject({ ok: false, mismatch: false, exit: -1 });
  });

  it('a run that throws is an error, not a crash', async () => {
    const c = new CrrClient(async () => {
      throw new Error('boom');
    }, PATH);
    expect(await c.serviceStatus()).toMatchObject({ ok: false, mismatch: false });
  });
});

describe('CrrClient: settings, logs and restart', () => {
  // test_client_argv_for_config_logs_restart
  it('builds each argv, with -- before a key or value so one starting with - still reaches crr', async () => {
    const { run, calls } = fake((argv) => ok(argv.includes('--json') ? fixture('config') : 'done\n'));
    const c = new CrrClient(run, PATH);
    await c.configEffective();
    await c.configSet('zombie_strikes', '7');
    await c.configSet('harden_active_hours_start', '-1');
    await c.configSet('--help', '--effective');
    await c.configUnset('zombie_strikes');
    await c.configUnset('--json');
    await c.logs('web', 200);
    await c.restart('web');
    await c.restart('awake');
    expect(calls).toEqual([
      [PATH, 'config', '--effective', '--json'],
      [PATH, 'config', 'set', '--', 'zombie_strikes', '7'],
      [PATH, 'config', 'set', '--', 'harden_active_hours_start', '-1'],
      [PATH, 'config', 'set', '--', '--help', '--effective'],
      [PATH, 'config', 'unset', '--', 'zombie_strikes'],
      [PATH, 'config', 'unset', '--', '--json'],
      [PATH, 'logs', '--service', 'web', '--lines', '200'],
      [PATH, 'service', 'restart', '--service', 'web'],
      [PATH, 'service', 'restart', '--service', 'awake'],
    ]);
  });

  it('parses the settings payload', async () => {
    const c = new CrrClient(async () => ok(fixture('config')), PATH);
    const r = await c.configEffective();
    expect(r.ok && r.value.keys.zombie_strikes.value).toBe(7);
  });

  // test_config_contract_skew_is_a_mismatch
  it('a settings contract this app does not read is a mismatch', async () => {
    const o = JSON.parse(fixture('config'));
    o.contract = 3;
    const c = new CrrClient(async () => ok(JSON.stringify(o)), PATH);
    expect(await c.configEffective()).toMatchObject({ ok: false, mismatch: true });
  });

  // test_set_keeps_crrs_hint_as_note
  it("keeps crr's stderr hint after a change as a note, apart from its stdout message", async () => {
    const hint = 'crr config: run `crr service restart --service web` for this to take effect';
    const c = new CrrClient(
      async () => ({
        code: 0,
        stdout: 'set zombie_strikes = 7 (takes effect: restart-web)\n',
        stderr: `${hint}\n`,
      }),
      PATH,
    );
    expect(await c.configSet('zombie_strikes', '7')).toEqual({
      ok: true,
      value: 'set zombie_strikes = 7 (takes effect: restart-web)',
      note: hint,
    });
    expect(await c.configUnset('zombie_strikes')).toMatchObject({ ok: true, note: hint });
  });

  it('has no note when crr printed no hint (a live setting)', async () => {
    const c = new CrrClient(
      async () => ok('set power_block = off (takes effect: live)\n'),
      PATH,
    );
    const r = await c.configSet('power_block', 'off');
    expect(r).toEqual({ ok: true, value: 'set power_block = off (takes effect: live)' });
    expect('note' in r).toBe(false);
  });

  // test_refused_set_surfaces_crrs_message
  it("a refused change gives crr's whole message, not a shortened one", async () => {
    const msg =
      "crr config: config 'context_bytes_per_token' is a built-in prior that crr does not read from settings; it cannot be changed";
    expect(msg.length).toBeGreaterThan(90);
    const c = new CrrClient(async () => ({ code: 2, stdout: '', stderr: `${msg}\n` }), PATH);
    expect(await c.configSet('context_bytes_per_token', '5')).toEqual({
      ok: false,
      error: msg,
      exit: 2,
      mismatch: false,
    });
  });

  it("an unreadable settings store's refusal (exit 1) is surfaced the same way", async () => {
    const msg =
      'crr config: /home/u/.local/state/crr/config_overrides.json cannot be read; fix or remove it before changing settings';
    const c = new CrrClient(async () => ({ code: 1, stdout: '', stderr: `${msg}\n` }), PATH);
    expect(await c.configUnset('zombie_strikes')).toEqual({
      ok: false,
      error: msg,
      exit: 1,
      mismatch: false,
    });
  });

  it("a refused restart gives crr's whole refusal", async () => {
    const msg =
      'crr service restart: NOT restarting crr-web.service — its installed unit predates KillMode=process, so a restart would kill sessions restored from the dashboard. Run `crr systemd --install` (rewrites the units; restarts nothing), then `crr service restart --service web`.';
    const c = new CrrClient(async () => ({ code: 1, stdout: '', stderr: `${msg}\n` }), PATH);
    expect(await c.restart('web')).toEqual({ ok: false, error: msg, exit: 1, mismatch: false });
  });

  it('an older crr without these commands is a mismatch', async () => {
    const c = new CrrClient(
      async () => ({
        code: 2,
        stdout: '',
        stderr:
          "usage: crr service [-h] {status,start,stop} ...\ncrr service: error: argument {status,start,stop}: invalid choice: 'restart' (choose from status, start, stop)\n",
      }),
      PATH,
    );
    expect(await c.restart('web')).toMatchObject({ ok: false, mismatch: true, exit: 2 });
  });

  // A refusal echoes what the user typed. Only argparse's own error is "an older crr".
  it("a refusal that quotes the user's own words is not mistaken for an older crr", async () => {
    const msg =
      "crr config: tunnel provider must be one of ('tailscale', 'cloudflare', 'none'), got 'invalid choice'";
    const c = new CrrClient(async () => ({ code: 2, stdout: '', stderr: `${msg}\n` }), PATH);
    expect(await c.configSet('tunnel_provider', 'invalid choice')).toEqual({
      ok: false,
      error: msg,
      exit: 2,
      mismatch: false,
    });
    const u = new CrrClient(
      async () => ({
        code: 2,
        stdout: '',
        stderr: "crr config: tunnel provider must be one of (...), got 'unrecognized arguments'\n",
      }),
      PATH,
    );
    expect(await u.configSet('tunnel_provider', 'unrecognized arguments')).toMatchObject({
      mismatch: false,
    });
  });

  it('logs returns the journal text as printed, without the trailing newline', async () => {
    const text = '2026-11-07T10:00:00+0000 host crr[1]: one\n  indented second\n';
    const c = new CrrClient(async () => ok(text), PATH);
    expect(await c.logs('revive', 200)).toEqual({
      ok: true,
      value: '2026-11-07T10:00:00+0000 host crr[1]: one\n  indented second',
    });
  });

  it('a failed logs call is an error, not text', async () => {
    const c = new CrrClient(
      async () => ({
        code: 2,
        stdout: '',
        stderr: "crr logs: unsupported here (no systemd user manager); crr's background units need systemd\n",
      }),
      PATH,
    );
    expect(await c.logs('web', 200)).toMatchObject({ ok: false, exit: 2, mismatch: false });
  });
});

describe('resolveCrrPath', () => {
  it('test_resolve_crr_path', async () => {
    const good = fake((argv) =>
      argv[0] === 'sh' ? ok(PATH) : ok('crr 0.9.0\n'),
    );
    expect(await resolveCrrPath(good.run)).toEqual({ ok: true, path: PATH });
    expect(good.calls).toEqual([
      ['sh', '-c', CRR_PATH_SCRIPT],
      [PATH, '--version'],
    ]);

    const bad = fake((argv) =>
      argv[0] === 'sh' ? ok(PATH) : { code: 127, stdout: '', stderr: 'no such file' },
    );
    const r = await resolveCrrPath(bad.run);
    expect(r.ok).toBe(false);
    expect(!r.ok && r.error).toContain(PATH);
  });

  it('rejects a version output that does not start with "crr "', async () => {
    const run = fake((argv) => (argv[0] === 'sh' ? ok(PATH) : ok('python 3.12\n'))).run;
    const r = await resolveCrrPath(run);
    expect(r.ok).toBe(false);
    expect(!r.ok && r.error).toContain(PATH);
  });

  it('fails cleanly when the path script fails or prints nothing', async () => {
    const a = await resolveCrrPath(async () => ({ code: -1, stdout: '', stderr: 'timed out' }));
    expect(a.ok).toBe(false);
    const b = await resolveCrrPath(async () => ok(''));
    expect(b.ok).toBe(false);
  });
});

describe("wsl.exe's own errors, through the real runner", () => {
  // What `wsl.exe -d NoSuchDistro -e true` prints on this host: exit 255,
  // UTF-16LE, on stdout, with nothing on stderr.
  const notFound = (): RunArgv =>
    realRunInDistro('NoSuchDistro', (_file, _args, _opts, cb) => {
      cb(
        Object.assign(new Error('Command failed'), { code: 255 }),
        Buffer.from(
          'There is no distribution with the supplied name.\r\nError code: Wsl/Service/WSL_E_DISTRO_NOT_FOUND\r\n',
          'utf16le',
        ),
        Buffer.alloc(0),
      );
    });

  // test_wsl_error_reaches_the_status_line
  it('a crr call reports the readable reason, falling back to stdout', async () => {
    const r = await new CrrClient(notFound(), PATH).serviceStatus();
    expect(r).toEqual({
      ok: false,
      error: 'Error code: Wsl/Service/WSL_E_DISTRO_NOT_FOUND',
      exit: 255,
      mismatch: false,
    });
  });

  it('resolving the crr path reports it too', async () => {
    const r = await resolveCrrPath(notFound());
    expect(r).toEqual({
      ok: false,
      error: 'could not locate crr: Error code: Wsl/Service/WSL_E_DISTRO_NOT_FOUND',
    });
  });

  it('a failure with nothing readable on either stream names the exit code', async () => {
    const c = new CrrClient(async () => ({ code: 255, stdout: '\u0000', stderr: '' }), PATH);
    const r = await c.serviceStatus();
    expect(!r.ok && r.error).toBe('exit 255');
  });
});

describe('CRR_PATH_SCRIPT', () => {
  it('is the fixed script', () => {
    expect(CRR_PATH_SCRIPT).toBe(
      'printf "%s" "${XDG_STATE_HOME:-$HOME/.local/state}/crr/app/bin/crr"',
    );
  });
});

describe('CrrClient tab handoff', () => {
  const ID = '0123456789abcdef0123456789abcdef';
  const ID1 = '00000000000000000000000000000001';
  const ID2 = '00000000000000000000000000000002';

  it('polls with the app version and pid, as an argv', async () => {
    const { run, calls } = fake(() => ok(fixture('tray-poll')));
    const r = await new CrrClient(run, PATH).trayPoll('0.1.0', 4242);
    expect(calls).toEqual([
      [PATH, 'tray', 'poll', '--json', '--app-version', '0.1.0', '--pid', '4242'],
    ]);
    expect(r.ok && r.value.requests.map((q) => q.id)).toEqual([ID1, ID2]);
  });

  it('a poll crr fails has claimed nothing', async () => {
    const c = new CrrClient(
      async () => ({ code: 1, stdout: '', stderr: 'crr tray poll: cannot use tray_queue.json\n' }),
      PATH,
    );
    const r = await c.trayPoll('0.1.0', 1);
    expect(r).toMatchObject({ ok: false, exit: 1, mismatch: false, unread: [] });
  });

  it('an older crr without the tray command is a mismatch', async () => {
    const c = new CrrClient(
      async () => ({
        code: 2,
        stdout: '',
        stderr: "usage: crr [-h]\ncrr: error: argument command: invalid choice: 'tray' (choose from 'status')\n",
      }),
      PATH,
    );
    expect(await c.trayPoll('0.1.0', 1)).toMatchObject({ ok: false, mismatch: true, unread: [] });
  });

  it('a poll answer it cannot read still names the requests crr claimed', async () => {
    const payload = JSON.parse(fixture('tray-poll'));
    payload.contract = 2;
    const c = new CrrClient(async () => ok(JSON.stringify(payload)), PATH);
    const r = await c.trayPoll('0.1.0', 1);
    expect(r).toMatchObject({ ok: false, mismatch: true, unread: [ID1, ID2] });
    expect(!r.ok && r.error).toMatch(/contract/);
  });

  it('a poll answer that is not JSON names none', async () => {
    const c = new CrrClient(async () => ok('Traceback'), PATH);
    expect(await c.trayPoll('0.1.0', 1)).toMatchObject({ ok: false, mismatch: false, unread: [] });
  });

  it('reports each of the three answers', async () => {
    const { run, calls } = fake(() => ok('recorded\n'));
    const c = new CrrClient(run, PATH);
    expect(await c.trayDone(ID, { ok: true })).toEqual({ ok: true, value: 'recorded' });
    await c.trayDone(ID, { ok: false, error: 'refused: no' });
    await c.trayDone(ID, { ok: null, unconfirmed: 'wt.exe did not answer' });
    expect(calls).toEqual([
      [PATH, 'tray', 'done', '--id', ID, '--ok'],
      [PATH, 'tray', 'done', '--id', ID, '--error=refused: no'],
      [PATH, 'tray', 'done', '--id', ID, '--unconfirmed=wt.exe did not answer'],
    ]);
  });

  it('a reason can never be read as another option', async () => {
    // `--error=TEXT`, one argv item: argparse takes everything after the `=`
    // as the value, so a reason that starts with `-` stays a reason.
    const { run, calls } = fake(() => ok('recorded\n'));
    await new CrrClient(run, PATH).trayDone(ID, { ok: false, error: '--ok' });
    expect(calls[0]).toEqual([PATH, 'tray', 'done', '--id', ID, '--error=--ok']);
  });

  it('never sends an empty reason', async () => {
    const { run, calls } = fake(() => ok('recorded\n'));
    const c = new CrrClient(run, PATH);
    await c.trayDone(ID, { ok: false, error: '' });
    await c.trayDone(ID, { ok: null, unconfirmed: '  ' });
    expect(calls[0].at(-1)).toBe('--error=no reason given');
    expect(calls[1].at(-1)).toBe('--unconfirmed=no reason given');
  });

  it('refuses to report an id that is not a request id, without running crr', async () => {
    const { run, calls } = fake(() => ok('recorded\n'));
    const r = await new CrrClient(run, PATH).trayDone('--ok', { ok: true });
    expect(r).toMatchObject({ ok: false, exit: 2 });
    expect(calls).toEqual([]);
  });

  it('passes on crr refusing the answer', async () => {
    const c = new CrrClient(
      async () => ({ code: 1, stdout: '', stderr: 'crr tray done: withdrawn\n' }),
      PATH,
    );
    expect(await c.trayDone(ID, { ok: true })).toMatchObject({
      ok: false, exit: 1, error: 'crr tray done: withdrawn',
    });
  });
});
