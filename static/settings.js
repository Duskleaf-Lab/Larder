/* Settings page. Renders from GET /api/settings, which describes every
   setting (label, type, limits, help, where its value came from), so adding a
   setting on the server needs no change here. Edits stay local per section
   until that section's Save; the server validates, refuses a stale version,
   and asks for confirmation before anything that deletes videos. */
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtBytes = (b) => {
  if (!b && b !== 0) return "-";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0, n = b;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(n >= 100 || i === 0 ? 0 : 1)} ${u[i]}`;
};
const ago = (t) => {
  const s = Math.max(0, Date.now() / 1000 - t);
  if (s < 90) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} d ago`;
};
const until = (t) => {
  const m = Math.max(0, Math.round((t - Date.now() / 1000) / 60));
  return m >= 60 ? `${Math.floor(m / 60)} h ${m % 60} min` : `${m} min`;
};
const BROWSER_TZ = (() => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone; } catch (_) { return ""; } })();

let P = null;                 // last payload from the server
const dirty = {};             // group -> {key: raw value, or null = back to default}
let errs = {};                // key -> message from the last failed save
const warn = {};              // key -> preview sentence (deletes)
const ai = {};                // url key -> {ok, models, error}
let health = null, caps = null, backfill = null;

function toast(msg) {
  const t = $("toast");
  t.textContent = msg;
  t.classList.remove("hidden");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => t.classList.add("hidden"), 2600);
}

async function call(path, opts = {}) {
  const res = await fetch(path, {
    cache: "no-store", ...opts,
    headers: opts.body ? { "Content-Type": "application/json" } : undefined,
  });
  const data = await res.json().catch(() => ({}));
  return { status: res.status, ok: res.ok, data };
}

/* ------------------------------------------------------------- values -- */
const specs = () => P.groups.flatMap((g) => g.settings.map((s) => ({ ...s, group: g.key })));
const spec = (key) => specs().find((s) => s.key === key);
const isDirty = (s) => dirty[s.group] && Object.prototype.hasOwnProperty.call(dirty[s.group], s.key);
function shown(s) {             // what the control should show right now
  if (!isDirty(s)) return s.value;
  const v = dirty[s.group][s.key];
  return v === null ? s.base : v;
}
const num = (v) => (typeof v === "number" ? String(+v.toFixed(2)) : String(v ?? ""));
/* a "lines" setting is a list on the server and one item per line on the page */
const lines = (v) => (Array.isArray(v) ? v : String(v ?? "").split("\n"))
  .map((x) => x.trim()).filter(Boolean);

function setDirty(key, raw) {
  const s = spec(key);
  dirty[s.group] = dirty[s.group] || {};
  const same = raw !== null && (s.kind === "secret" ? raw === "" && !s.value && s.source !== "saved"
                                 : s.kind === "lines" ? lines(raw).join("\n") === lines(s.value).join("\n")
                                 : String(raw) === String(s.value));
  if (same) delete dirty[s.group][key];
  else dirty[s.group][key] = raw;
  delete errs[key];
  paintFoot(s.group);
  const row = document.querySelector(`[data-row="${key}"]`);
  if (row) row.querySelector(".serr")?.remove();
  if (s.danger) schedulePreview();
}

/* ----------------------------------------------------------- controls -- */
function control(s) {
  const v = shown(s);
  const id = `f-${s.key}`;
  switch (s.kind) {
    case "bool":
      return `<div class="seg" role="group" aria-label="${esc(s.label)}">
        <button type="button" data-k="${s.key}" data-v="1" class="${v ? "on" : ""}">On</button>
        <button type="button" data-k="${s.key}" data-v="0" class="${v ? "" : "on off"}">Off</button></div>`;
    case "choice":
      return `<select id="${id}" data-k="${s.key}">${s.choices.map(([cv, cl]) =>
        `<option value="${esc(cv)}"${String(cv) === String(v) ? " selected" : ""}>${esc(cl)}</option>`).join("")}</select>`;
    case "time":
      return `<input type="time" id="${id}" data-k="${s.key}" value="${esc(v)}">`;
    case "secret":
      return `<input type="password" id="${id}" data-k="${s.key}" autocomplete="off"
        placeholder="${s.value ? "Saved. Type to replace it" : "Not set"}" value="${isDirty(s) && v ? esc(v) : ""}">`;
    case "int": case "float":
      return `<input type="text" inputmode="decimal" class="num" id="${id}" data-k="${s.key}" value="${esc(num(v))}">
        <span class="unit">${esc(s.unit || "")}</span>`;
    case "url":
      return `<input type="text" inputmode="url" id="${id}" data-k="${s.key}" value="${esc(v)}" spellcheck="false" autocapitalize="off">
        <button type="button" class="ghost tiny" data-test="${s.key}">Test</button>`;
    case "model":
      return `<input type="text" id="${id}" data-k="${s.key}" value="${esc(v)}" list="models-${s.of}" spellcheck="false" autocapitalize="off">`;
    case "lines": {
      const text = Array.isArray(v) ? v.join("\n") : String(v ?? "");
      return `<textarea id="${id}" data-k="${s.key}" rows="${Math.min(8, Math.max(3, lines(v).length + 1))}"
        spellcheck="false">${esc(text)}</textarea>`;
    }
    default:   // tz, text
      return `<input type="text" id="${id}" data-k="${s.key}" value="${esc(v)}" spellcheck="false" autocapitalize="off"
        ${s.kind === "tz" ? `list="tzlist"` : ""}>`;
  }
}

function note(s) {
  const bits = [];
  if (s.kind === "url" && ai[s.key]) {
    const a = ai[s.key];
    bits.push(a.ok ? `<div class="sok">Reachable, ${a.models.length} model${a.models.length === 1 ? "" : "s"}.</div>`
                   : `<div class="serr">${esc(a.error)}</div>`);
  }
  if (s.kind === "tz" && BROWSER_TZ && shown(s) !== BROWSER_TZ) {
    bits.push(`<div class="ssrc"><button type="button" class="linkish" data-mytz="1">Use ${esc(BROWSER_TZ)}</button>
      (this device's timezone, same run time)</div>`);
  }
  if (warn[s.key]) bits.push(`<div class="swarn">${esc(warn[s.key])}</div>`);
  if (errs[s.key]) bits.push(`<div class="serr">${esc(errs[s.key])}</div>`);
  if (isDirty(s) && dirty[s.group][s.key] === null) {
    const base = s.kind === "lines" ? (lines(s.base).join(", ") || "nothing") : num(s.base);
    bits.push(`<div class="ssrc">Goes back to ${s.source === "saved" && s.kind !== "secret" ? esc(base) : "the default"} on save.</div>`);
  } else if (s.source === "saved") {
    bits.push(`<div class="ssrc">Changed here. <button type="button" class="linkish" data-reset="${s.key}">Reset</button></div>`);
  } else if (s.source === "env") {
    bits.push(`<div class="ssrc">From the server's environment.</div>`);
  }
  return bits.join("");
}

function row(s) {
  const wide = ["url", "model", "secret", "tz", "lines"].includes(s.kind);
  return `<div class="sr${wide ? " wide" : ""}" data-row="${s.key}">
    <div class="sl"><label for="f-${s.key}">${esc(s.label)}</label>
      ${s.help ? `<div class="shelp">${esc(s.help)}</div>` : ""}
      <div class="snote">${note(s)}</div></div>
    <div class="sc">${control(s)}</div></div>`;
}

/* ----------------------------------------------------------- sections -- */
/* the same words the Learn tab uses: the answer, not "1 in 3 of 2" arithmetic */
function pickRate(share, auto) {
  const per = auto / Math.max(1, share);
  if (per >= 1) {
    const n = Math.round(per);
    return `about ${n} learning pick${n === 1 ? "" : "s"} a night`;
  }
  const every = Math.max(1, share) / auto, lo = Math.floor(every), hi = Math.ceil(every);
  const nights = lo === hi ? (lo === 1 ? "night" : `${lo} nights`)
    : lo === 1 ? "night or two" : `${lo} or ${hi} nights`;
  return `about 1 learning pick every ${nights}`;
}

function summary(g) {
  const i = P.info;
  if (g.key === "library") {
    const cap = spec("library_max_gb").value;
    return `<b>${fmtBytes(i.library_bytes)}</b> of ${num(cap)} GB, ${fmtBytes(i.disk_free)} free`;
  }
  if (g.key === "downloads") return i.running ? `<b>${i.running}</b> running now` : "nothing running";
  if (g.key === "reco") return i.next_run ? `next run in <b>${until(i.next_run)}</b>` : "off";
  if (g.key === "ai" && health) {
    const c = health.find((h) => h.name === "AI chat");
    return c ? (c.ok === "off" ? "not set up" : c.ok ? "reachable" : c.ok === null ? "checking" : `<b style="color:var(--err)">not reachable</b>`) : "";
  }
  if (g.key === "learn") {
    if (!spec("learn_enabled").value) return "off";
    const auto = spec("reco_auto_picks").value;
    return auto ? `<b>${esc(pickRate(spec("learn_share").value, auto))}</b>`
                : "offers only, auto-downloads are 0";
  }
  if (g.key === "captions" && caps) {
    return `<b>${caps.with_captions}</b> with captions${caps.remaining ? `, ${caps.remaining} left to merge` : ""}`;
  }
  return "";
}

function captionActions() {
  const b = backfill || {};
  const bf = b.running ? `Fetching: ${b.done || 0} of ${b.total || 0} done`
    : b.rate_limited ? "Stopped: YouTube is rate limiting, it retries later"
    : "Looks up captions for videos that have none.";
  const m = caps || {};
  const mg = m.paused ? "Paused" : m.running ? `Merging: ${esc(m.current || "")}`
    : m.waiting ? "Waiting while you watch" : m.remaining ? `${m.remaining} waiting` : "Up to date";
  return `
    <div class="sr"><div class="sl"><span class="lab">Missing captions</span><div class="shelp">${esc(bf)}</div></div>
      <div class="sc"><button type="button" class="ghost tiny" data-act="${b.running ? "bf-stop" : "bf-run"}">${b.running ? "Stop" : "Fetch now"}</button></div></div>
    <div class="sr"><div class="sl"><span class="lab">Merging into files</span><div class="shelp">${mg}</div></div>
      <div class="sc"><button type="button" class="ghost tiny" data-act="${m.paused ? "mg-resume" : "mg-pause"}">${m.paused ? "Resume" : "Pause"}</button></div></div>`;
}

function group(g) {
  return `<section class="sgroup" id="g-${g.key}" data-group="${g.key}">
    <div class="shead"><h2>${esc(g.title)}</h2><span class="ssum">${summary(g)}</span></div>
    ${g.settings.map(row).join("")}
    ${g.key === "captions" ? captionActions() : ""}
    <div class="sfoot hidden" data-foot="${g.key}">
      <span class="sdirty"></span>
      <button type="button" class="ghost" data-discard="${g.key}">Discard</button>
      <button type="button" data-save="${g.key}">Save</button></div>
  </section>`;
}

function healthSection() {
  const rows = (health || []).map((c) => `<div class="hl">
      <span class="dot ${c.ok === "off" ? "off" : c.ok ? "ok" : c.ok === null ? "wait" : "bad"}"></span>
      <div class="hn">${esc(c.name)}${c.hint ? `<small class="bad">${esc(c.hint)}</small>` : ""}</div>
      <div class="hv">${esc(c.detail)}</div></div>`).join("");
  return `<section class="sgroup" id="sec-health">
    <div class="shead"><h2>Health</h2><span class="ssum">
      <button type="button" class="linkish" data-act="health">Check again</button></span></div>
    ${rows || `<p class="empty">Checking...</p>`}</section>`;
}

function storageSection() {
  const i = P.info;
  const bk = (i.backups || []).slice(0, 7).map((b) => `<div class="hl">
      <div class="hn">${b.name.startsWith("auto") ? "Daily" : "Manual"} backup<small>${new Date(b.at * 1000).toLocaleString()}</small></div>
      <div class="hv blist">${fmtBytes(b.bytes)} · <a href="/api/admin/backups/${encodeURIComponent(b.name)}" download>Download</a></div></div>`).join("");
  return `<section class="sgroup" id="sec-storage">
    <div class="shead"><h2>Storage &amp; backup</h2><span class="ssum">${i.library_count} videos</span></div>
    <div class="hl"><div class="hn">Videos folder<small class="mono">${esc(i.downloads_dir)}</small></div>
      <div class="hv">${fmtBytes(i.library_bytes)}</div></div>
    <div class="hl"><div class="hn">Disk<small>Shared with everything else on this server</small></div>
      <div class="hv">${fmtBytes(i.disk_free)} free of ${fmtBytes(i.disk_total)}</div></div>
    <div class="hl"><div class="hn">Database<small class="mono">${esc(i.db_path)}</small>
      <small>Ratings, series, playlists, preferences, and what the recommender learned. Videos can be downloaded again; this cannot.</small></div>
      <div class="hv">${fmtBytes(i.db_bytes)}</div></div>
    ${bk || `<div class="hl"><div class="hn">No backups yet<small>The first daily one runs a minute after start.</small></div></div>`}
    <div class="acts"><button type="button" class="ghost" data-act="backup">Back up now</button></div>
    <div class="shelp" style="margin-top:8px">One automatic backup a day, the last 7 kept. To restore: stop the app, copy a backup over the database file, start it again.</div>
  </section>`;
}

function accountSection() {
  return `<section class="sgroup" id="sec-account">
    <div class="shead"><h2>Admin</h2></div>
    <div class="sr"><div class="sl"><span class="lab">Signed in on this device</span>
      <div class="shelp">${window.ytdlAuth && !ytdlAuth.reads()
        ? "Watching needs no password. Downloads, deletes, ratings and settings do."
        : "Everything needs this password: watching, downloads and settings. Sessions last 180 days."}</div></div>
      <div class="sc"><button type="button" class="ghost tiny" data-act="logout">Sign out</button></div></div>
    <div class="sr wide"><div class="sl"><span class="lab">Change password</span>
      <div class="shelp">Signs out every other device.</div></div>
      <form class="pwform" id="pwform" autocomplete="on">
        <input type="text" name="username" value="admin" autocomplete="username" hidden>
        <input type="password" id="pw-cur" autocomplete="current-password" placeholder="Current password" required>
        <input type="password" id="pw-new" autocomplete="new-password" placeholder="New password, 10+ characters" required>
        <input type="password" id="pw-new2" autocomplete="new-password" placeholder="New password again" required>
        <div class="serr hidden" id="pw-err"></div>
        <div class="acts" style="padding:0"><button type="submit">Change password</button>
          <button type="button" class="ghost" data-act="logout-all">Sign out everywhere</button></div>
      </form></div>
  </section>`;
}

function logSection() {
  const rows = (P.log || []).map((e) => `<div class="logrow">
      <div class="lt">${esc(e.label)} <i>${esc(e.old)} &rarr;</i> ${esc(e.new)}</div>
      <div class="lw">${ago(e.at)}</div></div>`).join("");
  return `<section class="sgroup" id="sec-log">
    <div class="shead"><h2>Recent changes</h2></div>
    ${rows || `<p class="empty">Nothing changed here yet.</p>`}</section>`;
}

function render() {
  const keep = document.activeElement?.id;
  $("root").innerHTML = P.groups.map(group).join("") + healthSection() + storageSection()
    + accountSection() + logSection()
    + `<datalist id="tzlist">${tzs().map((z) => `<option value="${esc(z)}">`).join("")}</datalist>`
    + Object.entries(ai).map(([k, a]) => `<datalist id="models-${k}">${(a.models || [])
        .map((m) => `<option value="${esc(m)}">`).join("")}</datalist>`).join("");
  P.groups.forEach((g) => paintFoot(g.key));
  if (keep && $(keep)) $(keep).focus();
  paintHeader();
}

function tzs() {
  try { return Intl.supportedValuesOf("timeZone"); } catch (_) { return [BROWSER_TZ, "UTC"].filter(Boolean); }
}

function paintFoot(g) {
  const foot = document.querySelector(`[data-foot="${g}"]`);
  if (!foot) return;
  const n = Object.keys(dirty[g] || {}).length;
  foot.classList.toggle("hidden", !n);
  foot.querySelector(".sdirty").textContent = `${n} unsaved change${n === 1 ? "" : "s"}`;
}

function paintHeader() {
  if (!health) return;
  const bad = health.filter((c) => c.ok === false).length;
  $("hstat").textContent = bad ? `${bad} problem${bad === 1 ? "" : "s"}, see Health` : "everything is working";
  $("hstat").style.color = bad ? "var(--err)" : "";
}

function repaintRow(key) {          // notes only; never rebuild an input mid-typing
  const s = spec(key);
  const r = document.querySelector(`[data-row="${key}"] .snote`);
  if (r && s) r.innerHTML = note(s);
}

/* ------------------------------------------------------------ preview -- */
let pvTimer = null;
function schedulePreview() {
  clearTimeout(pvTimer);
  pvTimer = setTimeout(async () => {
    const cap = shown(spec("library_max_gb")), floor = shown(spec("min_free_gb"));
    delete warn.library_max_gb; delete warn.min_free_gb;
    if (Number(cap) < spec("library_max_gb").value || Number(floor) > spec("min_free_gb").value) {
      const r = await call("/api/settings/preview", { method: "POST",
        body: JSON.stringify({ library_max_gb: cap, min_free_gb: floor }) });
      if (r.ok) {
        const key = Number(cap) < spec("library_max_gb").value ? "library_max_gb" : "min_free_gb";
        warn[key] = previewText(r.data);
      }
    }
    repaintRow("library_max_gb"); repaintRow("min_free_gb");
  }, 350);
}
function previewText(pv) {
  if (!pv.feasible) return "No amount of removing videos reaches this; new downloads would stop until there is space.";
  if (!pv.remove.length) return "";
  const names = pv.remove.slice(0, 3).map((r) => r.title).join(", ");
  const more = pv.remove.length > 3 ? ` and ${pv.remove.length - 3} more` : "";
  return `Saving removes ${pv.remove.length} video${pv.remove.length === 1 ? "" : "s"} (${fmtBytes(pv.bytes)}): ${names}${more}.`;
}

/* --------------------------------------------------------------- save -- */
function payloadFor(g) {
  const out = {};
  for (const [k, raw] of Object.entries(dirty[g] || {})) {
    const s = spec(k);
    out[k] = raw === null ? null
      : (s.kind === "int" || s.kind === "float") && raw !== "" && !isNaN(Number(raw)) ? Number(raw)
      : s.kind === "choice" ? (isNaN(Number(raw)) ? raw : Number(raw))
      : s.kind === "lines" ? lines(raw)
      : raw;
  }
  return out;
}

async function save(g, confirmed = false) {
  const btn = document.querySelector(`[data-save="${g}"]`);
  if (btn) btn.disabled = true;
  try {
    const r = await call("/api/settings", { method: "PUT",
      body: JSON.stringify({ version: P.version, values: payloadFor(g), confirm: confirmed }) });
    if (r.ok) {
      P = r.data; dirty[g] = {}; errs = {};
      delete warn.library_max_gb; delete warn.min_free_gb;
      render(); toast("Saved");
      return;
    }
    if (r.status === 409 && r.data.needs_confirm) {
      const pv = r.data.preview;
      const msg = pv.feasible
        ? `${previewText(pv)}\n\nThis cannot be undone (they can be downloaded again).`
        : previewText(pv);
      if (confirm(msg)) return save(g, true);
      return;
    }
    if (r.status === 409 && r.data.conflict) {
      P = r.data.current;
      for (const k of Object.keys(dirty)) dirty[k] = {};
      render(); toast("Changed on another device. Showing the new values.");
      return;
    }
    if (r.status === 422 && r.data.errors) {
      errs = r.data.errors; render(); toast("Some values need fixing");
      return;
    }
    if (r.status === 401) { toast("Sign in, then save again"); return; }
    toast(r.data.detail || `Save failed (${r.status})`);
  } catch (_) {
    toast("Could not reach the server");
  } finally {
    if (btn) btn.disabled = false;
  }
}

/* ------------------------------------------------------------- events -- */
document.addEventListener("input", (e) => {
  const k = e.target.dataset?.k;
  if (!k || e.target.tagName === "SELECT") return;
  setDirty(k, e.target.value);
});
document.addEventListener("change", (e) => {
  const k = e.target.dataset?.k;
  if (k && e.target.tagName === "SELECT") setDirty(k, e.target.value);
});
document.addEventListener("click", async (e) => {
  const t = e.target.closest("button, a");
  if (!t) return;
  const d = t.dataset;
  if (d.k && d.v !== undefined) {                       // on/off
    setDirty(d.k, d.v === "1");
    const seg = t.parentElement;
    seg.querySelectorAll("button").forEach((b) => b.classList.remove("on", "off"));
    t.classList.add("on");
    if (d.v === "0") t.classList.add("off");
  } else if (d.reset) {
    setDirty(d.reset, null); render();
  } else if (d.discard) {
    dirty[d.discard] = {}; errs = {};
    delete warn.library_max_gb; delete warn.min_free_gb;
    render();
  } else if (d.save) {
    save(d.save);
  } else if (d.test) {
    await testAi(d.test, true);
  } else if (d.mytz) {
    useMyTz();
  } else if (d.act) {
    await act(d.act, t);
  }
});
window.addEventListener("beforeunload", (e) => {
  if (Object.values(dirty).some((g) => Object.keys(g).length)) { e.preventDefault(); e.returnValue = ""; }
});
document.addEventListener("submit", async (e) => {
  if (e.target.id !== "pwform") return;
  e.preventDefault();
  const err = $("pw-err");
  const fail = (m) => { err.textContent = m; err.classList.remove("hidden"); };
  err.classList.add("hidden");
  const cur = $("pw-cur").value, nw = $("pw-new").value;
  if (nw.length < 10) return fail("Use at least 10 characters.");
  if (nw !== $("pw-new2").value) return fail("The two new passwords differ.");
  const r = await call("/api/auth/password", { method: "POST", body: JSON.stringify({ current: cur, new: nw }) });
  if (!r.ok) return fail(r.data.detail || `failed (${r.status})`);
  e.target.reset(); toast("Password changed. Other devices are signed out.");
});

function useMyTz() {
  const tzS = spec("reco_tz"), tS = spec("reco_time");
  // keep the same moment: show the next run in this device's timezone
  if (!isDirty(tzS) && !isDirty(tS) && P.info.next_run) {
    const hm = new Intl.DateTimeFormat("en-GB", { timeZone: BROWSER_TZ, hour: "2-digit",
      minute: "2-digit", hourCycle: "h23" }).format(new Date(P.info.next_run * 1000));
    setDirty("reco_time", hm);
  }
  setDirty("reco_tz", BROWSER_TZ);
  render();
}

async function testAi(key, explicit) {
  const s = spec(key);
  const url = String(shown(s) || "");
  const keyS = spec("api_key");
  const typedKey = isDirty(keyS) && dirty[keyS.group].api_key ? dirty[keyS.group].api_key : undefined;
  if (explicit) { ai[key] = { ok: false, error: "Testing..." }; repaintRow(key); }
  const r = await call("/api/settings/test-ai", { method: "POST", body: JSON.stringify({ url, api_key: typedKey }) });
  ai[key] = r.ok ? r.data : { ok: false, error: r.data.detail || `failed (${r.status})` };
  if (!ai[key].models) ai[key].models = [];
  // refresh the model suggestions without rebuilding inputs
  let dl = $(`models-${key}`);
  if (!dl) { dl = document.createElement("datalist"); dl.id = `models-${key}`; $("root").appendChild(dl); }
  dl.innerHTML = ai[key].models.map((m) => `<option value="${esc(m)}">`).join("");
  repaintRow(key);
  for (const m of specs().filter((x) => x.kind === "model" && x.of === key)) {
    if (ai[key].ok && shown(m) && !ai[key].models.includes(shown(m))) {
      warn[m.key] = `${shown(m)} is not on that server. It has: ${ai[key].models.slice(0, 6).join(", ")}`;
    } else delete warn[m.key];
    repaintRow(m.key);
  }
}

async function act(name, btn) {
  btn.disabled = true;
  try {
    if (name === "health") { await loadHealth(true); }
    else if (name === "backup") {
      const r = await call("/api/admin/backup", { method: "POST" });
      if (r.ok) { P.info.backups = r.data.backups; render(); toast("Backed up"); }
    } else if (name === "bf-run") { await call("/api/subs/backfill", { method: "POST" }); await loadCaptions(); }
    else if (name === "bf-stop") { await call("/api/subs/backfill/stop", { method: "POST" }); await loadCaptions(); }
    else if (name === "mg-pause") { await call("/api/subs/embed/pause", { method: "POST" }); await loadCaptions(); }
    else if (name === "mg-resume") { await call("/api/subs/embed/resume", { method: "POST" }); await loadCaptions(); }
    else if (name === "logout" || name === "logout-all") {
      if (!confirm(name === "logout-all"
        ? "Sign out every device, this one included? Videos saved on this device for offline are removed too."
        : "Sign out? Videos saved on this device for offline are removed too.")) return;
      await ytdlAuth.signOut(name === "logout-all");
      location.href = "/";
    }
  } finally {
    btn.disabled = false;
  }
}

/* --------------------------------------------------------------- load -- */
async function loadHealth(fresh) {
  const r = await call(`/api/health${fresh ? "?fresh=1" : ""}`);
  if (!r.ok) return;
  health = r.data.checks;
  const sec = $("sec-health");
  if (sec) sec.outerHTML = healthSection();
  const sum = document.querySelector('[data-group="ai"] .ssum');
  if (sum) sum.innerHTML = summary({ key: "ai" });
  paintHeader();
  if (health.some((c) => c.ok === null)) setTimeout(() => loadHealth(false), 8000);
}

async function loadCaptions() {
  const [a, b] = await Promise.all([call("/api/subs/embed"), call("/api/subs/backfill")]);
  if (a.ok) caps = a.data;
  if (b.ok) backfill = b.data;
  if (P) render();
}

let loading = null;
function load() {             // sign-in can fire twice (the event and the gate), load once
  loading = loading || doLoad().finally(() => { loading = null; });
  return loading;
}
async function doLoad() {
  const r = await call("/api/settings");
  if (r.status === 401) {
    $("root").innerHTML = `<p class="empty">Sign in to see the settings.</p>
      <div class="acts"><button type="button" id="signin">Sign in</button></div>`;
    $("signin").addEventListener("click", async () => { if (await ytdlAuth.gate(true)) load(); });
    return;
  }
  if (!r.ok) { $("root").innerHTML = `<p class="err">Could not load settings (${r.status}).</p>`; return; }
  const first = !P;
  P = r.data;
  render();
  if (first && location.hash) document.getElementById("g-" + location.hash.slice(1))?.scrollIntoView();
  loadHealth(false);
  loadCaptions();
  for (const s of specs().filter((x) => x.kind === "url")) testAi(s.key, false);
}

document.addEventListener("ytdl:signedin", load);
ytdlAuth.gate(true).then(load);
setInterval(() => { if (P) { const s = document.querySelector('[data-group="reco"] .ssum'); if (s) s.innerHTML = summary({ key: "reco" }); } }, 60000);
