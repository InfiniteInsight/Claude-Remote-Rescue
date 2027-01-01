# crr-tray

A Windows tray app for [Claude-Remote-Rescue (crr)](../README.md). It shows
crr's state in the system tray, opens the crr dashboard in a window, and starts
and stops crr in WSL. It reaches crr only through the dashboard's HTTP port and
`wsl.exe -d <distro> -e <crr path> ...`. It is built with Electron and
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

Nothing the app does on its own (polling, log refreshes, loading the settings)
ever boots a stopped WSL; only something you click does.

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
