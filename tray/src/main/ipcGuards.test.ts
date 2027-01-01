import { describe, expect, it } from 'vitest';
import {
  MAX_SETTING_VALUE_LENGTH,
  isDistroName,
  isPendingKind,
  isSettingKey,
  isSettingValue,
  isTab,
} from './ipcGuards.js';

describe('what the renderer may send', () => {
  it('a tab is one of the four', () => {
    for (const tab of ['control', 'sessions', 'logs', 'settings']) expect(isTab(tab), tab).toBe(true);
    for (const v of ['', 'Logs', 'devtools', undefined, null, 0, {}]) {
      expect(isTab(v), String(v)).toBe(false);
    }
  });

  it('a distro name is a short non-empty string', () => {
    expect(isDistroName('Ubuntu-24.04')).toBe(true);
    expect(isDistroName('')).toBe(false);
    expect(isDistroName('x'.repeat(257))).toBe(false);
    expect(isDistroName(7)).toBe(false);
  });

  it('a setting key looks like a crr config key', () => {
    expect(isSettingKey('dashboard_port')).toBe(true);
    expect(isSettingKey('terminal')).toBe(true);
    for (const v of ['', '--help', 'a b', 'Dashboard_Port', 'x'.repeat(129), '__proto__', 7, undefined, ['k']]) {
      expect(isSettingKey(v), String(v)).toBe(false);
    }
  });

  it('a setting value is a string of at most 10 kB', () => {
    expect(MAX_SETTING_VALUE_LENGTH).toBe(10_000);
    expect(isSettingValue('')).toBe(true);
    expect(isSettingValue('-1')).toBe(true);
    expect(isSettingValue('x'.repeat(10_000))).toBe(true);
    expect(isSettingValue('x'.repeat(10_001))).toBe(false);
    for (const v of [7, true, null, undefined, ['a'], { value: 'a' }]) {
      expect(isSettingValue(v), String(v)).toBe(false);
    }
  });

  it('a NUL can never reach an argv', () => {
    expect(isSettingValue('a\u0000b')).toBe(false);
  });

  it('an apply kind is one of the three the tab can do', () => {
    for (const kind of ['restart-web', 'restart-awake', 'reinstall']) {
      expect(isPendingKind(kind), kind).toBe(true);
    }
    for (const v of ['live', 'windows-installer', 'fixed', 'restart', '', undefined, 1]) {
      expect(isPendingKind(v), String(v)).toBe(false);
    }
  });
});
