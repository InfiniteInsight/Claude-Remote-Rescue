import { isLogService } from './logsView.js';
import { PENDING_KINDS, type PendingKind } from './settingsView.js';

/**
 * Checks on what the renderer sends over IPC, before any of it is acted on.
 * The renderer is the app's own page, but it is still the less trusted side:
 * every value that could end up in a `wsl.exe` argv is checked here first.
 * Kept free of Electron so it can be tested.
 */

export type Tab = 'control' | 'sessions' | 'logs' | 'settings';

const TABS: readonly Tab[] = ['control', 'sessions', 'logs', 'settings'];

/** A WSL distro name is short and printable; refuse anything else before it nears an argv. */
const MAX_DISTRO_LENGTH = 256;

/** The longest setting value the tab will send to crr (a list of paths is the big case). */
export const MAX_SETTING_VALUE_LENGTH = 10_000;

/** crr's config keys are lower-case words joined by underscores. */
const SETTING_KEY = /^[a-z][a-z0-9]*(_[a-z0-9]+)*$/;
const MAX_SETTING_KEY_LENGTH = 128;

export function isTab(v: unknown): v is Tab {
  return TABS.includes(v as Tab);
}

export function isDistroName(v: unknown): v is string {
  return typeof v === 'string' && v.length > 0 && v.length <= MAX_DISTRO_LENGTH;
}

/**
 * Shaped like a crr config key. Whether it is one of the settings crr last
 * reported is the Settings controller's check; this keeps anything else
 * (an option, a path, a prototype name) from getting that far.
 */
export function isSettingKey(v: unknown): v is string {
  return typeof v === 'string' && v.length <= MAX_SETTING_KEY_LENGTH && SETTING_KEY.test(v);
}

/** Any text up to the cap. crr validates what it means; a NUL cannot be in an argv at all. */
export function isSettingValue(v: unknown): v is string {
  return typeof v === 'string' && v.length <= MAX_SETTING_VALUE_LENGTH && !v.includes('\u0000');
}

export function isPendingKind(v: unknown): v is PendingKind {
  return PENDING_KINDS.includes(v as PendingKind);
}

export { isLogService };
