/**
 * @license
 * Copyright 2025 Qwen Team
 * SPDX-License-Identifier: Apache-2.0
 * Modified for Claude-Remote-Rescue (crr), 2026.
 */
// The window is sandboxed, so this file may require only 'electron'. Anything
// else it imports must be a type (erased by the bundler).
import { contextBridge, ipcRenderer } from 'electron';
import type { ControlView } from '../main/controlView.js';
import type { LogsView } from '../main/logsView.js';
import type { SettingsView } from '../main/settingsView.js';

type Tab = 'control' | 'sessions' | 'logs' | 'settings';

/** The `window.crr` surface the renderer consumes. */
export interface CrrApi {
  onView(cb: (v: ControlView) => void): void;
  onLogs(cb: (v: LogsView) => void): void;
  onSettings(cb: (v: SettingsView) => void): void;
  start(): Promise<void>;
  stop(): Promise<void>;
  repair(): Promise<void>;
  setDistro(d: string): Promise<void>;
  refresh(): Promise<void>;
  showTab(tab: Tab): Promise<void>;
  setLogService(service: 'revive' | 'web' | 'awake'): Promise<void>;
  setLogsPaused(paused: boolean): Promise<void>;
  /** `value` is the text the user typed; crr parses and validates it. */
  setSetting(key: string, value: string): Promise<void>;
  resetSetting(key: string): Promise<void>;
  applyPending(kind: 'restart-web' | 'restart-awake' | 'reinstall'): Promise<void>;
}

const api: CrrApi = {
  onView: (cb) => {
    ipcRenderer.on('view', (_event, view: ControlView) => cb(view));
  },
  onLogs: (cb) => {
    ipcRenderer.on('logs', (_event, view: LogsView) => cb(view));
  },
  onSettings: (cb) => {
    ipcRenderer.on('settings', (_event, view: SettingsView) => cb(view));
  },
  start: () => ipcRenderer.invoke('start'),
  stop: () => ipcRenderer.invoke('stop'),
  repair: () => ipcRenderer.invoke('repair'),
  setDistro: (d) => ipcRenderer.invoke('setDistro', d),
  refresh: () => ipcRenderer.invoke('refresh'),
  showTab: (tab) => ipcRenderer.invoke('showTab', tab),
  setLogService: (service) => ipcRenderer.invoke('setLogService', service),
  setLogsPaused: (paused) => ipcRenderer.invoke('setLogsPaused', paused),
  setSetting: (key, value) => ipcRenderer.invoke('setSetting', key, value),
  resetSetting: (key) => ipcRenderer.invoke('resetSetting', key),
  applyPending: (kind) => ipcRenderer.invoke('applyPending', kind),
};

contextBridge.exposeInMainWorld('crr', api);

declare global {
  interface Window {
    crr: CrrApi;
  }
}
