/* Luna security log: incidents from Luna Vision, one entry per thing that happened,
 * combined across cameras. Served and auto-loaded by the Luna Alarm integration.
 *
 *   type: custom:luna-security-log
 *   title: Event log        # optional
 *   limit: 10               # incidents per page
 *   watch: sensor.luna_vision_recent_events   # optional; refreshes when it changes
 */
const LEVELS = {
  none: { label: "Normal", cls: "normal" },
  info: { label: "Normal", cls: "normal" },
  suspicious: { label: "Suspicious", cls: "suspicious" },
  alarm: { label: "Danger", cls: "danger" },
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
      this._incidents = more ? this._incidents.concat(data.incidents) : data.incidents;
      this._next = data.next;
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
    else if (!this._incidents.length) body = `<p class="empty">Nothing detected yet.</p>`;
    else body = `<ul>${this._incidents.map((i) => this._row(i)).join("")}</ul>${this._next ? `<button class="more">Show older</button>` : ""}`;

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
