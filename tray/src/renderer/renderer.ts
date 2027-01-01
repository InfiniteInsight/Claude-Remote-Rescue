/**
 * The window's tabs. This is a dumb render of the views main pushes (a
 * `ControlView` for Control and Sessions, a `LogsView`, a `SettingsView`):
 * every label and every decision comes from the view-model. The page owns
 * only which tab is showing and what the user has typed but not yet saved.
 *
 * Everything from crr (log lines, setting values, its messages) is put on the
 * page with `textContent` or an input's `value`, never as markup.
 */
import type { ControlView } from '../main/controlView.js';
import type { LogsView } from '../main/logsView.js';
import type { SettingRow, SettingsView } from '../main/settingsView.js';

type Tab = 'control' | 'sessions' | 'logs' | 'settings';
const TABS: readonly Tab[] = ['control', 'sessions', 'logs', 'settings'];

function el<T extends HTMLElement>(id: string): T {
  const node = document.getElementById(id);
  if (!node) throw new Error(`missing #${id}`);
  return node as T;
}

const banner = el<HTMLDivElement>('banner');
const rows = el<HTMLUListElement>('rows');
const startStop = el<HTMLButtonElement>('start-stop');
const repair = el<HTMLButtonElement>('repair');
const refresh = el<HTMLButtonElement>('refresh');
const distroSelect = el<HTMLSelectElement>('distro');
const qrImage = el<HTMLImageElement>('qr-image');
const phoneUrl = el<HTMLParagraphElement>('phone-url');
const phoneUrlText = el<HTMLElement>('phone-url-text');
const phoneText = el<HTMLParagraphElement>('phone-text');
const passphrase = el<HTMLParagraphElement>('passphrase');
const login = el<HTMLParagraphElement>('login');
const sessionsStopped = el<HTMLDivElement>('sessions-stopped');
const sessionsStoppedText = el<HTMLParagraphElement>('sessions-stopped-text');
const sessionsMessage = el<HTMLParagraphElement>('sessions-message');
const sessionsStart = el<HTMLButtonElement>('sessions-start');

const DOT_TEXT = { on: 'running', off: 'stopped', missing: 'not installed' } as const;
const PASSPHRASE_TEXT = {
  set: 'Dashboard passphrase: set',
  'not set': 'Dashboard passphrase: not set',
  unknown: 'Dashboard passphrase: unknown',
} as const;
const LOGIN_TEXT = {
  on: 'Start at login: on (change it from the tray menu)',
  off: 'Start at login: off (change it from the tray menu)',
  unknown: 'Start at login: only available in the installed app',
} as const;

let lastView: ControlView | undefined;
let renderedDistros = '';
let renderedDistro: string | undefined;

function show(node: HTMLElement, visible: boolean): void {
  node.classList.toggle('hidden', !visible);
}

/** Never rebuild a control the user may be using, or a poll every 5 s would close an open dropdown. */
function renderDistros(view: ControlView): void {
  const names = [...view.distros];
  if (view.distro !== undefined && !names.includes(view.distro)) names.push(view.distro);
  const key = JSON.stringify(names);
  if (key !== renderedDistros) {
    renderedDistros = key;
    distroSelect.replaceChildren(
      ...names.map((name) => {
        const option = document.createElement('option');
        option.value = name;
        option.textContent = name;
        return option;
      }),
    );
    renderedDistro = undefined;
  }
  if (view.distro !== renderedDistro) {
    renderedDistro = view.distro;
    distroSelect.value = view.distro ?? '';
  }
  // `repair.enabled` is simply "no action is running": a distro switch mid-action would race it.
  distroSelect.disabled = !view.repair.enabled;
}

function render(view: ControlView): void {
  lastView = view;

  banner.textContent = view.banner ?? '';
  show(banner, view.banner !== undefined);

  rows.replaceChildren(
    ...view.rows.map((row) => {
      const li = document.createElement('li');
      const dot = document.createElement('span');
      dot.className = `dot ${row.dot}`;
      const label = document.createElement('span');
      label.textContent = row.label;
      const state = document.createElement('span');
      state.className = 'row-state';
      state.textContent = DOT_TEXT[row.dot];
      li.append(dot, label, state);
      return li;
    }),
  );

  startStop.textContent = view.startStop.label;
  startStop.disabled = !view.startStop.enabled;
  show(repair, view.repair.visible);
  repair.disabled = !view.repair.enabled;

  renderDistros(view);

  const phone = view.phone;
  if (phone.kind === 'qr') {
    if (qrImage.getAttribute('src') !== phone.image) qrImage.setAttribute('src', phone.image);
    phoneUrlText.textContent = phone.url;
    phoneText.textContent = '';
  } else {
    qrImage.removeAttribute('src');
    phoneUrlText.textContent = '';
    phoneText.textContent = phone.text;
  }
  show(qrImage, phone.kind === 'qr');
  show(phoneUrl, phone.kind === 'qr');
  show(phoneText, phone.kind !== 'qr');

  passphrase.textContent = PASSPHRASE_TEXT[view.passphrase];
  login.textContent = LOGIN_TEXT[view.login];

  // While the dashboard is up, main draws crr's own page over this panel (a
  // WebContentsView below the tab bar); this is what shows when it is not.
  const panel = view.sessions;
  const message = panel.kind === 'loading' || panel.kind === 'refused' ? panel.text : '';
  show(sessionsStopped, panel.kind === 'stopped');
  // Why there is no dashboard: the status line (WSL stopped, held, CRR stopped...).
  sessionsStoppedText.textContent = panel.kind === 'stopped' ? panel.text : '';
  // crr's own string (a refused URL): text only, never markup.
  sessionsMessage.textContent = message;
  sessionsMessage.classList.toggle('muted', panel.kind === 'loading');
  show(sessionsMessage, message !== '');
  sessionsStart.disabled = !view.startStop.enabled;
}

function selectTab(tab: Tab): void {
  for (const button of document.querySelectorAll<HTMLButtonElement>('.tab-button')) {
    const active = button.dataset['tab'] === tab;
    button.classList.toggle('active', active);
    button.setAttribute('aria-selected', String(active));
  }
  for (const name of TABS) el(`panel-${name}`).classList.toggle('active', name === tab);
  if (tab === 'logs') scrollLogToEnd();
  void window.crr.showTab(tab);
}

for (const button of document.querySelectorAll<HTMLButtonElement>('.tab-button')) {
  button.addEventListener('click', () => selectTab(button.dataset['tab'] as Tab));
}

/** Start or Stop, whichever the view-model currently offers. */
function toggle(): void {
  if (lastView === undefined) return;
  void (lastView.startStop.label.startsWith('Stop') ? window.crr.stop() : window.crr.start());
}

startStop.addEventListener('click', toggle);
sessionsStart.addEventListener('click', () => void window.crr.start());
repair.addEventListener('click', () => void window.crr.repair());
refresh.addEventListener('click', () => void window.crr.refresh());
distroSelect.addEventListener('change', () => {
  // When the action is over, show the distro the app actually has: a choice
  // it refused must not stay in the dropdown as if it had been taken.
  void window.crr.setDistro(distroSelect.value).finally(() => {
    renderedDistro = undefined;
    if (lastView !== undefined) renderDistros(lastView);
  });
});

// ---- Logs --------------------------------------------------------------------

const logService = el<HTMLSelectElement>('log-service');
const logPause = el<HTMLButtonElement>('log-pause');
const logStatus = el<HTMLParagraphElement>('log-status');
const logText = el<HTMLPreElement>('log-text');

let lastLogs: LogsView | undefined;
let shownLogText = '';
/**
 * Keep the end of the log in view. True until the user scrolls up to read,
 * and again once they scroll back down. Kept here rather than read off the
 * <pre> each time, because a hidden panel forgets its scroll position.
 */
let logFollow = true;

function scrollLogToEnd(): void {
  if (logFollow) logText.scrollTop = logText.scrollHeight;
}

logText.addEventListener('scroll', () => {
  // A hidden <pre> has no size; only a scroll the user can see counts.
  if (logText.clientHeight === 0) return;
  logFollow = logText.scrollTop + logText.clientHeight >= logText.scrollHeight - 8;
});

function renderLogs(view: LogsView): void {
  // Another service's log starts at its end.
  if (lastLogs !== undefined && lastLogs.service !== view.service) logFollow = true;
  lastLogs = view;
  if (logService.options.length !== view.services.length) {
    logService.replaceChildren(
      ...view.services.map((service) => {
        const option = document.createElement('option');
        option.value = service.id;
        option.textContent = service.label;
        return option;
      }),
    );
  }
  if (logService.value !== view.service) logService.value = view.service;
  logPause.textContent = view.paused ? 'Resume' : 'Pause';

  logStatus.textContent = view.status ?? '';
  show(logStatus, view.status !== undefined);

  const hasText = view.status === undefined;
  show(logText, hasText);
  const text = hasText ? view.text : '';
  if (text !== shownLogText) {
    shownLogText = text;
    // Log lines are crr's and the sessions' own text: text only, never markup.
    logText.textContent = text;
  }
  scrollLogToEnd();
}

logService.addEventListener('change', () => {
  const value = logService.value;
  if (value === 'revive' || value === 'web' || value === 'awake') {
    void window.crr.setLogService(value);
  }
});
logPause.addEventListener('click', () => {
  if (lastLogs !== undefined) void window.crr.setLogsPaused(!lastLogs.paused);
});

// ---- Settings ----------------------------------------------------------------

const settingsBanner = el<HTMLDivElement>('settings-banner');
const settingsNotice = el<HTMLParagraphElement>('settings-notice');
const settingsPending = el<HTMLDivElement>('settings-pending');
const settingsPlaceholder = el<HTMLParagraphElement>('settings-placeholder');
const settingsGroups = el<HTMLDivElement>('settings-groups');

const ORIGIN_TEXT = {
  default: 'default',
  configured: 'from config.toml',
  override: 'changed',
} as const;

type SettingInput = HTMLInputElement | HTMLTextAreaElement;

interface SettingDom {
  input: SettingInput;
  save: HTMLButtonElement;
  reset: HTMLButtonElement;
  origin: HTMLSpanElement;
  note: HTMLParagraphElement;
  error: HTMLParagraphElement;
  editable: boolean;
  /** The model's value as last put in the input; what the user typed since is theirs. */
  shown: string | undefined;
}

const settingDoms = new Map<string, SettingDom>();
/** Which rows exist and what kind of input each has; the DOM is rebuilt only when this changes. */
let settingsShape = '';
let settingsBusy = false;

function inputValue(input: SettingInput): string {
  if (input instanceof HTMLInputElement && input.type === 'checkbox') {
    return input.checked ? 'on' : 'off';
  }
  return input.value;
}

function setInputValue(input: SettingInput, value: string): void {
  if (input instanceof HTMLInputElement && input.type === 'checkbox') {
    input.checked = value === 'on';
  } else {
    input.value = value;
  }
}

/** Has the user changed the input away from the value crr has? */
function dirty(dom: SettingDom): boolean {
  return inputValue(dom.input) !== dom.shown;
}

function syncButtons(dom: SettingDom): void {
  dom.input.disabled = !dom.editable || settingsBusy;
  dom.save.disabled = settingsBusy || !dirty(dom);
  dom.reset.disabled = settingsBusy;
}

function buildInput(row: SettingRow): SettingInput {
  if (row.type === 'list') {
    const area = document.createElement('textarea');
    area.spellcheck = false;
    area.rows = 2;
    return area;
  }
  const input = document.createElement('input');
  if (row.type === 'bool') {
    input.type = 'checkbox';
  } else if (row.type === 'int' || row.type === 'float') {
    input.type = 'number';
    input.step = row.type === 'int' ? '1' : 'any';
    if (row.range !== undefined) {
      // 0 sits below `min` when crr allows it, so the field must not mark it invalid.
      input.min = String(row.range.zero_ok ? 0 : row.range.min);
      input.max = String(row.range.max);
    }
  } else {
    input.type = 'text';
    input.spellcheck = false;
  }
  return input;
}

function buildSetting(row: SettingRow): HTMLDivElement {
  const root = document.createElement('div');
  root.className = 'setting';
  const id = `setting-${row.key}`;

  const head = document.createElement('div');
  head.className = 'setting-head';
  const label = document.createElement('label');
  label.htmlFor = id;
  label.textContent = row.label;
  label.title = row.key;
  const origin = document.createElement('span');
  origin.className = 'setting-origin';
  head.append(label, origin);

  const controls = document.createElement('div');
  controls.className = 'setting-controls';
  const input = buildInput(row);
  input.id = id;
  const save = document.createElement('button');
  save.type = 'button';
  save.textContent = 'Save';
  const reset = document.createElement('button');
  reset.type = 'button';
  reset.className = 'secondary';
  reset.textContent = 'Reset';
  reset.title = 'Drop this change: the setting goes back to config.toml or its default';
  if (input instanceof HTMLInputElement && input.type === 'checkbox') {
    const wrap = document.createElement('span');
    wrap.className = 'switch';
    wrap.append(input);
    controls.append(wrap, save, reset);
  } else {
    controls.append(input, save, reset);
  }

  const note = document.createElement('p');
  note.className = 'setting-note';
  const error = document.createElement('p');
  error.className = 'setting-error';
  error.setAttribute('role', 'alert');
  root.append(head, controls, note, error);

  const dom: SettingDom = {
    input, save, reset, origin, note, error, editable: row.editable, shown: undefined,
  };
  settingDoms.set(row.key, dom);

  const submit = (): void => {
    if (!settingsBusy && dirty(dom)) void window.crr.setSetting(row.key, inputValue(input));
  };
  input.addEventListener('input', () => syncButtons(dom));
  input.addEventListener('change', () => syncButtons(dom));
  if (input instanceof HTMLInputElement && input.type !== 'checkbox') {
    input.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') submit();
    });
  }
  save.addEventListener('click', submit);
  reset.addEventListener('click', () => void window.crr.resetSetting(row.key));
  return root;
}

function updateSetting(dom: SettingDom, row: SettingRow): void {
  // Only a value that changed in crr replaces what is in the input, so a view
  // pushed for another row never wipes what the user is typing here.
  if (row.value !== dom.shown) {
    dom.shown = row.value;
    setInputValue(dom.input, row.value);
  }
  dom.origin.textContent =
    row.origin === 'default'
      ? ORIGIN_TEXT.default
      : `${ORIGIN_TEXT[row.origin]} (default: ${row.defaultValue === '' ? 'empty' : row.defaultValue})`;
  dom.origin.classList.toggle('changed', row.origin === 'override');
  dom.note.textContent = row.note ?? '';
  show(dom.note, row.note !== undefined);
  // crr's own refusal, or the tab's check: text only.
  dom.error.textContent = row.error ?? '';
  show(dom.error, row.error !== undefined);
  show(dom.save, row.editable);
  show(dom.reset, row.resettable);
  syncButtons(dom);
}

function renderSettings(view: SettingsView): void {
  settingsBusy = view.busy;

  settingsBanner.textContent = view.banner ?? '';
  show(settingsBanner, view.banner !== undefined);
  settingsNotice.textContent = view.notice ?? '';
  show(settingsNotice, view.notice !== undefined);
  settingsPlaceholder.textContent = view.placeholder ?? '';
  show(settingsPlaceholder, view.placeholder !== undefined);

  settingsPending.replaceChildren(
    ...view.pending.map((pending) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = pending.label;
      button.disabled = view.busy;
      button.addEventListener('click', () => void window.crr.applyPending(pending.kind));
      return button;
    }),
  );
  show(settingsPending, view.pending.length > 0);

  const shape = JSON.stringify(
    view.groups.map((g) => [
      g.name,
      g.rows.map((r) => [r.key, r.type, r.editable, r.range ?? null]),
    ]),
  );
  if (shape !== settingsShape) {
    settingsShape = shape;
    settingDoms.clear();
    settingsGroups.replaceChildren(
      ...view.groups.map((group) => {
        const fieldset = document.createElement('fieldset');
        fieldset.className = 'setting-group';
        const legend = document.createElement('legend');
        legend.textContent = group.name;
        fieldset.append(legend, ...group.rows.map(buildSetting));
        return fieldset;
      }),
    );
  }
  for (const group of view.groups) {
    for (const row of group.rows) {
      const dom = settingDoms.get(row.key);
      if (dom !== undefined) updateSetting(dom, row);
    }
  }
}

window.crr.onView(render);
window.crr.onLogs(renderLogs);
window.crr.onSettings(renderSettings);
