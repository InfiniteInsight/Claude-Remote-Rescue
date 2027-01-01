/**
 * @license
 * Copyright 2025 Qwen Team
 * SPDX-License-Identifier: Apache-2.0
 * Modified for Claude-Remote-Rescue (crr), 2026.
 */
import { ipcMain, type BrowserWindow, type IpcMainInvokeEvent } from 'electron';
import type { LogService } from './crrClient.js';
import {
  isDistroName,
  isLogService,
  isPendingKind,
  isSettingKey,
  isSettingValue,
  isTab,
  type Tab,
} from './ipcGuards.js';
import type { PendingKind } from './settingsView.js';

export { isDistroName, isTab, type Tab };

/** What the renderer may ask the app to do. Each is an explicit user action. */
export interface IpcActions {
  start(): Promise<void>;
  stop(): Promise<void>;
  repair(): Promise<void>;
  setDistro(distro: string): Promise<void>;
  refresh(): Promise<void>;
  showTab(tab: Tab): Promise<void>;
  /** The Logs tab: which service's journal to show, and Pause/Resume. */
  setLogService(service: LogService): Promise<void>;
  setLogsPaused(paused: boolean): Promise<void>;
  /** The Settings tab: change a setting, drop a change, or do what a change needs. */
  setSetting(key: string, value: string): Promise<void>;
  resetSetting(key: string): Promise<void>;
  applyPending(kind: PendingKind): Promise<void>;
}

const CHANNELS = [
  'start',
  'stop',
  'repair',
  'setDistro',
  'refresh',
  'showTab',
  'setLogService',
  'setLogsPaused',
  'setSetting',
  'resetSetting',
  'applyPending',
] as const;

/**
 * Wire the `window.crr` IPC surface (see preload.ts) for one BrowserWindow.
 * Every handler checks that the call came from this window's own renderer and
 * validates its arguments (ipcGuards.ts); the handlers carry no payload back,
 * because what the user needs to see (success, failure, new state) arrives as
 * a view pushed on the `view`, `logs` or `settings` channel.
 */
export function registerIpc(win: BrowserWindow, actions: IpcActions): void {
  const guarded =
    <A extends unknown[]>(fn: (...args: A) => Promise<void>) =>
    async (event: IpcMainInvokeEvent, ...args: A): Promise<void> => {
      if (win.isDestroyed() || event.sender !== win.webContents) return;
      try {
        await fn(...args);
      } catch (e) {
        // An action reports its own failures through the view. Anything that
        // still escapes is our bug: log it here rather than hand the renderer
        // a rejected promise nobody awaits.
        console.warn(`ipc action failed: ${e instanceof Error ? e.message : String(e)}`);
      }
    };

  ipcMain.handle('start', guarded(() => actions.start()));
  ipcMain.handle('stop', guarded(() => actions.stop()));
  ipcMain.handle('repair', guarded(() => actions.repair()));
  ipcMain.handle('refresh', guarded(() => actions.refresh()));
  ipcMain.handle(
    'setDistro',
    guarded(async (distro: unknown) => {
      if (isDistroName(distro)) await actions.setDistro(distro);
    }),
  );
  ipcMain.handle(
    'showTab',
    guarded(async (tab: unknown) => {
      if (isTab(tab)) await actions.showTab(tab);
    }),
  );
  ipcMain.handle(
    'setLogService',
    guarded(async (service: unknown) => {
      if (isLogService(service)) await actions.setLogService(service);
    }),
  );
  ipcMain.handle(
    'setLogsPaused',
    guarded(async (paused: unknown) => {
      if (typeof paused === 'boolean') await actions.setLogsPaused(paused);
    }),
  );
  ipcMain.handle(
    'setSetting',
    guarded(async (key: unknown, value: unknown) => {
      if (isSettingKey(key) && isSettingValue(value)) await actions.setSetting(key, value);
    }),
  );
  ipcMain.handle(
    'resetSetting',
    guarded(async (key: unknown) => {
      if (isSettingKey(key)) await actions.resetSetting(key);
    }),
  );
  ipcMain.handle(
    'applyPending',
    guarded(async (kind: unknown) => {
      if (isPendingKind(kind)) await actions.applyPending(kind);
    }),
  );

  win.on('closed', () => {
    for (const channel of CHANNELS) ipcMain.removeHandler(channel);
  });
}
