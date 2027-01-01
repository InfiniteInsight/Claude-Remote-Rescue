# Operator verification (Windows)

The tray app's Electron-runtime behaviour needs a real Windows desktop with a
GUI and a WSL distro that has crr installed: the tray icon, the window, the
embedded dashboard view, `wsl.exe` calls, login items, sleep and resume. CI
runs on ubuntu and can't drive any of that. The pure logic (poller, hold
parity, contracts, view-models, navigation decisions, the Electron wiring
against fakes) is unit-tested; everything below is checked by hand. The format
follows the Qwen launcher's `OPERATOR-VERIFY.md`: numbered checks, each with
steps and an expected result.

## Before you start

**Steps marked ⚠ end every WSL process, including tmux and Claude sessions.**
Three things do that:

- `wsl --shutdown`, and anything that runs it for you (`crr holder ...
  --shutdown`);
- any hold, even without `--shutdown`: `crr holder pause` or `stop` releases
  the holder that keeps WSL up, so about 60 s after the last WSL terminal
  closes, WSL idles out on its own. The tray app doesn't keep it up while a
  hold is in place, by design. End every check that sets a hold with
  `crr holder resume`;
- signing out of Windows or restarting it.

Save your work first, and run those steps only when the sessions are
disposable or you trust crr's revival (the watchdog normally revives them; it
is not guaranteed). Checks 5, 6, 7, 21, 22, 34, 41, 42, 54 and 68 are the ⚠
ones. Check 3 kills a session's `claude`, so it uses a throwaway session.
Checks 46 to 53 change crr settings; each says how to put the setting back.
Checks 59, 60, 66 and 67 untrack or un-tmux a session, so they use a throwaway
one too.

A check that fails becomes an issue or a fix PR. The three known gaps are
marked "Known gap" and are not failures.

## Setup

**The build is a folder, not an installer.** From WSL (wine and xvfb needed, as
for the Qwen launcher), in `tray/`:

```
npm install
WINEPREFIX=/path/to/fresh/dir WINEDEBUG=-all xvfb-run -a npm run package:win
```

It uses a fresh wine prefix because a broken `~/.wine` can fail the build
(`could not load kernel32.dll`); `~/.wine` is left alone. Pick any empty
directory for `WINEPREFIX`; wine creates the prefix there on first use.

This writes `tray/release/win-unpacked/CRR.exe` plus its support files. The
folder is gitignored.

**Install.** Copy the whole `tray/release/win-unpacked` folder to a Windows
folder, for example `C:\Tools\CRR\`, and run `CRR.exe` from the copy. Don't run
it from the `\\wsl$` path: login items and single-instance behave differently
there. Nothing else is installed or registered; deleting the folder removes the
app, except its data folder (next paragraph).

**Full reset.** Quit the app, then delete its userData folder,
`%APPDATA%\crr-tray` (the folder that holds `crr-tray.json`). That clears the
window bounds, the chosen distro and the dashboard login, which lives in the
`persist:crr-dashboard` partition inside that folder. Do this before a check
that needs a first-run or logged-out state.

**Start it hidden.** `CRR.exe --hidden` starts in the tray with no window. The
Start at login item registers exactly this.

**You need:** crr installed in a WSL distro (`crr doctor` is clean), crr's
Windows pieces if you use the boot holder (`crr reachable-at-boot --install`),
a phone on the same tailnet for the QR check, and optionally Sysinternals
Process Monitor for the `wsl.exe` checks. In Process Monitor filter on
`Process Name is wsl.exe`, `Command Line contains  -d `; a quiet list there is
the pass condition wherever a check says "no `wsl.exe -d` call".

Commands below that start with `crr` run inside the WSL distro unless noted.
Run `wsl -l --running` from a Windows terminal.

## A. Tray icon and states

1. **The icon appears.** Start `CRR.exe` with crr running. A tray icon appears
   in the notification area (check the overflow chevron). Hover it: the tooltip
   is the status line, then the build on a second line. *Expected:* the
   "running" icon, a status line like `CRR running · N sessions, M crashed`,
   and `CRR <version> (<commit>)` under it. Open the window: its title bar
   reads `CRR <version> (<commit>) · built <date> <time> UTC`, the same
   commit.

2. **Icon follows `crr service stop` and `start`.** Run `crr service stop`.
   Within one poll (about 5 to 7 s) the icon becomes "stopped" and the status
   line says `CRR stopped`. Run `crr service start`. *Expected:* the icon goes
   back to "running" within a poll. Keep-awake being off on its own never turns
   the icon to "stopped". **tmux sessions survive `crr service stop`:** run
   `tmux ls` before and after, and the list is the same both times.

3. **A crashed session shows "needs attention".** Use a throwaway session
   (start one in a new tmux window), not one you care about. Make it crash by
   killing that session's `claude` and let the watchdog notice, or use a
   session that is already crashed or running elsewhere. *Expected:* the "needs attention"
   icon. A crash reads `N sessions, M crashed` with M at least 1 and nothing
   after it: the crash is counted once. A session running elsewhere or in
   conflict adds `· K running elsewhere or in conflict`, and K doesn't count
   the crashed ones. After the session is revived or dismissed the icon
   returns to "running" and M or K drops.

4. **Menu content and order.** Right-click the icon. *Expected, top to bottom:*
   a greyed status line; Open CRR; Open dashboard in browser (greyed while the
   dashboard is down); Start CRR or Stop CRR; Start at login; Quit tray app.
   Left-clicking the icon opens the window.

## B. Never wake WSL

5. **After `wsl --shutdown`.** ⚠ Ends every WSL process, tmux and Claude
   sessions included; see Before you start. With the app open (window on the Control tab),
   run `wsl --shutdown` in a Windows terminal. *Expected:* the icon becomes
   "WSL down" and the status line says `WSL is stopped` within a poll.
   `wsl -l --running` **stays empty for 2 minutes** with the app open. The app
   never boots the distro back. (If the crr boot holder is installed it may
   re-arm WSL itself within a minute: pause it first with `crr holder pause 10
   --shutdown`, see check 6, which has the same ⚠, and clean up afterwards
   with `crr holder resume`.)

6. **No `wsl.exe -d` call under `crr holder pause 10`.** ⚠ `--shutdown` ends
   every WSL process, tmux and Claude sessions included; crr's watchdog
   normally revives them when WSL next starts; confirm with `crr status`. Run
   `crr holder pause 10 --shutdown`. With Process Monitor running, watch for 2 minutes. *Expected:* no
   `wsl.exe` process with `-d` in its command line starts, `wsl -l --running`
   stays empty, and the status line says `WSL is stopped`. The only `wsl.exe`
   calls are the plain `-l --running -q` list. After about 10 minutes the
   holder re-arms and the icon recovers by itself. If WSL is still up while a
   hold is in place (pause without `--shutdown`, which is ⚠ too: WSL idles
   out about 60 s after the last WSL terminal closes), the status line says
   `crr holder is holding WSL down — not checking crr`, the Control banner
   says `crr holder is holding WSL down. Start CRR boots WSL anyway, but the
   hold stays — run crr holder resume to lift it.`, and again no `-d` call
   appears. Clean up with `crr holder resume` rather than waiting out the
   pause.

7. **A hold survives sleep and resume (stop until reboot).** ⚠ Any hold
   lets WSL idle out about 60 s after the last WSL terminal closes, which
   ends every WSL process, tmux and Claude sessions included; `--shutdown`
   ends them at once. See Before you start. Run `crr holder stop
   --until-reboot` (keep a WSL terminal open if you want WSL to stay up, and
   the hold is then shown as the hold line, not `WSL is stopped`), or add
   `--shutdown` to take WSL down now. Confirm the
   status line shows the hold or `WSL is stopped`. Now sleep the machine and
   wake it. *Expected:* after wake the tray still shows the hold (or `WSL is
   stopped`), `wsl -l --running` stays empty if you shut WSL down, and Process
   Monitor shows no `wsl.exe -d` call, not on resume and not on the first poll
   after it. Clean up with `crr holder resume` (an explicit action, it may boot
   WSL). With a plain `crr holder stop` the same holds; `--until-reboot` is the
   case that lifts at the next Windows restart.

## C. Control tab

8. **Start CRR boots WSL and starts the units.** With WSL down (after check 5
   or 6; WSL can't idle out on its own while the app polls, because each
   poll's crr call keeps it up), click Start CRR in the tray menu (or on the
   Control tab). *Expected:* WSL boots, the watchdog, dashboard and
   keep-awake units start, and the icon goes "running". If a hold is still in
   place, Start works all the same but the hold stays: the status line keeps
   showing the hold until you run `crr holder resume`. Whether the sessions
   come back is crr's revival, not this check; tmux survival is check 9.

9. **Stop CRR stops the units, tmux sessions survive.** With a few live
   sessions, run `tmux ls` in WSL and note the list. Click Stop CRR, then run
   `tmux ls` again. *Expected:* the rows go to stopped, the icon goes to
   "stopped", and `tmux ls` lists exactly the same sessions as before. The
   button becomes Start CRR.

10. **Rows, picker, Repair and Refresh.** On the Control tab:
    - the rows Watchdog (revives sessions), Dashboard and Keep-awake each show
      a dot that matches `crr service status` (stop one unit with `systemctl
      --user stop` and watch its dot follow);
    - Repair appears only when the units are not installed, and then installs them;
    - Refresh forces a poll;
    - `Dashboard passphrase: set` or `not set` matches whether the dashboard
      asks for a passphrase in the browser;
    - the WSL distro picker lists `wsl -l -q`, and choosing another distro
      persists across an app restart and boots that distro (an explicit
      action, so this is allowed to start WSL).
    *Expected:* all of the above.

11. **The QR code scans.** In the Phone section, a QR code and its URL appear
    while WSL is running. Scan it with a phone on the tailnet. *Expected:* the
    phone opens the crr dashboard. The QR refreshes about every 60 s only while
    the window is shown on the Control tab, and **not** while WSL is stopped
    or held (no `-d` call).

## D. Sessions tab (the embedded dashboard)

12. **The tab shows the dashboard.** With CRR running, open the Sessions tab.
    *Expected:* the crr dashboard, the same page as in the browser.

13. **Layout.** The dashboard sits directly under the tab bar, with no gap and
    not covering the tabs' bottom line. Resize, maximize, restore and snap the
    window, and repeat at 125% and 150% display scaling. *Expected:* the view
    follows each time.

14. **Login persists across an app restart.** On the dashboard's passphrase
    page in the tab, log in. Quit with the tray menu's Quit tray app and
    relaunch. *Expected:* the Sessions tab is still logged in.

15. **Controls work.** Session actions (revive, close, kick and so on) work
    exactly as in the browser.

16. **External links open the default browser.** In the Re-authenticate Claude
    Code modal, click the sign-in link (or any other off-site link).
    *Expected:* it opens in the **default browser**; no Electron window opens;
    the tab stays on the dashboard. Alt+Left and the mouse back button don't
    leave the dashboard either.

17. **Stopped state.** Stop CRR from the tray. *Expected:* within one poll
    (about 5 to 7 s) the Sessions tab shows the status line, `CRR stopped`,
    with a Start CRR button. Start CRR brings the dashboard back.

18. **Loading, not stuck.** Stop crr-web (`systemctl --user stop crr-web.service`),
    then start it, while on the Sessions tab. *Expected:* while the page can't
    load, the panel says "Loading the dashboard…" rather than a blank white
    area, and the dashboard returns at the next poll after crr-web answers.

19. **Tab switch keeps the page.** Scroll the dashboard, switch to Control (the
    dashboard disappears and Control is fully visible), then switch back.
    *Expected:* the same scroll position, not a reload.

20. **Port change.** Change `dashboard_port` and apply it (reinstall plus
    restart crr-web; check 49 does this from the Settings tab). *Expected:* within a poll the Sessions tab shows the
    dashboard on the new port, and Alt+Left or the mouse back button don't
    return to the old port.

21. **Never wakes WSL.** ⚠ Ends every WSL process, tmux and Claude sessions
    included; see Before you start. With the Sessions tab open, run
    `wsl --shutdown`. *Expected:* the tab shows `WSL is stopped`, not "CRR
    stopped", and `wsl -l --running` stays empty for 2 minutes with the
    window open on Sessions.

22. **Hold takes the dashboard off screen.** ⚠ The hold lets WSL idle out
    about 60 s after the last WSL terminal closes, ending every WSL process;
    see Before you start. Run `crr holder pause 10` while on Sessions.
    *Expected:* the dashboard goes off screen at the next poll, the tab shows
    `crr holder is holding WSL down — not checking crr`, and no `wsl.exe -d`
    call follows. Clean up with `crr holder resume`.

23. **Sleep and resume on Sessions.** Sleep and resume the machine while on
    Sessions. *Expected:* the dashboard is off screen until a fresh poll
    lands, then returns. No `-d` call between resume and that poll.

24. **Clipboard.** A dashboard Copy button still copies (paste it somewhere).
    The clipboard permission is denied, so this relies on the page's
    `execCommand('copy')` fallback. Ctrl+C and Ctrl+V still work in the
    dashboard's inputs.

## E. Window behaviour and lockdown

25. **Closing the window hides it.** Click the window's X. *Expected:* the
    window disappears, the icon stays, and the process keeps running (Task
    Manager). Reopen from the tray (Open CRR) while on Sessions: the dashboard
    is shown. Minimize and restore: the same.

26. **Quit tray app ends the app.** Choose Quit tray app. *Expected:* the icon
    disappears and no `CRR.exe` process remains in Task Manager. crr and its
    units in WSL keep running.

27. **No DevTools, no app menu.** Click into the dashboard, then into the tab
    bar, and press Ctrl+Shift+I and F12 in each. *Expected:* nothing opens. Alt
    shows no menu bar.

28. **No zoom or reload of the app page.** Click the tab bar, then press
    Ctrl+=, Ctrl+- and Ctrl+mouse-wheel. *Expected:* the tab bar stays the same
    size and the dashboard doesn't overlap it. Ctrl+R does nothing.

29. **No permission prompts** appear at any point (camera, microphone,
    location, notifications, clipboard-read, and so on).

30. **No device is handed over.** The dashboard view has no DevTools, so run
    these from a test page or a temporary build: `navigator.bluetooth.
    requestDevice({acceptAllDevices:true})`, `navigator.hid.requestDevice(
    {filters:[]})`, `navigator.usb.requestDevice({filters:[]})` and
    `navigator.serial.requestPort()`. *Expected:* each rejects, with no picker
    shown and no device chosen, even with a Bluetooth device nearby.

31. **Known gap: client certificates and downloads are not verified in
    Electron.** The dashboard view answers `select-client-certificate` by
    cancelling, so it should never present a certificate, and cancels every
    `will-download`. The unit tests (`sessionsWiring.test.ts`) prove both
    handlers are registered before anything loads and that they cancel;
    nobody has verified Electron's runtime behaviour. A real certificate check
    needs a TLS server that requests a client certificate, a certificate in
    the Windows store, and a page that fetches a subresource from that server;
    a download check needs a page that starts one. The dashboard is plain http
    on loopback and does neither, so there is nothing to drive without
    building a test page and server just for this. Not a failure.

## F. Background behaviour

32. **The menu stays open across polls.** Right-click the tray icon to open the
    menu and leave it open for 15 seconds, without touching it. *Expected:* it
    stays open through the 5 s polls. It may close **once** when the status
    line itself changes (the session counts change); that is a known limit of
    Windows tray menus, not a failure. Run it again with nothing changing to
    confirm it doesn't close.

33. **No console windows flash.** Watch the screen and the taskbar for a minute
    while the app polls (window shown, then hidden to the tray). *Expected:*
    no black console window ever flashes. All `wsl.exe` calls use
    `windowsHide`.

34. **Start at login launches hidden.** ⚠ Signing out or restarting ends
    every WSL process, tmux and Claude sessions included; see Before you
    start. Tick Start at login in the tray menu
    (it exists in the packaged build only). Check Task Manager's Startup apps
    tab for CRR. Sign out and back in, or restart. *Expected:* CRR starts with
    the tray icon and **no window**. Run `CRR.exe --hidden` by hand for the same
    result without signing out. Untick the item: the startup entry goes away.

## G. Known gaps (not failures)

35. **Was a known gap, #186: "disable login" in the tray.** The dashboard's
    "disable login" control used `window.prompt()`, which Electron doesn't
    implement, so it did nothing in the Sessions tab. From dashboard page v84
    it asks in a dialog that is part of the page. That was checked in a
    browser with `prompt()` stubbed to return nothing, not yet in the tray
    app. In the Sessions tab, with login enabled, open Settings (the gear)
    and press Disable login. *Expected:* a "Disable dashboard login" dialog
    with a passphrase field appears over Settings. A wrong passphrase shows
    "current passphrase is incorrect" in the dialog. The right one closes it
    and Settings reads "Login is not enabled".

36. **Known gap: no custom executable icon.** `CRR.exe` in Explorer carries
    Electron's default icon. The tray icons (running, attention, stopped, WSL
    down) are drawn in code and are not affected.

## H. Logs tab

The Logs tab reads `crr logs --service <s> --lines 200` again about 3 s after
each answer, only while the tab is on screen. It never runs `crr logs
--follow`, so nothing is left running inside WSL.

37. **All three services show.** Open the Logs tab. *Expected:* Service reads
    Watchdog and the box shows the same lines as `crr logs --service revive
    --lines 200` in WSL, ending at the newest line. Pick Dashboard, then
    Keep-awake. *Expected:* each shows that service's journal (`crr logs
    --service web`, `--service awake`) within a few seconds, with "Loading…"
    in between and no lines left over from the previous service. A service
    with an empty journal says `No log lines yet.`

38. **It refreshes and stays at the end.** On Watchdog, wait for the next
    watchdog pass (every `watchdog_interval_seconds`, 30 s by default).
    *Expected:* its new lines appear at the bottom within about 5 s without
    touching anything. Scroll up a screen: the text stays where you put it
    across the next refreshes. Scroll back to the end: it follows again.
    Switch to Control and back to Logs: it is at the end.

39. **Pause holds the text.** Click Pause. *Expected:* the button reads
    Resume, the text stops changing, and Process Monitor shows no further
    `wsl.exe -d ... logs` call (the poll's `service status` and `status` calls
    go on). Click Resume: the text refreshes at once and the button reads
    Pause.

40. **Nothing is read off screen.** With Process Monitor running and Logs not
    paused, switch to the Control tab, then minimize the window, then close it
    to the tray, a minute each. *Expected:* no `wsl.exe -d ... logs` call in
    any of the three. Reopen the window on Logs: the refreshes start again.

41. **Logs never wake WSL.** ⚠ Ends every WSL process, tmux and Claude
    sessions included; see Before you start. With the Logs tab open and not
    paused, run `wsl --shutdown`. *Expected:* within a few seconds the text is
    replaced by `WSL is stopped`, `wsl -l --running` **stays empty for 2
    minutes** with the window left on Logs, and Process Monitor shows no
    `wsl.exe -d` call. Click Start CRR (Control tab or tray): the log comes
    back by itself.

42. **A hold stops the refreshes.** ⚠ The hold lets WSL idle out about 60 s
    after the last WSL terminal closes; see Before you start. On the Logs tab,
    run `crr holder pause 10`. *Expected:* within a poll the text is replaced
    by `crr holder is holding WSL down — not checking crr`, and no `wsl.exe
    -d` call follows. Clean up with `crr holder resume`; the log returns.

43. **Sleep and resume on Logs.** Sleep and wake the machine with the Logs tab
    open. *Expected:* after wake the tab says it is waiting for a fresh check
    of WSL (or shows the status line) until the first poll lands, then the log
    returns. No `wsl.exe -d` call between resume and that poll.

## I. Settings tab

The Settings tab shows every key from `crr config --effective --json`. crr
writes every change: the tab runs `crr config set -- KEY VALUE` and `crr
config unset -- KEY`, and never touches crr's files or `config.toml`.

44. **Every setting shows, with its origin.** Open Settings. *Expected:* the
    rows are grouped by the first word of the key, with an "other" group last.
    The number of rows equals `crr config --effective | grep -c ' = '`.
    Spot-check three values against `crr config --effective`. A key set in
    `config.toml` reads `from config.toml (default: …)`; one changed with `crr
    config set` or from the dashboard reads `changed (default: …)` and has a
    Reset button; the rest read `default`.

45. **It loads without a second click.** Quit the app, start it and click
    Settings at once, before the first status appears. *Expected:* "Loading
    settings…" or `Settings can't be read right now: Checking crr…`, then the
    rows appear by themselves within a poll (about 5 to 7 s).

46. **A live setting.** Change `power poll seconds` from 30 to 45 and click
    Save (Save is greyed until the value differs). *Expected:* the field keeps
    45, the origin reads `changed (default: 30)`, a Reset button appears, and
    no "to apply" button shows. `crr config --effective | grep
    power_poll_seconds` says `45  (override)`. Click Reset: back to 30 and
    `default`, and the Reset button goes.

47. **A dashboard setting, and Restart dashboard keeps the sessions.** Run
    `tmux ls` and note the list. Change `notice seconds` from 3 to 4 and Save.
    *Expected:* a notice with crr's own words, naming `crr service restart
    --service web`, and a **Restart dashboard to apply** button. Click it.
    *Expected:* the notice reads `restarted crr-web.service`, the button goes,
    the Sessions tab shows the dashboard again within a poll, and `tmux ls`
    lists **exactly the same sessions**. `systemctl --user show crr-web -p
    ActiveEnterTimestamp` is newer than before. Put it back: Reset, then
    Restart dashboard to apply again.

48. **Keep-awake.** Change `power block max hours` and Save. *Expected:* a
    **Restart keep-awake to apply** button; clicking it gives `restarted
    crr-awake.service`. Now stop keep-awake (`systemctl --user stop
    crr-awake`), change the value again and click the button. *Expected:* the
    notice says keep-awake is stopped and there was nothing to restart, and
    `crr service status` still shows it stopped: the button never starts a
    service you stopped. Put it back: Reset, and `systemctl --user start
    crr-awake`.

49. **Port change, applied from the tab.** Run `tmux ls`. Change `dashboard
    port` from 8377 to 8378 and Save. *Expected:* a **Reinstall and restart to
    apply** button. Click it. *Expected:* the notice reads `Reinstalled crr's
    units and restarted the dashboard.`, within a poll the Sessions tab shows
    the dashboard on port 8378 (`crr service status` agrees), and `tmux ls` is
    unchanged. Put it back: Reset on `dashboard port`, then Reinstall and
    restart to apply again, and confirm the Sessions tab is back on 8377.
    Note: the reinstall starts crr if it was stopped, as Repair does.

50. **A value crr refuses shows crr's message.** In `tunnel provider`, type
    `bogus` and Save. *Expected:* crr's own refusal in red under that field
    (`crr config: tunnel provider must be one of ('tailscale', 'cloudflare',
    'none'), got 'bogus'`), the text you typed still in the field, no notice,
    no "to apply" button, and `crr config --effective | grep tunnel_provider`
    unchanged. Then type `1.5` into `dashboard port` and Save. *Expected:*
    `Enter a whole number.` under the field, and Process Monitor shows no
    `wsl.exe -d ... config set` call for it. Then type `70000` into `dashboard
    port` and Save. *Expected:* `Enter a value from 1 to 65535.` under the
    field, again with no `config set` call: the tab checks a number against
    the range crr publishes (`crr config --effective --json`, `range`) before
    asking crr. Last, type `0` into `watchdog interval seconds` (*Expected:*
    `Enter a value from 1 to 2147483.`) and `0` into `archive retention days`
    (*Expected:* it saves, because 0 is allowed there; Reset it afterwards).
    Clear each refused field by typing the old value back.

51. **Read-only rows.** `harden active hours start` and `boot holder rearm
    minutes` have a greyed field, no Save button, and a note naming `crr
    harden --apply` and `crr reachable-at-boot --install`. `context bytes per
    token` is greyed and says crr doesn't read it from settings. `wsl repair
    interval seconds` can be edited; its note, and crr's notice after a Save,
    name `crr wsl-repair --install`, and no "to apply" button appears for it
    (Reset it afterwards).

52. **What you typed survives another row's save.** Type a new value into one
    field and don't save it. Save a different field. *Expected:* the first
    field still holds what you typed, with its Save button enabled.

53. **An unreadable settings file.** In WSL, back up
    `~/.local/state/crr/config_overrides.json` (create it first with any `crr
    config set` if it doesn't exist), then overwrite it with `{not json`.
    Click the Settings tab again. *Expected:* the banner `Some settings files
    couldn't be read; crr won't save changes to them until they're fixed.`
    Change `notice seconds` and Save. *Expected:* crr's refusal under the
    field (`… config_overrides.json cannot be read; fix or remove it before
    changing settings`), the value unchanged, no "to apply" button. Restore
    the backup and click the Settings tab: the banner goes.

54. **Settings never wake WSL.** ⚠ Ends every WSL process, tmux and Claude
    sessions included; see Before you start. With the Settings tab open, run
    `wsl --shutdown` and leave the window alone. *Expected:* `wsl -l
    --running` **stays empty for 2 minutes** and Process Monitor shows no
    `wsl.exe -d` call. Click the Logs tab and back to Settings: the banner
    reads `Not refreshed: WSL is stopped. These are the settings as last
    read.` and still no `-d` call. Saving a setting now **does** boot WSL:
    like Start CRR, it is an explicit action.

55. **The restart guard (only on an old install).** Skip this unless
    `systemctl --user show crr-web -p KillMode` prints something other than
    `KillMode=process`. On such a host, Restart dashboard to apply must be
    refused: crr's message (`crr service restart: NOT restarting
    crr-web.service — …`) shows in the Settings banner, the button stays, and
    `tmux ls` is unchanged. Run Repair or `crr systemd --install`, then the
    button works.

## J. Follow-ups from the first release (#188)

56. **wsl.exe's own messages read whole.** Quit the app. In
    `%APPDATA%\crr-tray\crr-tray.json` set `"distro"` to `NoSuchDistro` and
    remove the `"crrPath"` line, then start the app and click Start CRR.
    *Expected:* the Control banner names the failure in readable text, ending
    in `Error code: Wsl/Service/WSL_E_DISTRO_NOT_FOUND`, not blank and not
    spaced-out or garbled letters. Pick your real distro in the picker
    afterwards. (The app now starts `wsl.exe` with `WSL_UTF8=1`, so wsl.exe's
    own text and crr's arrive in one encoding.)

57. **The window coming back counts as you acting.** After a sleep and resume,
    restore the window from the taskbar, or click a tab. *Expected:* the
    status is fresh within a poll and nothing stays frozen on the pre-sleep
    state. This matters when Windows sends the app a suspend but no resume,
    which can't be forced by hand; the check is that the ordinary path still
    works.

## K. Scheduled Task watchdog (WSL without systemd)

Not a tray check: these cover `crr schtasks`, which only a Windows host can
run. They need a distro **without** `systemd=true` in `/etc/wsl.conf` (or one
where `crr systemd --install` was never run), a `claude` that is on PATH in
your shell, and ideally the Windows npm `claude` installed as well
(`%APPDATA%\npm\claude`), which is the case #191 is about.

58. **Install records the revival PATH (#191).** In your normal WSL shell run
    `crr schtasks --install`. *Expected:* both tasks are created, and the
    output names `revive_task_path.json` in the state dir, a PATH, and a
    `claude:` line pointing at the Linux `claude` (not one under `/mnt/c`).
    `crr doctor` shows `[ok  ] revival PATH` with the same PATH and `claude`.

59. **A task-started revival runs the Linux claude (#191).** Start a
    throwaway `claude`, then close its terminal. Wait for the `CRR Revive`
    task (up to a minute), or run it by hand from PowerShell with
    `wsl.exe -e <the crr path the task shows> revive`. *Expected:* `tmux ls`
    shows a `crr-...` session that is still there a minute later, and inside
    it `command -v claude` prints the path from check 58. Before #191 the
    session exited at once with "No conversation found with session ID".

60. **An older task keeps working (#191).** Delete
    `revive_task_path.json` from the state dir and leave the tasks in place.
    *Expected:* the task still runs `crr revive` without error, and
    `crr doctor` shows `[WARN] revival PATH` telling you to run
    `crr schtasks --install`. Run it again to put the record back.

61. **The tasks carry a version stamp (#46).** Right after check 58, look at
    what `crr schtasks --install` printed. *Expected:* a line
    `each task's Description says: generated by crr <version>
    (config-defaults vN)`, and nothing on stderr about a stamp that could
    not be written. In Task Scheduler, `CRR Revive` and `CRR Web` show that
    text as their Description, and `schtasks /Query /TN "CRR Revive" /V /FO
    LIST` shows it as the comment. `crr doctor` shows
    `[ok  ] install stamp (Scheduled Tasks)`.

62. **Stamping leaves the task as it was (#46).** Still after check 58:
    in Task Scheduler, `CRR Revive` still repeats every minute (or your
    `watchdog_interval_seconds`, rounded up) and its action is still
    `wsl.exe ... crr revive`; `CRR Web` still triggers at log on. Check 38
    then proves the stamped task runs. The same round trip on a throwaway
    task, as one command from a checkout of the repo inside WSL:
    `CRR_TEST_REAL_SCHTASKS=1 python -m pytest tests/test_scheduled_task.py -k real_task`.
    *Expected:* 1 passed. If the stamp step fails on your machine, the
    install says so and the tasks still work; report the PowerShell error
    it printed.

## L. Tab handoff (#161, step 4)

**None of this section has been run.** The handoff was written and tested on
Linux, where there is no Electron, no `wt.exe` and no `wsl.exe`. The unit
tests cover the decision of what to run, the `wt.exe` arguments, the loop
against fakes, and crr's queue and its two commands; crr's real commands were
also run against the app's loop with the launcher faked. Only the checks below
can show that `wt.exe` starts from the app, that Windows Terminal reads the
arguments as intended, and that the tab lands where you can see it.

You need crr running as its systemd services (`crr service status` says
running), the app pointed at that distro, and throwaway sessions in tmux
(`crr new ~` starts one; `crr status` lists their pids). Two commands are used
throughout:

```
crr doctor | grep -E "tray app|tab spawn"
Q="${XDG_STATE_HOME:-$HOME/.local/state}/crr/tray_queue.json"
```

Checks 61 to 65 put a request in crr's queue by hand, the way crr would. Run
this in WSL with the app running. Replace `ARGV` with the check's list and
`DISTRO` with the name `wsl -l` shows for the distro the app is set to, and
change `"cwd"`, `"profile"` or `"distro"` only where a check says so:

```
printf '%s\n' '{"v": 1, "requests": [{"id": "00000000000000000000000000000001",
 "argv": ARGV, "cwd": null, "title": "", "distro": "DISTRO", "profile": "",
 "created_at": '"$(date +%s)"', "state": "pending", "claimed_at": null,
 "result": null}]}' > "$Q"; sleep 4; python3 -m json.tool "$Q"
```

The app takes it at its next poll. What the last command prints is crr's
record of the request: `"state": "done"` with a `"result"` whose `"ok"` is
`true` (opened), `false` (`"detail"` says why not) or `null` (could not
tell). crr drops an answered request after a couple of minutes. Don't do this
while crr is opening a tab of its own: the file is crr's, and this overwrites
it.

63. **crr sees the app.** With the app running for 5 seconds, run the doctor
    command. *Expected:* `[ok  ] tray app — running (version …, Windows pid
    N), polled Ns ago — tabs are handed to it first`, and N is the pid of one
    of the `CRR.exe` processes in Task Manager. Quit the app from the tray
    menu and wait 15 seconds. *Expected:* `tray app — not running (last
    polled … ago) — tabs open through crr's own launchers`. Start the app
    again for the checks below.

64. **A tab opens through the app.** Run `crr untrack <pid>` for a throwaway
    tmux session (or press Untrack on it in the dashboard). *Expected:*
    within about 2 seconds **exactly one** new Windows Terminal tab, attached
    to that session; the command does not sit for 8 seconds first. The doctor
    command shows `tab spawn — opened by the tray app — …`. `crr retrack
    --last 1` puts the session back.

65. **A command with `;` in it (Un-tmux, fish).** For a throwaway tmux
    session whose shell is fish, run `crr untmux <pid>` (or press Un-tmux).
    *Expected:* exactly one new tab, in which `claude --resume …` starts
    under fish. No second tab or pane, no Windows Terminal error dialog, and
    no tab whose command line starts at `claude`: crr sends `status
    job-control full; claude --resume …` as one argument, and an unescaped
    `;` would make Windows Terminal split it there.

66. **`;` by hand.** Put a request in the queue (see above) with `ARGV` set
    to `["bash", "-c", "echo one; echo two; sleep 30"]`. *Expected:* one tab
    that prints `one` and `two` and closes after 30 seconds; no second tab;
    the result is `"ok": true`.

67. **The profile and the working directory are the request's.** Run `mkdir
    -p "/tmp/crr tab test"`. Put a request in the queue with `ARGV` `["bash",
    "-c", "pwd; sleep 30"]`, `"cwd": "/tmp/crr tab test"`, and `"profile"`
    set to the name of a Windows Terminal profile other than your default,
    one with a space in its name if you have one (`Windows PowerShell`
    works). *Expected:* one tab, opened with that profile (its icon, colours
    and tab name), printing `/tmp/crr tab test`.

68. **A program off the allowlist is refused.** Put a request in the queue
    with `ARGV` `["sh", "-c", "id"]`. *Expected:* **no tab**. The result is
    `"ok": false` with `"detail": "refused: the tray app does not run 'sh'
    (only tmux attach, crr, fish, bash and zsh)"`. Repeat with `ARGV`
    `["/usr/bin/bash", "-c", "id"]`: refused the same way (a path is not a
    bare name).

69. **tmux is allowed only as `tmux attach`.** Put a request in the queue
    with `ARGV` `["tmux", "list-sessions"]`. *Expected:* no tab; `"detail":
    "refused: the tray app runs tmux only as 'tmux attach', not 'tmux
    list-sessions'"`.

70. **A request for another distro, or with a quote, is refused.** Put a
    request in the queue with `ARGV` `["bash", "-c", "sleep 30"]` and
    `"distro": "NoSuchDistro"`. *Expected:* no tab; the detail starts
    `refused: the request is for the WSL distro 'NoSuchDistro'`. Then with
    your real distro and `"cwd": "/tmp/a\" -u root -e bash \""`.
    *Expected:* no tab; the detail says the working directory contains a
    double quote.

71. **With the app not running, crr opens tabs itself, at once.** Quit the
    app and wait 15 seconds (the doctor command says `not running`). Run `crr
    untrack <pid>` for a throwaway session. *Expected:* one tab, with no
    8-second wait, and the `tab spawn` line names crr's own launcher, not the
    tray app. `crr retrack --last 1` afterwards.

72. **A request the app never takes is withdrawn: one tab, not two.** With
    the app running, quit it and **within 5 seconds** run `crr untrack <pid>`
    for a throwaway session (crr still believes the app is alive). *Expected:*
    the command waits about 8 seconds (`tray_claim_timeout_seconds`), then
    crr opens the tab itself: exactly one tab. The `tab spawn` line names
    crr's own launcher and ends `; the tray app was asked first and did not
    open it: the tray app did not take the request within 8s`. Now start the
    app again and wait 10 seconds. *Expected:* **no second tab**: the
    withdrawn request can no longer be taken. `crr retrack --last 1`
    afterwards.

73. **The handoff loop never wakes WSL.** ⚠ Ends every WSL process, tmux and
    Claude sessions included; see Before you start. With Process Monitor
    running and the app open, first confirm the normal state: a `wsl.exe -d …
    tray poll --json …` call about every 2 seconds, each preceded by a plain
    `-l --running -q` list. Then run `crr holder pause 10 --shutdown`.
    *Expected:* the `tray poll` calls stop; for 2 minutes there is no
    `wsl.exe` call with `-d`, no `wt.exe` start, and `wsl -l --running` stays
    empty. Run `crr holder resume`, then Start CRR. *Expected:* the `tray
    poll` calls return by themselves and the doctor command says `running`
    again. Then sleep the machine and wake it. *Expected:* no `wsl.exe -d`
    call before the first status poll after the resume, and the `tray poll`
    calls return a few seconds later.

74. **Nothing flashes, and a tab is never hidden.** Watch the desktop for a
    minute with the app idle. *Expected:* no console window flashes, though
    the app runs `wsl.exe` every 2 seconds. Then close every Windows Terminal
    window, quit the app, start it as `CRR.exe --hidden`, and repeat check 64.
    *Expected:* a Windows Terminal window appears, visible, with the tab.

75. **What the polling costs.** With the app idle for 5 minutes, look at Task
    Manager's CPU column for `CRR.exe`, `wsl.exe` and (in WSL, `top`)
    `python`. Each poll starts `wsl.exe` and a `crr` process. Note the
    figures in the issue. If it is more than you want, raise `tray poll
    interval seconds` in the Settings tab: the app follows the value crr
    serves, and crr scales how long it calls the app alive with it.

76. **An older crr.** Only if you have a crr from before `crr tray` at hand:
    point the app at it. *Expected:* the tray, the tabs and Start and Stop
    work as before; Process Monitor shows a `tray poll` call only about every
    30 seconds; crr opens its tabs itself.

Not forceable by hand, so not a check: the app opening tabs while WSL interop
is gone from crr's service (the case this handoff exists for). When it
happens, `crr doctor` shows `tab spawn — opened by the tray app` where it
used to show a failed launcher.
