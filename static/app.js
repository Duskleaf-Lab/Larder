const $ = (id) => document.getElementById(id);
let probed = null;
let DEFAULTS = { max_height: 0, audio_kbps: 192 };   // house defaults, from Settings via /api/stats

/* ---------------------------------------------------------- formatting -- */
const fmtBytes = (b) => {
  if (!b && b !== 0) return "-";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0, n = b;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(n >= 100 || i === 0 ? 0 : 1)} ${u[i]}`;
};
const fmtDur = (s) => {
  if (!s && s !== 0) return "";
  s = Math.round(s);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}`
           : `${m}:${String(sec).padStart(2, "0")}`;
};
const fmtEta = (s) => (s || s === 0) ? `${fmtDur(s)} left` : "";
const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const LANG_NAMES = { en: "English", ar: "Arabic", de: "German", es: "Spanish", fr: "French",
  it: "Italian", pt: "Portuguese", nl: "Dutch", ru: "Russian", tr: "Turkish", ja: "Japanese",
  ko: "Korean", zh: "Chinese", hi: "Hindi", id: "Indonesian", pl: "Polish", uk: "Ukrainian" };
// only http(s) URLs may become a src/href; anything else is dropped
const safeUrl = (u) => /^https?:\/\//i.test(String(u || "")) ? esc(u) : "";

async function api(path, opts) {
  const res = await fetch(path, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `request failed (${res.status})`);
  return data;
}
function on(id, ev, fn) {
  const el = $(id);
  if (el) el.addEventListener(ev, fn);
  else console.warn(`larder: element #${id} is missing, skipping handler`);
}

/* --------------------------------------------------------------- probe -- */
async function doProbe(url) {
  $("probe-err").classList.add("hidden");
  $("probe").disabled = true;
  $("probe").textContent = "Probing";
  try {
    probed = await api("/api/probe", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    });
    renderProbe();
  } catch (e) {
    $("probe-err").textContent = e.message;
    $("probe-err").classList.remove("hidden");
    $("result").classList.add("hidden");
  } finally {
    $("probe").disabled = false;
    $("probe").textContent = "Probe";
  }
}

function renderProbe() {
  const p = probed;
  $("result").classList.remove("hidden");
  $("result-kind").textContent = p.kind === "playlist" ? "Playlist" : "Video";
  $("r-title").textContent = p.title;

  if (p.thumbnail) {
    $("r-thumb").src = p.thumbnail;
    $("r-thumb").classList.remove("hidden");
  } else {
    $("r-thumb").classList.add("hidden");
  }
  $("single-wrap").classList.toggle("hidden", !p.single_video_url);

  if (p.kind === "playlist") {
    $("r-sub").textContent = `${p.count} items${p.truncated ? " (list truncated)" : ""}`;
    $("entries-wrap").classList.remove("hidden");
    $("entries").innerHTML = p.entries.map((e, i) => `
      <label class="entry">
        <input type="checkbox" data-i="${i}" checked>
        <span>${esc(e.title)}</span>
        <span class="d">${fmtDur(e.duration)}</span>
      </label>`).join("");
    $("entries").querySelectorAll("input").forEach(
      (c) => c.addEventListener("change", updateCount));
  } else {
    const bits = [p.uploader, fmtDur(p.duration)].filter(Boolean);
    $("r-sub").textContent = (p.is_live ? "\u{1F534} LIVE now  |  " : "") + bits.join("  |  ");
    $("entries-wrap").classList.add("hidden");
  }
  const live = p.kind === "video" && !!p.is_live;
  $("mode").parentElement.classList.toggle("hidden", live);
  if (live) $("mode").value = "video";
  $("fs-wrap").classList.toggle("hidden", !live);
  if (live) {
    const yt = /youtu\.?be/.test(p.url || "");
    const possible = yt || !!p.from_start_url;
    $("from-start").checked = false;
    $("from-start").disabled = !possible;
    $("fs-label").textContent = possible
      ? "Record from the beginning of the stream"
      : "From-the-beginning not available: this channel keeps no VOD of the current stream";
  }

  const likeBtn = $("like-only");
  likeBtn.classList.toggle("hidden", p.kind !== "video");
  likeBtn.disabled = false;
  likeBtn.innerHTML = "&#128077; Seen it, more like this";

  const heights = p.heights && p.heights.length
    ? p.heights : [1080, 720, 480, 360];
  $("res").innerHTML = `<option value="">Best available</option>` +
    heights.filter((h) => h <= 1080)
      .map((h) => `<option value="${h}">${h}p or lower</option>`).join("");
  // preselect the house default: the tallest offered height that fits under it
  const fit = heights.filter((h) => DEFAULTS.max_height && h <= DEFAULTS.max_height);
  $("res").value = fit.length ? String(Math.max(...fit)) : "";
  $("rate").value = String(DEFAULTS.audio_kbps);

  updateCount();
  updateHint();
  if (live) {
    $("add").textContent = "\u23FA Record stream";
    $("fmt-hint").textContent =
      "Records from this moment until the stream ends, you press Stop & keep, " +
      "or it hits the safety cap. Saved as mp4.";
  }
}

function selectedEntries() {
  if (!probed) return [];
  if (probed.kind !== "playlist") {
    return [{ url: probed.url, title: probed.title,
              thumbnail: probed.thumbnail, duration: probed.duration }];
  }
  return [...$("entries").querySelectorAll("input:checked")]
    .map((c) => probed.entries[+c.dataset.i]);
}

function updateCount() {
  const n = selectedEntries().length;
  if (probed && probed.kind === "playlist") {
    $("sel-count").textContent = `${n} of ${probed.entries.length} selected`;
  }
  $("add").textContent = n > 1 ? `Add ${n} to queue` : "Add to queue";
  $("add").disabled = n === 0;
}

function updateHint() {
  const audio = $("mode").value === "mp3";
  $("res-field").classList.toggle("hidden", audio);
  $("rate-field").classList.toggle("hidden", !audio);
  $("fmt-hint").textContent = audio
    ? `Re-encoded to mp3 at ${$("rate").value} kbps. YouTube only serves Opus and AAC, ` +
      `so mp3 always costs a re-encode.`
    : "H.264 video with AAC audio in an .mp4. The one combination phones decode " +
      "in hardware, so it will not stutter. YouTube caps H.264 at 1080p.";
}

function profile() {
  const embed_metadata = $("meta").checked;
  if ($("mode").value === "mp3") {
    return { mode: "audio", audio_quality: +$("rate").value, embed_metadata };
  }
  const prof = {
    mode: "video",
    max_height: $("res").value ? +$("res").value : null,
    embed_metadata,
  };
  if (probed && probed.kind === "video" && probed.is_live) {
    prof.live = true;
    if ($("from-start").checked) prof.from_start = true;
  }
  return prof;
}

/* ---------------------------------------------------------------- jobs -- */
const jobs = new Map();
const flt = { q: "", chan: "", sort: "new", cat: "", audio: false, series: "", device: false };
let playing = null;

const ACTIVE = ["queued", "running", "processing"];

function rateButtons(j, big = false) {
  const r = j.rating || 0;
  const cls = big ? "rate big" : "rate";
  return `
    <button class="${cls} ${r === 1 ? "on" : ""}" data-rate="${j.id}:1"
      title="more like this">&#128077;</button>
    <button class="${cls} down ${r === -1 ? "on" : ""}" data-rate="${j.id}:-1"
      title="less like this">&#128078;</button>`;
}

/* Where a copy already lives. Inline SVG, not emoji: emoji glyphs depend on the
   device's fonts and rendered as empty boxes in a font-less browser. */
const ICON_PHONE = `<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="6.5" y="2" width="11" height="20" rx="2.5" fill="none" stroke="currentColor" stroke-width="2.2"/><circle cx="12" cy="18" r="1.3" fill="currentColor"/></svg>`;
const ICON_DEVICE = `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M19 9h-4V3H9v6H5l7 7 7-7zM5 18v2h14v-2H5z" fill="currentColor"/></svg>`;
const onDevice = (id) => !!(typeof registry !== "undefined" && registry[id]);
const ICON_PC = `<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="4" width="18" height="12" rx="1.5" fill="none" stroke="currentColor" stroke-width="2.2"/><path d="M1.5 20h21" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/></svg>`;
function savedBadges(j, cls) {
  const out = [];
  if (j.saved_phone) out.push(`<span class="svd" title="saved to your phone">${ICON_PHONE}</span>`);
  if (j.saved_pc) out.push(`<span class="svd" title="saved to your PC">${ICON_PC}</span>`);
  if (onDevice(j.id)) out.push(`<span class="svd" title="on this device, plays offline">${ICON_DEVICE}</span>`);
  return out.length ? `<span class="${cls || "svdwrap"}">${out.join("")}</span>` : "";
}

function vcard(j) {
  return `<div class="vcard" data-play="${j.id}" tabindex="0" role="button" aria-label="Play ${esc(j.title)}">
    <div class="vthumb">
      <img loading="lazy" src="/api/jobs/${j.id}/thumb" alt="" onerror="this.remove()">
      ${j.duration ? `<span class="dur">${fmtDur(j.duration)}</span>` : ""}
      ${j.source === "auto" ? `<span class="autotag">auto</span>` : ""}
      ${savedBadges(j)}
      ${j.subs ? `<span class="cctag">CC</span>` : ""}
      <span class="playhint">&#9654;</span>
    </div>
    <div class="vbody">
      <div class="vtitle" title="${esc(j.title)}">${esc(j.title)}</div>
      <div class="vsub">${esc(j.channel_name || "")}</div>
      ${j.note ? `<div class="vwhy">${esc(j.note)}</div>` : ""}
      <div class="vrow">
        <span class="vmeta">${fmtBytes(j.filesize)}${j.delivered_count ? ` &middot; ${j.delivered_count}x` : ""}</span>
        <span class="vacts">
          ${j.video_id ? rateButtons(j) : ""}
          ${OFFLINE_OK ? `<button class="mini${onDevice(j.id) ? " on" : ""}" data-dev="${j.id}" title="${onDevice(j.id) ? "on this device - tap to remove" : "save to this device"}">${ICON_DEVICE}</button>` : ""}
          <button class="mini dlmenu" data-id="${j.id}" data-subs="${j.subs ? 1 : 0}" title="download">&#8681;</button>
          <button class="mini" data-del="${j.id}" title="remove from library">&#10005;</button>
        </span>
      </div>
    </div>
  </div>`;
}

function qcard(j) {
  const live = !!(j.profile && j.profile.live);
  const pct = j.percent || 0;
  const sub = [];
  if (j.stage) sub.push(esc(j.stage));
  if (j.speed) sub.push(`${fmtBytes(j.speed)}/s`);
  if (j.eta) sub.push(fmtEta(j.eta));
  if (j.total) sub.push(`${fmtBytes(j.downloaded)} / ${fmtBytes(j.total)}`);
  else if (live && j.downloaded) sub.push(`${fmtBytes(j.downloaded)} captured`);
  return `<div class="qcard" data-yt="${esc(j.url)}" title="open on YouTube to see if it is worth it">
    <div class="qthumb"><img loading="lazy" src="/api/jobs/${j.id}/thumb" alt="" onerror="this.remove()"></div>
    <div class="qmain">
      <div class="qhead">
        <span class="qname">${esc(j.title)} <span class="ytlink">&#8599;</span></span>
        ${live ? `<span class="badge b-live">&#9210; rec</span>` : ""}
        ${j.source === "auto" ? `<span class="badge b-queued">auto</span>` : ""}
        ${j.lane === "learn" ? `<span class="badge b-learn">learn</span>` : ""}
        <span class="badge b-${j.status}">${j.status}</span>
      </div>
      ${j.source === "auto" && j.note ? `<div class="qwhy">${esc(j.note)}</div>` : ""}
      ${live ? `<div class="bar live"><i></i></div>`
             : `<div class="bar"><i style="width:${pct}%"></i></div>`}
      <div class="qsub">${sub.join("<span>&middot;</span>") || "&nbsp;"}</div>
      <div class="qacts">${live && j.status !== "queued"
        ? `<button class="tiny" data-stop="${j.id}">Stop &amp; keep</button>
           <button class="danger tiny" data-cancel="${j.id}">Discard</button>`
        : `<button class="ghost tiny" data-cancel="${j.id}">Cancel</button>`}</div>
    </div>
  </div>`;
}

function shortReason(j) {
  let r = (j.error || "").replace(/^ERROR:\s*(unable to download video data:|could not send http request:|unable to extract|unable to download)\s*/i, "");
  if (j.status === "evicted" && !r) r = "removed to make room";
  return (r || j.status).slice(0, 160);
}
function groupKey(j) {
  if (j.status === "evicted") return "evicted";
  const r = shortReason(j);
  const m = r.match(/HTTP (?:status )?error (\d{3})/i) || r.match(/^(\d{3}):\s*(Forbidden|Not Found|Unauthorized|Too Many Requests)/i);
  if (m) return "http-" + m[1];
  if (/Sign in to confirm/i.test(r)) return "signin";
  return "txt-" + r.slice(0, 60);
}
function groupLabel(key, items) {
  if (key === "evicted") return "removed to make room";
  const m = key.match(/^http-(\d{3})$/);
  if (m) {
    const names = { "401": "sign-in required", "403": "blocked by the site", "404": "not found", "429": "rate limited" };
    return `HTTP ${m[1]}${names[m[1]] ? " \u2014 " + names[m[1]] : ""}`;
  }
  if (key === "signin") return "sign-in wall";
  return shortReason(items[0]);
}
function orow(j) {
  // The failure reason used to sit in a flex-shrink:0 span: up to 60 characters
  // of "ERROR: unable to download video data: HTTP..." that could never shrink,
  // which on its own dragged the whole page to 579px on a 412px phone. Stacked
  // now, and the reason is allowed to wrap.
  const why = shortReason(j);
  return `<div class="orow">
    <div class="otop">
      <span class="badge b-${j.status}">${j.status}</span>
      <span class="t" title="${esc(j.title)}">${esc(j.title)}</span>
    </div>
    <div class="owhy" title="${esc(j.error || "")}">${esc(why)}</div>
    <div class="oacts">
      ${j.can_requeue ? `<button class="mini go" data-requeue="${j.id}">Retry</button>` : ""}
      <button class="mini" data-del="${j.id}">Remove</button>
    </div>
  </div>`;
}

function applyFilter(list) {
  let out = list;
  if (flt.q) {
    const q = flt.q.toLowerCase();
    out = out.filter((j) => (j.title || "").toLowerCase().includes(q) ||
                            (j.channel_name || "").toLowerCase().includes(q));
  }
  if (flt.chan) out = out.filter((j) => (j.channel_name || "") === flt.chan);
  if (flt.cat) out = out.filter((j) => (j.category || "") === flt.cat);
  // "audio only" is a separate axis from genre on purpose: a video essay and a
  // gameplay clip can both be gaming, but only one survives the screen being off.
  if (flt.audio) out = out.filter((j) => !!j.listenable);
  if (flt.device) out = out.filter((j) => onDevice(j.id));
  const sc = seriesCounts();
  out = out.filter((j) => !inShow(j, sc));
  const keys = {
    new: (j) => -(j.finished_at || j.created_at || 0),
    fetched: (j) => -(j.delivered_count || 0),
    size: (j) => -(j.filesize || 0),
    channel: (j) => (j.channel_name || "￿").toLowerCase(),
  };
  const k = keys[flt.sort] || keys.new;
  return out.slice().sort((a, b) => (k(a) < k(b) ? -1 : k(a) > k(b) ? 1 : 0));
}

function rebuildChannels(list) {
  const sel = $("chan");
  const current = sel.value;
  const names = [...new Set(list.map((j) => j.channel_name).filter(Boolean))].sort();
  sel.innerHTML = `<option value="">All channels</option>` +
    names.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`).join("");
  if (names.includes(current)) sel.value = current;
}

function render() {
  const all = [...jobs.values()].sort((a, b) => b.created_at - a.created_at);
  const active = all.filter((j) => ACTIVE.includes(j.status));
  const lib = all.filter((j) => j.status === "done");
  // Watch is video only. Music used to be a filter laid on top of this list, so
  // every mp3 showed up in both tabs; now it lives on the Music tab and nowhere else.
  // learning items live on Learn, the same way music lives on Music
  const vids = lib.filter((j) => !isMusic(j) && !isLearnItem(j));
  const rest = all.filter((j) => !ACTIVE.includes(j.status) && j.status !== "done");

  $("active").innerHTML = active.length
    ? active.map(qcard).join("") : `<div class="empty">Nothing running.</div>`;

  rebuildChannels(vids);
  renderChips(vids.filter((j) => !inShow(j, seriesCounts())));
  const sc2 = seriesCounts(), hidden = vids.filter((j) => inShow(j, sc2)).length;
  const sl = $("series-link");
  if (sl) {
    const shows = new Set(vids.filter((j) => inShow(j, sc2)).map((j) => j.series)).size;
    const lv = lib.filter((j) => !isMusic(j) && isLearnItem(j));
    const cparts = lv.filter(inCourse), lp = lv.length - cparts.length;
    const lbits = [];
    if (cparts.length) lbits.push(`Course ${cparts.filter((j) => j.completed).length}/${cparts.length} done`);
    if (lp) lbits.push(`${lp} pick${lp === 1 ? "" : "s"}`);
    const parts = [];
    if (hidden) parts.push(`${hidden} clips from ${shows} show${shows === 1 ? "" : "s"} are grouped in the <b>Shows</b> panel above`);
    if (lbits.length) parts.push(`${lbits.join(" \u00b7 ")} in <a href="#" data-goto="learn">Learn &rarr;</a>`);
    sl.innerHTML = parts.join(" &middot; ");
    sl.classList.toggle("hidden", !parts.length);
  }
  if (tab === "music") renderMusic();
  if (tab === "learn") renderLearn();
  if (tab === "watch") renderShows();
  const running = [...jobs.values()].filter((j) =>
    j.status === "running" || j.status === "queued").length;
  const dot = $("qdot");
  if (dot) { dot.textContent = running || ""; dot.classList.toggle("hidden", !running); }
  const shown = applyFilter(vids);
  $("grid").innerHTML = shown.length
    ? shown.map(vcard).join("")
    : `<div class="empty">${vids.length ? "Nothing matches the filter." : "Nothing saved yet."}</div>`;

  if (rest.length) {
    const groups = new Map();
    for (const j of rest) {
      const k = groupKey(j);
      if (!groups.has(k)) groups.set(k, []);
      groups.get(k).push(j);
    }
    let body = "";
    for (const [k, items] of [...groups.entries()].sort((a, b) => b[1].length - a[1].length)) {
      if (items.length === 1) { body += orow(items[0]); continue; }
      const label = groupLabel(k, items);
      const ids = items.map((j) => j.id).join(",");
      const verb = k === "evicted" ? "Re-download" : "Retry";
      const st = new Set(items.map((j) => j.status)).size === 1 ? items[0].status : "error";
      body += `<div class="ogroup">
        <div class="oghead">
          <span class="badge b-${st}">${st}</span>
          <span class="oglabel" title="${esc(shortReason(items[0]))}">${esc(label)}</span>
        </div>
        <div class="oacts">
          <button class="mini go" data-requeueall="${ids}">${verb} all ${items.length}</button>
          <button class="mini" data-delall="${ids}">Remove all ${items.length}</button>
          <details class="oglist"><summary>list</summary>${items.map(orow).join("")}</details>
        </div>
      </div>`;
    }
    $("others").innerHTML = `<details${rest.length <= 3 ? " open" : ""}><summary><h3>Not in the library</h3><span class="ocount">${rest.length}</span></summary>` + body + "</details>";
  } else $("others").innerHTML = "";
  const oc = $("others-card");
  if (oc) oc.classList.toggle("hidden", !rest.length);

  if (playing && jobs.has(playing)) syncPlayerRating(jobs.get(playing));
}

/* -------------------------------------------------------------- player -- */
/* One queue model for everything that plays: a base order (what the user picked), a
   play order (the same, or a shuffled copy) and a repeat mode. Video plays inside
   the overlay as before. Audio plays in ONE persistent <audio> element that
   outlives the overlay, so music keeps going while the user browses other tabs; the
   overlay turns into a now-playing panel and a mini bar sits above the tabs.
   The old native <audio controls> was a dark bar on a black panel: on the phone
   it read as "plays with no controls". */
let baseQueue = [], playQueue = [], playIdx = 0;
let shuffleOn = false, repeatMode = "off";          // off | all | one
let audioMode = false;
const aud = $("aud");

function seriesCounts() {
  const n = {};
  for (const j of jobs.values())
    if (j.status === "done" && j.series) n[j.series] = (n[j.series] || 0) + 1;
  return n;
}
function inShow(j, counts) {
  if (offline) return false;      // the Series tab needs the server; offline, clips show here
  return !!j.series && (counts[j.series] || 0) >= 2;
}

function seriesItems(name) {
  const inShow = [...jobs.values()].filter(
    (j) => j.status === "done" && j.series === name);
  const num = inShow.filter((j) => j.part_no != null)
    .sort((a, b) => a.part_no - b.part_no ||
                    (a.title || "").localeCompare(b.title || ""));
  const rest = inShow.filter((j) => j.part_no == null)
    .sort((a, b) => (a.title || "").localeCompare(b.title || ""));
  return num.concat(rest);
}
function playSeries(name) {
  const items = seriesItems(name);
  if (items.length) startQueue(items.map((j) => j.id), 0, false);
}

/* The Shows panel on Watch: one box per multi-part show. Opening a box lists
   the parts in order with the gaps, so the order and the missing parts are
   visible. Replaces the old standalone Series tab.
*/
let showsCache = { at: 0, names: [], data: [] };

function sameNames(a, b) {
  if (!a || a.length !== b.size) return false;
  for (const x of a) if (!b.has(x)) return false;
  return true;
}

async function renderShows() {
  const card = $("shows-card"); if (!card) return;
  if (offline) { card.classList.add("hidden"); return; }
  const names = new Set();
  for (const j of jobs.values()) if (j.status === "done" && j.series) names.add(j.series);
  if (!sameNames(showsCache.names, names) || Date.now() - showsCache.at > 10000) {
    let d;
    try { d = await (await fetch("/api/series")).json(); } catch (_) { return; }
    const list = d.series || [];
    if (!list.length) { card.classList.add("hidden"); showsCache = { at: Date.now(), names: [...names], data: [] }; return; }
    showsCache = { at: Date.now(), names: [...names], data: list };
  }
  card.classList.remove("hidden");
  const wrap = $("shows"); if (!wrap) return;
  if (wrap._cache !== showsCache) wrap.innerHTML = showsCache.data.map(showBox).join("");
  wrap._cache = showsCache;
}

/* 1,2,3,...,34,36,37 -> "1–34, 36, 37" so long gap lists stay one line. */
function partList(nums) {
  const a = [...new Set(nums.map(Number).filter((n) => !isNaN(n)))].sort((x, y) => x - y);
  const out = [];
  for (let i = 0; i < a.length; i++) {
    let j = i;
    while (j + 1 < a.length && a[j + 1] === a[j] + 1) j++;
    const run = j - i + 1;
    out.push(run >= 3 ? a[i] + "\u2013" + a[j] : run === 2 ? a[i] + ", " + a[j] : "" + a[i]);
    i = j;
  }
  return out.join(", ");
}

function showBox(e) {
  const k = seriesKey(e.series);
  const miss = e.missing || [];
  return `<div class="showbox">
    <div class="showhead" data-showopen="${esc(e.series)}" role="button" tabindex="0" aria-expanded="false">
      <div class="showname"><span class="caret">&#9656;</span>${esc(e.series)}</div>
      <div class="ssub">${esc(e.channel_name || "")} &middot; ${e.clips} clip${e.clips === 1 ? "" : "s"}${
        e.total ? " &middot; " + (e.have ? e.have.length : 0) + " of " + e.total : ""}${
        e.loose ? " &middot; " + e.loose + " unnumbered" : ""}</div>
      ${miss.length ? `<div class="gap">missing part ${partList(miss)}</div>` : e.complete ? `<div class="gap good">complete &middot; ${e.total ? `all ${e.total} parts` : "no numbered parts"}</div>` : ""}
    </div>
    <div class="sacts">
      <button class="mini go" data-playall="${esc(e.series)}">&#9654; Play in order</button>
      ${miss.length ? `<button class="mini" data-getmissing="${esc(e.series)}"
         data-ch="${esc(e.channel_name || "")}" data-parts="${miss.join(",")}">Get ${miss.length} missing</button>` : ""}
      <a class="mini savezip" href="/api/series/zip?name=${encodeURIComponent(e.series)}"
         download title="one file, every clip numbered 01-, 02-... in order">&#8681; Save all ${e.clips}</a>
    </div>
    <div class="showpanel hidden">
      <div class="sclips hidden" id="clips-${k}"></div>
      <div class="sglist smissing hidden" id="miss-${k}"></div>
    </div>
  </div>`;
}

let smName = null;
let smReturnFocus = null;
function smRefreshBody() {
  if (!smName) return;
  const k = seriesKey(smName);
  const c = $("clips-" + k), m = $("miss-" + k), b = $("sm-body");
  if (!b) return;
  b.innerHTML = (c ? c.innerHTML : "") + (m && m.innerHTML.trim() ? m.innerHTML : "");
  const sb = c && c.closest ? c.closest(".showbox") : null;
  if (sb) { const ph = sb.querySelector(".showpanel"); if (ph) ph.classList.add("hidden"); }
}

function syncShowHeads() {
  document.querySelectorAll("[data-showopen]").forEach((h) => {
    const on = h.getAttribute("data-showopen") === smName;
    h.classList.toggle("open", on);
    h.setAttribute("aria-expanded", on ? "true" : "false");
  });
}

function openShowModal(name) {
  renderShowParts(name);
  const meta = (showsCache.data || []).find((x) => x.series === name);
  const miss = (meta && meta.missing) || [];
  $("sm-title").textContent = name;
  const sub = [];
  if (meta && meta.channel_name) sub.push(meta.channel_name);
  if (meta) sub.push(meta.clips + " clip" + (meta.clips === 1 ? "" : "s"));
  if (meta && meta.total) sub.push((meta.have ? meta.have.length : 0) + " of " + meta.total);
  if (meta && meta.loose) sub.push(meta.loose + " unnumbered");
  $("sm-sub").textContent = sub.join(" \u00b7 ");
  $("sm-gap").innerHTML = miss.length
    ? `<span class="gap">missing part ${partList(miss)}</span>`
    : (meta && meta.complete ? `<span class="gap good">complete &middot; ${meta.total ? `all ${meta.total} parts` : "no numbered parts"}</span>` : "");
  $("sm-acts").innerHTML =
    `<button class="mini go" data-playall="${esc(name)}">&#9654; Play in order</button>` +
    (miss.length ? `<button class="mini" data-getmissing="${esc(name)}" data-ch="${esc((meta && meta.channel_name) || "")}" data-parts="${miss.join(",")}">Get ${miss.length} missing</button>` : "") +
    `<a class="mini savezip" href="/api/series/zip?name=${encodeURIComponent(name)}" download title="one file, every clip numbered 01-, 02-... in order">&#8681; Save all ${meta ? meta.clips : 0}</a>`;
  smName = name;
  smRefreshBody();
  $("showmodal").classList.remove("hidden");
  document.body.classList.add("smlock");
  smReturnFocus = document.activeElement;
  const x = $("showmodal").querySelector(".smx"); if (x) x.focus({ preventScroll: true });
}

function closeShowModal() {
  const m = $("showmodal");
  if (!m || m.classList.contains("hidden")) return;
  if (smName) {
    const c = $("clips-" + seriesKey(smName));
    const sb = c && c.closest ? c.closest(".showbox") : null;
    if (sb) { const ph = sb.querySelector(".showpanel"); if (ph) ph.classList.add("hidden"); }
  }
  m.classList.add("hidden");
  document.body.classList.remove("smlock");
  smName = null;
  syncShowHeads();
  if (smReturnFocus && smReturnFocus.focus) { try { smReturnFocus.focus({ preventScroll: true }); } catch (_) {} }
  smReturnFocus = null;
}

function toggleShow(so) {
  const name = so.getAttribute("data-showopen");
  if (smName === name) closeShowModal();
  else { openShowModal(name); syncShowHeads(); }
}

document.addEventListener("click", (e) => {
  if (e.target.closest && e.target.closest("[data-smclose]")) { closeShowModal(); return; }
  const so = e.target.closest ? e.target.closest("[data-showopen]") : null;
  if (so) toggleShow(so);
});

document.addEventListener("keydown", (e) => {
  if (e.key !== "Enter" && e.key !== " ") return;
  const so = e.target.closest ? e.target.closest("[data-showopen]") : null;
  if (!so) return;
  e.preventDefault();
  toggleShow(so);
});

document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeShowModal(); });
/* Keyboard parity for library cards: the card itself was the only mouse-only
   play target left. Inner buttons keep their own keys. */
document.addEventListener("keydown", (ev) => {
  if (ev.key !== "Enter" && ev.key !== " ") return;
  if (!ev.target || !ev.target.closest) return;
  const card = ev.target.closest(".vcard[data-play]");
  if (!card || ev.target !== card) return;
  ev.preventDefault();
  if (jobs.has(card.dataset.play)) openPlayer(jobs.get(card.dataset.play));
});

/* One show's parts in order, with a dashed row for every missing number. Same
   row markup as the old Series tab list, so play-from / save-as-Nth still work. */
function renderShowParts(name) {
  const box = $("clips-" + seriesKey(name)); if (!box) return;
  const meta = (showsCache.data || []).find((x) => x.series === name);
  const items = seriesItems(name);
  const idx = (j) => items.indexOf(j);
  const partRow = (j, label) => `<div class="mrow" data-playfrom="${esc(name)}" data-i="${idx(j)}">
    <span class="mn">${label}</span>
    <img class="mthumb" loading="lazy" src="/api/jobs/${j.id}/thumb" alt="" onerror="this.remove()">
    <span class="mmain"><b>${esc((j.title || "").split("|")[0].trim() || j.title)}</b>
      <i>${j.duration ? fmtDur(j.duration) : ""}${j.delivered_count ? " &middot; opened " + j.delivered_count + "x" : ""}${savedBadges(j, "svdinline")}</i></span>
    <a class="clipsave" href="/api/jobs/${j.id}/file?n=${idx(j) + 1}&of=${items.length}" download
       title="save as ${String(idx(j) + 1).padStart(Math.max(2, String(items.length).length), "0")}- ..."
       data-nosel="1">&#8681;</a>
  </div>`;
  const missRow = (p) => `<div class="mrow miss" data-nosel="1">
    <span class="mn">P${p}</span>
    <span class="mmain"><b>missing</b><i>part ${p} is not in the library</i></span>
    <button class="mini missget" data-getmissing="${esc(name)}" data-ch="${esc((meta && meta.channel_name) || "")}" data-parts="${p}">Get</button>
  </div>`;
  const byNum = {};
  items.forEach((j) => { if (j.part_no != null) byNum[j.part_no] = j; });
  const loose = items.filter((j) => j.part_no == null);
  const total = (meta && meta.total) ? meta.total : 0;
  const rows = [];
  if (total) {
    for (let p = 1; p <= total; p++) rows.push(byNum[p] ? partRow(byNum[p], "P" + p) : missRow(p));
    if (loose.length) rows.push(`<div class="plabel">unnumbered clips</div>`);
    loose.forEach((j) => rows.push(partRow(j, "&middot;")));
  } else {
    items.forEach((j) => rows.push(partRow(j, j.part_no != null ? "P" + j.part_no : "&middot;")));
  }
  box.innerHTML = rows.join("");
}


function shuffled(arr) {
  const a = arr.slice();
  for (let i = a.length - 1; i > 0; i--) {
    const k = Math.floor(Math.random() * (i + 1));
    [a[i], a[k]] = [a[k], a[i]];
  }
  return a;
}
function buildPlayOrder(currentId) {
  if (!shuffleOn) playQueue = baseQueue.slice();
  else {
    const rest = shuffled(baseQueue.filter((id) => id !== currentId));
    playQueue = currentId ? [currentId, ...rest] : rest;
  }
  playIdx = Math.max(0, playQueue.indexOf(currentId));
}
/* shuffle: true = shuffle on and start anywhere, false = in order, null = keep */
function startQueue(ids, startIdx = 0, shuffle = null) {
  ids = ids.filter((id) => jobs.has(id));
  if (!ids.length) return;
  if (shuffle !== null) shuffleOn = shuffle;
  baseQueue = ids.slice();
  const first = shuffle === true
    ? ids[Math.floor(Math.random() * ids.length)]
    : ids[Math.min(startIdx, ids.length - 1)];
  buildPlayOrder(first);
  openPlayer(jobs.get(first), true);
}
function toggleShuffle() { shuffleOn = !shuffleOn; buildPlayOrder(playing); syncTransport(); renderAQueue(); }
function cycleRepeat() {
  repeatMode = repeatMode === "off" ? "all" : repeatMode === "all" ? "one" : "off";
  syncTransport();
  toast(repeatMode === "off" ? "Repeat off" : repeatMode === "all" ? "Repeat all" : "Repeat one");
}

function playNext(step) {
  let i = playIdx + step;
  if (i >= playQueue.length || i < 0) {
    if (repeatMode === "all" && playQueue.length) i = (i + playQueue.length) % playQueue.length;
    else { if (audioMode) { aud.pause(); syncTransport(); } else closePlayer(); return; }
  }
  const j = jobs.get(playQueue[i]);
  if (!j) { if (audioMode) stopAudio(); else closePlayer(); return; }
  playIdx = i;
  openPlayer(j, true);
}

/* seconds actually played since the last report, per item. A seek adds
   nothing, so Learn's minutes are minutes watched, not minutes skipped. */
const played = {};
function tickPlayed(id, media) {
  const t = media.currentTime || 0, p = media._pt;
  media._pt = t;
  if (p == null || media.paused || media.seeking || !id) return;
  const d = t - p;
  if (d > 0 && d < 2 * (media.playbackRate || 1) + 0.5) played[id] = (played[id] || 0) + d;
}

let _lastReport = 0;
function reportProgress(id, media, force) {
  if (!media) return;
  const now = Date.now();
  if (!force && now - _lastReport < 4000) return;
  _lastReport = now;
  const position = media.currentTime || 0, duration = media.duration || 0;
  if (!duration) return;
  const j = jobs.get(id);
  let firstFinish = false;
  if (j) {
    j.position = position;
    if (position / duration >= 0.90) {
      firstFinish = !j.completed_at;
      j.completed = 1; j.position = 0; j.completed_at = j.completed_at || Date.now() / 1000;
    }
  }
  const watched = Math.round((played[id] || 0) * 10) / 10;
  delete played[id];
  if (offline) { queueProgress(id, position, duration, watched); return; }
  fetch(`/api/jobs/${id}/progress`, { method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ position, duration, watched }), keepalive: true })
    .then((r) => {
      if (!r.ok) queueProgress(id, position, duration, watched);
      // a finished learning video opens its build prompt on the server
      else if (firstFinish && j && isLearnItem(j)) setTimeout(loadLearn, 400);
    })
    .catch(() => queueProgress(id, position, duration, watched));
}

function isAudioFile(j) { return /\.(mp3|m4a|opus|flac)$/i.test(j.filename || ""); }

function openPlayer(j, keepQueue) {
  if (!keepQueue) { baseQueue = [j.id]; buildPlayOrder(j.id); }
  playing = j.id;
  const isAudio = isAudioFile(j);
  const pm = $("pmedia"), ap = $("apanel");
  if (isAudio) {
    const v = pm.firstElementChild;
    if (v) { try { v.pause(); v.removeAttribute("src"); v.load(); } catch (_) {} }
    pm.innerHTML = ""; pm.classList.add("hidden"); ap.classList.remove("hidden");
    audioMode = true;
    if (aud.dataset.job !== j.id) {
      aud.dataset.job = j.id;
      aud._resume = (j.position && j.position > 5 && !j.completed) ? j.position : 0;
      aud.src = `/api/jobs/${j.id}/stream`;
      aud.volume = vol; aud.muted = volMuted;   /* saved level on every open, not just at boot */
      aud.play().catch(() => {});
    } else if (aud.paused) aud.play().catch(() => {});
    $("aart").src = `/api/jobs/${j.id}/thumb`;
    setMediaSession(j);
    renderAQueue();
  } else {
    if (aud.dataset.job) stopAudio(true);          // one thing plays at a time
    audioMode = false;
    ap.classList.add("hidden"); pm.classList.remove("hidden");
    const sl = /^[a-z]{2,3}$/.test(j.subs_lang || "") ? j.subs_lang : "en";
    let slName = LANG_NAMES[sl] || sl;
    try { if (!LANG_NAMES[sl]) slName = new Intl.DisplayNames([navigator.language || "en"], { type: "language" }).of(sl) || sl; } catch (_) {}
    const track = j.subs
      ? `<track kind="captions" srclang="${sl}" label="${esc(slName)}" default src="/api/jobs/${j.id}/subs">`
      : "";
    pm.innerHTML = `<video controls autoplay playsinline crossorigin="anonymous" src="/api/jobs/${j.id}/stream">${track}</video>`;
    const media = pm.firstElementChild;
    media.volume = vol; media.muted = volMuted;
    // captions are drawn as an overlay: drop shadow, no native black box
    const trackEl = media.querySelector("track");
    if (trackEl) {
      const cueBox = document.createElement("div");
      cueBox.className = "cues";
      pm.appendChild(cueBox);
      const tt = media.textTracks[0];
      if (tt) {
        tt.mode = "hidden";
        const paint = () => {
          const live = tt.activeCues;
          const text = live && live.length ? [...live].map(c => c.text).join("\n") : "";
          cueBox.textContent = text;
          cueBox.classList.toggle("on", !!text);
        };
        tt.addEventListener("cuechange", paint);
        // fullscreen on the <video> element alone leaves the overlay behind: use native cues there
        const syncFs = () => {
          const fsEl = document.fullscreenElement;
          const nativeOk = !!fsEl && !fsEl.contains(cueBox);
          tt.mode = nativeOk ? "showing" : "hidden";
          cueBox.style.visibility = nativeOk ? "hidden" : "";
        };
        document.addEventListener("fullscreenchange", syncFs);
        media.addEventListener("seeked", paint);
        media.addEventListener("emptied", () => { cueBox.textContent = ""; cueBox.classList.remove("on"); });
      }
    }
    media.addEventListener("ended", () => {
      reportProgress(j.id, media, true);
      if (repeatMode === "one") { media.currentTime = 0; media.play().catch(() => {}); }
      else if (playIdx < playQueue.length - 1 || repeatMode === "all") playNext(1);
    });
    if (j.position && j.position > 5 && !j.completed) {
      media.addEventListener("loadedmetadata", () => {
        try { if (j.position < media.duration - 5) media.currentTime = j.position; } catch (_) {}
      }, { once: true });
    }
    let last = 0;
    media.addEventListener("timeupdate", () => {
      tickPlayed(j.id, media);
      const t = media.currentTime || 0;
      if (t - last >= 5 || last - t > 2) { last = t; reportProgress(j.id, media, false); }
    });
    media.addEventListener("pause", () => reportProgress(j.id, media, false));
  }
  $("ptitle").textContent = j.title;
  const bits = [j.channel_name, fmtDur(j.duration), fmtBytes(j.filesize)].filter(Boolean);
  $("psub").textContent = bits.join("  ·  ");
  const pw = $("pwhy");
  if (pw) { pw.textContent = j.note || ""; pw.classList.toggle("hidden", !j.note); }
  const pdl = $("pdl");
  if (pdl) { pdl.dataset.id = j.id; pdl.dataset.subs = j.subs ? "1" : "0"; }
  const nav = $("pnav");
  if (nav) {
    const many = playQueue.length > 1;
    nav.classList.toggle("hidden", !many || isAudio);   // audio has its own transport
    if (many) $("ppos").textContent = partLabel(j) || `${playIdx + 1} / ${playQueue.length}`;
    $("pprev").disabled = playIdx <= 0 && repeatMode !== "all";
    $("pnext").disabled = playIdx >= playQueue.length - 1 && repeatMode !== "all";
  }
  syncPlayerRating(j);
  syncLaneBtn(j);
  syncTransport();
  syncSaveBtn(j);
  $("player").classList.remove("hidden");
  updateMini();
}
function syncPlayerRating(j) {
  $("pup").classList.toggle("hidden", !j.video_id);
  $("pdown").classList.toggle("hidden", !j.video_id);
  $("pup").classList.toggle("on", j.rating === 1);
  $("pdown").classList.toggle("on", j.rating === -1);
}
/* Close = minimise for audio (it keeps playing, the mini bar takes over);
   for video it stops, as before. The mini bar's X is the real stop. */
function closePlayer() {
  if (audioMode && aud.dataset.job) {
    $("player").classList.add("hidden");
    updateMini();
    return;
  }
  const m = $("pmedia").firstElementChild;
  if (m && playing) reportProgress(playing, m, true);
  if (m) { try { m.pause(); m.removeAttribute("src"); m.load(); } catch (_) {} }
  $("pmedia").innerHTML = "";
  $("player").classList.add("hidden");
  playing = null;
  baseQueue = []; playQueue = []; playIdx = 0;
  if (tab === "learn") setTimeout(loadLearn, 800);   // the minutes just watched
}
function stopAudio(keepOverlay) {
  if (aud.dataset.job) reportProgress(aud.dataset.job, aud, true);
  try { aud.pause(); aud.removeAttribute("src"); aud.load(); } catch (_) {}
  delete aud.dataset.job; aud._resume = 0;
  $("apanel").classList.add("hidden");
  audioMode = false;
  if (!keepOverlay) {
    $("player").classList.add("hidden");
    playing = null; baseQueue = []; playQueue = []; playIdx = 0;
  }
  if ("mediaSession" in navigator) { try { navigator.mediaSession.playbackState = "none"; } catch (_) {} }
  updateMini();
}
function reopenPlayer() {
  const j = jobs.get(playing || aud.dataset.job);
  if (!j) return;
  syncTransport(); renderAQueue();
  $("player").classList.remove("hidden");
  updateMini();
}

/* ---- audio element: wired once, drives the panel, the mini bar and progress ---- */
/* inline SVG, not emoji: the transport must render identically on every
   device, and a missing emoji font turns the whole control row into boxes */
const SVG = (d) => `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${d}"/></svg>`;
const ICON = {
  play:    SVG("M8 5v14l11-7z"),
  pause:   SVG("M6 5h4v14H6zm8 0h4v14h-4z"),
  prev:    SVG("M6 6h2v12H6zm3.5 6 8.5 6V6z"),
  next:    SVG("M16 6h2v12h-2zM6 18l8.5-6L6 6z"),
  shuffle: SVG("M10.59 9.17 5.41 4 4 5.41l5.17 5.17 1.42-1.41zM14.5 4l2.04 2.04L4 18.59 5.41 20 17.96 7.46 20 9.5V4h-5.5zm.33 9.41-1.41 1.41 3.13 3.13L14.5 20H20v-5.5l-2.04 2.04-3.13-3.13z"),
  repeat:  SVG("M7 7h10v3l4-4-4-4v3H5v6h2V7zm10 10H7v-3l-4 4 4 4v-3h12v-6h-2v4z"),
  repeat1: SVG("M7 7h10v3l4-4-4-4v3H5v6h2V7zm10 10H7v-3l-4 4 4 4v-3h12v-6h-2v4zm-4-2V9h-1l-2 1v1h1.5v4H13z"),
  stop:    SVG("M18.3 5.71 12 12.01l-6.3-6.3-1.41 1.41 6.3 6.3-6.3 6.3 1.41 1.41 6.3-6.3 6.3 6.3 1.41-1.41-6.3-6.3 6.3-6.3z"),
};
for (const [id, k] of [["aprev", "prev"], ["anext", "next"], ["ashuf", "shuffle"], ["mini-next", "next"], ["mini-stop", "stop"]]) {
  const el = $(id); if (el) el.innerHTML = ICON[k];
}
{ const sb = $("mshuffle-all"); if (sb) sb.innerHTML = ICON.shuffle + " Shuffle"; }
{ const pb = $("mplay-all"); if (pb) pb.innerHTML = ICON.play + " Play"; }
let _seeking = false, _aLast = 0;
function syncSeek() {
  const d = aud.duration || 0, t = aud.currentTime || 0;
  if (!_seeking) $("aseek").value = d ? Math.round(t / d * 1000) : 0;
  $("acur").textContent = fmtDur(Math.floor(t));
  $("adur").textContent = d ? fmtDur(Math.floor(d)) : "";
}
function syncTransport() {
  const paused = aud.paused;
  const glyph = paused ? ICON.play : ICON.pause;
  $("aplay").innerHTML = glyph; $("mini-play").innerHTML = glyph;
  $("ashuf").classList.toggle("on", shuffleOn);
  $("arep").classList.toggle("on", repeatMode !== "off");
  $("arep").innerHTML = repeatMode === "one" ? ICON.repeat1 : ICON.repeat;
  $("aprev").disabled = playIdx <= 0 && repeatMode !== "all";
  $("anext").disabled = playIdx >= playQueue.length - 1 && repeatMode !== "all";
  $("mini-next").disabled = $("anext").disabled;
  if ("mediaSession" in navigator && aud.dataset.job) {
    try { navigator.mediaSession.playbackState = paused ? "paused" : "playing"; } catch (_) {}
  }
}
function updateMini() {
  const show = !!aud.dataset.job && $("player").classList.contains("hidden");
  $("mini").classList.toggle("hidden", !show);
  document.body.classList.toggle("has-mini", show);
  if (!show) return;
  const j = jobs.get(aud.dataset.job);
  if (!j) return;
  $("mini-art").src = `/api/jobs/${j.id}/thumb`;
  $("mini-title").textContent = j.title;
  $("mini-sub").textContent = j.channel_name || "";
  syncTransport();
}
function setMediaSession(j) {
  if (!("mediaSession" in navigator)) return;
  try {
    navigator.mediaSession.metadata = new MediaMetadata({
      title: j.title || "", artist: j.channel_name || "",
      artwork: [{ src: `${location.origin}/api/jobs/${j.id}/thumb`, sizes: "512x512", type: "image/jpeg" }],
    });
    navigator.mediaSession.setActionHandler("play", () => aud.play());
    navigator.mediaSession.setActionHandler("pause", () => aud.pause());
    navigator.mediaSession.setActionHandler("previoustrack", () => playNext(-1));
    navigator.mediaSession.setActionHandler("nexttrack", () => playNext(1));
    navigator.mediaSession.setActionHandler("seekto", (d) => { if (d.seekTime != null) aud.currentTime = d.seekTime; });
  } catch (_) {}
}
function renderAQueue() {
  const box = $("aqueue");
  if (!box) return;
  if (playQueue.length < 2) { box.innerHTML = ""; return; }
  box.innerHTML = playQueue.map((id, i) => {
    const j = jobs.get(id);
    if (!j) return "";
    return `<div class="aq${i === playIdx ? " now" : ""}" data-aq="${i}">
      <span class="mn">${i + 1}</span><span class="aqt">${esc(j.title)}</span>
      <span class="mdur">${j.duration ? fmtDur(j.duration) : ""}</span></div>`;
  }).join("");
  const now = box.querySelector(".aq.now");
  if (now) now.scrollIntoView({ block: "nearest" });
}
aud.addEventListener("loadedmetadata", () => {
  aud._pt = null;                    // a new item: its first tick is not a jump from the last one
  if (aud._resume && aud._resume < aud.duration - 5) { try { aud.currentTime = aud._resume; } catch (_) {} }
  aud._resume = 0;
  syncSeek();
});
aud.addEventListener("timeupdate", () => {
  syncSeek();
  tickPlayed(aud.dataset.job, aud);
  const t = aud.currentTime || 0;
  if (t - _aLast >= 5 || _aLast - t > 2) { _aLast = t; if (aud.dataset.job) reportProgress(aud.dataset.job, aud, false); }
});
aud.addEventListener("pause", () => { if (aud.dataset.job) reportProgress(aud.dataset.job, aud, false); syncTransport(); });
aud.addEventListener("play", syncTransport);
aud.addEventListener("ended", () => {
  if (aud.dataset.job) reportProgress(aud.dataset.job, aud, true);
  if (repeatMode === "one") { aud.currentTime = 0; aud.play().catch(() => {}); return; }
  playNext(1);
});
on("aseek", "input", () => { _seeking = true; $("acur").textContent = fmtDur(Math.floor((aud.duration || 0) * $("aseek").value / 1000)); });
on("aseek", "change", () => { const d = aud.duration || 0; if (d) aud.currentTime = d * $("aseek").value / 1000; _seeking = false; });
const togglePlay = () => { if (!aud.dataset.job) return; if (aud.paused) aud.play().catch(() => {}); else aud.pause(); };
on("aplay", "click", togglePlay);
on("mini-play", "click", togglePlay);
on("aprev", "click", () => playNext(-1));
on("anext", "click", () => playNext(1));
on("mini-next", "click", () => playNext(1));
on("ashuf", "click", toggleShuffle);
on("arep", "click", cycleRepeat);
on("mini-stop", "click", () => stopAudio());


/* Volume: one setting for music AND video, persisted per browser. */
let vol = 1, volMuted = false, volPreMute = 1;
try { const _v0 = parseFloat(localStorage.getItem("ytdl-vol"));
      if (isFinite(_v0) && _v0 >= 0 && _v0 <= 1) vol = _v0; } catch (_) {}
function applyVol() {
  aud.volume = vol; aud.muted = volMuted;
  const _vid = $("pmedia") && $("pmedia").firstElementChild;
  if (_vid && _vid.tagName === "VIDEO") { _vid.volume = vol; _vid.muted = volMuted; }
  const _sl = $("avol-range"); if (_sl) _sl.value = Math.round(vol * 100);
  const _ic = (volMuted || vol === 0) ? "&#128263;" : "&#128266;";
  const _m = $("amute"); if (_m) _m.innerHTML = _ic;
  const _mm = $("mini-mute"); if (_mm) _mm.innerHTML = _ic;
  try { localStorage.setItem("ytdl-vol", String(vol)); } catch (_) {}
}
function toggleMute() {
  volMuted = !volMuted;
  if (volMuted) { if (vol > 0) volPreMute = vol; }
  else if (vol === 0) { vol = volPreMute || 1; }
  applyVol();
}
on("avol-range", "input", (e) => { vol = +e.target.value / 100; if (vol > 0) volMuted = false; applyVol(); });
on("amute", "click", toggleMute);
on("mini-mute", "click", toggleMute);
applyVol();
on("mini-open", "click", reopenPlayer);
on("aqueue", "click", (e) => {
  const r = e.target.closest("[data-aq]");
  if (!r) return;
  const i = +r.dataset.aq, j = jobs.get(playQueue[i]);
  if (j) { playIdx = i; openPlayer(j, true); }
});

let _toastT = 0;
function toast(msg) {
  const t = $("toast");
  if (!t) return;
  t.textContent = msg; t.classList.remove("hidden");
  clearTimeout(_toastT);
  _toastT = setTimeout(() => t.classList.add("hidden"), 2200);
}

async function sendRating(jid, val) {
  const j = jobs.get(jid);
  const next = j && j.rating === val ? 0 : val;   // clicking again clears it
  try {
    await api(`/api/jobs/${jid}/rate`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ rating: next }),
    });
  } catch (e) { alert(e.message); }
}

/* -------------------------------------------------------------- clicks -- */
const bulkBusy = new Set();
document.addEventListener("click", async (ev) => {
  const rateBtn = ev.target.closest("[data-rate]");
  if (rateBtn) {
    ev.stopPropagation();
    const [jid, val] = rateBtn.dataset.rate.split(":");
    await sendRating(jid, +val);
    return;
  }
  const del = ev.target.closest("[data-del]");
  if (del) {
    ev.stopPropagation();
    const dj = jobs.get(del.dataset.del);
    if (dj && !confirmCoursePart(dj)) return;
    await api(`/api/jobs/${del.dataset.del}`, { method: "DELETE" })
      .catch((e) => alert(e.message));
    jobs.delete(del.dataset.del);
    render();
    return;
  }
  const cancel = ev.target.closest("[data-cancel]");
  if (cancel) {
    await api(`/api/jobs/${cancel.dataset.cancel}/cancel`, { method: "POST" })
      .catch((e) => alert(e.message));
    return;
  }
  const stop = ev.target.closest("[data-stop]");
  if (stop) {
    await api(`/api/jobs/${stop.dataset.stop}/stop`, { method: "POST" })
      .catch((e) => alert(e.message));
    return;
  }
  const yt = ev.target.closest("[data-yt]");
  if (yt) {
    window.open(yt.dataset.yt, "_blank", "noopener");
    return;
  }
  const again = ev.target.closest("[data-requeue]");
  if (again) {
    const key = "rq1:" + again.dataset.requeue;
    if (bulkBusy.has(key)) return;
    bulkBusy.add(key);
    try {
      await api(`/api/jobs/${again.dataset.requeue}/requeue`, { method: "POST" })
        .catch((e) => alert(e.message));
    } finally {
      bulkBusy.delete(key);
    }
    render();
    return;
  }

  const rall = ev.target.closest("[data-requeueall]");
  if (rall) {
    const key = "rq:" + rall.dataset.requeueall;
    if (bulkBusy.has(key)) return;
    bulkBusy.add(key);
    const ids = rall.dataset.requeueall.split(",");
    let ok = 0;
    try {
      for (const id of ids) {
        try { await api(`/api/jobs/${id}/requeue`, { method: "POST" }); ok++; } catch (_) {}
        toast(`retrying ${ok}/${ids.length}\u2026`);
      }
      toast(`Requeued ${ok} of ${ids.length}`);
      render();
    } finally {
      bulkBusy.delete(key);
    }
    return;
  }

  const dall = ev.target.closest("[data-delall]");
  if (dall) {
    ev.stopPropagation();
    const key = "del:" + dall.dataset.delall;
    if (bulkBusy.has(key)) return;
    const ids = dall.dataset.delall.split(",");
    if (!confirm(`Remove all ${ids.length}? Their queue entries and any partial files go too. Finished library files are not touched.`)) return;
    bulkBusy.add(key);
    let ok = 0;
    try {
      for (const id of ids) {
        try { await api(`/api/jobs/${id}`, { method: "DELETE" }); ok++; jobs.delete(id); } catch (_) {}
        toast(`removing ${ok}/${ids.length}\u2026`);
      }
      render();
      toast(`Removed ${ok} of ${ids.length}`);
    } finally {
      bulkBusy.delete(key);
    }
    return;
  }
  if (ev.target.closest("a")) return;
  const play = ev.target.closest("[data-play]");
  if (play && jobs.has(play.dataset.play)) openPlayer(jobs.get(play.dataset.play));
});
on("player", "click", (ev) => { if (ev.target === $("player")) closePlayer(); });
on("pclose", "click", closePlayer);
on("pprev", "click", () => playNext(-1));
// Delete used to be one tap on the card, no confirmation, a thumb-width from
// Download. In the player it takes two taps inside three seconds.
let delArm = null;
/* a course part is not a clip: one stray tap beside Close should not cost
   part 31 of 72, so it asks in words what it is about to delete */
function confirmCoursePart(j) {
  if (!inCourse(j)) return true;
  return confirm(`This is part ${j.part_no ?? "?"} of your course "${learnCfg.course}". Delete it from the library?`);
}
on("pdel", "click", async () => {
  const b = $("pdel"), id = playing;
  if (!id) return;
  if (jobs.has(id) && inCourse(jobs.get(id))) {
    if (!confirmCoursePart(jobs.get(id))) return;
    delArm = id;                     // the dialog was the second tap
  }
  if (delArm !== id) {
    delArm = id; b.textContent = "Tap again"; b.classList.add("danger");
    setTimeout(() => { if (delArm === id) { delArm = null; b.textContent = "Delete"; b.classList.remove("danger"); } }, 3000);
    return;
  }
  delArm = null; b.textContent = "Delete"; b.classList.remove("danger");
  try { await api(`/api/jobs/${id}`, { method: "DELETE" }); }
  catch (e) { alert(e.message); return; }
  jobs.delete(id);
  const bi = baseQueue.indexOf(id);
  if (bi >= 0) baseQueue.splice(bi, 1);
  const qi = playQueue.indexOf(id);
  if (qi >= 0) { playQueue.splice(qi, 1); if (qi < playIdx) playIdx--; }
  if (audioMode) { delete aud.dataset.job; try { aud.pause(); aud.removeAttribute("src"); aud.load(); } catch (_) {} }
  if (playQueue.length && playIdx < playQueue.length) openPlayer(jobs.get(playQueue[playIdx]), true);
  else if (audioMode) stopAudio(); else closePlayer();
  render();
});
on("pnext", "click", () => playNext(1));
document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape" && playing) closePlayer();
});
on("pup", "click", () => playing && sendRating(playing, 1));
on("pdown", "click", () => playing && sendRating(playing, -1));

/* -------------------------------------------------------------- events -- */
function connect() {
  const es = new EventSource("/api/events");
  es.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    sseFails = 0;
    if (offline) setOffline(false);
    if (msg.type === "snapshot") {
      jobs.clear();
      msg.jobs.forEach((j) => jobs.set(j.id, j));
      saveSnapshot(msg.jobs);
      scheduleAutoKeep();
    } else if (msg.type === "job") {
      if (msg.job.status === "deleted") jobs.delete(msg.job.id);
      else jobs.set(msg.job.id, msg.job);
    }
    render();
  };
  es.onerror = () => {
    es.close();
    sseFails++;
    // the browser's onLine flag misses "network up, server unreachable"; two
    // straight failures to reach the stream is treated the same as no network
    if (!navigator.onLine || sseFails >= 2) setOffline(true);
    setTimeout(connect, 3000);
  };
}
let sseFails = 0;

/* captions being baked into library mp4s so downloads carry them. Hidden when
   there is nothing left to do: a "0 remaining" line is just noise. */
function renderCaptions(c) {
  const row = $("cap-row");
  if (!row || !c) return;
  const show = c.remaining > 0 || c.paused;
  row.classList.toggle("hidden", !show);
  if (!show) return;
  const fail = c.failed ? ` ${c.failed} could not be done.` : "";
  $("cap-line").textContent = c.paused
    ? `Caption merging paused. ${c.remaining} video${c.remaining === 1 ? "" : "s"} left.${fail}`
    : c.waiting === "playback"
    ? `Adding captions into downloads: ${c.remaining} left. Waiting while you watch.${fail}`
    : `Adding captions into downloads: ${c.remaining} left${c.current ? `, now ${c.current.slice(0, 48)}` : ""}.${fail}`;
  $("cap-toggle").textContent = c.paused ? "Resume" : "Pause";
  $("cap-toggle").dataset.paused = c.paused ? "1" : "";
}
on("cap-toggle", "click", async () => {
  const resume = $("cap-toggle").dataset.paused === "1";
  try { renderCaptions(await api(`/api/subs/embed/${resume ? "resume" : "pause"}`, { method: "POST" })); } catch (e) { alert(e.message); }
});

async function refreshStats() {
  try {
    const s = await api("/api/stats");
    $("s-free").textContent = `${s.free_gb} GB`;
    const lowFree = s.min_free_gb && s.free_gb < s.min_free_gb * 1.5;
    $("s-free").classList.toggle("low", !!lowFree);
    $("s-free").title = lowFree ? `Downloads pause below ${s.min_free_gb} GB free` : "";
    $("s-lib").textContent = `${fmtBytes(s.library_bytes)} / ${fmtBytes(s.library_max_bytes)}`;
    $("s-slots").textContent = s.max_concurrent;
    if (s.defaults) DEFAULTS = s.defaults;
    const pct = s.library_max_bytes
      ? Math.min(100, (s.library_bytes / s.library_max_bytes) * 100) : 0;
    $("lib-bar").style.width = `${pct}%`;
    $("lib-line").textContent =
      `${s.library_count} saved, ${fmtBytes(s.library_bytes)} of a ` +
      `${fmtBytes(s.library_max_bytes)} cap. ${s.free_gb} GB free on disk. ` +
      `When space runs out, items older than ${s.ttl_days} days go first, then the least used.`;
    renderCaptions(s.captions);
    // AI features need a model; without one their cards only confuse
    document.body.classList.toggle("ai-off", !(s.ai && s.ai.configured));
    const empty = s.library_count === 0 && ![...jobs.values()].some((j) => j.status !== "done");
    $("welcome")?.classList.toggle("hidden", !empty || offline);
    $("lib-card")?.classList.toggle("hidden", empty && !offline);
  } catch (err) {
    console.error("larder: stats refresh failed", err);
    $("s-free").textContent = "error";
  }
}

async function refreshReco() {
  try {
    const s = await api("/api/reco/status");
    $("reco-state").textContent = s.running ? "thinking, the model may need a minute to load..." : "";
    const L = s.last;
    if (!L) {
      $("reco-last").textContent =
        s.enabled === false ? "Nightly picks are off (Settings), but the button still works."
          : `No runs yet. It runs nightly at ${s.time || "00:30"}${s.tz && s.tz !== "UTC" ? "" : " UTC"}, or press the button.`;
    } else {
      const when = new Date(L.started_at * 1000).toLocaleTimeString();
      let txt = `${when} (${L.trigger}${L.ranker ? ", " + L.ranker : ""}): ` +
                `${L.candidates} candidates`;
      txt += L.picked.length
        ? `, queued ${L.picked.length}: ${L.picked.map((p) => p.title).join(" | ")}`
        : ", queued nothing";
      if (L.notes && L.notes.length) txt += `  [${L.notes.join("; ")}]`;
      $("reco-last").textContent = txt;
    }
    $("reco-run").classList.toggle("hidden", !!s.running);
    if (s.running) setTimeout(refreshReco, 4000);
  } catch (_) { /* the stats line reports connectivity */ }
}

/* --------------------------------------------------------------- wire --- */
on("probe", "click", () => doProbe($("url").value));
on("url", "keydown", (e) => { if (e.key === "Enter") doProbe($("url").value); });
on("single-btn", "click", () => {
  $("url").value = probed.single_video_url;
  doProbe(probed.single_video_url);
});
on("sel-all", "click", () => {
  $("entries").querySelectorAll("input").forEach((c) => (c.checked = true)); updateCount();
});
on("sel-none", "click", () => {
  $("entries").querySelectorAll("input").forEach((c) => (c.checked = false)); updateCount();
});
["mode", "res", "rate"].forEach((id) => on(id, "change", updateHint));
on("q", "input", (e) => { flt.q = e.target.value.trim(); render(); });
on("chan", "change", (e) => { flt.chan = e.target.value; render(); });
on("sort", "change", (e) => { flt.sort = e.target.value; render(); });

/* ------------------------------------------------------ category chips -- */
const CATS = ["comedy", "gaming", "horror", "internet", "stories", "music", "tech", "news", "other"];
function renderChips(lib) {
  const box = $("chips");
  if (!box) return;
  const n = {};
  lib.forEach((j) => { if (j.category) n[j.category] = (n[j.category] || 0) + 1; });
  const audioN = lib.filter((j) => j.listenable).length;
  const unclass = lib.filter((j) => !j.category).length;
  let html = `<button class="chip ${flt.cat ? "" : "on"}" data-cat="">All ${lib.length}</button>`;
  html += `<button class="chip ${flt.audio ? "on" : ""}" data-audio="1" title="works with the screen off">&#127911; Audio ok ${audioN}</button>`;
  if (OFFLINE_OK) {
    const devN = lib.filter((j) => onDevice(j.id)).length;
    html += `<button class="chip ${flt.device ? "on" : ""}" data-device="1" title="saved on this device, plays offline">${ICON_DEVICE} On device ${devN}</button>`;
  }
  CATS.forEach((c) => { if (n[c]) html += `<button class="chip ${flt.cat === c ? "on" : ""}" data-cat="${c}">${c} ${n[c]}</button>`; });
  if (unclass) html += `<button class="chip ghosty ai-only" id="classify-run" title="tag them with the local model">tag ${unclass} untagged</button>`;
  box.innerHTML = html;
}
document.addEventListener("click", async (e) => {
  const c = e.target.closest("[data-cat]");
  if (c) { flt.cat = c.getAttribute("data-cat"); flt.series = ""; render(); return; }
  const a = e.target.closest("[data-audio]");
  if (a) { flt.audio = !flt.audio; render(); return; }
  const dv = e.target.closest("[data-device]");
  if (dv) { flt.device = !flt.device; render(); return; }
  const r = e.target.closest("#classify-run");
  if (r) {
    r.disabled = true; r.textContent = "tagging...";
    try {
      const res = await fetch("/api/classify/run", { method: "POST",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify({ limit: 24 }) });
      const j = await res.json();
      r.textContent = `tagged ${j.classified}, ${j.remaining} left`;
    } catch (_) { r.textContent = "tagging failed"; }
    r.disabled = false;
    return;
  }
  const sp = e.target.closest("[data-series]");
  if (sp) { flt.series = sp.getAttribute("data-series"); flt.cat = ""; flt.audio = false; render(); }
});

/* ------------------------------------------------------------- series --- */
function seriesKey(name) { return (name || "").toLowerCase().replace(/[^a-z0-9]+/g, "-"); }

/* The "miss" box now lives inside a show panel on Watch; showing results has
   to open the panel, not just the box. */
function openMissBox(box) {
  box.classList.remove("hidden");
  const sb = box.closest(".showbox");
  if (sb) {
    const panel = sb.querySelector(".showpanel");
    if (panel) panel.classList.remove("hidden");
    const head = sb.querySelector("[data-showopen]");
    if (head) { head.classList.add("open"); head.setAttribute("aria-expanded", "true"); }
  }
}

document.addEventListener("click", async (e) => {
  const pa = e.target.closest("[data-playall]");
  if (pa) { playSeries(pa.getAttribute("data-playall")); closeShowModal(); return; }

  const gm = e.target.closest("[data-getmissing]");
  if (!gm) return;
  const name = gm.getAttribute("data-getmissing");
  const box = $("miss-" + seriesKey(name));
  gm.disabled = true; gm.textContent = "searching...";
  try {
    const r = await api("/api/series/missing", { method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ series: name, channel: gm.getAttribute("data-ch"),
        parts: gm.getAttribute("data-parts").split(",").map(Number) }) });
    const found = (r.items || []).filter((c) => c.video_id);
    if (!found.length) {
      box.innerHTML = `<div class="hint">Could not find those parts on YouTube.</div>`;
    } else {
      box.innerHTML = `<div class="row" style="margin:2px 0 6px">
          <button class="mini go" data-dlall="${esc(name)}">Download all ${found.length}</button>
          <span class="hint" style="margin:0">check the titles first - matched by search</span>
        </div>` + found.map((c) => `<div class="sgcard">
          <div class="sgthumb"><img loading="lazy" src="${safeUrl(c.thumbnail)}" alt="" onerror="this.remove()">
            ${c.duration ? `<span class="dur">${fmtDur(c.duration)}</span>` : ""}</div>
          <div class="sgbody">
            <div class="sgtitle"><span class="ptag">part ${c.part}</span> ${esc(c.title)}</div>
            <div class="sgsub">${esc(c.channel || "")}</div>
            <div class="sgacts">
              ${c.retry_job
                ? `<button class="mini go" data-retry="${esc(c.retry_job)}" title="${esc(c.retry_reason || "")}">Retry (failed before)</button>`
                : `<button class="mini go" data-getone='${esc(JSON.stringify(c))}'>Download</button>`}
              <a href="${safeUrl(c.url)}" target="_blank" rel="noopener"><button class="mini">Preview &#8599;</button></a>
            </div>
          </div></div>`).join("");
      box._found = found;
    }
    openMissBox(box); smRefreshBody();
  } catch (err) { box.innerHTML = `<div class="hint">${esc(err.message)}</div>`; openMissBox(box); smRefreshBody(); }
  gm.disabled = false; gm.textContent = "Search again";
});

async function enqueueMany(list) {
  return api("/api/enqueue", { method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ profile: { mode: "video" },
      items: list.map((c) => ({ url: c.url, title: c.title,
        thumbnail: c.thumbnail, duration: c.duration })) }) });
}
document.addEventListener("click", async (e) => {
  const rt = e.target.closest("[data-retry]");
  if (rt) {
    rt.disabled = true; rt.textContent = "retrying";
    try { await api(`/api/jobs/${rt.getAttribute("data-retry")}/requeue`, { method: "POST" }); rt.textContent = "queued"; }
    catch (err) { rt.disabled = false; rt.textContent = "Retry"; alert(err.message); }
    return;
  }
  const one = e.target.closest("[data-getone]");
  if (one) {
    one.disabled = true; one.textContent = "queued";
    try { await enqueueMany([JSON.parse(one.getAttribute("data-getone"))]); }
    catch (err) { one.disabled = false; one.textContent = "Download"; alert(err.message); }
    return;
  }
  const all = e.target.closest("[data-dlall]");
  if (!all) return;
  const box = $("miss-" + seriesKey(all.getAttribute("data-dlall")));
  const found = (box && box._found) || [];
  if (!found.length) return;
  all.disabled = true; all.textContent = "queueing...";
  try {
    const fresh = found.filter((c) => !c.retry_job);
    for (const c of found.filter((c) => c.retry_job))
      await api(`/api/jobs/${c.retry_job}/requeue`, { method: "POST" });
    if (fresh.length) await enqueueMany(fresh);
    all.textContent = `queued ${found.length}`;
    box.querySelectorAll("[data-getone],[data-retry]").forEach((b) => { b.disabled = true; b.textContent = "queued"; });
    toast(`Queued ${found.length}`);
  } catch (err) { all.disabled = false; all.textContent = "Download all"; alert(err.message); }
});
/* A show's clips now live ONLY here, so the row has to open into them. Same
   order as "Play in order", and tapping a clip plays the show FROM that clip. */
function renderClips(name) {
  const box = $("clips-" + seriesKey(name)); if (!box) return;
  const items = seriesItems(name);
  box.innerHTML = items.map((j, i) => `<div class="mrow" data-playfrom="${esc(name)}" data-i="${i}">
      <span class="mn">${j.part_no != null ? "P" + j.part_no : "&middot;"}</span>
      <img class="mthumb" loading="lazy" src="/api/jobs/${j.id}/thumb" alt="" onerror="this.remove()">
      <span class="mmain"><b>${esc((j.title || "").split("|")[0].trim() || j.title)}</b>
        <i>${j.duration ? fmtDur(j.duration) : ""}${j.delivered_count ? " &middot; opened " + j.delivered_count + "x" : ""}${savedBadges(j, "svdinline")}</i></span>
      <a class="clipsave" href="/api/jobs/${j.id}/file?n=${i + 1}&of=${items.length}" download
         title="save as ${String(i + 1).padStart(Math.max(2, String(items.length).length), "0")}- ..."
         data-nosel="1">&#8681;</a>
    </div>`).join("");
}
document.addEventListener("click", (e) => {
  const ex = e.target.closest("[data-expand]");
  if (ex) {
    const name = ex.getAttribute("data-expand");
    const box = $("clips-" + seriesKey(name));
    const open = box.classList.contains("hidden");
    if (open) renderClips(name);
    box.classList.toggle("hidden", !open);
    ex.classList.toggle("open", open);
    return;
  }
  if (e.target.closest("[data-nosel]")) return;
  const pf = e.target.closest("[data-playfrom]");
  if (pf) {
    const items = seriesItems(pf.getAttribute("data-playfrom"));
    playQueue = items.map((j) => j.id);
    playIdx = +pf.getAttribute("data-i");
    openPlayer(items[playIdx], true);
    closeShowModal();
    return;
  }
  const go = e.target.closest("[data-goto]");
  if (go) { e.preventDefault(); setTab(go.getAttribute("data-goto")); }
});

on("add", "click", async () => {
  let items = selectedEntries();
  if (!items.length) return;
  // the playlist is what makes these a series, so it travels with each item
  if (probed && probed.kind === "playlist" && probed.id) {
    const pl = { id: probed.id, title: probed.title, count: probed.count };
    items = items.map((it) => ({ ...it, playlist: { ...pl, index: it.index } }));
  }
  if (probed && probed.is_live && $("from-start").checked) {
    if (probed.from_start_url) {
      items[0] = { ...items[0], url: probed.from_start_url,
                   title: (items[0].title || "") + " (from start)" };
    }
  }
  $("add").disabled = true;
  try {
    await api("/api/enqueue", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ items, profile: profile() }),
    });
    $("result").classList.add("hidden");
    $("url").value = "";
    probed = null;
    // stay on Add: the user often queues several in a row. The Queue tab badge ticks up.
    toast(`Queued ${items.length}. Paste the next one.`);
  } catch (e) {
    alert(e.message);
  } finally {
    $("add").disabled = false;
  }
});

on("like-only", "click", async () => {
  if (!probed || probed.kind !== "video") return;
  const b = $("like-only");
  b.disabled = true;
  b.textContent = "recording...";
  try {
    const r = await api("/api/like", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url: probed.url }),
    });
    b.innerHTML = `&#128077; recorded${r.channel ? " (" + esc(r.channel) + " noted)" : ""}`;
  } catch (e) {
    b.disabled = false;
    b.innerHTML = "&#128077; Seen it, more like this";
    alert(e.message);
  }
});

on("reco-run", "click", async () => {
  try { await api("/api/reco/run", { method: "POST" }); }
  catch (e) { alert(e.message); }
  refreshReco();
});

/* ------------------------------------------------------ nightly offers -- */
let offers = [];
async function loadOffers() {
  const box = document.getElementById("offers");
  if (!box) return;
  let d;
  try { d = await (await fetch("/api/reco/offers")).json(); } catch (_) { return; }
  offers = d.items || [];
  if (!offers.length) {
    box.innerHTML = `<div class="hint">Nothing waiting. The overnight run (or "Find me something" above) fills this.</div>`;
    return;
  }
  box.innerHTML = offers.map((c) => offerCard(c)).join("");
}
/* Fun offers sit on Add, learning ones on Learn; same card, and the lane
   rides along so a learning offer downloads into Learn. */
/* The length sits beside the channel because it is what the user decides on; the
   topic says why it is here; "Not for me" is a small X, not a third equal button. */
function offerCard(c, lane) {
  return `<div class="sgcard" data-offer="${esc(c.video_id)}"${lane ? ` data-lane="${lane}"` : ""}>
      <div class="sgthumb"><img loading="lazy" src="${safeUrl(c.thumbnail)}" alt="" onerror="this.remove()"></div>
      <div class="sgbody">
        ${c.topic ? `<div class="sgtopic">${esc(c.topic)}</div>` : ""}
        <div class="sgtitle">${esc(c.title)}</div>
        <div class="sgsub">${[c.channel && c.channel !== "?" ? esc(c.channel) : "",
          c.duration ? `<b>${fmtDur(c.duration)}</b>` : ""].filter(Boolean).join(" &middot; ")}</div>
        ${c.reason ? `<div class="sgwhy">${esc(c.reason)}</div>` : ""}
        <div class="sgacts">
          <button class="mini" data-offerpv="${esc(c.video_id)}">Preview</button>
          <button class="mini go" data-offerget="${esc(c.video_id)}">Download</button>
          <button class="mini sgno" data-offerno="${esc(c.video_id)}" title="Not for me" aria-label="Not for me">${ICON.stop}</button>
        </div>
      </div>
    </div>`;
}
const findOffer = (vid) => offers.concat(learnOffers).find((c) => c.video_id === vid);
document.addEventListener("click", async (e) => {
  // a sample cut is cached locally, so deciding never means opening YouTube
  const pv = e.target.closest("[data-offerpv]");
  if (pv) {
    const c = findOffer(pv.getAttribute("data-offerpv"));
    if (!c) return;
    const card = pv.closest(".sgcard");
    pv.disabled = true; pv.textContent = "fetching sample...";
    try {
      const r = await api(`/api/reco/preview/${c.video_id}`, { method: "POST" });
      const thumb = card.querySelector(".sgthumb");
      thumb.classList.add("pv");
      thumb.innerHTML = `<video controls autoplay playsinline preload="auto" src="${esc(r.url)}"></video>`;
      const at = r.starts.map(fmtDur).join(" \u00b7 ");
      const lbl = document.createElement("div");
      lbl.className = "sgpv";
      lbl.textContent = r.starts.length > 1
        ? `Sample: ${r.bit} s from ${at}`
        : `Sample: first ${r.bit} s`;
      card.classList.add("pvon");
      card.querySelector(".sgbody").prepend(lbl);
      pv.remove();
    } catch (err) { pv.disabled = false; pv.textContent = "Preview"; alert(err.message); }
    return;
  }
  const g = e.target.closest("[data-offerget]");
  if (g) {
    const c = findOffer(g.getAttribute("data-offerget"));
    if (!c) return;
    const lane = g.closest(".sgcard").dataset.lane || null;
    g.disabled = true; g.textContent = "queued";
    try {
      await api("/api/enqueue", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ profile: { mode: "video" },
          items: [{ url: c.url, title: c.title, thumbnail: c.thumbnail, duration: c.duration, lane }] }) });
      g.closest(".sgcard").style.opacity = ".5";
      toast("Queued");
    } catch (err) { g.disabled = false; g.textContent = "Download"; alert(err.message); }
    return;
  }
  const no = e.target.closest("[data-offerno]");
  if (no) {
    const vid = no.getAttribute("data-offerno");
    no.closest(".sgcard").remove();
    offers = offers.filter((c) => c.video_id !== vid);
    learnOffers = learnOffers.filter((c) => c.video_id !== vid);
    fetch(`/api/reco/offers/${vid}/dismiss`, { method: "POST" }).catch(() => {});
  }
});

/* ---------------------------------------------------------------- tabs -- */
const TABS = ["watch", "learn", "music", "queue", "add"];
let tab = "watch";
function setTab(t) {
  if (!TABS.includes(t)) return;
  tab = t;
  TABS.forEach((x) => $("tab-" + x).classList.toggle("hidden", x !== t));
  document.querySelectorAll(".tb").forEach((b) => {
    const on = b.getAttribute("data-tab") === t;
    b.classList.toggle("on", on);
    b.setAttribute("aria-selected", on ? "true" : "false");
  });
  try { localStorage.setItem("ytdl-tab", t); } catch (_) {}
  const _h = "#/" + t;
  if (location.hash !== _h) { try { history.replaceState(null, "", _h); } catch (_) {} }
  window.scrollTo(0, 0);
  if (t === "learn") { renderLearn(); loadLearn(); }
  if (t === "music") { renderMusic(); loadPlaylists().then(renderMusic); }
  if (t === "queue") renderDevice();
  if (t === "add") { loadOffers(); loadPrefs(); }
}
document.querySelectorAll(".tb").forEach((b) =>
  b.addEventListener("click", () => setTab(b.getAttribute("data-tab"))));

/* --------------------------------------------------------------- music -- */
/* Groups: auto by artist (the channel) and by mood (the model's music_tag), and
   their own playlists (stored). Tapping a track plays the list it sits in, in
   order; Shuffle starts anywhere. */
function isMusic(j) { return j.category === "music" || isAudioFile(j); }
function musicItems() {
  const sc = seriesCounts();
  return [...jobs.values()]
    .filter((j) => j.status === "done" && !inShow(j, sc) && isMusic(j))
    .sort((a, b) => b.created_at - a.created_at);
}
let playlists = [];
async function loadPlaylists() {
  try { playlists = (await api("/api/playlists")).playlists || []; } catch (_) {}
}
let musicView = { mode: "all", group: null };
let musicVisible = [];

function groupsOf(items, keyFn, fallback) {
  const m = new Map();
  for (const j of items) {
    const k = keyFn(j) || fallback;
    if (!m.has(k)) m.set(k, []);
    m.get(k).push(j);
  }
  return [...m.entries()].sort((a, b) => b[1].length - a[1].length || a[0].localeCompare(b[0]));
}
function trackRow(j, i, inPlaylist) {
  const tag = j.music_tag && j.music_tag !== "other" ? ` &middot; ${esc(j.music_tag)}` : "";
  const acts = inPlaylist
    ? `<button class="mact" data-plup="${i}" title="move up">&#9650;</button>
       <button class="mact" data-pldn="${i}" title="move down">&#9660;</button>
       <button class="mact" data-plrm="${j.id}" title="remove from playlist">&#10005;</button>`
    : `<button class="mact" data-pladd="${j.id}" title="add to a playlist">+</button>`;
  const dev = OFFLINE_OK ? `<button class="mact${onDevice(j.id) ? " on" : ""}" data-dev="${j.id}" title="${onDevice(j.id) ? "on this device" : "save to this device"}">${ICON_DEVICE}</button>` : "";
  return `<div class="mrow" data-mplay="${i}">
    <span class="mn">${i + 1}</span>
    <img class="mthumb" loading="lazy" src="/api/jobs/${j.id}/thumb" alt="" onerror="this.remove()">
    <span class="mmain"><b>${esc(j.title)}</b><i>${esc(j.channel_name || "")}${tag}</i></span>
    ${savedBadges(j, "svdinline")}
    <span class="mdur">${j.duration ? fmtDur(j.duration) : ""}</span>
    ${dev}${acts}
  </div>`;
}
function renderMusic() {
  const box = $("mlist");
  if (!box) return;
  const all = musicDeviceOnly ? musicItems().filter((j) => onDevice(j.id)) : musicItems();
  const line = $("music-line"), head = $("mhead"), play = $("mplay"), groups = $("mgroups");
  const md = $("m-device");
  if (md) { md.classList.toggle("hidden", !OFFLINE_OK); md.classList.toggle("on", musicDeviceOnly); }
  document.querySelectorAll("[data-mseg]").forEach((b) =>
    b.classList.toggle("on", b.dataset.mseg === musicView.mode));
  const mode = musicView.mode, inGroup = musicView.group != null, isPl = mode === "playlists";
  head.classList.toggle("hidden", !inGroup);
  $("mnewpl").classList.toggle("hidden", !(isPl && !inGroup));
  $("mpl-rename").classList.toggle("hidden", !(isPl && inGroup));
  $("mpl-save").classList.toggle("hidden", !(isPl && inGroup && OFFLINE_OK));
  $("mpl-delete").classList.toggle("hidden", !(isPl && inGroup));
  if (!(isPl && inGroup)) $("mrename").classList.add("hidden");
  let tracks = null, title = "";
  if (mode === "all") { tracks = all; title = "All audio"; }
  else if (inGroup) {
    if (mode === "artists") { tracks = all.filter((j) => (j.channel_name || "Unknown artist") === musicView.group); title = musicView.group; }
    else if (mode === "moods") { tracks = all.filter((j) => (j.music_tag || "untagged") === musicView.group); title = musicView.group; }
    else {
      const pl = playlists.find((p) => p.id === musicView.group);
      if (!pl) { musicView.group = null; return renderMusic(); }
      tracks = pl.items.map((id) => jobs.get(id)).filter(Boolean); title = pl.name;
    }
  }
  if (tracks) {
    groups.innerHTML = "";
    musicVisible = tracks.map((j) => j.id);
    $("mgname").textContent = title;
    $("mgcount").textContent = `${tracks.length} track${tracks.length === 1 ? "" : "s"}`;
    play.classList.toggle("hidden", !tracks.length);
    if (line) line.textContent = mode === "all"
      ? (tracks.length ? `${tracks.length} track${tracks.length === 1 ? "" : "s"}. Tap one to play the list from there.`
                       : "Nothing to listen to yet. Add a link with Mode = Audio (mp3), or tag a video as music in Watch.")
      : "";
    box.innerHTML = tracks.length ? tracks.map((j, i) => trackRow(j, i, isPl)).join("")
      : (isPl ? `<div class="empty">Empty playlist. Use + on any track to add it.</div>` : "");
    return;
  }
  box.innerHTML = ""; play.classList.add("hidden"); musicVisible = [];
  let rows;
  if (mode === "artists") rows = groupsOf(all, (j) => j.channel_name, "Unknown artist").map(([k, v]) => ({ key: k, name: k, n: v.length, thumb: v[0].id }));
  else if (mode === "moods") rows = groupsOf(all, (j) => j.music_tag, "untagged").map(([k, v]) => ({ key: k, name: k, n: v.length, thumb: v[0].id }));
  else rows = playlists.map((p) => ({ key: p.id, name: p.name, n: p.items.length, thumb: p.items[0] }));
  if (line) line.textContent = rows.length
    ? `${rows.length} ${isPl ? "playlist" : "group"}${rows.length === 1 ? "" : "s"}`
    : (isPl ? "No playlists yet. Make one below, then use + on any track." : "Nothing to group yet.");
  groups.innerHTML = rows.map((r) => `<div class="grow" data-mgroup="${esc(r.key)}">
      ${r.thumb ? `<img class="mthumb" loading="lazy" src="/api/jobs/${r.thumb}/thumb" alt="" onerror="this.remove()">`
                : `<span class="mthumb gph">&#9834;</span>`}
      <span class="mmain"><b>${esc(r.name)}</b><i>${r.n} track${r.n === 1 ? "" : "s"}</i></span>
      <span class="chev">&rsaquo;</span>
    </div>`).join("");
}
const JSON_H = { "Content-Type": "application/json" };
on("tab-music", "click", async (e) => {
  const seg = e.target.closest("[data-mseg]");
  if (seg) { musicView = { mode: seg.dataset.mseg, group: null }; renderMusic(); return; }
  const g = e.target.closest("[data-mgroup]");
  if (g) { musicView.group = g.dataset.mgroup; renderMusic(); return; }
  const up = e.target.closest("[data-plup]"), dn = e.target.closest("[data-pldn]");
  if (up || dn) {
    const i = +(up ? up.dataset.plup : dn.dataset.pldn), k = up ? i - 1 : i + 1;
    const pl = playlists.find((p) => p.id === musicView.group);
    if (!pl || k < 0 || k >= pl.items.length) return;
    [pl.items[i], pl.items[k]] = [pl.items[k], pl.items[i]];
    renderMusic();
    await api(`/api/playlists/${pl.id}`, { method: "PATCH", headers: JSON_H, body: JSON.stringify({ items: pl.items }) }).catch((err) => alert(err.message));
    return;
  }
  const rm = e.target.closest("[data-plrm]");
  if (rm) {
    const pl = playlists.find((p) => p.id === musicView.group);
    if (!pl) return;
    pl.items = pl.items.filter((id) => id !== rm.dataset.plrm);
    renderMusic();
    await api(`/api/playlists/${pl.id}/items/${rm.dataset.plrm}`, { method: "DELETE" }).catch((err) => alert(err.message));
    return;
  }
  const add = e.target.closest("[data-pladd]");
  if (add) { openPlSheet(add.dataset.pladd); return; }
  const row = e.target.closest("[data-mplay]");
  if (row) startQueue(musicVisible, +row.dataset.mplay, false);
});
on("mback", "click", () => { musicView.group = null; renderMusic(); });
on("mplay-all", "click", () => startQueue(musicVisible, 0, false));
on("mshuffle-all", "click", () => startQueue(musicVisible, 0, true));
on("mnewpl-add", "click", async () => {
  const name = $("mnewpl-name").value.trim();
  if (!name) return;
  await api("/api/playlists", { method: "POST", headers: JSON_H, body: JSON.stringify({ name }) }).catch((err) => alert(err.message));
  $("mnewpl-name").value = "";
  await loadPlaylists(); renderMusic();
});
on("mnewpl-name", "keydown", (e) => { if (e.key === "Enter") $("mnewpl-add").click(); });
on("mpl-rename", "click", () => {
  const pl = playlists.find((p) => p.id === musicView.group);
  if (!pl) return;
  $("mrename-in").value = pl.name;
  $("mrename").classList.toggle("hidden");
});
on("mrename-save", "click", async () => {
  const pl = playlists.find((p) => p.id === musicView.group), name = $("mrename-in").value.trim();
  if (!pl || !name) return;
  pl.name = name; $("mrename").classList.add("hidden"); renderMusic();
  await api(`/api/playlists/${pl.id}`, { method: "PATCH", headers: JSON_H, body: JSON.stringify({ name }) }).catch((err) => alert(err.message));
});
let plDelArm = null;
on("mpl-delete", "click", async () => {
  const b = $("mpl-delete"), pid = musicView.group;
  if (!pid) return;
  if (plDelArm !== pid) {
    plDelArm = pid; b.textContent = "Tap again"; b.classList.add("danger");
    setTimeout(() => { if (plDelArm === pid) { plDelArm = null; b.textContent = "Delete"; b.classList.remove("danger"); } }, 3000);
    return;
  }
  plDelArm = null; b.textContent = "Delete"; b.classList.remove("danger");
  await api(`/api/playlists/${pid}`, { method: "DELETE" }).catch((err) => alert(err.message));
  playlists = playlists.filter((p) => p.id !== pid);
  musicView.group = null; renderMusic();
});

/* ---- add-to-playlist sheet ---- */
let plsFor = null;
function openPlSheet(jid) {
  plsFor = jid;
  const j = jobs.get(jid);
  $("pls-title").textContent = j ? `Add "${j.title}" to` : "Add to playlist";
  renderPlSheet();
  $("plsheet").classList.remove("hidden");
}
function renderPlSheet() {
  $("pls-list").innerHTML = playlists.length
    ? playlists.map((p) => `<label class="plsrow"><input type="checkbox" data-plst="${p.id}" ${p.items.includes(plsFor) ? "checked" : ""}><span>${esc(p.name)}</span><i>${p.items.length}</i></label>`).join("")
    : `<div class="hint" style="margin:0">No playlists yet. Create one below.</div>`;
}
on("pls-list", "change", async (e) => {
  const cb = e.target.closest("[data-plst]");
  if (!cb || !plsFor) return;
  const pl = playlists.find((p) => p.id === cb.dataset.plst);
  if (!pl) return;
  if (cb.checked) {
    pl.items.push(plsFor);
    await api(`/api/playlists/${pl.id}/items`, { method: "POST", headers: JSON_H, body: JSON.stringify({ job_id: plsFor }) }).catch((err) => alert(err.message));
  } else {
    pl.items = pl.items.filter((id) => id !== plsFor);
    await api(`/api/playlists/${pl.id}/items/${plsFor}`, { method: "DELETE" }).catch((err) => alert(err.message));
  }
  renderPlSheet();
  if (tab === "music") renderMusic();
});
on("pls-create", "click", async () => {
  const name = $("pls-new").value.trim();
  if (!name || !plsFor) return;
  await api("/api/playlists", { method: "POST", headers: JSON_H, body: JSON.stringify({ name, items: [plsFor] }) }).catch((err) => alert(err.message));
  $("pls-new").value = "";
  await loadPlaylists(); renderPlSheet();
  if (tab === "music") renderMusic();
  toast(`Added to ${name}`);
});
on("pls-new", "keydown", (e) => { if (e.key === "Enter") $("pls-create").click(); });
on("pls-close", "click", () => $("plsheet").classList.add("hidden"));
on("plsheet", "click", (e) => { if (e.target === $("plsheet")) $("plsheet").classList.add("hidden"); });

/* ------------------------------------------------------ ask the picker -- */
// Asking used to feed the AUTO-PICK pipeline, so a request went away and queued
// things by itself. Asking should SHOW options. This renders them and downloads
// nothing until a card is tapped.
let suggestions = [];
function renderSuggest() {
  const box = $("sg-list"); if (!box) return;
  if (!suggestions.length) { box.innerHTML = ""; return; }
  box.innerHTML = suggestions.map((c, i) => `<div class="sgcard">
      <div class="sgthumb"><img loading="lazy" src="${safeUrl(c.thumbnail)}" alt="" onerror="this.remove()">
        ${c.duration ? `<span class="dur">${fmtDur(c.duration)}</span>` : ""}</div>
      <div class="sgbody">
        <div class="sgtitle">${esc(c.title)}</div>
        <div class="sgsub">${esc(c.channel || "")}</div>
        ${c.reason ? `<div class="sgwhy">${esc(c.reason)}</div>` : ""}
        <div class="sgacts">
          <button class="mini go" data-get="${i}">Download</button>
          <a href="https://www.youtube.com/watch?v=${esc(c.video_id)}" target="_blank"
             rel="noopener"><button class="mini">Preview &#8599;</button></a>
        </div>
      </div>
    </div>`).join("");
}
/* Conversational find-me-something: a short back-and-forth that ends in cards,
   and quietly saves standing preferences ("less reaction videos") the user states. */
let chatMsgs = [];
function renderChat() {
  const box = $("chatlog"); if (!box) return;
  box.innerHTML = chatMsgs.map((m) =>
    `<div class="bubble ${m.role}">${esc(m.content)}</div>`).join("");
  box.scrollTop = box.scrollHeight;
}
on("want-go", "click", async () => {
  const b = $("want-go"), inp = $("want"), v = (inp.value || "").trim();
  if (!v) return;
  chatMsgs.push({ role: "user", content: v });
  inp.value = ""; renderChat();
  b.disabled = true; b.textContent = "...";
  chatMsgs.push({ role: "assistant", content: "..." }); renderChat();
  try {
    const r = await api("/api/reco/chat", { method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ messages: chatMsgs.filter((m) => m.content !== "...") }) });
    chatMsgs.pop();                                   // drop the "..." placeholder
    let reply = r.reply || (r.action === "search" ? "Here you go." : "");
    if ((r.saved_prefs || []).length) {
      reply += "  (saved: " + r.saved_prefs.map((p) => p.text).join(", ") + ")";
      loadPrefs();
    }
    chatMsgs.push({ role: "assistant", content: reply }); renderChat();
    if (r.action === "search") {
      suggestions = r.items || [];
      renderSuggest();
      const st = $("reco-last");
      if (st) st.textContent = suggestions.length ? `${suggestions.length} picks` : "nothing matched";
    }
  } catch (e) {
    chatMsgs.pop();
    chatMsgs.push({ role: "assistant", content: "hmm, that failed: " + e.message });
    renderChat();
  }
  b.disabled = false; b.textContent = "Send";
});
on("chat-reset", "click", () => { chatMsgs = []; suggestions = []; renderChat(); renderSuggest();
  const st = $("reco-last"); if (st) st.textContent = ""; });

/* ---- preferences ---- */
async function loadPrefs() {
  const box = $("preflist"); if (!box) return;
  let d; try { d = await (await fetch("/api/prefs")).json(); } catch (_) { return; }
  const ps = d.prefs || [];
  box.innerHTML = ps.length ? ps.map((p) =>
    `<div class="prefrow"><span class="prefpol ${p.polarity}">${p.polarity}</span>
      <span class="preftext">${esc(p.text)}</span>
      <button class="mini" data-prefdel="${p.id}">&#10005;</button></div>`).join("")
    : `<div class="hint">None yet. Say "less reaction videos" in the chat, or add one below.</div>`;
}
on("pref-add", "click", async () => {
  const inp = $("pref-in"), v = (inp.value || "").trim();
  if (!v) return;
  const low = v.toLowerCase();
  const polarity = /\b(more|love|like)\b/.test(low) ? "more" : "less";
  const terms = v.replace(/\b(less|more|no|stop|fewer|love|like|showing)\b/gi, "")
                 .split(/[,/]/).map((x) => x.trim()).filter(Boolean);
  await api("/api/prefs", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text: v, polarity, terms }) }).catch((e) => alert(e.message));
  inp.value = ""; loadPrefs();
});
document.addEventListener("click", async (e) => {
  const d = e.target.closest("[data-prefdel]");
  if (!d) return;
  await fetch(`/api/prefs/${d.getAttribute("data-prefdel")}`, { method: "DELETE" }).catch(() => {});
  loadPrefs();
});
on("pref-in", "keydown", (e) => { if (e.key === "Enter") $("pref-add").click(); });
document.addEventListener("click", async (e) => {
  const g = e.target.closest("[data-get]");
  if (!g) return;
  const c = suggestions[+g.getAttribute("data-get")];
  if (!c) return;
  g.disabled = true; g.textContent = "queued";
  try {
    await api("/api/enqueue", { method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ profile: { mode: "video" },
        items: [{ url: c.url, title: c.title, thumbnail: c.thumbnail,
                  duration: c.duration }] }) });
    toast("Queued");
  } catch (err) { g.disabled = false; g.textContent = "Download"; alert(err.message); }
});
on("want", "keydown", (e) => { if (e.key === "Enter") $("want-go").click(); });

/* -------------------------------------------------------------- offline -- */
/* Only on a secure origin (https or localhost): browsers refuse
   service workers and media storage on plain LAN http, so there Save is just
   not offered. Saved media lives in Cache Storage under the SAME urls the
   player already uses; the worker answers from cache when it can, so playback,
   subtitles and resume need no special offline path. */
const OFFLINE_OK = !!(window.isSecureContext && navigator.serviceWorker && window.caches);
const REG_KEY = "ytdl.offline", SNAP_KEY = "ytdl.snapshot", PEND_KEY = "ytdl.pendingProgress", AK_KEY = "ytdl.autokeep";
const lsGet = (k, d) => { try { const v = localStorage.getItem(k); return v ? JSON.parse(v) : d; } catch (_) { return d; } };
const lsSet = (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)); } catch (_) {} };
const MEDIA_CACHE = "media-v1";
const mediaUrl = (id, kind) => `${location.origin}/api/jobs/${id}/${kind}`;
let registry = lsGet(REG_KEY, {});
let offline = !navigator.onLine;
let musicDeviceOnly = false;
let akCfg = Object.assign({ on: true, n: 5, cap: 4 }, lsGet(AK_KEY, {}));
const saveRegistry = () => lsSet(REG_KEY, registry);

if (OFFLINE_OK) navigator.serviceWorker.register("/sw.js").catch((e) => console.warn("sw:", e));
// a fresh install asks for the admin password straight away; a signed-out
// device is asked once per tab, then again only when it tries to change something
if (window.ytdlAuth) ytdlAuth.gate();

function setOffline(v) {
  if (offline === v) return;
  offline = v;
  $("offbar").classList.toggle("hidden", !v);
  if (v) { flt.device = true; musicDeviceOnly = true; hydrateFromSnapshot(); }
  else { flushProgress(); scheduleAutoKeep(); }
  render();
}
window.addEventListener("online", () => setOffline(false));
window.addEventListener("offline", () => setOffline(true));

/* the library arrives over the event stream, which is exactly what is gone
   when offline: keep a slim copy of it so the lists still render */
const SNAP_KEYS = ["id", "title", "channel_name", "duration", "filename", "filesize", "category",
  "music_tag", "listenable", "series", "part_no", "part_total", "status", "created_at",
  "finished_at", "position", "completed", "subs", "note", "video_id", "rating", "saved_phone", "saved_pc"];
function saveSnapshot(list) {
  lsSet(SNAP_KEY, list.filter((j) => j.status === "done").map((j) => {
    const o = {}; SNAP_KEYS.forEach((k) => { if (j[k] != null) o[k] = j[k]; }); return o;
  }));
}
function hydrateFromSnapshot() {
  if (jobs.size) return;
  lsGet(SNAP_KEY, []).forEach((j) => jobs.set(j.id, j));
  Object.values(registry).forEach((r) => { if (!jobs.has(r.id)) jobs.set(r.id, Object.assign({ status: "done" }, r)); });
  const pend = lsGet(PEND_KEY, {});
  Object.entries(pend).forEach(([id, p]) => {
    const j = jobs.get(id);
    if (!j) return;
    j.position = p.position;
    if (p.duration && p.position / p.duration >= 0.9) { j.completed = 1; j.position = 0; }
  });
}

/* progress made offline is kept per item and pushed when the server is back */
function queueProgress(id, position, duration, watched) {
  const p = lsGet(PEND_KEY, {});
  const w = ((p[id] && p[id].watched) || 0) + (watched || 0);
  p[id] = { position, duration, t: Date.now(), watched: w };
  lsSet(PEND_KEY, p);
}
async function flushProgress() {
  const p = lsGet(PEND_KEY, {});
  for (const id of Object.keys(p)) {
    try {
      const r = await fetch(`/api/jobs/${id}/progress`, { method: "POST", headers: JSON_H,
        body: JSON.stringify({ position: p[id].position, duration: p[id].duration,
                               watched: p[id].watched || 0, at: p[id].t / 1000 }) });
      if (r.ok || r.status === 404) delete p[id];
    } catch (_) { break; }
  }
  lsSet(PEND_KEY, p);
}

/* ---- saving: one at a time, counted through a transform so progress shows
   without buffering the file in memory; the cache writes as the bytes land ---- */
let saveQueue = [], saving = null, saveAbort = null, saveProg = null;
async function persistStorage() {
  try { if (navigator.storage && navigator.storage.persist) await navigator.storage.persist(); } catch (_) {}
}
function saveOffline(j, auto = false) {
  if (!OFFLINE_OK || !j || j.status !== "done" || !j.filename) return;
  if (registry[j.id]) {
    if (!auto && registry[j.id].auto) { registry[j.id].auto = false; saveRegistry(); }   // now their, never auto-evicted
    return;
  }
  if (saving === j.id || saveQueue.some((q) => q.id === j.id)) return;
  saveQueue.push({ id: j.id, auto });
  renderDevice(); runSaveQueue();
}
async function runSaveQueue() {
  if (saving || !saveQueue.length) return;
  const item = saveQueue.shift();
  saving = item.id; saveAbort = new AbortController();
  const j = jobs.get(item.id);
  try { if (j) await doSave(j, item.auto, saveAbort.signal); }
  catch (e) { if (e.name !== "AbortError") { console.warn("save failed", e); toast(`Could not save: ${e.message}`); } }
  saving = null; saveAbort = null; saveProg = null;
  renderDevice(); render();
  if (playing && jobs.get(playing)) syncSaveBtn(jobs.get(playing));
  runSaveQueue();
}
async function doSave(j, auto, signal) {
  await persistStorage();
  const cache = await caches.open(MEDIA_CACHE);
  const url = mediaUrl(j.id, "stream");
  const res = await fetch(url, { cache: "no-store", signal });
  if (res.status !== 200) throw new Error(`server said ${res.status}`);
  const total = +res.headers.get("content-length") || j.filesize || 0;
  const type = res.headers.get("content-type") || (isAudioFile(j) ? "audio/mpeg" : "video/mp4");
  let got = 0, last = 0;
  const counted = res.body.pipeThrough(new TransformStream({
    transform(chunk, ctrl) {
      got += chunk.byteLength; ctrl.enqueue(chunk);
      if (Date.now() - last > 400) { last = Date.now(); saveProg = { id: j.id, got, total }; renderDeviceBusy(); }
    },
  }));
  await cache.put(url, new Response(counted, { status: 200, headers: {
    "Content-Type": type, "Content-Length": String(total), "Accept-Ranges": "bytes" } }));
  for (const kind of ["thumb"].concat(j.subs ? ["subs"] : [])) {
    try { const r = await fetch(mediaUrl(j.id, kind), { signal }); if (r.ok) await cache.put(mediaUrl(j.id, kind), r); } catch (_) {}
  }
  const o = {}; SNAP_KEYS.forEach((k) => { if (j[k] != null) o[k] = j[k]; });
  registry[j.id] = Object.assign(o, { bytes: got || total, saved_at: Date.now(), auto });
  saveRegistry();
  if (!auto) toast("Saved to this device");
}
async function removeOffline(id) {
  if (saving === id && saveAbort) saveAbort.abort();
  saveQueue = saveQueue.filter((q) => q.id !== id);
  try {
    const cache = await caches.open(MEDIA_CACHE);
    for (const k of ["stream", "thumb", "subs"]) await cache.delete(mediaUrl(id, k));
  } catch (_) {}
  delete registry[id]; saveRegistry();
  renderDevice(); render();
  if (playing && jobs.get(playing)) syncSaveBtn(jobs.get(playing));
}

/* ---- auto-keep: playlists + the newest N unwatched, under the cap. Only
   auto-saved items are ever evicted; anything the user saved themselves stays. ---- */
let _akT = 0;
function scheduleAutoKeep() {
  if (!OFFLINE_OK || !akCfg.on || offline) return;
  clearTimeout(_akT); _akT = setTimeout(runAutoKeep, 6000);
}
async function runAutoKeep() {
  if (!OFFLINE_OK || !akCfg.on || offline || saving) return;
  const capB = (+akCfg.cap || 4) * 1e9;
  const sc = seriesCounts();
  const want = new Set();
  playlists.forEach((p) => p.items.forEach((id) => want.add(id)));
  [...jobs.values()]
    .filter((j) => j.status === "done" && j.filename && !j.completed && !inShow(j, sc))
    .sort((a, b) => (b.finished_at || b.created_at || 0) - (a.finished_at || a.created_at || 0))
    .slice(0, Math.max(0, +akCfg.n || 0))
    .forEach((j) => want.add(j.id));
  for (const r of Object.values(registry)) if (r.auto && !want.has(r.id)) await removeOffline(r.id);
  let used = Object.values(registry).reduce((n, r) => n + (r.bytes || 0), 0);
  for (const id of want) {
    if (registry[id] || saveQueue.some((q) => q.id === id)) continue;
    const j = jobs.get(id);
    if (!j || !j.filename) continue;
    const size = j.filesize || 0;
    if (used + size > capB) continue;
    used += size; saveOffline(j, true);
  }
}

/* ---- device card (Queue tab) ---- */
function renderDeviceBusy() {
  const busy = $("dev-busy");
  if (!busy) return;
  const q = saveQueue.length;
  const pct = saveProg && saveProg.total ? ` ${Math.round(saveProg.got / saveProg.total * 100)}%` : "";
  busy.textContent = saving ? `Saving ${((jobs.get(saving) || {}).title || saving)}${pct}${q ? `, ${q} more queued` : ""}` : "";
}
async function renderDevice() {
  const card = $("devcard");
  if (!card || tab !== "queue") return;
  const line = $("dev-line"), list = $("dev-list");
  if (!OFFLINE_OK) {
    line.innerHTML = `Offline saving only works when this page is opened at a secure <b>https</b> address, not ${location.origin}. ` +
      `<details class="why"><summary>why?</summary>Browsers refuse to store media for a page served over plain http, so the Save button is hidden here. Open the app at its https address (or mark this site as secure in your browser) and Save appears.</details>`;
    $("ak-row").classList.add("hidden"); $("dev-clear").classList.add("hidden"); list.innerHTML = ""; $("dev-busy").textContent = "";
    return;
  }
  $("ak-row").classList.remove("hidden");
  const items = Object.values(registry).sort((a, b) => b.saved_at - a.saved_at);
  $("dev-clear").classList.toggle("hidden", !items.length);
  const bytes = items.reduce((n, r) => n + (r.bytes || 0), 0);
  let quota = "";
  try {
    if (navigator.storage && navigator.storage.estimate) {
      const e = await navigator.storage.estimate();
      quota = ` The browser allows ${fmtBytes(e.quota || 0)} here.`;
    }
  } catch (_) {}
  line.textContent = `${items.length} item${items.length === 1 ? "" : "s"}, ${fmtBytes(bytes)} on this device.${quota}`;
  $("ak-on").checked = !!akCfg.on; $("ak-n").value = akCfg.n; $("ak-cap").value = akCfg.cap;
  renderDeviceBusy();
  list.innerHTML = items.map((r) => `<div class="mrow" data-play="${r.id}">
      <img class="mthumb" loading="lazy" src="/api/jobs/${r.id}/thumb" alt="" onerror="this.remove()">
      <span class="mmain"><b>${esc(r.title)}</b><i>${esc(r.channel_name || "")} &middot; ${fmtBytes(r.bytes)}${r.auto ? " &middot; auto" : ""}</i></span>
      <button class="mact" data-devrm="${r.id}" title="remove from this device">&#10005;</button>
    </div>`).join("") || `<div class="empty">Nothing saved here yet. Tap the save icon on any item, or let auto-keep do it.</div>`;
}
function syncSaveBtn(j) {
  const b = $("psave");
  if (!b) return;
  b.classList.toggle("hidden", !OFFLINE_OK);
  const on = onDevice(j.id);
  b.classList.toggle("on", on);
  b.textContent = on ? "On device" : (saving === j.id || saveQueue.some((q) => q.id === j.id)) ? "Saving..." : "Save offline";
}
document.addEventListener("click", async (e) => {
  const d = e.target.closest("[data-dev]");
  if (d) {
    e.stopPropagation();
    const id = d.dataset.dev;
    if (onDevice(id)) removeOffline(id); else saveOffline(jobs.get(id));
    return;
  }
  const rm = e.target.closest("[data-devrm]");
  if (rm) { e.stopPropagation(); removeOffline(rm.dataset.devrm); }
}, true);
on("psave", "click", () => { if (!playing) return; if (onDevice(playing)) removeOffline(playing); else { saveOffline(jobs.get(playing)); syncSaveBtn(jobs.get(playing)); } });
on("mpl-save", "click", () => {
  const pl = playlists.find((p) => p.id === musicView.group);
  if (!pl) return;
  pl.items.forEach((id) => saveOffline(jobs.get(id)));
  toast(`Saving ${pl.items.length} to this device`);
});
on("m-device", "click", () => { musicDeviceOnly = !musicDeviceOnly; renderMusic(); });
let devClearArm = false;
on("dev-clear", "click", async () => {
  const b = $("dev-clear");
  if (!devClearArm) { devClearArm = true; b.textContent = "Tap again to remove everything"; b.classList.add("danger");
    setTimeout(() => { devClearArm = false; b.textContent = "Remove all from device"; b.classList.remove("danger"); }, 3000); return; }
  devClearArm = false; b.textContent = "Remove all from device"; b.classList.remove("danger");
  for (const id of Object.keys(registry)) await removeOffline(id);
});
for (const id of ["ak-on", "ak-n", "ak-cap"]) on(id, "change", () => {
  akCfg = { on: $("ak-on").checked, n: Math.max(0, +$("ak-n").value || 0), cap: Math.max(1, +$("ak-cap").value || 1) };
  lsSet(AK_KEY, akCfg); scheduleAutoKeep();
});

/* --------------------------------------------------------------- learn -- */
/* Its own lane: picks chosen to teach, one course worked through in order,
   and what the user builds from them. The headline is minutes learned this week,
   because it climbs every session (a count of finished videos only moves when
   a whole one ends), with things built beside it. Counts, never streaks. The
   job list is already here; /api/learn adds the settings, the course, the
   minutes, the builds and the offers, and a copy stays on the device. */
const LEARN_KEY = "ytdl.learn", TODAY_KEY = "ytdl.learn.today";
let learnCfg = Object.assign({ enabled: true, course: "", topics: [], courses: [], time: [], builds: [] },
  lsGet(LEARN_KEY, {}));
let learnOffers = [], coursePick = false, learnPoll = 0;

function isLearnItem(j) {
  return j.lane === "learn" || inCourse(j);
}
function inCourse(j) {
  return !!learnCfg.course && j.series === learnCfg.course;
}

function setLearn(d) {
  learnCfg = d;
  learnOffers = d.offers || [];
  const { offers: _o, last: _l, ...keep } = d;
  lsSet(LEARN_KEY, keep);
}
async function loadLearn() {
  try { setLearn(await api("/api/learn")); }
  catch (_) { /* offline: the saved copy */ }
  render();                      // the course decides what Watch shows too
  clearTimeout(learnPoll);
  // poll while a search runs, and while the local AI is still writing a build idea
  if (learnCfg.running) learnPoll = setTimeout(loadLearn, 4000);
  else if (learnCfg.hinting && tab === "learn") learnPoll = setTimeout(loadLearn, 15000);
}

/* "1 in 3 of 2 auto-downloads a night" is arithmetic the user has to do; this is the answer */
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
function pickLine() {
  const c = learnCfg, a = c.auto_per_night || 0;
  return !c.enabled ? "Learning picks are off. Turn them on in Settings to get new ones."
    : c.nightly === false ? "Nightly picks are off in Settings, so only Find more now adds to this."
    : a ? `The nightly run adds ${pickRate(c.share || 3, a)} from your topics. The other downloads stay fun.`
    : "Auto-downloads are set to 0, so learning picks wait here as offers.";
}
const fmtLeft = (s) => {
  const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60);
  return h ? `${h} h ${m} m` : `${Math.max(1, m)} min`;
};
function dayAgo(ts) {
  const d = Math.round((weekStart0(new Date()) - weekStart0(new Date(ts * 1000))) / 864e5);
  return d <= 0 ? "today" : d === 1 ? "yesterday" : `${d} days ago`;
}
const weekStart0 = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();

/* weeks start where this device says they do (Sunday when it does not say) */
function weekStart(d) {
  let first = 0;
  try {
    const loc = new Intl.Locale(navigator.language);
    const info = loc.getWeekInfo ? loc.getWeekInfo() : loc.weekInfo;
    if (info && info.firstDay) first = info.firstDay % 7;
  } catch (_) {}
  const s = new Date(d.getFullYear(), d.getMonth(), d.getDate());
  s.setDate(s.getDate() - ((s.getDay() - first + 7) % 7));
  return s;
}
const weeksAgo = (sec, start) => sec * 1000 >= start ? 0 : Math.ceil((start - sec * 1000) / 6048e5);

function renderHero(items) {
  // Greeting: learning should feel like coming home to a lit desk, not a dashboard.
  try {
    const h = new Date().getHours();
    const part = h < 5 ? "Late-night session" : h < 12 ? "Good morning" : h < 18 ? "Good afternoon" : "Good evening";
    const open = items.filter((j) => !j.completed_at).length;
    const g = $("l-greet");
    if (g) g.textContent = open
      ? `${part} \u2014 ${open} item${open === 1 ? "" : "s"} still open. No rush; the lamp is on.`
      : `${part} \u2014 everything you had queued is done. A clean desk and a quiet mind.`;
  } catch (e) { /* greeting is optional */ }
  const W = 8, mins = Array(W).fill(0), built = Array(W).fill(0);
  const start = weekStart(new Date()).getTime();
  for (const [h, s] of learnCfg.time || []) {
    const k = weeksAgo(h * 3600, start);
    if (k < W) mins[k] += s / 60;
  }
  const B = learnCfg.builds || [];
  for (const b of B) {
    if (!b.built_at) continue;
    const k = weeksAgo(b.built_at, start);
    if (k < W) built[k]++;
  }
  const fin = items.filter((j) => j.completed_at && j.completed_at * 1000 >= start).length;
  const total = learnCfg.built_total || 0;
  // day one is not "0" over eight dashes: the card waits for the first minute
  const any = mins.some((v) => v >= 1) || total || B.length || items.some((j) => j.completed_at);
  $("l-hero").classList.toggle("hidden", !any);
  const t = learnCfg.topics || [], tl = $("l-topics");
  tl.textContent = t.length ? `${t.length} topic${t.length === 1 ? "" : "s"}` : "Add topics";
  tl.title = t.join(" · ");
  if (!any) return;
  const m = Math.floor(mins[0]);
  const big = m < 100 ? `<b>${m}</b><em>min</em>` : `<b>${(m / 60).toFixed(1)}</b><em>h</em>`;
  // a light week still has a floor tick, so one long video does not make every other week a dash
  const max = Math.max(60, ...mins);
  const bars = mins.map((v, k) => {
    const lbl = k === 0 ? "this week" : k === 1 ? "last week" : `${k} weeks ago`;
    return `<div class="wb${k === 0 ? " now" : ""}" title="${lbl}: ${Math.round(v)} min${
      built[k] ? `, ${built[k]} built` : ""}"><i style="height:${v >= 1 ? Math.max(6, v / max * 100) : 0}%"></i></div>`;
  }).reverse().join("");
  $("l-week").innerHTML = `<div class="wnum">${big}<span>learned this week
      <small>${built[0]} built &middot; ${fin} finished</small></span></div>
    <div class="wchart"><div class="wbars" aria-hidden="true">${bars}</div><div class="wcap">8 weeks</div></div>
    ${total ? `<div class="wlife">Built by hand, all time <b>${total}</b></div>` : ""}`;
}
/* the topics the user has asked for, kept visible: this is what the nightly run
   serves, so it belongs in view, not buried in a settings tooltip */
function renderTopics() {
  const box = $("l-topics-card");
  if (!box) return;
  const t = learnCfg.topics || [];
  box.classList.toggle("hidden", !t.length);
  $("l-topics-list").innerHTML = t.map((x) => `<span class="tchip">${esc(x)}</span>`).join("");
}

/* The one thing to do next, chosen by where the user is, not by the clock: a plan
   to build beats a prompt to plan, which beats proving, finishing a half
   watched video, then a new pick. When the course is next, Continue is the
   card, so this stays out of the way. Hidden for the day on a tap, no guilt. */
function todayPick(next, picks) {
  const B = learnCfg.builds || [];
  const plan = B.find((b) => b.state === "planned" && !b.parked);
  if (plan) return { label: "Build", title: plan.what, sub: `From ${plan.source}`, btn: "I built it blind",
    act: `data-bstep="${plan.id}:blind"`, low: "Low on energy: write only the first function, then stop." };
  const pend = B.find((b) => b.state === "pending");
  if (pend) return { label: "Plan a build", title: `What will you build from ${pend.source}?`,
    sub: pend.hint ? `Idea: ${pend.hint}` : "One line is enough.", btn: "Plan it", act: `data-bfocus="${pend.id}"` };
  const blind = B.find((b) => b.state === "blind");
  if (blind) return { label: "Prove it", title: blind.what,
    sub: "Run it on an input you never tried, and say out loud why it works.", btn: "Proved it",
    act: `data-bstep="${blind.id}:proved"`, low: "Low on energy: just run it once." };
  const half = [...jobs.values()].filter((j) => j.status === "done" && isLearnItem(j) && !j.completed
      && j.position > 30 && j.duration && (!next || j.id !== next.id))
    .sort((a, b) => (b.last_access || 0) - (a.last_access || 0))[0];
  if (half) return { label: "Finish", title: half.title,
    sub: `${fmtLeft(Math.max(0, half.duration - half.position))} left`, btn: "Resume",
    act: `data-play="${half.id}"`, low: "Low on energy: just the next 10 minutes." };
  if (next) return null;
  const fresh = picks.find((j) => !j.completed && !j.delivered_count);
  if (fresh) return { label: "New pick", title: fresh.title,
    sub: [fresh.channel_name, fresh.duration ? fmtDur(fresh.duration) : ""].filter(Boolean).join(" · "),
    btn: "Play", act: `data-play="${fresh.id}"`, low: "Low on energy: the first 10 minutes is plenty." };
  return null;
}
function renderToday(next, picks) {
  const box = $("l-today"), t = todayPick(next, picks);
  const show = !!t && lsGet(TODAY_KEY, "") !== new Date().toDateString();
  box.classList.toggle("hidden", !show);
  if (!show) return false;
  box.innerHTML = `<div class="tdhead"><span class="tdlabel">Today &middot; ${esc(t.label)}</span>
      <button class="tdx" id="l-today-x" title="Hide until tomorrow" aria-label="Hide until tomorrow">${ICON.stop}</button></div>
    <div class="tdtext"><div class="tdtitle">${esc(t.title)}</div>
      ${t.sub ? `<div class="tdsub">${esc(t.sub)}</div>` : ""}</div>
    <button class="tdgo" ${t.act}>${esc(t.btn)}</button>
    ${t.low ? `<div class="tdlow">${esc(t.low)}</div>` : ""}`;
  return true;
}

function coursePicker(canCancel) {
  const cs = learnCfg.courses || [];
  if (!cs.length) {
    return `<div class="empty">No series in the library yet. Add a YouTube playlist on the Add tab,
      then pick it here as your course.</div>`;
  }
  return `<div class="hint" style="margin:0 0 8px">Pick one series to work through in order.
      Its next unwatched part waits here.</div>
    <div class="row cpick">
      <select id="l-course-sel">${cs.map((c) => `<option value="${esc(c.name)}"${c.name === learnCfg.course ? " selected" : ""}>${
        esc(c.name)} (${c.parts} parts${c.done ? `, ${c.done} done` : ""})</option>`).join("")}</select>
      <button class="tiny" id="l-course-set">Set course</button>
      ${canCancel || !learnCfg.course ? `<button class="ghost tiny" id="l-course-cancel">Cancel</button>` : ""}
      ${learnCfg.course ? `<button class="ghost tiny" id="l-course-clear">No course</button>` : ""}
    </div>`;
}
function courseNext() {
  const items = learnCfg.course ? seriesItems(learnCfg.course) : [];
  return items.find((j) => !j.completed) || null;
}

/* Continue: small picture, the part and the time left, then one Play. Every
   part of a course has the same thumbnail, so the picture earns little room. */
function renderCourse(primary) {
  const card = $("l-course-card"), box = $("l-course");
  const name = learnCfg.course;
  const items = name ? seriesItems(name) : [];
  card.classList.toggle("hidden", !items.length && !coursePick);
  if (coursePick || !items.length) {
    if (coursePick) box.innerHTML = coursePicker(items.length > 0);
    return;
  }
  const done = items.filter((j) => j.completed).length;
  const i = items.findIndex((j) => !j.completed);
  const left = items.reduce((a, j) => a + (j.completed ? 0 : Math.max(0, (j.duration || 0) - (j.position || 0))), 0);
  const ch = items[0].channel_name || "";
  const head = `<div class="chead"><b>${esc(name)}</b>${ch ? `<span>${esc(ch)}</span>` : ""}
      <button class="linkish" id="l-change">Change</button></div>`;
  const prog = `<div class="cprog"><div class="bar"><i style="width:${done / items.length * 100}%"></i></div>
      <span class="cnum">${done} of ${items.length}${i >= 0 && left ? ` &middot; ${fmtLeft(left)} left` : ""}</span></div>`;
  if (i < 0) {
    box.innerHTML = head + prog + `<div class="hint">Finished, all ${items.length} parts. Pick the next course with Change.</div>`;
    return;
  }
  const nx = items[i];
  const part = nx.part_no ?? i + 1;
  const started = nx.position > 5 && nx.duration;
  const after = items.slice(i + 1, i + 3);
  box.innerHTML = head + `<div class="cnext" data-cont="${i}">
      <div class="cthumb"><img loading="lazy" src="/api/jobs/${nx.id}/thumb" alt="" onerror="this.remove()">
        ${started ? `<span class="cpos"><i style="width:${Math.min(100, nx.position / nx.duration * 100)}%"></i></span>` : ""}</div>
      <div class="cbody">
        <div class="cpart">Part ${part} of ${nx.part_total || items.length}</div>
        <div class="ctitle">${esc(nx.title)}</div>
        <div class="csub">${started
          ? `${fmtDur(Math.floor(nx.position))} in, ${fmtDur(Math.max(0, Math.floor(nx.duration - nx.position)))} left`
          : nx.duration ? fmtDur(nx.duration) : ""}</div>
      </div></div>
    <button class="cgo${primary ? "" : " ghost"}" data-cont="${i}">${ICON.play}${started ? "Resume" : "Play"} part ${part}</button>
    ${prog}
    ${after.length ? `<div class="cthen"><span>Then</span>${after.map((j) =>
      `<b>${esc(j.title)}</b>`).join("")}</div>` : ""}`;
}

/* Builds: what the videos turned into. A finished learning video opens a
   one-line prompt; a plan moves planned -> built blind -> proved. Re-renders
   come with every job event, so the card is only rewritten when it changed
   and whatever the user is typing survives. */
const STEPS = ["Planned", "Built blind", "Proved"];
function renderBuilds() {
  const B = learnCfg.builds || [];
  const card = $("l-builds-card"), box = $("l-builds");
  card.classList.toggle("hidden", !B.length);
  const pend = B.filter((b) => b.state === "pending").slice(0, 3);
  const live = B.filter((b) => (b.state === "planned" && !b.parked) || b.state === "blind");
  const proved = B.filter((b) => b.state === "proved"), parked = B.filter((b) => b.parked);
  const prompt = (b) => `<div class="bprompt">
      <div class="bfrom">Finished <b>${esc(b.source)}</b> ${dayAgo(b.created_at)}</div>
      <div class="row bplan">
        <input type="text" id="bw-${b.id}" data-bw="${b.id}" maxlength="160" autocomplete="off"
          placeholder="What will you build from it? One line.">
        <button class="tiny" data-bplan="${b.id}">Plan it</button>
      </div>
      <div class="bidea">${b.hint
        ? `<button class="bhint" data-bhint="${b.id}" title="Use this idea">Idea: ${esc(b.hint)}</button>`
        : learnCfg.hinting ? `<span class="hint">The local AI is reading the captions for an idea...</span>` : ""}
        <button class="linkish" data-bskip="${b.id}">Skip</button></div>
    </div>`;
  const row = (b) => {
    const n = b.state === "proved" ? 3 : b.state === "blind" ? 2 : 1;
    const act = b.parked ? `<button class="ghost tiny" data-bstep="${b.id}:planned">Pick it up</button>`
      : b.state === "planned" ? `<button class="ghost tiny" data-bstep="${b.id}:blind">Built it blind</button>`
      : b.state === "blind" ? `<button class="ghost tiny" data-bstep="${b.id}:proved">Proved it</button>` : "";
    return `<div class="brow${b.parked ? " parked" : ""}">
      <div class="bmain">
        <div class="bwhat">${esc(b.what)}</div>
        <div class="bsub">from ${esc(b.source)}${b.parked ? " &middot; parked, no rush" : ""}</div>
        <div class="bsteps">${STEPS.map((s, k) => `<span${k < n ? ` class="on"` : ""}>${s}</span>`).join("")}</div>
      </div>
      <div class="bacts">${act}
        <button class="mini" data-bdrop="${b.id}" title="Drop this build" aria-label="Drop this build">${ICON.stop}</button>
      </div></div>`;
  };
  const fold = [proved.length ? `Proved (${proved.length})` : "", parked.length ? `Parked (${parked.length})` : ""]
    .filter(Boolean).join(" &middot; ");
  const html = pend.map(prompt).join("") + live.map(row).join("")
    + (fold ? `<details class="ldone bfold"><summary>${fold}</summary>${proved.map(row).join("")}${parked.map(row).join("")}</details>` : "")
    + `<div class="hint bkey">Built blind: from memory, no video, no AI. Proved: it runs, and you can say why.</div>`;
  if (box._html === html) return;
  const typed = {};
  box.querySelectorAll("[data-bw]").forEach((el) => { typed[el.id] = el.value; });
  const focus = document.activeElement && box.contains(document.activeElement) ? document.activeElement.id : "";
  box.innerHTML = html;
  box._html = html;
  for (const [id, v] of Object.entries(typed)) { const el = $(id); if (el) el.value = v; }
  if (focus && $(focus)) $(focus).focus();
}

function renderLearn() {
  if (!$("tab-learn")) return;
  const all = [...jobs.values()].filter((j) => j.status === "done" && isLearnItem(j));
  const picks = all.filter((j) => !inCourse(j))
    .sort((a, b) => (b.finished_at || b.created_at || 0) - (a.finished_at || a.created_at || 0));
  const B = learnCfg.builds || [];
  // day one: one block that says what happens next, not three "nothing here"s
  const empty = !learnCfg.course && !coursePick && !picks.length && !learnOffers.length
    && !B.length && !learnCfg.running;
  renderHero(all);
  renderTopics();
  const next = courseNext();
  const today = !empty && renderToday(next, picks);
  if (empty) $("l-today").classList.add("hidden");
  renderCourse(!today);
  renderBuilds();
  renderEmpty(empty);
  const todo = picks.filter((j) => !j.completed), done = picks.filter((j) => j.completed);
  $("l-picks-card").classList.toggle("hidden", !picks.length);
  $("l-grid").innerHTML = todo.length ? todo.map(vcard).join("")
    : `<div class="empty">All watched. New ones arrive overnight.</div>`;
  $("l-done-wrap").classList.toggle("hidden", !done.length);
  $("l-done-sum").textContent = `Finished (${done.length})`;
  $("l-done").innerHTML = done.map(vcard).join("");
  $("l-line").textContent = pickLine();
  $("l-more-card").classList.toggle("hidden", empty);
  renderLearnOffers(picks.length > 0);
}

function renderEmpty(on) {
  const box = $("l-empty");
  box.classList.toggle("hidden", !on);
  if (!on) return;
  const t = learnCfg.topics || [], cs = learnCfg.courses || [];
  box.innerHTML = `<h2>Learn</h2>
    <div class="lempty">
      <b>Nothing to learn from yet.</b>
      <p>${t.length ? esc(pickLine())
        : `Say what you want to learn in <a class="lset" href="/settings#learn">Settings</a>, and the nightly run starts picking.`}</p>
      <div class="row">
        <button data-lrun>Find more now</button>
        ${cs.length ? `<button class="ghost" id="l-pick-course">Work through a series</button>` : ""}
      </div>
      <div class="hint lstate">${esc(learnState())}</div>
    </div>`;
  syncRunButtons();
}

function learnState() {
  return learnCfg.running ? "Searching your topics and ranking. A minute or two."
    : learnCfg.busy ? "The nightly run is going. Try again after it."
    : lastLook(learnCfg.last);
}
function syncRunButtons() {
  document.querySelectorAll("[data-lrun]").forEach((b) => {
    b.disabled = !!(learnCfg.running || learnCfg.busy || !learnCfg.enabled);
    b.textContent = learnCfg.running ? "Looking..." : "Find more now";
  });
}
function renderLearnOffers(hasPicks) {
  const box = $("l-offers");
  if (!box) return;
  box.innerHTML = learnOffers.length
    ? learnOffers.map((c) => offerCard(c, "learn")).join("")
    : `<div class="hint">${learnCfg.running ? "Looking..." : "Nothing waiting. The nightly run adds some, or tap Find more now."}</div>`;
  const st = learnState();
  // with no picks card on screen, this is where the nightly rule gets said
  $("l-state").textContent = hasPicks === false && !learnCfg.running ? [pickLine(), st].filter(Boolean).join(" ") : st;
  syncRunButtons();
}

function lastLook(L) {
  if (!L) return "";
  if ((L.notes || []).includes("no topics yet")) return "Add a topic in Settings first.";
  const when = new Date(L.started_at * 1000).toLocaleString([],
    { weekday: "short", hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
  const bits = [];
  if (L.queued) bits.push(`${L.queued} downloaded`);
  bits.push(`${L.offered || 0} offered from ${L.candidates || 0} found`);
  const notes = L.notes || [];
  const why = notes.some((n) => /llm unavailable|rank llm/.test(n))
    ? " The AI server did not answer, so these are in search order."
    : notes.some((n) => /^crashed/.test(n)) ? " It stopped on an error; the server log has it."
    : notes.some((n) => /search failed/.test(n)) ? " A YouTube search failed." : "";
  return `Last look ${when}: ${bits.join(", ")}.${why}`;
}

async function buildStep(id, state, what, btn) {
  if (btn) btn.disabled = true;
  const body = { state };
  if (what != null) body.what = what;
  try {
    setLearn(await api(`/api/builds/${id}`, { method: "POST", headers: JSON_H, body: JSON.stringify(body) }));
    renderLearn();
    toast({ planned: "Planned", blind: "Built blind. Counted.", proved: "Proved", skipped: "Skipped" }[state] || "Saved");
  } catch (err) { if (btn) btn.disabled = false; alert(err.message); }
}
function planFrom(id) {
  const el = $(`bw-${id}`);
  const what = el ? el.value.trim() : "";
  if (!what) { if (el) el.focus(); toast("One line: what will you build?"); return; }
  buildStep(id, "planned", what, el && el.nextElementSibling);
}
document.addEventListener("keydown", (e) => {
  const el = e.target.closest && e.target.closest("[data-bw]");
  if (el && e.key === "Enter") { e.preventDefault(); planFrom(+el.dataset.bw); }
});

document.addEventListener("click", async (e) => {
  const t = e.target;
  const cont = t.closest("[data-cont]");
  if (cont) {
    const items = seriesItems(learnCfg.course);
    const i = +cont.dataset.cont;
    if (items[i]) startQueue(items.slice(i).map((j) => j.id), 0, false);   // plays on, in order
    return;
  }
  const hint = t.closest("[data-bhint]");
  if (hint) {
    const b = (learnCfg.builds || []).find((x) => x.id === +hint.dataset.bhint), el = $(`bw-${hint.dataset.bhint}`);
    if (b && el) { el.value = b.hint; el.focus(); }
    return;
  }
  const plan = t.closest("[data-bplan]");
  if (plan) { planFrom(+plan.dataset.bplan); return; }
  const skip = t.closest("[data-bskip]");
  if (skip) { buildStep(+skip.dataset.bskip, "skipped", null, skip); return; }
  const step = t.closest("[data-bstep]");
  if (step) { const [id, st] = step.dataset.bstep.split(":"); buildStep(+id, st, null, step); return; }
  const drop = t.closest("[data-bdrop]");
  if (drop) {
    const b = (learnCfg.builds || []).find((x) => x.id === +drop.dataset.bdrop);
    if (b && confirm(b.built_at ? "Drop this build? It comes off your built count." : "Drop this plan?")) {
      buildStep(b.id, "skipped", null, drop);
    }
    return;
  }
  const focus = t.closest("[data-bfocus]");
  if (focus) {
    const el = $(`bw-${focus.dataset.bfocus}`);
    if (el) { el.scrollIntoView({ block: "center", behavior: "smooth" }); el.focus({ preventScroll: true }); }
    return;
  }
  if (t.closest("#l-today-x")) { lsSet(TODAY_KEY, new Date().toDateString()); renderLearn(); return; }
  if (t.closest("#l-pick-course, #l-change")) { coursePick = true; renderLearn(); return; }
  if (t.closest("#l-course-cancel")) { coursePick = false; renderLearn(); return; }
  const run = t.closest("[data-lrun]");
  if (run) {
    run.disabled = true;
    try { setLearn(await api("/api/learn/run", { method: "POST" })); }
    catch (err) { alert(err.message); }
    loadLearn();
    return;
  }
  const set = t.closest("#l-course-set, #l-course-clear");
  if (!set) return;
  const name = set.id === "l-course-clear" ? "" : $("l-course-sel").value;
  set.disabled = true;
  try {
    setLearn(await api("/api/learn/course", { method: "POST", headers: JSON_H, body: JSON.stringify({ name }) }));
    coursePick = false;
    render();
    toast(name ? `Course: ${name}` : "No course");
  } catch (err) { set.disabled = false; alert(err.message); }
});

/* "Part 2 of 72", the course's own numbering, instead of the queue's "1 / 71" */
function partLabel(j) {
  if (!j.series || j.part_no == null || shuffleOn) return "";
  if (!playQueue.every((id) => (jobs.get(id) || {}).series === j.series)) return "";
  return `Part ${j.part_no} of ${j.part_total || seriesItems(j.series).length}`;
}

/* Watch or Learn, by hand: a video the user downloaded themselves can be learning
   material, and an auto-pick can turn out to be just fun. The taste moves too. */
function syncLaneBtn(j) {
  const b = $("plane");
  if (!b) return;
  const inCourse = !!learnCfg.course && j.series === learnCfg.course;
  b.classList.toggle("hidden", !j.video_id || inCourse);
  b.textContent = j.lane === "learn" ? "Move to Watch" : "Move to Learn";
}
on("plane", "click", async () => {
  const j = jobs.get(playing);
  if (!j) return;
  const lane = j.lane === "learn" ? null : "learn";
  try {
    await api(`/api/jobs/${j.id}/lane`, { method: "POST", headers: JSON_H, body: JSON.stringify({ lane }) });
    j.lane = lane;
    syncLaneBtn(j); render();
    toast(lane ? "Moved to Learn" : "Moved to Watch");
  } catch (e) { alert(e.message); }
});

connect();
refreshStats();
refreshReco();
loadLearn();
loadOffers();
loadPlaylists().then(scheduleAutoKeep);
if (offline) { $("offbar").classList.remove("hidden"); flt.device = true; musicDeviceOnly = true; hydrateFromSnapshot(); render(); }
else flushProgress();
// a dead stream never fires onerror fast on some builds: if nothing arrived, fall back to the local copy
setTimeout(() => { if (!jobs.size) { hydrateFromSnapshot(); if (jobs.size) { setOffline(true); } } }, 4000);
setInterval(refreshStats, 5000);
/* remember where the user was: a #/tab deep link wins, else the last tab on this device */
(function () {
  let t = "watch";
  const h = (location.hash || "").replace(/^#\//, "");
  if (TABS.includes(h)) t = h;
  else { try { const sv = localStorage.getItem("ytdl-tab"); if (TABS.includes(sv)) t = sv; } catch (_) {} }
  setTab(t);
})();
window.addEventListener("hashchange", () => {
  const h = (location.hash || "").replace(/^#\//, "");
  if (TABS.includes(h) && h !== tab) setTab(h);
});

/* ---- download menu: plain file, or a copy with the captions burned in ---- */
document.addEventListener("click", async (ev) => {
  const btn = ev.target.closest(".dlmenu");
  const pop = document.querySelector(".dlpop");
  if (!btn) {
    if (!pop) return;
    if (!pop.contains(ev.target)) { pop.remove(); return; }
    // A click on a menu row: let the default action run first. Removing the
    // <a> from the document during the same click cancels the save on iOS.
    if (ev.target.closest("a")) setTimeout(() => pop.remove(), 400);
    return;
  }
  ev.preventDefault();
  if (pop) pop.remove();
  const id = btn.dataset.id, hasSubs = btn.dataset.subs === "1";
  const r = btn.getBoundingClientRect();
  const box = document.createElement("div");
  box.className = "dlpop";
  box.style.position = "fixed";
  box.style.visibility = "hidden";
  box.innerHTML =
    `<a href="/api/jobs/${id}/file" download>video only</a>` +
    (hasSubs ? `<button type="button" data-burn="${id}">burn subtitles in</button>` : `<span class="dlno">no captions on this one</span>`);
  document.body.appendChild(box);
  // Already rendered once? Offer the subtitled copy straight away instead of
  // sitting through the whole encode again.
  if (hasSubs) {
    fetch(`/api/jobs/${id}/burn`).then(r => r.json()).then(s => {
      if (!s || !s.ready) return;
      const bb = box.querySelector("[data-burn]");
      if (!bb) return;
      const a = document.createElement("a");
      a.className = "dlget";
      a.href = `/api/jobs/${id}/file?subs=burn`;
      a.setAttribute("download", "");
      a.textContent = "save with subtitles";
      bb.replaceWith(a);
    }).catch(() => {});
  }
  // Keep the whole menu in the viewport: right-align it to the button, and open
  // in the direction with room. The player's Download sits at the bottom of the
  // screen on a phone, so always dropping the menu below the button pushes it
  // off-screen ("half of it is off screen").
  const M = 8, bw = box.offsetWidth, bh = box.offsetHeight;
  const vw = innerWidth, vh = innerHeight;
  const left = Math.min(Math.max(M, r.right - bw), Math.max(M, vw - bw - M));
  const below = r.bottom + 6, above = r.top - bh - 6;
  let top;
  if (below + bh <= vh - M) top = below;
  else if (above >= M) top = above;
  else top = Math.max(M, vh - bh - M);
  box.style.left = left + "px";
  box.style.top = top + "px";
  box.style.visibility = "";
});

document.addEventListener("click", async (ev) => {
  const b = ev.target.closest("[data-burn]");
  if (!b) return;
  ev.preventDefault();
  const id = b.dataset.burn;
  const say = (t) => { if (b.isConnected) b.textContent = t; };
  const stop = (t) => { b.disabled = false; say(t); };
  b.disabled = true;
  say("starting...");
  // When the render finishes, swap the button for a real link. The save is then
  // a TAP, which is the only download trigger phones reliably honour; pointing
  // location at an octet-stream URL after an async wait just shows a blank page
  // on iOS Safari (and the app's state is lost either way).
  const offer = () => {
    if (!b.isConnected) { location.href = `/api/jobs/${id}/file?subs=burn`; return; }
    const a = document.createElement("a");
    a.href = `/api/jobs/${id}/file?subs=burn`;
    a.setAttribute("download", "");
    a.className = "dlget";
    a.textContent = "tap to save (subtitled)";
    b.replaceWith(a);
  };
  let r, s;
  try { r = await fetch(`/api/jobs/${id}/burn`, {method: "POST"}); } catch (e) {}
  if (!r) { stop("offline - tap to retry"); return; }
  try { s = await r.json(); } catch (e) {}
  if (!s) { stop("bad reply - tap to retry"); return; }
  if (s.state === "error") { stop("failed: " + String(s.error || "").slice(0, 44)); return; }
  if (s.state === "done") { offer(); return; }
  const tick = async () => {
    let t;
    try { t = await (await fetch(`/api/jobs/${id}/burn`)).json(); }
    catch (e) { stop("connection lost - tap to retry"); return; }
    if (t.state === "done") { offer(); return; }
    if (t.state === "error") { stop("failed: " + String(t.error || "").slice(0, 44)); return; }
    if (t.state !== "running") { stop("render lost - tap to retry"); return; }
    const pct = (typeof t.pct === "number" && t.pct > 0)
      ? Math.round(t.pct) + "%"
      : Math.round((Date.now() / 1000) - (t.started || Date.now() / 1000)) + "s";
    say("rendering " + pct);
    setTimeout(tick, 1500);
  };
  tick();
});

$("welcome-add")?.addEventListener("click", () => { setTab("add"); setTimeout(() => $("url")?.focus(), 50); });
