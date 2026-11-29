"use strict";
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const time = (iso) => iso ? new Date(iso).toLocaleString([], { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "";
const ACTION_TEXT = { walking_through: "walked through", walking: "walking", stopped: "stopped", loitering: "loitering", back_and_forth: "back & forth" };

let oldest = null;
let liveTimer = null;
let currentJob = null;
const history = [];

// ---------------------------------------------------------------- status & resources
function pill(text, cls) { return `<span class="pill ${cls}">${esc(text)}</span>`; }

function renderStatus(s) {
  $("version").textContent = "v" + s.version;
  const m = s.models, q = s.mqtt;
  $("pills").innerHTML = [
    pill(m.tracker_loaded ? "Tracker ready" : "Tracker loading", m.tracker_loaded ? "ok" : "warn"),
    pill(m.objects_error ? "Objects off" : m.objects_loaded ? "Objects ready" : (m.objects_model ? "Objects loading" : "Objects off"), m.objects_error ? "bad" : m.objects_loaded ? "ok" : "warn"),
    q.enabled ? pill(q.connected ? "MQTT connected" : "MQTT offline", q.connected ? "ok" : "bad") : pill("MQTT off", ""),
    pill(`${(s.queue || []).length} queued`, ""),
  ].join("");

  const r = s.resources;
  const bars = [
    ["CPU", r.cpu, `${r.cpu.toFixed(0)} % · load ${r.load.join(" / ")}`],
    ["RAM", 100 * r.ram_used_mb / r.ram_total_mb, `${gb(r.ram_used_mb)} / ${gb(r.ram_total_mb)} · service ${gb(r.process_rss_mb)}`],
    ["Swap", r.swap_total_mb ? 100 * r.swap_used_mb / r.swap_total_mb : 0, `${gb(r.swap_used_mb)} / ${gb(r.swap_total_mb)}`],
  ];
  if (r.gpu) bars.push(["iGPU", r.gpu.busy, `${r.gpu.busy} %` + (r.gpu.gtt_used_mb != null ? ` · GTT ${gb(r.gpu.gtt_used_mb)}` : "")]);
  $("bars").innerHTML = bars.map(([name, pct, label]) => {
    const cls = pct > 90 ? "bad" : pct > 75 ? "warn" : "";
    return `<div class="bar"><div class="bar-top"><span>${name}</span><b>${esc(label)}</b></div><div class="track"><i class="${cls}" style="width:${Math.min(100, pct).toFixed(1)}%"></i></div></div>`;
  }).join("");

  $("models").innerHTML = [
    ["Tracker", `${m.tracker_model}${m.track_ms_avg != null ? ` · ${m.track_ms_avg} ms/frame` : ""}`],
    ["Faces", m.recognition === false ? "off" : m.faces_error ? "unavailable" : m.faces_loaded ? `YuNet + SFace${m.face_ms_avg != null ? ` · ${m.face_ms_avg} ms` : ""}` : "loads on first use"],
    ["Objects", m.objects_model ? `${m.objects_model}${m.objects_ms_avg != null ? ` · ${m.objects_ms_avg} ms` : ""}` : "off"],
    ...(m.objects_error ? [["Object error", m.objects_error]] : []),
    ["Uptime", dur(r.uptime_s)],
  ].map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");

  history.push({ cpu: r.cpu, ram: 100 * r.ram_used_mb / r.ram_total_mb, gpu: r.gpu ? r.gpu.busy : null });
  if (history.length > 150) history.shift();
  spark();

  if (!$("run-camera").options.length) {
    const cams = Object.entries(s.cameras || {});
    $("run-camera").innerHTML = cams.map(([id, n]) => `<option value="${esc(id)}">${esc(n)}</option>`).join("");
    $("f-camera").innerHTML = `<option value="">All cameras</option>` + cams.map(([id, n]) => `<option value="${esc(n)}">${esc(n)}</option>`).join("");
  }
  renderJob(s.current, s.queue || []);
}

const gb = (mb) => mb >= 1024 ? (mb / 1024).toFixed(1) + " GB" : Math.round(mb) + " MB";
const dur = (s) => s >= 86400 ? `${Math.floor(s / 86400)} d ${Math.floor(s % 86400 / 3600)} h` : s >= 3600 ? `${Math.floor(s / 3600)} h ${Math.floor(s % 3600 / 60)} min` : `${Math.floor(s / 60)} min`;

function spark() {
  const c = $("spark"), ctx = c.getContext("2d");
  const w = c.width = c.clientWidth * devicePixelRatio, h = c.height = 70 * devicePixelRatio;
  ctx.clearRect(0, 0, w, h);
  const css = getComputedStyle(document.documentElement);
  const line = (key, colour) => {
    ctx.beginPath(); ctx.strokeStyle = colour; ctx.lineWidth = 1.5 * devicePixelRatio;
    let started = false;
    history.forEach((p, i) => {
      if (p[key] == null) return;
      const x = (i / Math.max(history.length - 1, 30)) * w, y = h - (p[key] / 100) * (h - 4) - 2;
      started ? ctx.lineTo(x, y) : ctx.moveTo(x, y); started = true;
    });
    ctx.stroke();
  };
  line("ram", css.getPropertyValue("--blue")); line("gpu", css.getPropertyValue("--ok")); line("cpu", css.getPropertyValue("--ember"));
}

// ---------------------------------------------------------------- live job
function renderJob(job, queue) {
  const live = document.querySelector(".live");
  if (job && job.status === "running") {
    currentJob = job;
    live.classList.add("on");
    $("live-dot").classList.add("on");
    if (!liveTimer) liveTimer = setInterval(() => { $("live-img").src = "/api/live.jpg?t=" + Date.now(); }, 700);
    const pct = Math.min(100, 100 * job.elapsed / job.duration);
    $("job").innerHTML = `<span><b>${esc(job.camera_name)}</b></span><span>${job.elapsed.toFixed(0)} / ${job.duration.toFixed(0)} s</span>
      <span>${job.frames} frames</span><span>${job.people_now} ${job.people_now === 1 ? "person" : "people"} now</span><span>from ${esc(job.client)}</span>${job.mode === "adaptive" ? `<span>${esc(job.stage || "triage pending")}${job.verdict ? " · <b>" + esc(job.verdict.level) + "</b>" : ""}</span>` : ""}
      <div class="progress" style="flex-basis:100%"><i style="width:${pct}%"></i></div>`;
  } else {
    currentJob = null;
    live.classList.remove("on");
    $("live-dot").classList.remove("on");
    clearInterval(liveTimer); liveTimer = null;
    $("job").innerHTML = "";
  }
  $("queue").textContent = queue.length ? "Queued: " + queue.map((j) => `${j.camera_name} (${j.client})`).join(", ") : "";
}

// ---------------------------------------------------------------- events
const LEVEL_TEXT = { info: "harmless", suspicious: "suspicious", alarm: "alarm" };
function chips(ev) {
  const out = [];
  const v = ev.verdict;
  if (v && v.level !== "none") out.push(`<span class="chip lvl-${esc(v.level)}" title="${esc((v.reasons || []).join(", "))}">${esc(LEVEL_TEXT[v.level] || v.level)}</span>`);
  for (const n of ev.names || []) out.push(`<span class="chip name">${esc(n)}</span>`);
  if (ev.is_human) out.push(`<span class="chip human">${ev.humans} ${ev.humans === 1 ? "person" : "people"}</span>`);
  for (const [k, n] of Object.entries(ev.others || {})) out.push(`<span class="chip">${n} ${esc(k)}</span>`);
  for (const a of ev.actions || []) out.push(`<span class="chip">${esc(ACTION_TEXT[a] || a.replace(":", " "))}</span>`);
  return out.join("");
}

function eventItem(ev, fresh) {
  const li = document.createElement("li");
  li.className = "event" + (fresh ? " new" : "");
  li.innerHTML = `<img loading="lazy" src="/api/events/${ev.id}/snapshot.jpg" alt="" onerror="this.style.visibility='hidden'">
    <div><div class="meta"><span>${time(ev.started)}</span><span>${esc(ev.camera)}</span><span>${(ev.duration ?? 0).toFixed(0)} s</span>${ev.client ? `<span>${esc(ev.client)}</span>` : ""}</div>
    <div class="sum">${esc(ev.summary)}</div>${ev.description ? `<div class="desc">${esc(ev.description)}</div>` : ""}<div class="chips">${chips(ev)}</div></div>`;
  li.onclick = () => openEvent(ev.id);
  return li;
}

function matchesFilter(ev) {
  const cam = $("f-camera").value, hum = $("f-human").value;
  return (!cam || ev.camera === cam) && (!hum || String(ev.is_human) === hum);
}

async function loadEvents(reset) {
  if (reset) { $("events").innerHTML = ""; oldest = null; }
  const p = new URLSearchParams({ limit: 30 });
  if ($("f-human").value) p.set("human", $("f-human").value);
  if (oldest) p.set("before", oldest);
  const list = await (await fetch("/api/events?" + p)).json();
  const cam = $("f-camera").value;
  for (const ev of list) { if (!cam || ev.camera === cam) $("events").appendChild(eventItem(ev)); }
  if (list.length) oldest = list[list.length - 1].id;
  $("more").style.display = list.length < 30 ? "none" : "";
}

const SOURCE_TEXT = { face: "face", body: "same clothes today", label: "labelled", rejected: "marked unknown" };

function personBlock(eventId, t) {
  const crops = [0, 1, 2].map((n) => `<img src="/api/events/${eventId}/crops/${t.track_id}/${n}.jpg" alt="" onerror="this.remove()">`).join("");
  const who = t.identity ? esc(t.identity) : "Unknown person";
  const src = t.identity_source ? `<small>${esc(SOURCE_TEXT[t.identity_source] || t.identity_source)}${t.identity_score != null && t.identity_source !== "label" ? " · " + Number(t.identity_score).toFixed(2) : ""}</small>` : "";
  const options = people.map((p) => `<option value="${p.id}" ${p.name === t.identity ? "selected" : ""}>${esc(p.name)}</option>`).join("");
  return `<div class="person" data-track="${t.track_id}">
    <div class="crops">${crops}</div>
    <div><div class="who">#${t.track_id} · ${who}${src}</div>
      <form class="label-form">
        <select name="pid"><option value="">Choose…</option>${options}<option value="new">New name…</option></select>
        <input name="name" placeholder="Name" maxlength="40" hidden>
        <button type="submit">${t.identity ? "Correct" : "Label"}</button>
        <button type="button" class="quiet" data-unknown>Not a known person</button>
      </form>
      <div class="muted msg"></div></div></div>`;
}

async function sendLabel(eventId, trackId, body, box) {
  box.querySelector(".msg").textContent = "Saving…";
  const res = await fetch(`/api/events/${eventId}/tracks/${trackId}/label`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const out = await res.json();
  if (!res.ok) { box.querySelector(".msg").textContent = out.detail || "Failed"; return; }
  await loadPeople();
  await openEvent(eventId);
  loadEvents(true);
}

async function openEvent(id) {
  const ev = await (await fetch(`/api/events/${id}`)).json();
  const d = ev.data;
  if (!people.length) await loadPeople();
  const persons = (d.tracks || []).filter((t) => t.label === "person");
  const rows = (d.tracks || []).map((t) => `<tr><td>#${t.track_id} ${esc(t.label)}</td><td>${t.duration} s</td><td>${t.longest_stop} s</td>
    <td>${esc(Object.keys(t.zones || {}).join(", "))}</td><td>${esc((t.actions || []).join(", "))}</td></tr>`).join("");
  $("detail-body").innerHTML = `<h2>${esc(d.camera)} · ${time(d.started)}</h2>
    ${d.clip ? `<video src="/api/events/${id}/clip.mp4" controls playsinline muted autoplay loop poster="/api/events/${id}/snapshot.jpg"></video>` : ev.snapshot ? `<img src="/api/events/${id}/snapshot.jpg" alt="">` : ""}
    <p>${esc(d.summary)}</p>${d.description ? `<p class="muted">${esc(d.description)}</p>` : ""}
    ${persons.length ? `<h2>People in this event</h2><div class="persons">${persons.map((t) => personBlock(id, t)).join("")}</div>` : ""}
    <table><thead><tr><th>Track</th><th>In view</th><th>Longest stop</th><th>Zones</th><th>Actions</th></tr></thead><tbody>${rows || `<tr><td colspan="5">No tracks</td></tr>`}</tbody></table>
    <p class="muted">${d.frames} frames · ${d.duration} s · ${esc(ev.client || "")}${(d.objects || []).length ? " · objects: " + esc(d.objects.join(", ")) : ""}</p>`;
  for (const box of $("detail-body").querySelectorAll(".person")) {
    const trackId = Number(box.dataset.track), form = box.querySelector("form");
    form.pid.onchange = () => { form.name.hidden = form.pid.value !== "new"; if (!form.name.hidden) form.name.focus(); };
    form.onsubmit = (e) => {
      e.preventDefault();
      if (form.pid.value === "new") { if (form.name.value.trim()) sendLabel(id, trackId, { name: form.name.value.trim() }, box); }
      else if (form.pid.value) sendLabel(id, trackId, { person_id: Number(form.pid.value) }, box);
    };
    box.querySelector("[data-unknown]").onclick = () => sendLabel(id, trackId, {}, box);
  }
  if (!$("detail").open) $("detail").showModal();
}

// ---------------------------------------------------------------- people
let people = [];
async function loadPeople() {
  people = await (await fetch("/api/people")).json();
  const ul = $("people");
  if (!people.length) { ul.innerHTML = `<li class="empty">Nobody known yet. Open an event with a person and give them a name.</li>`; return; }
  ul.innerHTML = people.map((p) => `<li class="pcard" data-id="${p.id}">
    ${p.cover ? `<img src="/api/samples/${p.cover}.jpg" alt="">` : `<div class="ph"></div>`}
    <div><div class="name">${esc(p.name)}</div>
      <div class="muted">${p.faces} face ${p.faces === 1 ? "sample" : "samples"} · ${p.bodies} clothing${p.last_sample ? " · last " + time(p.last_sample) : ""}</div>
      <div class="actions"><button class="quiet" data-act="samples">Samples</button><button class="quiet" data-act="rename">Rename</button><button class="danger" data-act="delete">Delete</button></div></div>
    <div class="samples" hidden></div></li>`).join("");
  for (const li of ul.children) {
    const pid = Number(li.dataset.id), p = people.find((x) => x.id === pid);
    li.querySelector("[data-act=samples]").onclick = () => toggleSamples(li, pid);
    li.querySelector("[data-act=rename]").onclick = async () => {
      const name = prompt("New name", p.name);
      if (!name || name === p.name) return;
      const res = await fetch(`/api/people/${pid}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name }) });
      if (!res.ok) alertInline((await res.json()).detail || "Rename failed");
      loadPeople(); loadEvents(true);
    };
    li.querySelector("[data-act=delete]").onclick = async () => {
      if (!confirm(`Delete ${p.name} and all their samples? Events keep their history.`)) return;
      await fetch(`/api/people/${pid}`, { method: "DELETE" });
      loadPeople(); loadEvents(true);
    };
  }
}

async function toggleSamples(li, pid) {
  const box = li.querySelector(".samples");
  if (!box.hidden) { box.hidden = true; return; }
  const list = await (await fetch(`/api/people/${pid}/samples`)).json();
  box.innerHTML = list.length ? list.map((s) => `<figure>${s.image ? `<img src="/api/samples/${s.id}.jpg" alt="">` : ""}<figcaption>${s.kind === "face" ? "face" : "clothes " + esc(s.day.slice(5))}</figcaption><button class="danger" data-sid="${s.id}" title="Remove this sample">×</button></figure>`).join("") : `<span class="muted">No samples.</span>`;
  for (const b of box.querySelectorAll("[data-sid]")) b.onclick = async () => {
    await fetch(`/api/samples/${b.dataset.sid}`, { method: "DELETE" });
    b.closest("figure").remove();
    loadPeople();
  };
  box.hidden = false;
}

// ---------------------------------------------------------------- logs
function logLine(l) {
  const lvl = $("f-level").value;
  if (lvl && !(l.level === lvl || (lvl === "WARNING" && ["ERROR", "CRITICAL"].includes(l.level)))) return;
  const span = document.createElement("span");
  span.className = "l-" + l.level;
  span.innerHTML = `<span class="l-ts">${esc(l.ts.slice(11))}</span> ${esc(l.level.padEnd(7))} ${esc(l.logger)}: ${esc(l.message)}\n`;
  const pre = $("log");
  pre.appendChild(span);
  while (pre.childNodes.length > 800) pre.removeChild(pre.firstChild);
  if ($("follow").checked) pre.scrollTop = pre.scrollHeight;
}

async function loadLogs() {
  $("log").innerHTML = "";
  for (const l of await (await fetch("/api/logs?limit=400")).json()) logLine(l);
}

// ---------------------------------------------------------------- wiring
function connect() {
  const es = new EventSource("/api/stream");
  es.onmessage = (m) => {
    const msg = JSON.parse(m.data);
    if (msg.type === "status") renderStatus(msg.data);
    else if (msg.type === "job") {
      if (msg.data.status === "running") renderJob(msg.data, []);
      else if (currentJob && currentJob.id === msg.data.id) renderJob(null, []);
    }
    else if (msg.type === "event" && matchesFilter(msg.data)) $("events").prepend(eventItem(msg.data, true));
    else if (msg.type === "log") logLine(msg.data);
    else if (msg.type === "people" && msg.data.rematched) loadEvents(true);
  };
  es.onerror = () => { $("live-dot").classList.remove("on"); };
}

$("run").onsubmit = async (e) => {
  e.preventDefault();
  const res = await fetch("/api/jobs", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ camera: $("run-camera").value, duration: Number($("run-duration").value), client: "frontend" }) });
  if (!res.ok) alertInline((await res.json()).detail || "Request failed");
};
function alertInline(text) { logLine({ ts: new Date().toISOString(), level: "ERROR", logger: "frontend", message: text }); }
$("f-camera").onchange = () => loadEvents(true);
$("f-human").onchange = () => loadEvents(true);
$("f-level").onchange = loadLogs;
$("more").onclick = () => loadEvents(false);
window.addEventListener("resize", spark);

fetch("/api/resources/history").then((r) => r.json()).then((h) => {
  for (const r of h) history.push({ cpu: r.cpu, ram: 100 * r.ram_used_mb / r.ram_total_mb, gpu: r.gpu ? r.gpu.busy : null });
});
loadEvents(true);
loadPeople();
loadLogs();
connect();
