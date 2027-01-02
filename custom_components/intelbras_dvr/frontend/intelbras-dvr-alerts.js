import { t } from "./i18n.js";

const PLATFORM = "intelbras_dvr";
const NIGHT = ["22:00", "06:00"];

const STYLE = `
  :host { display:block }
  ha-card { padding:16px; max-width:560px; box-sizing:border-box }
  h2 { margin:0 0 4px; font-size:18px; font-weight:500 }
  h3 { margin:16px 0 0; font-size:14px; font-weight:500; color:var(--secondary-text-color) }
  .camera { border-bottom:1px solid var(--divider-color) }
  label.line { display:flex; align-items:center; gap:12px; min-height:48px; cursor:pointer; font-size:16px }
  label.line span { flex:1; min-width:0; overflow-wrap:anywhere }
  input[type=checkbox] { appearance:none; flex:none; position:relative; width:44px; height:26px; margin:0;
    border-radius:13px; background:var(--disabled-color, #9e9e9e); cursor:pointer; transition:background .15s }
  input[type=checkbox]::after { content:""; position:absolute; top:3px; left:3px; width:20px; height:20px;
    border-radius:50%; background:#fff; transition:transform .15s }
  input[type=checkbox]:checked { background:var(--primary-color) }
  input[type=checkbox]:checked::after { transform:translateX(18px) }
  .how { display:grid; grid-template-columns:minmax(0, 1fr); gap:12px; padding:0 0 16px }
  .field { display:grid; gap:4px; align-content:start; font-size:13px; color:var(--secondary-text-color) }
  .hours { display:flex; align-items:center; gap:8px; font-size:13px; color:var(--secondary-text-color) }
  @media (min-width:480px) {
    .how { grid-template-columns:repeat(2, minmax(0, 1fr)) }
    .hours { order:1; grid-column:1 / -1; max-width:320px }
  }
  select, input[type=time] { font:inherit; font-size:16px; min-height:44px; padding:0 10px; border-radius:10px;
    width:100%; min-width:0; box-sizing:border-box; border:1px solid var(--divider-color);
    background:var(--secondary-background-color); color:var(--primary-text-color) }
  select:focus-visible, input:focus-visible { outline:2px solid var(--primary-color); outline-offset:1px }
  .note { margin:0; padding:0 0 14px; font-size:14px; color:var(--secondary-text-color) }
  .note.warn { color:var(--warning-color, #ffa600) }
  .row { display:flex; flex-wrap:wrap; gap:8px; margin-top:16px }
  .row .gap { flex:1 }
  .row button:first-child { margin-left:-18px }
  .row button { all:unset; box-sizing:border-box; cursor:pointer; min-height:44px; padding:0 18px;
    border-radius:22px; display:inline-flex; align-items:center; font-size:14px; font-weight:500;
    color:var(--primary-color) }
  .row button.go { background:var(--primary-color); color:var(--text-primary-color) }
  .row button[disabled] { opacity:.5; cursor:default }
  .row button:focus-visible { outline:2px solid var(--primary-color); outline-offset:2px }
  @media (prefers-reduced-motion:reduce) { input[type=checkbox], input[type=checkbox]::after { transition:none } }
`;

const make = (tag, cls, text) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text != null) node.textContent = text;
  return node;
};

/** Which cameras tell the phone that a person showed up, when and on which phones. */
class IntelbrasDvrAlerts extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._blind = new Set();
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first) this._load();
  }

  _t(key, vars) {
    return t(this._hass, key, vars);
  }

  _tell(text, { bad = false, done = false } = {}) {
    this.dispatchEvent(new CustomEvent("alerts-told", { detail: { text, bad, done } }));
  }

  async _load() {
    try {
      const answer = await this._hass.callWS({ type: `${PLATFORM}/alerts/get` });
      this._entry = answer.entry_id;
      this._pauses = answer.pauses;
      this._available = answer.available;
      this._cameras = new Map();
      for (let channel = 1; channel <= answer.channels; channel += 1) {
        this._cameras.set(channel, { on: false, start: null, end: null, pause: 5, ...answer.cameras[channel] });
      }
      this._phones = new Set(answer.phones || answer.available.map((phone) => phone.id));
      this._render();
      for (const [channel, camera] of this._cameras) if (camera.on) this._checkDetection(channel);
    } catch (err) {
      this._tell(this._t("alerts_failed", { err: err.message || String(err) }), { bad: true, done: true });
    }
  }

  // The notice depends on the DVR's own detection, which is turned on per camera in the DVR.
  async _checkDetection(channel) {
    try {
      const answer = await this._hass.callWS({ type: `${PLATFORM}/people`, channels: [channel], entry_id: this._entry });
      if (answer.enabled !== false || this._blind.has(channel)) return;
      this._blind.add(channel);
      this._render();
    } catch (_) { /* saving works without knowing */ }
  }

  _name(channel) {
    const registry = this._hass.entities || {};
    const own = Object.values(registry).find((e) => (e.pl || e.platform) === PLATFORM &&
      (e.ei || e.entity_id).startsWith("camera.") && new RegExp(`\\D${channel}$`).test(e.ei || e.entity_id));
    const userName = own && (own.en || own.name);
    const given = userName && !/^(DVR Canal |DVR Channel )?\d+$/.test(userName) ? userName : null;
    return given || this._t("channel", { n: channel });
  }

  _every(minutes) {
    if (minutes === 60) return this._t("alerts_hour");
    return this._t(minutes === 1 ? "alerts_minute" : "alerts_minutes", { n: minutes });
  }

  _choice() {
    const ids = this._available.map((phone) => phone.id);
    const chosen = ids.filter((id) => this._phones.has(id));
    // Every phone stays "all", so a phone added later gets the notices too.
    return chosen.length === ids.length ? null : chosen;
  }

  async _save(button) {
    button.disabled = true;
    try {
      await this._hass.callWS({
        type: `${PLATFORM}/alerts/set`,
        entry_id: this._entry,
        cameras: Object.fromEntries(this._cameras),
        phones: this._choice(),
      });
      this._tell(this._t("alerts_saved"), { done: true });
    } catch (err) {
      button.disabled = false;
      this._tell(this._t("alerts_failed", { err: err.message || String(err) }), { bad: true });
    }
  }

  async _test(button) {
    button.disabled = true;
    button.textContent = this._t("alerts_testing");
    const on = [...this._cameras].find(([, camera]) => camera.on);
    try {
      const { sent } = await this._hass.callWS({
        type: `${PLATFORM}/alerts/test`,
        entry_id: this._entry,
        channel: on ? on[0] : 1,
        phones: this._choice(),
      });
      this._tell(this._t(sent ? "alerts_tested" : "alerts_none_sent"), { bad: !sent });
    } catch (err) {
      this._tell(this._t("alerts_failed", { err: err.message || String(err) }), { bad: true });
    }
    button.disabled = false;
    button.textContent = this._t("alerts_test");
  }

  _toggle(label, on, change) {
    const line = make("label", "line");
    const box = make("input");
    box.type = "checkbox";
    box.setAttribute("role", "switch");
    box.checked = on;
    box.addEventListener("change", () => change(box.checked));
    line.append(make("span", "", label), box);
    return line;
  }

  _select(label, options, value, change) {
    const field = make("label", "field", label);
    const select = make("select");
    for (const [id, text] of options) select.append(new Option(text, id, false, String(id) === String(value)));
    select.addEventListener("change", () => change(select.value));
    field.append(select);
    return field;
  }

  _camera(channel, camera) {
    const box = make("div", "camera");
    box.append(this._toggle(this._name(channel), camera.on, (on) => {
      camera.on = on;
      this._render();
      if (on) this._checkDetection(channel);
    }));
    if (!camera.on) return box;
    if (this._blind.has(channel)) box.append(make("p", "note warn", this._t("people_off")));
    const how = make("div", "how");
    how.append(this._select(this._t("alerts_when"),
      [["day", this._t("alerts_all_day")], ["hours", this._t("alerts_hours")]],
      camera.start ? "hours" : "day", (value) => {
        [camera.start, camera.end] = value === "hours" ? NIGHT : [null, null];
        this._render();
      }));
    if (camera.start) {
      const hours = make("div", "hours");
      for (const edge of ["start", "end"]) {
        const input = make("input");
        input.type = "time";
        input.value = camera[edge];
        input.style.colorScheme = this._hass.themes && this._hass.themes.darkMode ? "dark" : "light";
        input.setAttribute("aria-label", this._t(`alerts_${edge}`));
        input.addEventListener("change", () => {
          if (input.value) camera[edge] = input.value.slice(0, 5);
          else input.value = camera[edge];
        });
        hours.append(input);
        if (edge === "start") hours.append(make("span", "", this._t("alerts_to")));
      }
      how.append(hours);
    }
    how.append(this._select(this._t("alerts_pause"),
      this._pauses.map((minutes) => [minutes, this._every(minutes)]),
      camera.pause, (value) => { camera.pause = Number(value); }));
    box.append(how);
    return box;
  }

  _render() {
    const style = make("style", "", STYLE);
    const card = make("ha-card");
    card.append(make("h2", "", this._t("alerts_title")));
    for (const [channel, camera] of this._cameras) card.append(this._camera(channel, camera));
    card.append(make("h3", "", this._t("alerts_phones")));
    for (const phone of this._available) {
      card.append(this._toggle(phone.name, this._phones.has(phone.id), (on) => {
        this._phones[on ? "add" : "delete"](phone.id);
      }));
    }
    if (!this._available.length) card.append(make("p", "note", this._t("alerts_no_phone")));
    const row = make("div", "row");
    const test = make("button", "", this._t("alerts_test"));
    test.disabled = !this._available.length;
    test.addEventListener("click", () => this._test(test));
    const close = make("button", "", this._t("close"));
    close.addEventListener("click", () => this._tell(null, { done: true }));
    const save = make("button", "go", this._t("alerts_save"));
    save.addEventListener("click", () => this._save(save));
    row.append(test, make("div", "gap"), close, save);
    card.append(row);
    this.shadowRoot.replaceChildren(style, card);
  }
}

customElements.define("intelbras-dvr-alerts", IntelbrasDvrAlerts);
