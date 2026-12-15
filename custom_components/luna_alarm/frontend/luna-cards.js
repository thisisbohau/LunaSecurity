/* Luna security log: incidents from Luna Vision, one entry per thing that happened,
 * combined across cameras. Served and auto-loaded by the Luna Alarm integration.
 *
 *   type: custom:luna-security-log
 *   title: Event log        # optional
 *   limit: 10               # incidents per page
 *   watch: sensor.luna_vision_recent_events   # optional; refreshes when it changes
 *   hours: 24               # optional; only incidents that started within this many hours
 */
const LEVELS = {
  none: { label: "Normal", cls: "normal" },
  info: { label: "Normal", cls: "normal" },
  suspicious: { label: "Suspicious", cls: "suspicious" },
  alarm: { label: "Danger", cls: "danger" },
  unconfirmed: { label: "Not confirmed", cls: "unconfirmed" },
};
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

class LunaSecurityLog extends HTMLElement {
  setConfig(config) {
    this._config = { title: "Event log", limit: 10, ...config };
    this._incidents = [];
    this._next = null;
    this._open = null; // expanded incident id
    this._pick = {}; // incident id -> selected event id
    this._error = null;
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    this._render();
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    const watch = this._config.watch || Object.keys(hass.states).find((e) => e.startsWith("sensor.luna_vision_recent"));
    const stamp = watch && hass.states[watch] ? hass.states[watch].last_updated : null;
    if (first) {
      this._stamp = stamp;
      this._load();
    } else if (stamp && stamp !== this._stamp) {
      this._stamp = stamp;
      this._open ? (this._stale = true) : this._load(); // don't restart a clip someone is watching
    }
  }

  connectedCallback() {
    this._timer = setInterval(() => (this._open ? (this._stale = true) : this._load()), 5 * 60 * 1000); // signed links expire
  }

  disconnectedCallback() {
    clearInterval(this._timer);
  }

  getCardSize() {
    return 2 + Math.min(this._incidents.length, this._config.limit);
  }

  static getStubConfig() {
    return { title: "Event log", limit: 10 };
  }

  async _load(more = false) {
    if (!this._hass) return;
    const q = new URLSearchParams({ limit: this._config.limit });
    if (more && this._next) q.set("before", this._next);
    try {
      const data = await this._hass.callApi("GET", `luna_alarm/incidents?${q}`);
      this._error = data.error || null;
      let list = more ? this._incidents.concat(data.incidents) : data.incidents;
      this._next = data.next;
      if (this._config.hours) {
        const cutoff = Date.now() - this._config.hours * 3600 * 1000;
        const kept = list.filter((i) => new Date(i.start).getTime() >= cutoff);
        if (kept.length < list.length) this._next = null; // nothing older is wanted
        list = kept;
      }
      this._incidents = list;
    } catch (err) {
      this._error = "unreachable";
    }
    this._stale = false;
    this._render();
  }

  _when(iso) {
    const d = new Date(iso);
    const lang = this._hass?.locale?.language || navigator.language;
    if (Date.now() - d.getTime() < 24 * 3600 * 1000) return d.toLocaleTimeString(lang, { hour: "2-digit", minute: "2-digit" });
    return d.toLocaleDateString(lang, { day: "2-digit", month: "2-digit", year: d.getFullYear() !== new Date().getFullYear() ? "numeric" : undefined });
  }

  _full(iso) {
    const lang = this._hass?.locale?.language || navigator.language;
    return new Date(iso).toLocaleString(lang, { weekday: "short", day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }

  _dur(s) {
    return s >= 60 ? `${Math.floor(s / 60)} min ${s % 60 ? (s % 60) + " s" : ""}`.trim() : `${s} s`;
  }

  _row(inc) {
    const lvl = LEVELS[inc.level] || LEVELS.info;
    const main = inc.events.find((e) => e.id === inc.main_event) || inc.events[0];
    const open = this._open === inc.id;
    const thumb = main.snapshot_url ? `<img src="${esc(main.snapshot_url)}" alt="" loading="lazy">` : `<div class="noimg"></div>`;
    let detail = "";
    if (open) {
      const sel = inc.events.find((e) => e.id === this._pick[inc.id]) || main;
      const media = sel.clip_url
        ? `<video src="${esc(sel.clip_url)}" ${sel.snapshot_url ? `poster="${esc(sel.snapshot_url)}"` : ""} controls autoplay muted loop playsinline></video>`
        : sel.snapshot_url ? `<img class="big" src="${esc(sel.snapshot_url)}" alt="">` : "";
      const tabs = inc.events.length > 1
        ? `<div class="tabs">${inc.events.map((e) => `<button data-ev="${e.id}" class="${e.id === sel.id ? "on" : ""}">${esc(e.camera)} \u00b7 ${this._when(e.started)}</button>`).join("")}</div>`
        : "";
      detail = `<div class="detail">${tabs}${media}
        <div class="sum">${esc(sel.summary)}</div>
        ${inc.reasons.length ? `<div class="reasons">${esc(inc.reasons.join(" \u00b7 "))}</div>` : ""}
        <div class="meta">${esc(this._full(inc.start))} \u00b7 ${this._dur(inc.duration)}</div></div>`;
    }
    return `<li class="${open ? "open" : ""}" data-id="${inc.id}">
      <div class="head" role="button" tabindex="0">
        ${thumb}
        <div class="text">
          <div class="title">${esc(inc.title)}</div>
          <div class="sub">${esc(inc.cameras.join(" \u00b7 "))}${inc.events.length > 1 ? ` \u00b7 ${inc.events.length} clips` : ""}</div>
        </div>
        <div class="side"><span class="when">${this._when(inc.start)}</span><span class="lvl ${lvl.cls}">${lvl.label}</span></div>
      </div>${detail}</li>`;
  }

  _render() {
    if (!this.shadowRoot || !this._config) return;
    let body;
    if (this._error === "not_configured") body = `<p class="empty">Set the Luna Vision address in the Luna Alarm options.</p>`;
    else if (this._error && !this._incidents.length) body = `<p class="empty">Luna Vision is not reachable right now.</p>`;
    else if (!this._incidents.length) body = `<p class="empty">${this._config.hours ? `Nothing in the last ${this._config.hours} hours.` : "Nothing detected yet."}</p>`;
    else body = `<ul>${this._incidents.map((i) => this._row(i)).join("")}</ul>${this._next ? `<button class="more">Show older</button>` : ""}`;

    if (this._config.hours) {
      // keep the list honest while the page stays open
      clearTimeout(this._expire);
      this._expire = setTimeout(() => (this._open ? (this._stale = true) : this._load()), 10 * 60 * 1000);
    }
    this.shadowRoot.innerHTML = `<style>${CSS}</style><ha-card>
      ${this._config.title ? `<div class="card-title">${esc(this._config.title)}</div>` : ""}${body}</ha-card>`;

    this.shadowRoot.querySelectorAll("li .head").forEach((head) => {
      const id = Number(head.parentElement.dataset.id);
      const toggle = () => {
        this._open = this._open === id ? null : id;
        if (!this._open && this._stale) return this._load();
        this._render();
      };
      head.onclick = toggle;
      head.onkeydown = (e) => (e.key === "Enter" || e.key === " ") && (e.preventDefault(), toggle());
    });
    this.shadowRoot.querySelectorAll(".tabs button").forEach((b) => {
      b.onclick = () => {
        this._pick[this._open] = Number(b.dataset.ev);
        this._render();
      };
    });
    const more = this.shadowRoot.querySelector(".more");
    if (more) more.onclick = () => this._load(true);
  }
}

const CSS = `
ha-card { padding: 4px 0 8px; overflow: hidden; }
.card-title { padding: 12px 16px 6px; font-size: 16px; font-weight: 500; color: var(--primary-text-color); }
ul { list-style: none; margin: 0; padding: 0 8px; }
li { border-radius: 12px; margin: 2px 0; }
li.open { background: var(--secondary-background-color, rgba(127,127,127,.08)); }
.head { display: grid; grid-template-columns: 96px 1fr auto; gap: 12px; align-items: center; padding: 8px; cursor: pointer; border-radius: 12px; }
.head:hover { background: var(--secondary-background-color, rgba(127,127,127,.08)); }
.head:focus-visible { outline: 2px solid var(--primary-color); }
.head img, .noimg { width: 96px; aspect-ratio: 16/9; object-fit: cover; border-radius: 8px; background: #111; display: block; }
.text { min-width: 0; }
.title { font-weight: 500; color: var(--primary-text-color); line-height: 1.3; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.sub { font-size: 12px; color: var(--secondary-text-color); margin-top: 2px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.side { display: flex; flex-direction: column; align-items: flex-end; gap: 4px; }
.when { font-size: 12px; color: var(--secondary-text-color); font-variant-numeric: tabular-nums; }
.lvl { font-size: 11px; font-weight: 600; padding: 2px 8px; border-radius: 99px; white-space: nowrap; }
.lvl.normal { color: var(--success-color, #43a047); background: color-mix(in srgb, var(--success-color, #43a047) 14%, transparent); }
.lvl.suspicious { color: var(--warning-color, #ffa600); background: color-mix(in srgb, var(--warning-color, #ffa600) 16%, transparent); }
.lvl.unconfirmed { color: var(--secondary-text-color); background: rgba(127,127,127,.16); }
.lvl.danger { color: var(--error-color, #db4437); background: color-mix(in srgb, var(--error-color, #db4437) 18%, transparent); }
li.open .title { -webkit-line-clamp: unset; }
.detail { padding: 0 8px 10px; }
.detail video, .detail img.big { width: 100%; border-radius: 10px; background: #000; display: block; }
.tabs { display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 8px; }
.tabs button, .more { font: inherit; font-size: 12px; border: 1px solid var(--divider-color); background: none; color: var(--primary-text-color); border-radius: 99px; padding: 4px 10px; cursor: pointer; }
.tabs button.on { background: var(--primary-color); border-color: var(--primary-color); color: var(--text-primary-color, #fff); }
.sum { margin-top: 8px; color: var(--primary-text-color); font-size: 14px; }
.reasons { margin-top: 4px; font-size: 13px; color: var(--warning-color, #ffa600); }
.meta { margin-top: 4px; font-size: 12px; color: var(--secondary-text-color); }
.more { display: block; margin: 8px auto 4px; }
.empty { padding: 8px 16px 12px; margin: 0; color: var(--secondary-text-color); }
@media (max-width: 420px) { .head { grid-template-columns: 80px 1fr auto; gap: 10px; } .head img, .noimg { width: 80px; } }
`;

if (!customElements.get("luna-security-log")) {
  customElements.define("luna-security-log", LunaSecurityLog);
  window.customCards = window.customCards || [];
  window.customCards.push({ type: "luna-security-log", name: "Luna security log", description: "Camera incidents from Luna Vision with snapshots and clips." });
}

/* ------------------------------------------------------------------ shared helpers */

const fire = (node, type, detail) => node.dispatchEvent(new CustomEvent(type, { detail, bubbles: true, composed: true }));
const moreInfo = (node, entityId) => fire(node, "hass-more-info", { entityId });

function agoText(iso, lang) {
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  if (!Number.isFinite(s)) return "";
  const rtf = new Intl.RelativeTimeFormat(lang, { numeric: "auto" });
  if (s < 60) return rtf.format(0, "second");
  if (s < 3600) return rtf.format(-Math.round(s / 60), "minute");
  if (s < 86400) return rtf.format(-Math.round(s / 3600), "hour");
  return rtf.format(-Math.round(s / 86400), "day");
}

const DE = (hass) => (hass?.locale?.language || "de").startsWith("de");

/* ------------------------------------------------------------------ camera card */
/* Compact camera tile: last event picture, name, status and two key values.
 *
 *   type: custom:luna-camera-card
 *   prefix: front_door          # entity prefix of the eufy camera
 *   name: Eingang
 *   wired: true                 # shows Wi-Fi instead of battery
 */
const CAM_EVENTS = {
  person: ["Person", "Person", "mdi:account"],
  stranger: ["Unbekannt", "Stranger", "mdi:account-question"],
  vehicle: ["Fahrzeug", "Vehicle", "mdi:car"],
  pet: ["Haustier", "Pet", "mdi:paw"],
  dog: ["Hund", "Dog", "mdi:dog"],
  motion: ["Bewegung", "Motion", "mdi:motion-sensor"],
  sound: ["Ger\u00e4usch", "Sound", "mdi:volume-high"],
  crying: ["Weinen", "Crying", "mdi:emoticon-cry-outline"],
  package_delivered: ["Paket", "Package", "mdi:package-variant-closed"],
  package_taken: ["Paket weg", "Package taken", "mdi:package-variant"],
  package_stranded: ["Paket liegt", "Package waiting", "mdi:package-variant-closed"],
  ring: ["Geklingelt", "Rang", "mdi:bell-ring"],
};

class LunaCameraCard extends HTMLElement {
  setConfig(config) {
    if (!config.prefix) throw new Error("prefix is required");
    this._config = config;
    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" }).innerHTML = `<style>${CAM_CSS}</style>
        <ha-card>
          <button class="shot" aria-label="Live"><div class="none"><ha-icon icon="mdi:cctv"></ha-icon></div><div class="evt"></div></button>
          <div class="foot"><div class="name"></div><div class="state"><span class="dot"></span><span class="lbl"></span></div></div>
          <div class="vals"></div>
        </ha-card>`;
      this.shadowRoot.querySelector(".shot").onclick = () => moreInfo(this, this._id("camera", "") || this._id("image", "last_event"));
    }
  }

  _id(dom, key) {
    const id = key ? `${dom}.${this._config.prefix}_${key}` : `${dom}.${this._config.prefix}`;
    return this._hass?.states[id] ? id : null;
  }

  _st(dom, key) {
    const id = this._id(dom, key);
    return id ? this._hass.states[id] : null;
  }

  set hass(hass) {
    this._hass = hass;
    const de = DE(hass), sr = this.shadowRoot, c = this._config;
    const img = this._st("image", "last_event");
    const det = this._st("event", "detection");
    const bell = this._st("event", "doorbell");
    const online = this._st("binary_sensor", "connectivity");
    const ringing = this._st("binary_sensor", "ringing")?.state === "on";
    const moving = this._st("binary_sensor", "motion")?.state === "on" || this._st("binary_sensor", "person")?.state === "on";

    // picture: the last event image (no live wake-ups for battery cameras)
    const pic = img?.attributes.entity_picture;
    const shot = sr.querySelector(".shot");
    if (pic && pic !== this._pic) {
      this._pic = pic;
      shot.style.backgroundImage = `url("${pic}")`;
    }
    sr.querySelector(".none").hidden = !!pic;

    // last event: newest of detection / doorbell press
    let last = null;
    for (const [ent, type] of [[det, det?.attributes.event_type], [bell, "ring"]]) {
      if (ent && !["unknown", "unavailable"].includes(ent.state) && (!last || ent.state > last.at)) last = { at: ent.state, type };
    }
    const evt = sr.querySelector(".evt");
    if (last) {
      const [lde, len, icon] = CAM_EVENTS[last.type] || [last.type || "Ereignis", last.type || "Event", "mdi:motion-sensor"];
      const who = this._st("sensor", "last_person")?.state;
      const name = who && !["unknown", "unavailable", "Unknown", ""].includes(who) && last.type === "person" ? ` \u00b7 ${who}` : "";
      evt.innerHTML = `<span class="tag"><ha-icon icon="${icon}"></ha-icon>${de ? lde : len}${name}</span><span class="tag">${agoText(last.at, hass.locale?.language || "de")}</span>`;
    } else evt.innerHTML = "";

    sr.querySelector(".name").textContent = c.name || this._st("camera", "")?.attributes.friendly_name || c.prefix;
    // Offline only on a real "off" from the connectivity sensor, or when the camera itself is
    // unavailable. A connectivity sensor the integration no longer provides ("unavailable",
    // e.g. ha-eufy-sdk 0.8.0, issues #217/#222) is no proof that the camera is offline.
    const off = online?.state === "off" || this._st("camera", "")?.state === "unavailable";
    const status = off ? ["Offline", "Offline", "off"] : ringing ? ["Klingelt", "Ringing", "ring"] : moving ? ["Bewegung", "Motion", "move"] : ["Online", "Online", "on"];
    sr.querySelector(".state").className = `state ${status[2]}`;
    sr.querySelector(".lbl").textContent = de ? status[0] : status[1];

    // two key values: power and the one most likely to need attention
    const vals = [];
    const num = (dom, key) => {
      const v = parseFloat(this._st(dom, key)?.state);
      return Number.isFinite(v) ? v : null;
    };
    if (c.wired) {
      vals.push(["mdi:power-plug", de ? "Kabel" : "Wired", null]);
      const rssi = num("sensor", "wifi_rssi");
      if (rssi != null) vals.push(["mdi:wifi", `${rssi} dBm`, this._id("sensor", "wifi_rssi")]);
    } else {
      const bat = num("sensor", "battery");
      const charging = this._st("binary_sensor", "charging")?.state === "on";
      if (bat != null) vals.push([charging ? "mdi:battery-charging" : bat < 20 ? "mdi:battery-alert" : "mdi:battery", `${Math.round(bat)} %`, this._id("sensor", "battery"), bat < 20 ? "warn" : ""]);
      const temp = num("sensor", "battery_temperature");
      if (temp != null) vals.push(["mdi:thermometer", `${Math.round(temp)} \u00b0C`, this._id("sensor", "battery_temperature"), temp < 0 ? "warn" : ""]);
    }
    const box = sr.querySelector(".vals");
    const key = JSON.stringify(vals);
    if (key !== this._vals) {
      this._vals = key;
      box.innerHTML = vals.map(([icon, text, id, cls]) => `<button class="val ${cls || ""}" ${id ? `data-id="${id}"` : "disabled"}><ha-icon icon="${icon}"></ha-icon>${text}</button>`).join("");
      box.querySelectorAll("[data-id]").forEach((b) => (b.onclick = () => moreInfo(this, b.dataset.id)));
    }
  }

  getCardSize() {
    return 3;
  }

  getGridOptions() {
    return { columns: 6, min_columns: 4 };
  }

  static getStubConfig() {
    return { prefix: "front_door", name: "Eingang" };
  }
}

const CAM_CSS = `
ha-card { padding: 8px; overflow: hidden; height: 100%; box-sizing: border-box; display: flex; flex-direction: column; gap: 6px; }
.shot { all: unset; cursor: pointer; position: relative; display: block; aspect-ratio: 16 / 10; border-radius: calc(var(--ha-card-border-radius, 16px) - 6px); overflow: hidden; background: rgba(0,0,0,.35) center / cover no-repeat; }
.shot:focus-visible { outline: 2px solid var(--primary-color); }
.shot .none { position: absolute; inset: 0; display: grid; place-items: center; color: var(--secondary-text-color); }
.shot .none ha-icon { --mdc-icon-size: 28px; opacity: .5; }
.shot::after { content: ""; position: absolute; inset: auto 0 0 0; height: 55%; background: linear-gradient(180deg, transparent, rgba(0,0,0,.55)); pointer-events: none; }
.evt { position: absolute; left: 6px; right: 6px; bottom: 6px; z-index: 1; display: flex; gap: 4px; flex-wrap: wrap; }
.tag { display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px 2px 6px; border-radius: 99px; background: rgba(0,0,0,.5); backdrop-filter: blur(6px); color: #fff; font-size: 11px; font-weight: 500; white-space: nowrap; }
.tag ha-icon { --mdc-icon-size: 14px; color: rgb(235,168,92); }
.foot { display: flex; align-items: center; justify-content: space-between; gap: 6px; padding: 0 4px; }
.name { font-weight: 600; font-size: 14px; color: var(--primary-text-color); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.state { display: inline-flex; align-items: center; gap: 5px; font-size: 11px; color: var(--secondary-text-color); white-space: nowrap; }
.dot { width: 7px; height: 7px; border-radius: 50%; background: #5fd38d; }
.state.move .dot { background: rgb(235,168,92); }
.state.ring .dot { background: rgb(255,150,90); animation: pulse 1s infinite; }
.state.off .dot { background: var(--error-color, #db4437); }
@keyframes pulse { 50% { opacity: .3; } }
.vals { display: flex; gap: 4px; flex-wrap: wrap; padding: 0 2px 2px; }
.val { all: unset; cursor: pointer; display: inline-flex; align-items: center; gap: 4px; font-size: 12px; color: var(--primary-text-color); padding: 2px 8px 2px 6px; border-radius: 99px; background: rgba(127,127,127,.12); }
.val[disabled] { cursor: default; }
.val ha-icon { --mdc-icon-size: 14px; color: var(--secondary-text-color); }
.val.warn, .val.warn ha-icon { color: var(--warning-color, #ffa600); }
`;

/* ------------------------------------------------------------------ alarm card */
/* Luna Alarm at a glance: state, arm/disarm, what happens next, automations, pause, journal.
 *
 *   type: custom:luna-alarm-card
 *   entity: alarm_control_panel.luna_alarm   # optional
 */
const MODES = {
  disarmed: ["Deaktiviert", "Disarmed", "mdi:shield-off-outline", "150,150,150"],
  disabled: ["Abgeschaltet", "Switched off", "mdi:shield-remove-outline", "150,150,150"],
  arming: ["Wird aktiviert", "Arming", "mdi:shield-sync-outline", "235,168,92"],
  armed_away: ["Abwesenheitsschutz", "Away protection", "mdi:shield-lock", "95,211,141"],
  armed_night: ["Nachtschutz", "Night protection", "mdi:shield-moon", "120,160,255"],
  pending: ["Verz\u00f6gerung", "Pending", "mdi:shield-alert-outline", "255,150,90"],
  triggered: ["Alarm!", "Alarm!", "mdi:shield-alert", "255,90,90"],
  paused: ["Pausiert", "Paused", "mdi:shield-half-full", "235,168,92"],
};

class LunaAlarmCard extends HTMLElement {
  setConfig(config) {
    this._config = { entity: "alarm_control_panel.luna_alarm", ...config };
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    clearInterval(this._tick);
  }

  connectedCallback() {
    this._tick = setInterval(() => this._hass && this._render(), 1000); // countdowns
  }

  disconnectedCallback() {
    clearInterval(this._tick);
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  _ent(suffix) {
    const base = this._config.entity.split(".")[1];
    return `${suffix.split(".")[0]}.${base}_${suffix.split(".")[1]}`;
  }

  _render() {
    const hass = this._hass, de = DE(hass), sr = this.shadowRoot;
    const st = hass.states[this._config.entity];
    if (!st) {
      sr.innerHTML = `<ha-card><p style="padding:16px">${this._config.entity} not found</p></ha-card>`;
      return;
    }
    const a = st.attributes;
    const mode = a.mode || st.state;
    const [lde, len, icon, rgb] = MODES[mode] || MODES[st.state] || MODES.disarmed;
    const time = (iso) => new Date(iso).toLocaleTimeString(hass.locale?.language, { hour: "2-digit", minute: "2-digit" });
    const left = (iso) => {
      const s = Math.max(0, Math.round((new Date(iso) - Date.now()) / 1000));
      return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
    };

    let sub = "";
    if (a.paused_until) sub = (de ? "pausiert bis " : "paused until ") + time(a.paused_until);
    else if (mode === "arming" && a.arming_until) sub = (de ? "aktiv in " : "active in ") + left(a.arming_until);
    else if (mode === "pending" && a.pending_until) sub = (de ? "Alarm in " : "alarm in ") + left(a.pending_until);
    else if (mode === "triggered") sub = a.alarm_reason || "";
    else if (mode === "armed_night") sub = (de ? "endet um " : "ends at ") + a.night_end;

    // what happens next (planned arming / disarming)
    const plan = [];
    if (mode === "disabled") plan.push(["mdi:power", de ? "Die Alarmanlage ist ausgeschaltet. Nichts wird automatisch aktiviert." : "Switched off. Nothing arms automatically."]);
    else {
      if (a.armed_mode === "armed_night" || mode === "armed_night")
        plan.push(["mdi:weather-sunset-up", de ? `Wird um ${a.night_end} deaktiviert, oder beim Aufsperren von innen.` : `Disarms at ${a.night_end}, or when unlocked from inside.`]);
      else if (a.auto_night)
        plan.push(["mdi:weather-night", de ? "Nachtschutz startet automatisch, wenn der Geb\u00e4udemodus auf Nacht wechselt." : "Night protection starts when the building mode switches to night."]);
      if (a.armed_mode === "armed_away" || mode === "armed_away")
        plan.push(["mdi:home-import-outline", de ? "Wird deaktiviert, wenn jemand nach Hause kommt." : "Disarms when someone comes home."]);
      else if (a.auto_away)
        plan.push(["mdi:home-export-outline", a.anyone_home === false ? (de ? "Niemand zuhause: Abwesenheitsschutz startet gleich." : "Nobody home: away protection starts shortly.") : (de ? "Abwesenheitsschutz startet automatisch, wenn alle weg sind." : "Away protection starts when everyone has left.")]);
      if (!a.auto_night && !a.auto_away) plan.push(["mdi:hand-back-right-outline", de ? "Keine Automatik: nur manuell scharf schalten." : "No automation: arm manually."]);
    }

    const sw = (id, label, hint) => {
      const s = hass.states[id];
      if (!s) return "";
      return `<label class="sw"><span><b>${label}</b><small>${hint}</small></span><ha-switch data-sw="${id}" ${s.state === "on" ? "checked" : ""}></ha-switch></label>`;
    };
    const check = hass.states["binary_sensor.luna_alarm_self_check"];
    const vision = hass.states["binary_sensor.luna_vision_status"];
    const ok = check?.state !== "on";
    const health = `<div class="health">
      <span class="${ok ? "good" : "bad"}"><ha-icon icon="${ok ? "mdi:check-circle-outline" : "mdi:alert-circle-outline"}"></ha-icon>${ok ? (de ? "Selbsttest OK" : "Self-check OK") : (de ? "Selbsttest: " : "Self-check: ") + (a.self_check_failing || []).join(", ")}</span>
      ${vision ? `<span class="${vision.state === "on" ? "good" : "bad"}"><ha-icon icon="mdi:cctv"></ha-icon>Vision ${vision.state === "on" ? (de ? "verbunden" : "connected") : "offline"}</span>` : ""}
      ${a.test_mode ? `<span class="warn"><ha-icon icon="mdi:flask-outline"></ha-icon>${de ? "Testmodus" : "Test mode"}</span>` : ""}
    </div>`;

    const armed = (m) => (a.armed_mode === m && ["arming", "armed_away", "armed_night", "pending", "triggered"].includes(mode)) || mode === m;
    const btn = (svc, m, ic, label, on) => `<button class="seg ${on ? "on" : ""}" data-svc="${svc}" ${mode === "disabled" ? "disabled" : ""}><ha-icon icon="${ic}"></ha-icon>${label}</button>`;

    const html = `<style>${ALARM_CSS}</style><ha-card style="--rgb:${rgb}">
      <div class="top">
        <div class="disc"><ha-icon icon="${icon}"></ha-icon></div>
        <div class="title"><div class="mode">${de ? lde : len}</div>${sub ? `<div class="sub">${sub}</div>` : ""}</div>
      </div>
      <div class="segs">
        ${btn("alarm_arm_away", "armed_away", "mdi:shield-lock-outline", de ? "Abwesend" : "Away", armed("armed_away"))}
        ${btn("alarm_arm_night", "armed_night", "mdi:shield-moon-outline", de ? "Nacht" : "Night", armed("armed_night"))}
        ${btn("alarm_disarm", "disarmed", "mdi:shield-off-outline", de ? "Aus" : "Off", mode === "disarmed")}
      </div>
      <div class="plan">${plan.map(([ic, t]) => `<div><ha-icon icon="${ic}"></ha-icon><span>${t}</span></div>`).join("")}</div>
      <div class="sws">
        ${sw(this._ent("switch.alarm_system"), de ? "Alarmanlage" : "Alarm system", de ? "Hauptschalter" : "Master switch")}
        ${sw(this._ent("switch.auto_arm_away"), de ? "Automatisch bei Abwesenheit" : "Auto away", de ? "wenn alle das Haus verlassen" : "when everyone has left")}
        ${sw(this._ent("switch.auto_arm_night"), de ? "Automatisch in der Nacht" : "Auto night", de ? "mit dem Geb\u00e4udemodus Nacht" : "with the night building mode")}
        ${sw(this._ent("switch.vision_verification"), de ? "Pr\u00fcfung durch Vision" : "Vision check", de ? "Kameras best\u00e4tigen vor dem Alarm" : "cameras confirm before alarming")}
      </div>
      <div class="acts">
        <button class="act" data-act="pause" ${mode === "disabled" ? "disabled" : ""}><ha-icon icon="mdi:pause-circle-outline"></ha-icon>${de ? "5 Min. pausieren" : "Pause 5 min"}</button>
        <button class="act" data-act="log"><ha-icon icon="mdi:text-box-search-outline"></ha-icon>${de ? "Protokoll" : "Log"}</button>
      </div>
      ${health}
    </ha-card>`;
    if (html === this._html) return;
    this._html = html;
    sr.innerHTML = html + (this._dialog || "");
    this._wire();
  }

  _wire() {
    const sr = this.shadowRoot, hass = this._hass, ent = this._config.entity;
    sr.querySelectorAll("[data-svc]").forEach((b) => (b.onclick = () => hass.callService("alarm_control_panel", b.dataset.svc, { entity_id: ent })));
    sr.querySelectorAll("[data-sw]").forEach((s) => (s.onchange = () => hass.callService("switch", s.checked ? "turn_on" : "turn_off", { entity_id: s.dataset.sw })));
    const pause = sr.querySelector('[data-act="pause"]');
    if (pause) pause.onclick = () => hass.callService("luna_alarm", "pause", { minutes: 5, reason: "card" });
    sr.querySelector('[data-act="log"]').onclick = () => this._openLog();
    const close = sr.querySelector(".logdlg .x");
    if (close) close.onclick = () => ((this._dialog = ""), (this._html = ""), this._render());
  }

  async _openLog() {
    const de = DE(this._hass);
    let rows = [];
    try {
      rows = await this._hass.callApi("GET", "luna_alarm/journal?limit=300");
    } catch (e) {
      rows = [];
    }
    const lang = this._hass.locale?.language;
    let day = "";
    const items = rows.map((r) => {
      const d = new Date(r.ts);
      const dl = d.toLocaleDateString(lang, { weekday: "short", day: "2-digit", month: "2-digit" });
      const head = dl !== day ? `<li class="day">${(day = dl)}</li>` : "";
      return `${head}<li><time>${d.toLocaleTimeString(lang, { hour: "2-digit", minute: "2-digit" })}</time><span class="k k-${esc(r.kind)}">${esc(r.kind)}</span><span class="m">${esc(r.message)}</span></li>`;
    });
    this._dialog = `<div class="logdlg" role="dialog" aria-label="Log"><div class="box">
      <div class="hd"><b>${de ? "Alarm-Protokoll" : "Alarm log"}</b><button class="x" aria-label="Close"><ha-icon icon="mdi:close"></ha-icon></button></div>
      <ul>${items.join("") || `<li>${de ? "Keine Eintr\u00e4ge." : "No entries."}</li>`}</ul></div></div>`;
    this._html = "";
    this._render();
  }

  getCardSize() {
    return 8;
  }

  static getStubConfig() {
    return { entity: "alarm_control_panel.luna_alarm" };
  }
}

const ALARM_CSS = `
ha-card { padding: 16px; display: flex; flex-direction: column; gap: 14px; }
.top { display: flex; align-items: center; gap: 14px; }
.disc { width: 52px; height: 52px; border-radius: 50%; display: grid; place-items: center; background: rgba(var(--rgb), .16); color: rgb(var(--rgb)); flex: none; }
.disc ha-icon { --mdc-icon-size: 28px; }
.mode { font-size: 20px; font-weight: 600; color: var(--primary-text-color); }
.sub { font-size: 13px; color: var(--secondary-text-color); margin-top: 2px; font-variant-numeric: tabular-nums; }
.segs { display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; background: rgba(127,127,127,.1); padding: 4px; border-radius: 14px; }
.seg { all: unset; cursor: pointer; display: flex; flex-direction: column; align-items: center; gap: 2px; padding: 8px 4px; border-radius: 10px; font-size: 12px; color: var(--secondary-text-color); text-align: center; }
.seg ha-icon { --mdc-icon-size: 20px; }
.seg:hover { background: rgba(127,127,127,.12); }
.seg.on { background: rgba(var(--rgb), .22); color: var(--primary-text-color); }
.seg.on ha-icon { color: rgb(var(--rgb)); }
.seg[disabled] { opacity: .4; cursor: default; }
.plan { display: flex; flex-direction: column; gap: 6px; }
.plan div { display: flex; gap: 10px; align-items: flex-start; font-size: 13px; color: var(--primary-text-color); line-height: 1.35; }
.plan ha-icon { --mdc-icon-size: 18px; color: var(--secondary-text-color); flex: none; }
.sws { display: flex; flex-direction: column; border-top: 1px solid var(--divider-color); }
.sw { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 9px 0; border-bottom: 1px solid var(--divider-color); cursor: pointer; }
.sw b { display: block; font-weight: 500; font-size: 14px; color: var(--primary-text-color); }
.sw small { display: block; font-size: 12px; color: var(--secondary-text-color); }
.acts { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.act { all: unset; cursor: pointer; display: flex; align-items: center; justify-content: center; gap: 6px; padding: 9px; border-radius: 12px; background: rgba(127,127,127,.12); color: var(--primary-text-color); font-size: 13px; font-weight: 500; }
.act:hover { background: rgba(127,127,127,.2); }
.act[disabled] { opacity: .4; cursor: default; }
.act ha-icon { --mdc-icon-size: 18px; }
.health { display: flex; flex-wrap: wrap; gap: 6px 12px; font-size: 12px; color: var(--secondary-text-color); }
.health span { display: inline-flex; align-items: center; gap: 4px; }
.health ha-icon { --mdc-icon-size: 16px; }
.health .good ha-icon { color: var(--success-color, #43a047); }
.health .bad { color: var(--error-color, #db4437); }
.health .warn ha-icon { color: var(--warning-color, #ffa600); }
.logdlg { position: fixed; inset: 0; z-index: 10; background: rgba(0,0,0,.55); display: grid; place-items: center; padding: 16px; }
.logdlg .box { width: min(560px, 100%); max-height: 80vh; display: flex; flex-direction: column; background: var(--card-background-color, #1c1c1f); border-radius: 18px; overflow: hidden; box-shadow: 0 20px 60px rgba(0,0,0,.5); }
.logdlg .hd { display: flex; justify-content: space-between; align-items: center; padding: 14px 16px; border-bottom: 1px solid var(--divider-color); color: var(--primary-text-color); }
.logdlg .x { all: unset; cursor: pointer; color: var(--secondary-text-color); display: grid; }
.logdlg ul { list-style: none; margin: 0; padding: 6px 16px 14px; overflow: auto; }
.logdlg li { display: grid; grid-template-columns: 44px auto 1fr; gap: 8px; padding: 5px 0; font-size: 13px; color: var(--primary-text-color); align-items: baseline; }
.logdlg li.day { display: block; font-size: 12px; font-weight: 600; color: var(--secondary-text-color); padding-top: 12px; text-transform: uppercase; letter-spacing: .04em; }
.logdlg time { color: var(--secondary-text-color); font-variant-numeric: tabular-nums; }
.logdlg .k { font-size: 11px; padding: 1px 6px; border-radius: 6px; background: rgba(127,127,127,.15); color: var(--secondary-text-color); }
.logdlg .k-alarm, .logdlg .k-error { background: rgba(255,90,90,.18); color: #ff8a8a; }
.logdlg .k-armed, .logdlg .k-arming { background: rgba(95,211,141,.16); color: #7fe0a6; }
`;

for (const [tag, cls, name, description] of [
  ["luna-camera-card", LunaCameraCard, "Luna camera", "Compact camera tile with the last event picture, status and key values."],
  ["luna-alarm-card", LunaAlarmCard, "Luna alarm", "Luna Alarm state, arming, automations, pause and journal."],
]) {
  if (!customElements.get(tag)) {
    customElements.define(tag, cls);
    window.customCards = window.customCards || [];
    window.customCards.push({ type: tag, name, description });
  }
}
