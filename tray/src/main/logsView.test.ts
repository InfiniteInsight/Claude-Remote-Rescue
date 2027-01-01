import { describe, expect, it } from 'vitest';
import {
  LOGS_LINES,
  LOGS_POLL_MS,
  LOG_SERVICES,
  isLogService,
  logsRefreshAllowed,
  logsView,
} from './logsView.js';

describe('logs constants', () => {
  it('refreshes every 3 s and shows the last 200 lines', () => {
    expect(LOGS_POLL_MS).toBe(3_000);
    expect(LOGS_LINES).toBe(200);
  });

  it("names crr's three services as the Control tab does", () => {
    expect(LOG_SERVICES).toEqual([
      { id: 'revive', label: 'Watchdog' },
      { id: 'web', label: 'Dashboard' },
      { id: 'awake', label: 'Keep-awake' },
    ]);
  });

  it('isLogService accepts only those ids', () => {
    for (const id of ['revive', 'web', 'awake']) expect(isLogService(id), id).toBe(true);
    for (const v of ['watchdog', '', 'web ', undefined, null, 1, ['web']]) {
      expect(isLogService(v), String(v)).toBe(false);
    }
  });
});

describe('logsRefreshAllowed', () => {
  const YES = { tabVisible: true, windowVisible: true, paused: false, gate: true };

  // test_logs_refresh_allowed_table
  it('only with the Logs tab showing in a visible window, not paused, and the never-wake gate open', () => {
    expect(logsRefreshAllowed(YES)).toBe(true);
    expect(logsRefreshAllowed({ ...YES, tabVisible: false })).toBe(false);
    expect(logsRefreshAllowed({ ...YES, windowVisible: false })).toBe(false);
    expect(logsRefreshAllowed({ ...YES, paused: true })).toBe(false);
    expect(logsRefreshAllowed({ ...YES, gate: false })).toBe(false);
  });
});

describe('logsView', () => {
  const base = { service: 'web' as const, paused: false };

  it('shows the journal text', () => {
    const v = logsView({ ...base, result: { ok: true, value: 'line one\nline two' } });
    expect(v).toEqual({
      services: [...LOG_SERVICES],
      service: 'web',
      paused: false,
      text: 'line one\nline two',
    });
  });

  it('says so while the first answer is on its way, and when the journal is empty', () => {
    expect(logsView(base)).toMatchObject({ text: '', status: 'Loading…' });
    expect(logsView({ ...base, result: { ok: true, value: '' } })).toMatchObject({
      text: '',
      status: 'No log lines yet.',
    });
  });

  it("shows why a refresh was refused in place of the text (the poll's status line)", () => {
    const v = logsView({
      ...base,
      result: { ok: true, value: 'old lines' },
      refusal: 'WSL is stopped',
    });
    expect(v).toMatchObject({ text: '', status: 'WSL is stopped' });
  });

  it("shows crr's error in place of the text when the call failed", () => {
    const v = logsView({
      ...base,
      result: { ok: false, error: 'crr logs: unsupported here', exit: 2, mismatch: false },
    });
    expect(v).toMatchObject({ text: '', status: 'Logs unavailable: crr logs: unsupported here' });
  });

  it('an older crr without crr logs says to update', () => {
    const v = logsView({
      ...base,
      result: { ok: false, error: "invalid choice: 'logs'", exit: 2, mismatch: true },
    });
    expect(v.status).toBe('This crr has no logs command — update crr.');
  });

  it('carries the paused flag', () => {
    expect(logsView({ ...base, paused: true, result: { ok: true, value: 'x' } })).toMatchObject({
      paused: true,
      text: 'x',
    });
  });
});
