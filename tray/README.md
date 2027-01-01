# crr-tray

A Windows tray app for [Claude-Remote-Rescue (crr)](../README.md). It shows
crr's state in the system tray, opens the crr dashboard in a window, starts
and stops crr in WSL, and opens the terminal tabs crr asks for. It reaches crr
only through the dashboard's HTTP port and `wsl.exe -d <distro> -e <crr path>
...`. It is built with Electron and
TypeScript, and reuses code from the owner's Qwen Remote Launcher (see
`NOTICE`).

The window has four tabs:

- **Control**: the three services, Start and Stop, the distro picker and the
  phone QR code.
- **Sessions**: crr's own dashboard.
- **Logs**: the journal of the watchdog, the dashboard or keep-awake (`crr
  logs`), read again every few seconds while the tab is open, with Pause.
- **Settings**: every crr setting (`crr config --effective --json`), editable.
  crr validates and writes each change (`crr config set`, `crr config unset`);
  when crr refuses a value, its message shows under the field. A change that
  needs a restart gets a button that runs `crr service restart`, or `crr
  systemd --install` and then the restart.

Nothing the app does on its own (polling, log refreshes, loading the settings,
the tab handoff below) ever boots a stopped WSL; only something you click does.

## Tab handoff

crr runs in WSL as a systemd service, and from there starting a Windows
program is unreliable: a tab it opens can fail or never appear. The app runs
in your interactive Windows session, where `wt.exe` works. So while the app is
running, crr hands it the tabs it wants opened (a reopened or untracked
session, a revival):

1. About every 2 seconds (crr's `tray_poll_interval_seconds`) the app runs
   `crr tray poll --json`. That is also the heartbeat: crr asks the app only
   while the last poll is recent, and otherwise uses its own launchers as
   before.
2. crr answers with the requests it has claimed for the app. Each names the
   command, the working directory, its WSL distro and the Windows Terminal
   profile.
3. The app runs `wt.exe new-tab [-p <profile>] wsl.exe -d <distro> [--cd
   <cwd>] -e <command…>` and reports back with `crr tray done`: the tab
   opened, it did not (crr then opens it itself), or the app cannot tell (crr
   then opens nothing, and says it could not confirm).

**What the app will run.** A request is a line in a file inside the distro,
so the app does not run whatever it is handed. It runs a request only when
all of this holds, and refuses it otherwise, telling crr why (`crr doctor`
shows the reason on its `tab spawn` line):

- the command is `tmux attach …`, `crr …`, or a shell crr launches (`fish`,
  `bash`, `zsh`), named bare, never by a path;
- the request names the distro the app polled (the tab opens in that distro,
  with the Windows Terminal profile the request names);
- the working directory is an absolute Linux path;
- no argument, working directory, profile or title holds a double quote or a
  control character, none is an empty argument, and none has a space and ends
  in a backslash: Windows Terminal would not pass those on unchanged.

Every argument then has Windows Terminal's `;` command separator escaped
(`\;`), the same rule crr's own launcher uses, and `wt.exe` is started with an
argument array, never through a shell. The rules live in
`src/main/handoff.ts`; `src/main/handoff.test.ts` holds the hostile cases.

## Develop

```
npm install
npm test            # vitest
npm run typecheck   # tsc --noEmit
npm start           # build and launch; run this from Windows
```

## Package

From WSL with wine installed, the same way the Qwen launcher is built:

```
WINEPREFIX=/path/to/fresh/dir WINEDEBUG=-all xvfb-run -a npm run package:win
```

It uses a fresh wine prefix because a broken `~/.wine` can fail the build
(`could not load kernel32.dll`); `~/.wine` is left alone. Use any empty
directory for `WINEPREFIX`.

This writes `release/win-unpacked`. Copy that folder to Windows and run
`CRR.exe` from the copy.

## Verify on Windows

CI can't drive a Windows GUI, so the Electron runtime behaviour (tray icon,
window, the embedded dashboard, sleep and resume, login items) is checked by
hand. [OPERATOR-VERIFY.md](OPERATOR-VERIFY.md) is the checklist, including how to
install the build and start it hidden (`CRR.exe --hidden`).
