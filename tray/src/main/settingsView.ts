import {
  inConfigRange,
  type ConfigApply,
  type ConfigKey,
  type ConfigPayload,
  type ConfigRange,
  type ConfigValueType,
} from './contracts.js';
import type { CrrResult } from './crrClient.js';

/**
 * The Settings tab, as data. Every setting crr reports becomes a row; the
 * renderer is a dumb DOM render of this. crr owns the settings: the tab only
 * shows what `crr config --effective --json` said and sends changes back
 * through `crr config set` and `crr config unset`.
 */

/** What a changed setting still needs before it takes effect, that the tray can do itself. */
export type PendingKind = 'restart-web' | 'restart-awake' | 'reinstall';

export const PENDING_KINDS: readonly PendingKind[] = ['reinstall', 'restart-web', 'restart-awake'];

export const PENDING_LABELS: Record<PendingKind, string> = {
  'restart-web': 'Restart dashboard to apply',
  'restart-awake': 'Restart keep-awake to apply',
  reinstall: 'Reinstall and restart to apply',
};

export const DEGRADED_BANNER =
  "Some settings files couldn't be read; crr won't save changes to them until they're fixed.";

export const MISMATCH_BANNER =
  'This crr and this tray app disagree about the settings format — update crr or the tray app.';

export interface SettingRow {
  key: string;
  /** The key with its underscores as spaces. */
  label: string;
  /** The value as the text the user would type: a list as JSON, a bool as `on` or `off`. */
  value: string;
  defaultValue: string;
  type: ConfigValueType;
  origin: ConfigKey['origin'];
  /** False for settings a Windows installer bakes in, and for ones crr never reads from settings. */
  editable: boolean;
  /** Whether there is a change made through crr to drop. */
  resettable: boolean;
  /** What crr accepts for a numeric setting (min to max, or 0 when `zero_ok`), when crr publishes it. */
  range?: ConfigRange;
  /** What a change needs, or why the row is read-only. */
  note?: string;
  /** Why the last change to this row was not made: the tab's own check, or crr's refusal. */
  error?: string;
}

export interface SettingsView {
  groups: Array<{ name: string; rows: SettingRow[] }>;
  banner?: string;
  /** What the last change or apply said (crr's own words where it has any). */
  notice?: string;
  /** The apply buttons to show. */
  pending: Array<{ kind: PendingKind; label: string }>;
  /** A change or an apply is running: the controls are disabled. */
  busy: boolean;
  /** Shown in place of the rows before the first load. */
  placeholder?: string;
}

export interface SettingsViewInput {
  payload?: CrrResult<ConfigPayload>;
  pending: ReadonlySet<PendingKind>;
  /** Per key: why its last change was not made. */
  errors: Readonly<Record<string, string>>;
  /** Why the last automatic load was not allowed to run (it would have woken WSL). */
  blocked?: string;
  /** crr's refusal of the last apply. */
  applyError?: string;
  notice?: string;
  busy?: boolean;
}

/** The group for settings whose first word no other setting shares. */
const OTHER = 'other';

/** The value as the text the user would type for it. */
export function displayValue(value: unknown, type: ConfigValueType): string {
  if (type === 'bool') return value === true ? 'on' : 'off';
  if (type === 'list') return JSON.stringify(value);
  return String(value);
}

function isReadOnly(apply: ConfigApply): boolean {
  return apply === 'windows-installer' || apply === 'fixed';
}

/**
 * The settings `crr wsl-repair --install` bakes into root's units. crr marks
 * them `reinstall`, but `crr systemd --install` does not rewrite those units,
 * so the tray's Reinstall button would not apply them. Mirrors `_apply_commands`
 * in crr/cli.py.
 */
function isWslRepairKey(key: string): boolean {
  return key.startsWith('wsl_repair_');
}

/**
 * The apply button a change to `key` calls for, or undefined when there is
 * nothing for the tray to do: a live setting, or one only a crr installer
 * applies (crr's own note says which).
 */
export function pendingFor(key: string, apply: ConfigApply): PendingKind | undefined {
  if (apply === 'restart-web' || apply === 'restart-awake') return apply;
  if (apply === 'reinstall' && !isWslRepairKey(key)) return 'reinstall';
  return undefined;
}

function noteFor(key: string, apply: ConfigApply): string | undefined {
  switch (apply) {
    case 'fixed':
      return "Read-only: crr doesn't read this from settings.";
    case 'windows-installer': {
      // The same rule as crr's `_apply_commands`.
      const command = key.startsWith('harden_')
        ? 'crr harden --apply'
        : 'crr reachable-at-boot --install';
      return `Read-only here: a Windows installer bakes this in. Change it with crr config set in WSL, then run ${command}.`;
    }
    case 'reinstall':
      return isWslRepairKey(key)
        ? 'After a change, run crr wsl-repair --install in WSL; the tray cannot apply this one.'
        : "A change needs crr's units reinstalled.";
    case 'restart-web':
      return 'A change needs a dashboard restart.';
    case 'restart-awake':
      return 'A change needs a keep-awake restart.';
    case 'live':
      return undefined;
  }
}

function rowFor(key: string, k: ConfigKey, error: string | undefined): SettingRow {
  const editable = !isReadOnly(k.apply);
  const row: SettingRow = {
    key,
    label: key.replaceAll('_', ' '),
    value: displayValue(k.value, k.type),
    defaultValue: displayValue(k.default, k.type),
    type: k.type,
    origin: k.origin,
    editable,
    resettable: editable && k.origin === 'override',
  };
  if (k.range !== undefined && k.range !== null) row.range = k.range;
  const note = noteFor(key, k.apply);
  if (note !== undefined) row.note = note;
  if (error !== undefined) row.error = error;
  return row;
}

function groupsFor(
  payload: ConfigPayload,
  errors: Readonly<Record<string, string>>,
): SettingsView['groups'] {
  const byPrefix = new Map<string, string[]>();
  for (const key of Object.keys(payload.keys).sort()) {
    const prefix = key.split('_')[0];
    const keys = byPrefix.get(prefix);
    if (keys) keys.push(key);
    else byPrefix.set(prefix, [key]);
  }
  const named: SettingsView['groups'] = [];
  const other: string[] = [];
  for (const [prefix, keys] of byPrefix) {
    // A lone key is not a group; and a real `other_` prefix joins the catch-all.
    if (keys.length === 1 || prefix === OTHER) other.push(...keys);
    else named.push({ name: prefix, rows: keys.map((k) => rowFor(k, payload.keys[k], errors[k])) });
  }
  named.sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
  if (other.length > 0) {
    other.sort();
    named.push({ name: OTHER, rows: other.map((k) => rowFor(k, payload.keys[k], errors[k])) });
  }
  return named;
}

/**
 * A refused apply, then a refused load (never-wake), then a failed load, then
 * crr's own "some file was unreadable".
 */
function bannerFor(input: SettingsViewInput): string | undefined {
  const { payload, blocked, applyError } = input;
  if (applyError !== undefined && applyError !== '') return applyError;
  if (blocked !== undefined) {
    return payload !== undefined && payload.ok
      ? `Not refreshed: ${blocked}. These are the settings as last read.`
      : `Settings can't be read right now: ${blocked}`;
  }
  if (payload === undefined) return undefined;
  if (!payload.ok) {
    return payload.mismatch ? MISMATCH_BANNER : `Settings could not be read: ${payload.error}`;
  }
  return payload.value.degraded ? DEGRADED_BANNER : undefined;
}

export function settingsView(input: SettingsViewInput): SettingsView {
  const { payload } = input;
  const view: SettingsView = {
    groups: payload !== undefined && payload.ok ? groupsFor(payload.value, input.errors) : [],
    pending: PENDING_KINDS.filter((kind) => input.pending.has(kind)).map((kind) => ({
      kind,
      label: PENDING_LABELS[kind],
    })),
    busy: input.busy ?? false,
  };
  const banner = bannerFor(input);
  if (banner !== undefined) view.banner = banner;
  if (input.notice !== undefined && input.notice !== '') view.notice = input.notice;
  if (payload === undefined && input.blocked === undefined) view.placeholder = 'Loading settings…';
  return view;
}

const BOOL_WORDS = ['true', 'false', 'yes', 'no', 'on', 'off', '1', '0'];
const LIST_HELP = 'Enter a JSON list of strings, like ["a", "b"].';

/**
 * An obvious mistake in what the user typed, or undefined when it looks fine.
 * This only saves a round trip: crr validates every value again and its
 * refusal is what counts, so anything not clearly wrong is let through.
 */
export function validateInput(key: ConfigKey, raw: string): string | undefined {
  const text = raw.trim();
  switch (key.type) {
    case 'int':
    case 'float': {
      const shape = key.type === 'int' ? /^[+-]?\d+$/ : /^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$/;
      const n = Number(text);
      if (!shape.test(text) || !Number.isFinite(n)) {
        return key.type === 'int' ? 'Enter a whole number.' : 'Enter a number.';
      }
      const range = key.range;
      if (range !== undefined && range !== null && !inConfigRange(n, range)) {
        return range.zero_ok
          ? `Enter a value from ${range.min} to ${range.max}, or 0.`
          : `Enter a value from ${range.min} to ${range.max}.`;
      }
      return undefined;
    }
    case 'bool':
      return BOOL_WORDS.includes(text.toLowerCase()) ? undefined : 'Choose on or off.';
    case 'list': {
      let parsed: unknown;
      try {
        parsed = JSON.parse(text);
      } catch {
        return LIST_HELP;
      }
      return Array.isArray(parsed) && parsed.every((item) => typeof item === 'string')
        ? undefined
        : LIST_HELP;
    }
    case 'str':
      return undefined;
  }
}
