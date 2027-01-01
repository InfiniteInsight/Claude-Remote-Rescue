/**
 * crr's JSON contracts, as the tray app reads them.
 *
 * `service`, `qr` and `config` mirror `validate_service_payload`,
 * `validate_qr_payload` and `validate_config_payload` in crr/core/contracts.py
 * exactly (exact key sets, exact contract version).
 * `status` is read loosely: only `contract`, `sessions[].state`,
 * `.running_elsewhere` and `.conflict` matter, every other key is ignored.
 *
 * Every parser throws ContractError (never anything else) on output it does not
 * understand, so callers can report a mismatch instead of crashing.
 */

export const SERVICE_CONTRACT = 1;
export const QR_CONTRACT = 1;
/**
 * The config contracts this app reads. v2 is what crr serves: each setting
 * carries a `range`, `{min, max, zero_ok}` for a numeric one and null for the
 * rest (#183). v1 is a crr from before the range checks: the same payload
 * with no `range`. The Settings tab works against both; against v1 it has no
 * range to show and crr alone decides. Any other shape is a mismatch.
 */
export const CONFIG_CONTRACTS = [1, 2] as const;
export const SESSIONS_MIN_CONTRACT = 19;

/** crr's output does not match what this app reads: wrong version, shape or type. */
export class ContractError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'ContractError';
  }
}

/**
 * The output was not JSON at all (a traceback, a shell banner, nothing). A
 * ContractError, but not evidence of a version skew, so callers can tell the
 * two apart.
 */
export class NotJsonError extends ContractError {
  constructor(message: string) {
    super(message);
    this.name = 'NotJsonError';
  }
}

export interface ServiceUnit {
  name: string; // crr validates it only as a string, so a new unit name must not break us
  unit: string;
  installed: boolean;
  enabled: boolean;
  active: boolean;
}

export interface ServiceStatus {
  contract: 1;
  backend: 'systemd' | 'unsupported';
  reason: string;
  state: 'not-installed' | 'running' | 'stopped' | 'partial';
  services: ServiceUnit[];
  dashboard_url: string;
  dashboard_login: boolean;
}

export interface QrInfo {
  contract: 1;
  provider: string | null;
  url: string | null;
  loopback_url: string;
  hint: string | null;
  dashboard_reachable: boolean;
  degraded: boolean;
}

export type ConfigOrigin = 'default' | 'configured' | 'override';
export type ConfigValueType = 'bool' | 'int' | 'float' | 'str' | 'list';
export type ConfigApply =
  | 'live'
  | 'restart-web'
  | 'restart-awake'
  | 'reinstall'
  | 'windows-installer'
  | 'fixed';

/**
 * The values a numeric setting accepts (crr's `Bounds`): `min <= value <= max`,
 * or exactly 0 when `zero_ok`. `min` is the smallest accepted value other than
 * 0 and is always above 0.
 */
export interface ConfigRange {
  min: number;
  max: number;
  zero_ok: boolean;
}

/** Whether `n` is a value `range` accepts. The one place this rule is written. */
export function inConfigRange(n: number, range: ConfigRange): boolean {
  return (n >= range.min && n <= range.max) || (range.zero_ok && n === 0);
}

/** One setting. `value` and `default` have the declared `type` (a list is a list of strings). */
export interface ConfigKey {
  value: unknown;
  default: unknown;
  /** `override`: changed with `crr config set` or from the dashboard; `configured`: from config.toml. */
  origin: ConfigOrigin;
  type: ConfigValueType;
  /** What makes a change take effect (crr's APPLY_RULES). */
  apply: ConfigApply;
  /** Contract 2 only: what crr accepts for a numeric setting; null for any other. Absent in contract 1. */
  range?: ConfigRange | null;
}

export interface ConfigPayload {
  contract: (typeof CONFIG_CONTRACTS)[number];
  defaults_version: number;
  keys: Record<string, ConfigKey>;
  /** Some settings file could not be read, so an origin may be wrong and crr refuses writes to it. */
  degraded: boolean;
}

export interface SessionCounts {
  total: number;
  live: number;
  parked: number;
  crashed: number;
  ghost: number;
  /** crashed, running elsewhere, or in conflict. */
  attention: number;
}

// Same tuples as crr/core/contracts.py.
const SERVICE_PAYLOAD_KEYS = [
  'contract', 'backend', 'reason', 'state', 'services', 'dashboard_url',
  'dashboard_login',
] as const;
const SERVICE_UNIT_FIELDS = ['name', 'unit', 'installed', 'enabled', 'active'] as const;
const SERVICE_BACKENDS = ['systemd', 'unsupported'] as const;
const SERVICE_STATES = ['not-installed', 'running', 'stopped', 'partial'] as const;
const QR_PAYLOAD_KEYS = [
  'contract', 'provider', 'url', 'loopback_url', 'hint', 'dashboard_reachable',
  'degraded',
] as const;
const SESSION_STATES = ['live', 'ghost', 'crashed', 'parked'] as const;
const CONFIG_PAYLOAD_KEYS = ['contract', 'defaults_version', 'keys', 'degraded'] as const;
const CONFIG_KEY_FIELDS = ['value', 'default', 'origin', 'type', 'apply'] as const;
const CONFIG_KEY_FIELDS_V2 = [...CONFIG_KEY_FIELDS, 'range'] as const;
const CONFIG_RANGE_FIELDS = ['min', 'max', 'zero_ok'] as const;
const CONFIG_ORIGINS = ['default', 'configured', 'override'] as const;
const CONFIG_VALUE_TYPES = ['bool', 'int', 'float', 'str', 'list'] as const;
const CONFIG_APPLY_KINDS = [
  'live', 'restart-web', 'restart-awake', 'reinstall', 'windows-installer', 'fixed',
] as const;

type Mapping = Record<string, unknown>;

function parseJson(stdout: string, what: string): unknown {
  try {
    return JSON.parse(stdout);
  } catch {
    throw new NotJsonError(`${what} output is not JSON`);
  }
}

function typeName(v: unknown): string {
  if (v === null) return 'null';
  if (Array.isArray(v)) return 'list';
  return typeof v;
}

function requireMapping(v: unknown, what: string): Mapping {
  if (typeof v !== 'object' || v === null || Array.isArray(v)) {
    throw new ContractError(`${what} must be a mapping, got ${typeName(v)}`);
  }
  return v as Mapping;
}

function requireExactKeys(v: Mapping, keys: readonly string[], what: string): void {
  const missing = keys.filter((k) => !Object.hasOwn(v, k)).sort();
  const unknown = Object.keys(v).filter((k) => !keys.includes(k)).sort();
  if (missing.length > 0) {
    throw new ContractError(`${what} missing key(s): ${missing.join(', ')}`);
  }
  if (unknown.length > 0) {
    throw new ContractError(`${what} has unknown key(s): ${unknown.join(', ')}`);
  }
}

function requireString(v: unknown, what: string): void {
  if (typeof v !== 'string') {
    throw new ContractError(`${what} must be str, got ${typeName(v)}`);
  }
}

function requireNullableString(v: unknown, what: string): void {
  if (v !== null && typeof v !== 'string') {
    throw new ContractError(`${what} must be str/NoneType, got ${typeName(v)}`);
  }
}

function requireBool(v: unknown, what: string): void {
  if (typeof v !== 'boolean') {
    throw new ContractError(`${what} must be bool, got ${typeName(v)}`);
  }
}

function requireEnum(v: unknown, allowed: readonly string[], what: string): void {
  if (typeof v !== 'string' || !allowed.includes(v)) {
    throw new ContractError(
      `${what} must be one of ${allowed.join('/')}, got ${JSON.stringify(v)}`,
    );
  }
}

function requireInt(v: unknown, what: string): number {
  if (typeof v !== 'number' || !Number.isInteger(v)) {
    throw new ContractError(`${what} 'contract' must be an int, got ${typeName(v)}`);
  }
  return v;
}

function requireContract(payload: Mapping, expected: number, what: string): void {
  const got = requireInt(payload.contract, what);
  if (got !== expected) {
    throw new ContractError(
      `${what} 'contract' is ${got}, this app reads ${expected}`,
    );
  }
}

export function parseServiceStatus(stdout: string): ServiceStatus {
  const payload = requireMapping(parseJson(stdout, 'service status'), 'service payload');
  requireExactKeys(payload, SERVICE_PAYLOAD_KEYS, 'service payload');
  requireContract(payload, SERVICE_CONTRACT, 'service');
  requireEnum(payload.backend, SERVICE_BACKENDS, "service 'backend'");
  requireString(payload.reason, "service 'reason'");
  requireEnum(payload.state, SERVICE_STATES, "service 'state'");
  requireString(payload.dashboard_url, "service 'dashboard_url'");
  requireBool(payload.dashboard_login, "service 'dashboard_login'");
  if (!Array.isArray(payload.services)) {
    throw new ContractError(
      `service 'services' must be list, got ${typeName(payload.services)}`,
    );
  }
  payload.services.forEach((raw: unknown, i: number) => {
    const what = `service 'services'[${i}]`;
    const row = requireMapping(raw, what);
    requireExactKeys(row, SERVICE_UNIT_FIELDS, what);
    for (const f of ['name', 'unit'] as const) requireString(row[f], `${what} '${f}'`);
    for (const f of ['installed', 'enabled', 'active'] as const) {
      requireBool(row[f], `${what} '${f}'`);
    }
  });
  return payload as unknown as ServiceStatus;
}

export function parseQr(stdout: string): QrInfo {
  const payload = requireMapping(parseJson(stdout, 'qr'), 'qr payload');
  requireExactKeys(payload, QR_PAYLOAD_KEYS, 'qr payload');
  requireContract(payload, QR_CONTRACT, 'qr');
  for (const f of ['provider', 'url', 'hint'] as const) {
    requireNullableString(payload[f], `qr '${f}'`);
  }
  requireString(payload.loopback_url, "qr 'loopback_url'");
  requireBool(payload.dashboard_reachable, "qr 'dashboard_reachable'");
  requireBool(payload.degraded, "qr 'degraded'");
  return payload as unknown as QrInfo;
}

export function parseSessionCounts(stdout: string): SessionCounts {
  const payload = requireMapping(parseJson(stdout, 'status'), 'status payload');
  if (!Object.hasOwn(payload, 'contract')) {
    throw new ContractError("status payload missing key(s): contract");
  }
  const contract = requireInt(payload.contract, 'status');
  if (contract < SESSIONS_MIN_CONTRACT) {
    throw new ContractError(
      `status 'contract' is ${contract}, this app needs ${SESSIONS_MIN_CONTRACT} or newer`,
    );
  }
  if (!Array.isArray(payload.sessions)) {
    throw new ContractError(
      `status 'sessions' must be list, got ${typeName(payload.sessions)}`,
    );
  }
  const counts: SessionCounts = {
    total: 0, live: 0, parked: 0, crashed: 0, ghost: 0, attention: 0,
  };
  payload.sessions.forEach((raw: unknown, i: number) => {
    const what = `status 'sessions'[${i}]`;
    const s = requireMapping(raw, what);
    // Any string state is accepted: crr bumps the sessions contract often and a
    // new label must not read as a version mismatch. Unknown states count in
    // `total` only.
    requireString(s.state, `${what} 'state'`);
    requireBool(s.running_elsewhere, `${what} 'running_elsewhere'`);
    requireBool(s.conflict, `${what} 'conflict'`);
    const state = s.state as string;
    counts.total += 1;
    if ((SESSION_STATES as readonly string[]).includes(state)) {
      counts[state as (typeof SESSION_STATES)[number]] += 1;
    }
    if (state === 'crashed' || s.running_elsewhere === true || s.conflict === true) {
      counts.attention += 1;
    }
  });
  return counts;
}

/** crr's `_config_value_matches`: does `v` have the setting's declared type? */
function configValueMatches(v: unknown, type: ConfigValueType): boolean {
  switch (type) {
    case 'bool':
      return typeof v === 'boolean';
    case 'int':
      return typeof v === 'number' && Number.isInteger(v);
    case 'float':
      // crr prints 1.0, which JSON reads back as 1: any finite number is a float.
      return typeof v === 'number' && Number.isFinite(v);
    case 'str':
      return typeof v === 'string';
    case 'list':
      return Array.isArray(v) && v.every((item) => typeof item === 'string');
  }
}

/**
 * `_validate_config_range` in crr/core/contracts.py: a numeric setting declares
 * a well-formed range that holds its own value and default; any other setting
 * declares none.
 */
function requireConfigRange(fields: Record<string, unknown>, type: ConfigValueType, what: string): void {
  const raw = fields.range;
  if (type !== 'int' && type !== 'float') {
    if (raw !== null) throw new ContractError(`${what} 'range' must be null for a ${type} setting`);
    return;
  }
  const range = requireMapping(raw, `${what} 'range'`);
  requireExactKeys(range, CONFIG_RANGE_FIELDS, `${what} 'range'`);
  requireBool(range.zero_ok, `${what} 'range' 'zero_ok'`);
  for (const bound of ['min', 'max'] as const) {
    if (!configValueMatches(range[bound], type)) {
      throw new ContractError(
        `${what} 'range' '${bound}' must be ${type}, got ${typeName(range[bound])}`,
      );
    }
  }
  const bounds = range as unknown as ConfigRange;
  if (!(bounds.min > 0 && bounds.min <= bounds.max)) {
    throw new ContractError(
      `${what} 'range' must have 0 < min <= max, got min ${bounds.min} and max ${bounds.max}`,
    );
  }
  for (const field of ['value', 'default'] as const) {
    if (!inConfigRange(fields[field] as number, bounds)) {
      throw new ContractError(`${what} '${field}' ${String(fields[field])} is outside its range`);
    }
  }
}

export function parseConfig(stdout: string): ConfigPayload {
  const payload = requireMapping(parseJson(stdout, 'config'), 'config payload');
  requireExactKeys(payload, CONFIG_PAYLOAD_KEYS, 'config payload');
  const contract = requireInt(payload.contract, 'config');
  if (!(CONFIG_CONTRACTS as readonly number[]).includes(contract)) {
    throw new ContractError(
      `config 'contract' is ${contract}, this app reads ${CONFIG_CONTRACTS.join(' or ')}`,
    );
  }
  if (typeof payload.defaults_version !== 'number' || !Number.isInteger(payload.defaults_version)) {
    throw new ContractError(
      `config 'defaults_version' must be int, got ${typeName(payload.defaults_version)}`,
    );
  }
  requireBool(payload.degraded, "config 'degraded'");
  const keys = requireMapping(payload.keys, "config 'keys'");
  const fieldNames = contract === 1 ? CONFIG_KEY_FIELDS : CONFIG_KEY_FIELDS_V2;
  for (const [name, raw] of Object.entries(keys)) {
    const what = `config key '${name}'`;
    const fields = requireMapping(raw, what);
    requireExactKeys(fields, fieldNames, what);
    requireEnum(fields.origin, CONFIG_ORIGINS, `${what} 'origin'`);
    requireEnum(fields.type, CONFIG_VALUE_TYPES, `${what} 'type'`);
    requireEnum(fields.apply, CONFIG_APPLY_KINDS, `${what} 'apply'`);
    const type = fields.type as ConfigValueType;
    for (const field of ['value', 'default'] as const) {
      if (!configValueMatches(fields[field], type)) {
        const expected = type === 'list' ? 'list of str' : type;
        throw new ContractError(
          `${what} '${field}' must be ${expected}, got ${typeName(fields[field])}`,
        );
      }
    }
    if (contract !== 1) requireConfigRange(fields, type, what);
  }
  return payload as unknown as ConfigPayload;
}
