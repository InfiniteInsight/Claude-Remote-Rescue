import type { ConfigKey, ConfigPayload } from './contracts.js';
import type { CrrResult, RestartService } from './crrClient.js';
import {
  pendingFor,
  settingsView,
  validateInput,
  type PendingKind,
  type SettingsView,
} from './settingsView.js';

/**
 * What the Settings tab does, without Electron: load the settings, save or
 * reset one, and apply what a change needs. crr does all of it; this only
 * decides which crr command to run and what to show afterwards.
 *
 * Two kinds of call, kept apart:
 * - `load()` is automatic (the tab was opened). It runs only after the fresh
 *   never-wake gate allows it, so an open Settings tab can never boot WSL.
 * - `save()`, `reset()` and `apply()` are explicit user actions and may boot
 *   WSL, like Start and Stop. The reload that follows one belongs to the same
 *   action: crr answered a moment ago, so it wakes nothing.
 */

/** The crr calls the tab makes; `CrrClient` is one. */
export interface SettingsClient {
  configEffective(): Promise<CrrResult<ConfigPayload>>;
  configSet(key: string, value: string): Promise<CrrResult<string>>;
  configUnset(key: string): Promise<CrrResult<string>>;
  restart(service: RestartService): Promise<CrrResult<string>>;
  /** `crr systemd --install`. */
  repair(): Promise<CrrResult<string>>;
}

export interface SettingsDeps {
  /** The fresh never-wake check for an automatic load: undefined when it may run, else why not. */
  gate(): Promise<string | undefined>;
  /** Resolving the crr path is itself a `wsl.exe -d` call: asked for only after the gate, or for an explicit action. */
  client(): Promise<SettingsClient | { error: string }>;
  /** Whether that service is running, by the latest poll; undefined when that is not known. */
  serviceActive(service: RestartService): boolean | undefined;
  /** Something changed: push a fresh view. */
  onChange(): void;
  /** An apply was attempted: the services may have changed, so poll. */
  onApplied(): void;
}

/** An older crr without `config set` or `service restart`. */
export const TOO_OLD =
  'This crr does not have the command the tray needs for that — update crr.';

const SERVICE_NAMES: Record<RestartService, string> = { web: 'dashboard', awake: 'keep-awake' };

function message(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

function failed(error: string): CrrResult<never> {
  return { ok: false, error, exit: -1, mismatch: false };
}

function isReadOnly(k: ConfigKey): boolean {
  return k.apply === 'windows-installer' || k.apply === 'fixed';
}

export class SettingsController {
  private payload: CrrResult<ConfigPayload> | undefined;
  private readonly pending = new Set<PendingKind>();
  private errors: Record<string, string> = {};
  private blocked: string | undefined;
  private applyError: string | undefined;
  private notice: string | undefined;
  private busy = false;
  private loading: Promise<void> | undefined;
  /** Bumped by `forget()`, so an answer that was asked for before it is dropped. */
  private generation = 0;

  constructor(private readonly deps: SettingsDeps) {}

  view(): SettingsView {
    return settingsView({
      payload: this.payload,
      pending: this.pending,
      errors: this.errors,
      blocked: this.blocked,
      applyError: this.applyError,
      notice: this.notice,
      busy: this.busy,
    });
  }

  /** Is `key` one of the settings crr last reported? The IPC layer refuses any other. */
  knows(key: string): boolean {
    return this.key(key) !== undefined;
  }

  /**
   * Has no load succeeded yet? The tab can be opened before the first poll
   * lands, or while WSL is down; the caller then retries `load()` (still
   * gated) as polls arrive, until the settings have been read once.
   */
  wantsLoad(): boolean {
    return this.payload === undefined || !this.payload.ok;
  }

  /** The distro changed: nothing read from the old one may be shown or acted on. */
  forget(): void {
    this.generation += 1;
    this.payload = undefined;
    this.pending.clear();
    this.errors = {};
    this.blocked = undefined;
    this.applyError = undefined;
    this.notice = undefined;
    this.deps.onChange();
  }

  /** Read the settings, if that can be done without waking WSL. Automatic: the tab was opened. */
  load(): Promise<void> {
    // An action under way reloads when it finishes.
    if (this.busy) return Promise.resolve();
    this.loading ??= this.gatedLoad().finally(() => {
      this.loading = undefined;
    });
    return this.loading;
  }

  /** Change a setting to what the user typed. */
  async save(key: string, raw: string): Promise<void> {
    const k = this.key(key);
    if (this.busy || k === undefined || isReadOnly(k)) return;
    const problem = validateInput(k, raw);
    if (problem !== undefined) {
      this.errors[key] = problem;
      this.deps.onChange();
      return;
    }
    // A string is sent exactly as typed; anything else has no use for the padding.
    const value = k.type === 'str' ? raw : raw.trim();
    await this.change(key, k, (client) => client.configSet(key, value));
  }

  /** Drop a change made through crr, so the setting falls back to config.toml or its default. */
  async reset(key: string): Promise<void> {
    const k = this.key(key);
    if (this.busy || k === undefined || isReadOnly(k) || k.origin !== 'override') return;
    await this.change(key, k, (client) => client.configUnset(key));
  }

  /** Do what a changed setting needs: restart a service, or reinstall crr's units and restart. */
  async apply(kind: PendingKind): Promise<void> {
    if (this.busy || !this.pending.has(kind)) return;
    const generation = this.begin();
    try {
      const done =
        kind === 'reinstall'
          ? await this.reinstall()
          : await this.restart(kind === 'restart-web' ? 'web' : 'awake', kind);
      if (done && generation === this.generation) await this.fetch(generation);
    } catch (e) {
      this.applyError = message(e);
    } finally {
      this.busy = false;
      this.deps.onApplied();
      this.deps.onChange();
    }
  }

  private key(key: string): ConfigKey | undefined {
    const payload = this.payload;
    if (payload === undefined || !payload.ok) return undefined;
    return Object.hasOwn(payload.value.keys, key) ? payload.value.keys[key] : undefined;
  }

  /** Start an explicit action: busy, with the last action's messages cleared. */
  private begin(): number {
    this.busy = true;
    this.applyError = undefined;
    this.notice = undefined;
    this.deps.onChange();
    return this.generation;
  }

  private async client(): Promise<SettingsClient | { error: string }> {
    try {
      return await this.deps.client();
    } catch (e) {
      return { error: message(e) };
    }
  }

  private async gatedLoad(): Promise<void> {
    const generation = this.generation;
    let refusal: string | undefined;
    try {
      refusal = await this.deps.gate();
    } catch (e) {
      // A gate that cannot answer has not said yes.
      refusal = message(e);
    }
    if (generation !== this.generation) return;
    this.blocked = refusal;
    if (refusal === undefined) await this.fetch(generation);
    this.deps.onChange();
  }

  /** Ask crr for the settings. Ungated: the caller has either passed the gate or is an explicit action. */
  private async fetch(generation: number): Promise<void> {
    let result: CrrResult<ConfigPayload>;
    const client = await this.client();
    if ('error' in client) {
      result = failed(client.error);
    } else {
      try {
        result = await client.configEffective();
      } catch (e) {
        result = failed(message(e));
      }
    }
    if (generation !== this.generation) return;
    this.payload = result;
    this.blocked = undefined;
  }

  /** Run one `config set` or `config unset`, then show what crr made of it. */
  private async change(
    key: string,
    before: ConfigKey,
    run: (client: SettingsClient) => Promise<CrrResult<string>>,
  ): Promise<void> {
    const generation = this.begin();
    try {
      const client = await this.client();
      if ('error' in client) {
        this.errors[key] = `crr not found: ${client.error}`;
        return;
      }
      const result = await run(client);
      if (generation !== this.generation) return;
      if (!result.ok) {
        // crr's refusal, on the field it is about. Nothing was written, so
        // there is nothing to reload and the row keeps its value.
        this.errors[key] = result.mismatch ? TOO_OLD : result.error;
        return;
      }
      delete this.errors[key];
      await this.fetch(generation);
      if (generation !== this.generation) return;
      // Only a value that really changed needs anything restarted. If the
      // reload failed we cannot tell, and the change was made: offer it.
      const after = this.key(key);
      const changed =
        after === undefined || JSON.stringify(after.value) !== JSON.stringify(before.value);
      if (!changed) return;
      const kind = pendingFor(key, before.apply);
      if (kind !== undefined) this.pending.add(kind);
      // crr's own words on what the change needs (a command to run, for the
      // settings the tray has no button for).
      this.notice = result.note;
    } catch (e) {
      this.errors[key] = message(e);
    } finally {
      this.busy = false;
      this.deps.onChange();
    }
  }

  /** Returns whether crr did it. A refusal is kept for the banner and the kind stays pending. */
  private async restart(service: RestartService, kind: PendingKind): Promise<boolean> {
    if (this.deps.serviceActive(service) === false) {
      // Restarting a stopped unit would start it, against the user's Stop.
      this.pending.delete(kind);
      this.notice = `The ${SERVICE_NAMES[service]} is stopped, so there was nothing to restart. It reads the new settings when it starts.`;
      return false;
    }
    const client = await this.client();
    if ('error' in client) {
      this.applyError = `crr not found: ${client.error}`;
      return false;
    }
    const result = await client.restart(service);
    if (!result.ok) {
      this.applyError = result.mismatch ? TOO_OLD : result.error;
      return false;
    }
    this.pending.delete(kind);
    this.notice = result.value;
    return true;
  }

  /** `crr systemd --install`, then a dashboard restart: the install alone leaves a running dashboard as it was. */
  private async reinstall(): Promise<boolean> {
    const client = await this.client();
    if ('error' in client) {
      this.applyError = `crr not found: ${client.error}`;
      return false;
    }
    const installed = await client.repair();
    if (!installed.ok) {
      this.applyError = installed.mismatch ? TOO_OLD : installed.error;
      return false;
    }
    // The units are rewritten; what is left is the restart.
    this.pending.delete('reinstall');
    this.pending.add('restart-web');
    const restarted = await client.restart('web');
    if (!restarted.ok) {
      this.applyError = restarted.mismatch ? TOO_OLD : restarted.error;
      return false;
    }
    this.pending.delete('restart-web');
    this.notice = "Reinstalled crr's units and restarted the dashboard.";
    return true;
  }
}
