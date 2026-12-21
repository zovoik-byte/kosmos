/* ΚΟΣΜΟΣ — personal news front end.
 *
 * Reads data/news.json (built every couple of hours by pipeline/build.py) and re-ranks it
 * for the reader using what he has liked, disliked, saved and opened. Everything he does is
 * stored in this browser's localStorage, so no account or server is needed.
 */
"use strict";

const STORE_KEY = "kosmos.v1";
const DATA_URL = "data/news.json";
const CHECK_EVERY_MIN = 10;   // how often to look for a new edition
const LEARN_RATE = 0.12;      // how fast preferences move per interaction
const RECENCY_HOURS = 30;     // a story's freshness halves roughly every day

let DATA = null;
let ARTICLES = [];
let BY_ID = {};
let TOPICS = {};
let pendingData = null;
let lastCheck = 0;
let listLimit = 40;

/* ------------------------------------------------------------------ storage */

function defaults() {
  return {
    votes: {},                                  // id -> 1 (like) | -1 (dislike)
    saved: {},                                  // id -> article snapshot
    read: {},                                   // id -> timestamp
    learn: { topic: {}, source: {}, term: {} }, // learned adjustments, each in [-1, 1]
    weights: {},                                // manual topic weights from the sliders
    lastVisit: null,
    prevVisit: null,
  };
}
function loadState() {
  try {
    const s = Object.assign(defaults(), JSON.parse(localStorage.getItem(STORE_KEY) || "{}"));
    s.learn = Object.assign({ topic: {}, source: {}, term: {} }, s.learn);
    return s;
  } catch (e) {
    return defaults();
  }
}
let S = loadState();
function saveState() {
  try { localStorage.setItem(STORE_KEY, JSON.stringify(S)); } catch (e) { /* private mode */ }
}

/* ------------------------------------------------------------------ helpers */

const $ = (sel, el = document) => el.querySelector(sel);
const clamp = (x, a, b) => Math.max(a, Math.min(b, x));
const avg = (xs) => (xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : 0);
const nrm = (s) => String(s).normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/ς/g, "σ");
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const safeUrl = (u) => (/^https?:\/\//i.test(u || "") ? u : "#");
const hoursAgo = (iso) => (Date.now() - new Date(iso).getTime()) / 3.6e6;

function ago(iso) {
  const mins = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins} min ago`;
  const h = Math.round(mins / 60);
  if (h < 24) return `${h} hr${h > 1 ? "s" : ""} ago`;
  const d = Math.round(h / 24);
  return d === 1 ? "yesterday" : `${d} days ago`;
}

const ICONS = {
  like: '<svg viewBox="0 0 24 24"><path d="M7 10v11H3V10h4Zm0 0 4-8c1.7 0 3 1.3 3 3v4h5.2c1.2 0 2.1 1.1 1.9 2.3l-1.5 8.2c-.2.9-1 1.5-1.9 1.5H7"/></svg>',
  dislike: '<svg viewBox="0 0 24 24"><path d="M17 14V3h4v11h-4Zm0 0-4 8c-1.7 0-3-1.3-3-3v-4H4.8c-1.2 0-2.1-1.1-1.9-2.3l1.5-8.2C4.6 3.6 5.4 3 6.3 3H17"/></svg>',
  save: '<svg viewBox="0 0 24 24"><path d="M6 3h12v18l-6-4.5L6 21V3Z"/></svg>',
  out: '<svg viewBox="0 0 24 24"><path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/></svg>',
};

/* ------------------------------------------------------------------ personalisation */

function topicWeight(id) {
  const t = TOPICS[id];
  if (!t) return 0.8;
  return S.weights[id] ?? t.weight;
}

/** How well a story matches him, 0–1: the builder's score adjusted by everything he has taught it. */
function personalMatch(a) {
  const t = TOPICS[a.topic];
  const def = t ? t.weight : 1;
  const slider = def > 0 ? topicWeight(a.topic) / def : 1;
  const L = S.learn;
  const others = (a.topics || []).slice(1).map((x) => L.topic[x] || 0);
  const terms = (a.terms || []).map((x) => L.term[nrm(x)] || 0);
  const learned =
      0.6 * (L.topic[a.topic] || 0)
    + 0.25 * avg(others)
    + 0.35 * (L.source[a.source] || 0)
    + 0.3 * avg(terms);
  // work in log-odds so each like/dislike nudges the score without pinning everything at 99%
  const base = clamp((a.relevance / 100) * slider, 0.01, 0.99);
  const z = Math.log(base / (1 - base)) + 1.6 * learned;
  return clamp(1 / (1 + Math.exp(-z)), 0.01, 0.99);
}

/** Final ordering: mostly match, partly freshness. Disliked stories disappear. */
function rankScore(a) {
  if (S.votes[a.id] === -1) return -1;
  const fresh = Math.exp(-Math.max(0, hoursAgo(a.published)) / RECENCY_HOURS);
  return 0.68 * personalMatch(a) + 0.32 * fresh;
}

function learnFrom(a, strength) {
  const bump = (map, key, amt) => {
    if (!key) return;
    map[key] = clamp((map[key] || 0) + amt, -1, 1);
    if (Math.abs(map[key]) < 0.004) delete map[key];
  };
  (a.topics || [a.topic]).forEach((t, i) => bump(S.learn.topic, t, LEARN_RATE * strength * (i === 0 ? 1 : 0.5)));
  bump(S.learn.source, a.source, LEARN_RATE * strength * 0.8);
  (a.terms || []).forEach((t) => bump(S.learn.term, nrm(t), LEARN_RATE * strength * 0.6));
}

const STRENGTH = { like: 1, dislike: -1.5, save: 0.5, open: 0.25 };

function vote(a, kind) {
  const val = kind === "like" ? 1 : -1;
  const prev = S.votes[a.id];
  if (prev) learnFrom(a, -(prev === 1 ? STRENGTH.like : STRENGTH.dislike)); // undo old vote
  if (prev === val) {
    delete S.votes[a.id];
  } else {
    S.votes[a.id] = val;
    learnFrom(a, STRENGTH[kind]);
  }
  saveState();
}

function toggleSave(a) {
  if (S.saved[a.id]) {
    delete S.saved[a.id];
    learnFrom(a, -STRENGTH.save);
  } else {
    const keep = ["id", "title", "url", "source", "summary", "why", "topic", "topics", "terms", "published", "image", "lang", "relevance", "also"];
    S.saved[a.id] = Object.fromEntries(keep.map((k) => [k, a[k]]));
    S.saved[a.id].savedAt = new Date().toISOString();
    learnFrom(a, STRENGTH.save);
  }
  saveState();
}

function markRead(a) {
  if (S.read[a.id]) return;
  S.read[a.id] = Date.now();
  learnFrom(a, STRENGTH.open);
  // forget very old read marks
  const cutoff = Date.now() - 30 * 864e5;
  for (const [k, v] of Object.entries(S.read)) if (v < cutoff) delete S.read[k];
  saveState();
}

/* ------------------------------------------------------------------ data */

async function fetchData() {
  const res = await fetch(`${DATA_URL}?t=${Date.now()}`, { cache: "no-store" });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

function useData(d) {
  DATA = d;
  ARTICLES = d.articles || [];
  BY_ID = Object.fromEntries(ARTICLES.map((a) => [a.id, a]));
  TOPICS = Object.fromEntries((d.topics || []).map((t) => [t.id, t]));
  const ed = d.edition || {};
  $("#edition-name").textContent = ed.name || "ΚΟΣΜΟΣ";
  $("#edition-subtitle").textContent = ed.subtitle || "";
  $("#dedication").textContent = ed.dedication || "";
  document.title = `${ed.name || "ΚΟΣΜΟΣ"} — Personal Edition`;
  updateClock();
}

async function checkForUpdate(manual = false) {
  lastCheck = Date.now();
  const btn = $("#refresh");
  if (manual) btn.classList.add("spin");
  try {
    const d = await fetchData();
    if (DATA && d.generated_at !== DATA.generated_at) {
      if (document.hidden || manual) {
        useData(d);
        render();
        if (manual) toast("New stories loaded.");
      } else {
        pendingData = d;
        $("#banner").hidden = false;
      }
    } else if (manual) {
      toast(`This is the latest edition (prepared ${ago(DATA.generated_at)}).`);
    }
  } catch (e) {
    if (manual) toast("Couldn't reach the news server — try again in a moment.");
  } finally {
    btn.classList.remove("spin");
  }
}

function updateClock() {
  const now = new Date();
  $("#date-en").textContent = now.toLocaleDateString("en-GB", { weekday: "long", day: "numeric", month: "long", year: "numeric" });
  $("#date-el").textContent = now.toLocaleDateString("el-GR", { weekday: "long", day: "numeric", month: "long" });
  if (DATA) $("#updated").textContent = `Edition updated ${ago(DATA.generated_at)}`;
}

/* ------------------------------------------------------------------ rendering: cards */

function isNew(a) {
  return S.prevVisit && a.first_seen && new Date(a.first_seen) > new Date(S.prevVisit) && !S.read[a.id];
}

function card(a, size, opts = {}) {
  const t = TOPICS[a.topic];
  const showImg = opts.image && a.image && /^https:\/\//.test(a.image);
  const showSummary = a.summary && size !== "rail";
  const pct = Math.round(personalMatch(a) * 100);
  const liked = S.votes[a.id] === 1, disliked = S.votes[a.id] === -1, saved = !!S.saved[a.id];
  const also = (a.also || []).slice(0, 3);
  const extra = (a.also || []).length - also.length;
  return `
  <article class="story ${S.read[a.id] ? "read" : ""} ${showImg ? "" : "noimg"}" data-id="${esc(a.id)}">
    ${showImg ? `<a href="${esc(safeUrl(a.url))}" target="_blank" rel="noopener" data-open tabindex="-1"><img class="photo" src="${esc(a.image)}" alt="" loading="lazy" referrerpolicy="no-referrer"></a>` : ""}
    <div class="body">
      <div class="kicker">${esc(t ? t.label : "")}${a.flag ? `<span class="flag">★ ${esc(a.flag)}</span>` : ""}${isNew(a) ? '<span class="new">New</span>' : ""}${a.lang === "el" ? '<span class="lang" title="Greek-language source">ΕΛ</span>' : ""}</div>
      <h3 class="headline"><a href="${esc(safeUrl(a.url))}" target="_blank" rel="noopener" data-open>${esc(a.title)}</a></h3>
      ${showSummary ? `<p class="summary">${esc(a.summary)}</p>` : ""}
      ${a.why ? `<p class="why"><b>Why for you</b>${esc(a.why)}</p>` : ""}
      <div class="meta">
        <span class="source">${esc(a.source)}</span>
        <span>${ago(a.published)}</span>
        <span class="match" title="How closely this matches your interests">${pct}% match</span>
      </div>
      ${also.length ? `<div class="also">Also reported by ${also.map((x) => `<a href="${esc(safeUrl(x.url))}" target="_blank" rel="noopener">${esc(x.source)}</a>`).join(", ")}${extra > 0 ? ` and ${extra} more` : ""}</div>` : ""}
      <div class="actions">
        <button class="act like ${liked ? "on" : ""}" data-act="like" aria-pressed="${liked}" title="More like this">${ICONS.like}<span class="label">More</span></button>
        <button class="act dislike ${disliked ? "on" : ""}" data-act="dislike" aria-pressed="${disliked}" title="Fewer like this">${ICONS.dislike}<span class="label">Fewer</span></button>
        <button class="act save ${saved ? "on" : ""}" data-act="save" aria-pressed="${saved}" title="${saved ? "Remove bookmark" : "Save for later"}">${ICONS.save}<span class="label">${saved ? "Saved" : "Save"}</span></button>
        <a class="act read-link" href="${esc(safeUrl(a.url))}" target="_blank" rel="noopener" data-open>${ICONS.out}<span class="label">Read</span></a>
      </div>
    </div>
  </article>`;
}

function ranked(list = ARTICLES) {
  return list
    .map((a) => ({ a, s: rankScore(a) }))
    .filter((x) => x.s >= 0)
    .sort((x, y) => y.s - x.s)
    .map((x) => x.a);
}

/** Pick n stories while gently avoiding many in a row from the same topic or outlet. */
function diversify(list, n, used) {
  const out = [];
  const topicCount = {}, srcCount = {};
  const pool = list.filter((a) => !used.has(a.id)).slice(0, n * 4);
  while (out.length < n && pool.length) {
    let best = 0, bestScore = -1;
    pool.forEach((a, i) => {
      const s = rankScore(a) * Math.pow(0.82, topicCount[a.topic] || 0) * Math.pow(0.75, srcCount[a.source] || 0);
      if (s > bestScore) { bestScore = s; best = i; }
    });
    const [a] = pool.splice(best, 1);
    out.push(a);
    used.add(a.id);
    topicCount[a.topic] = (topicCount[a.topic] || 0) + 1;
    srcCount[a.source] = (srcCount[a.source] || 0) + 1;
  }
  return out;
}

function topicOrder() {
  return Object.values(TOPICS)
    .map((t) => ({ t, w: topicWeight(t.id) * (1 + 0.6 * (S.learn.topic[t.id] || 0)) }))
    .filter((x) => x.w > 0.05)
    .sort((x, y) => y.w - x.w)
    .map((x) => x.t);
}

/* ------------------------------------------------------------------ rendering: pages */

function currentView() {
  const v = decodeURIComponent(location.hash.slice(1));
  return v || "front";
}

function renderNav() {
  const v = currentView();
  const savedN = Object.keys(S.saved).length;
  const btn = (id, label, extra = "") =>
    `<button data-nav="${esc(id)}" ${v === id ? 'aria-current="page"' : ""}>${label}${extra}</button>`;
  $("#nav").innerHTML =
    btn("front", "Front Page") +
    Object.values(TOPICS).map((t) => btn(t.id, esc(t.short || t.label))).join("") +
    '<span class="divider"></span>' +
    btn("saved", "Saved", savedN ? `<span class="count">${savedN}</span>` : "") +
    btn("search", "Search") +
    btn("interests", "Your Interests");
}

/** The front page: only must-reads (95%+ match for him), at most 10. */
function frontPageStories() {
  const fp = (DATA && DATA.front_page) || {};
  const max = fp.max_stories || 10;
  const min = (fp.min_match || 95) / 100;
  const maxAge = fp.max_age_hours || 168;
  const hideRead = (fp.hide_read_after_hours || 12) * 3.6e6;
  const pool = ranked().filter((a) =>
    personalMatch(a) >= min - 0.0049 &&             // shown rounded, so 94.6% displays as 95%
    hoursAgo(a.published) <= maxAge &&
    !(S.read[a.id] && Date.now() - S.read[a.id] > hideRead));
  return diversify(pool, max, new Set());
}

function renderFront() {
  const picks = frontPageStories();
  const fp = (DATA && DATA.front_page) || {};
  const min = fp.min_match || 95;
  const sections = topicOrder().map((t) => `<button class="btn ghost" data-nav="${esc(t.id)}">${esc(t.short || t.label)}</button>`).join("");
  if (!picks.length) {
    return `<div class="empty">Nothing has reached ${min}% for you yet in this edition.<br>New stories arrive every two hours — meanwhile, browse a section:</div>
      <div class="btn-row" style="justify-content:center">${sections}</div>`;
  }
  const leadIdx = Math.max(0, picks.slice(0, 3).findIndex((a) => a.image));
  const [lead] = picks.splice(leadIdx, 1);
  const rail = picks.slice(0, 3);
  const rest = picks.slice(3);
  const total = rest.length + rail.length + 1;
  return `
    <p class="edition-note">Today's must-reads: <b>${total}</b> ${total === 1 ? "story" : "stories"} scoring ${min}% or higher for you</p>
    <section class="front ${rail.length ? "" : "solo"}">
      <div class="lead">${card(lead, "lead", { image: true })}</div>
      ${rail.length ? `<aside class="rail">${rail.map((a) => card(a, "rail")).join("")}</aside>` : ""}
    </section>
    ${rest.length ? `
      <div class="section-head"><h2>Also essential today</h2></div>
      <section class="cols">
        ${[0, 1, 2].map((c) => `<div class="col">${rest.filter((_, i) => i % 3 === c).map((a) => card(a, "col", { image: i0(a, rest) })).join("")}</div>`).join("")}
      </section>` : ""}
    <div class="edition-end">
      <div class="rule double"></div>
      <p>That's the front page. Everything else is ranked inside each section.</p>
      <div class="btn-row" style="justify-content:center">${sections}</div>
    </div>`;
}

/** in the lower columns, only the first story of each column gets a photo */
function i0(a, rest) { return rest.indexOf(a) < 3; }

function renderTopic(id) {
  const t = TOPICS[id];
  const items = ranked().filter((a) => (a.topics || []).includes(id));
  return `
    <div class="section-head page-title"><h2>${esc(t.label)}${t.label_gr ? ` <small lang="el">${esc(t.label_gr)}</small>` : ""}</h2></div>
    <p class="lede">${items.length} stories from the past week, most relevant to you first.</p>
    ${listHtml(items)}`;
}

function listHtml(items) {
  if (!items.length) return '<div class="empty">Nothing here yet.</div>';
  const shown = items.slice(0, listLimit);
  return `<section class="list">${shown.map((a) => card(a, "list", { image: true })).join("")}</section>
    ${items.length > shown.length ? `<div class="btn-row" style="justify-content:center;margin-top:22px"><button class="btn ghost" data-more>Show more stories</button></div>` : ""}`;
}

function renderSaved() {
  const items = Object.values(S.saved).sort((a, b) => (b.savedAt || "").localeCompare(a.savedAt || ""));
  return `
    <div class="section-head page-title"><h2>Saved for later</h2></div>
    <p class="lede">Your bookmarks stay here even after the stories leave the front page.</p>
    ${items.length ? `<section class="list">${items.map((a) => card(BY_ID[a.id] || a, "list", { image: true })).join("")}</section>`
      : '<div class="empty">Tap the bookmark on any story to keep it here.</div>'}`;
}

let searchQuery = "";
function renderSearch() {
  const q = nrm(searchQuery.trim());
  const items = q.length < 2 ? [] : ranked().filter((a) => nrm(`${a.title} ${a.summary} ${a.source}`).includes(q));
  return `
    <div class="section-head page-title"><h2>Search this week's stories</h2></div>
    <div class="search"><input id="q" type="search" placeholder="e.g. lncRNA, Κτηματολόγιο, Ukraine, ECB…" value="${esc(searchQuery)}" autocomplete="off"></div>
    <div id="results">${q.length < 2 ? "" : `<p class="lede">${items.length} result${items.length === 1 ? "" : "s"}</p>` + listHtml(items)}</div>`;
}

function renderInterests() {
  const likes = Object.values(S.votes).filter((v) => v === 1).length;
  const dislikes = Object.values(S.votes).filter((v) => v === -1).length;
  const chips = (map, labelFn = (k) => k) => {
    const entries = Object.entries(map).filter(([, v]) => Math.abs(v) >= 0.05).sort((a, b) => Math.abs(b[1]) - Math.abs(a[1])).slice(0, 14);
    if (!entries.length) return '<p class="learned">Nothing learned yet.</p>';
    return `<div class="chips">${entries.map(([k, v]) => `<span class="chip ${v > 0 ? "up" : "down"}">${v > 0 ? "▲" : "▼"} ${esc(labelFn(k))}</span>`).join("")}</div>`;
  };
  const rows = Object.values(TOPICS).map((t) => {
    const w = topicWeight(t.id);
    const l = S.learn.topic[t.id] || 0;
    const lpct = Math.round(l * 60);
    return `
      <div class="pref-row">
        <div class="name">${esc(t.label)}<small lang="el">${esc(t.label_gr || "")}</small>
          ${lpct ? `<span class="learned ${lpct > 0 ? "up" : "down"}">learned ${lpct > 0 ? "+" : ""}${lpct}%</span>` : ""}</div>
        <input type="range" min="0" max="1.5" step="0.05" value="${w}" data-weight="${esc(t.id)}" aria-label="Importance of ${esc(t.label)}">
        <div class="val" id="val-${esc(t.id)}">${weightLabel(w)}</div>
      </div>`;
  }).join("");
  return `
    <div class="section-head page-title"><h2>Your interests</h2></div>
    <p class="lede">The edition learns from what you like, dislike, save and open. You can also steer it directly with these sliders.</p>
    <div class="prefs">
      <div>${rows}</div>
      <div class="panel">
        <div class="stats">
          <div class="stat"><b>${likes}</b><span>Liked</span></div>
          <div class="stat"><b>${dislikes}</b><span>Fewer</span></div>
          <div class="stat"><b>${Object.keys(S.saved).length}</b><span>Saved</span></div>
        </div>
        <h3>Outlets it has learned about</h3>
        ${chips(S.learn.source)}
        <h3>Subjects it has learned about</h3>
        ${chips(S.learn.term)}
        <h3>Use on another device</h3>
        <p>Your preferences live in this browser. To bring them to your phone or another computer, copy the code here and paste it there.</p>
        <div class="btn-row">
          <button class="btn ghost" data-sync="export">Copy my preferences</button>
          <button class="btn ghost" data-sync="import">Paste preferences</button>
        </div>
        <h3>Start over</h3>
        <div class="btn-row"><button class="btn ghost" data-sync="reset">Reset what it has learned</button></div>
      </div>
    </div>`;
}

function weightLabel(w) {
  if (w < 0.05) return "Off";
  if (w < 0.5) return "Low";
  if (w < 0.9) return "Medium";
  if (w < 1.2) return "High";
  return "Top";
}

function render() {
  if (!DATA) return;
  const v = currentView();
  renderNav();
  let html;
  if (v === "front") html = renderFront();
  else if (v === "saved") html = renderSaved();
  else if (v === "search") html = renderSearch();
  else if (v === "interests") html = renderInterests();
  else if (TOPICS[v]) html = renderTopic(v);
  else html = renderFront();
  $("#main").innerHTML = html;
  if (v === "search") {
    const q = $("#q");
    q.focus();
    q.setSelectionRange(q.value.length, q.value.length);
  }
}

/** Re-draw a single card in place (keeps the reader's scroll position). */
function refreshCard(id) {
  document.querySelectorAll(`.story[data-id="${CSS.escape(id)}"]`).forEach((el) => {
    const a = BY_ID[id] || S.saved[id];
    if (!a) return;
    const size = el.closest(".lead") ? "lead" : el.closest(".rail") ? "rail" : el.closest(".list") ? "list" : el.closest(".cols") ? "col" : "grid";
    const tmp = document.createElement("div");
    tmp.innerHTML = card(a, size, { image: !!el.querySelector("img.photo") });
    el.replaceWith(tmp.firstElementChild);
  });
  renderNav();
}

/* ------------------------------------------------------------------ interaction */

let toastTimer = null;
function toast(msg, undo) {
  const el = $("#toast");
  el.innerHTML = `<span>${esc(msg)}</span>${undo ? '<button type="button">Undo</button>' : ""}`;
  el.hidden = false;
  if (undo) el.querySelector("button").onclick = () => { undo(); el.hidden = true; };
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (el.hidden = true), undo ? 6000 : 3500);
}

function onMainClick(e) {
  const nav = e.target.closest("[data-nav]");
  if (nav) { go(nav.dataset.nav); return; }
  if (e.target.closest("[data-more]")) { listLimit += 40; render(); return; }

  const sync = e.target.closest("[data-sync]");
  if (sync) { handleSync(sync.dataset.sync); return; }

  const storyEl = e.target.closest(".story");
  if (!storyEl) return;
  const id = storyEl.dataset.id;
  const a = BY_ID[id] || S.saved[id];
  if (!a) return;

  if (e.target.closest("[data-open]")) { markRead(a); setTimeout(() => refreshCard(id), 300); return; }

  const act = e.target.closest("[data-act]");
  if (!act) return;
  const kind = act.dataset.act;
  if (kind === "save") {
    toggleSave(a);
    if (currentView() === "saved" && !S.saved[id]) render(); else refreshCard(id);
    toast(S.saved[id] ? "Saved for later." : "Removed from saved.");
  } else if (kind === "like") {
    vote(a, "like");
    refreshCard(id);
    if (S.votes[id] === 1) toast(`Noted — more like this from ${a.source} and ${TOPICS[a.topic]?.label || "this topic"}.`);
  } else if (kind === "dislike") {
    const wasDisliked = S.votes[id] === -1;
    vote(a, "dislike");
    if (wasDisliked) { refreshCard(id); return; }
    storyEl.classList.add("gone");
    setTimeout(render, 350);
    toast("Hidden. You'll see fewer stories like this.", () => { vote(a, "dislike"); render(); });
  }
}

function go(view) {
  listLimit = 40;
  if (currentView() === view) { render(); }
  else location.hash = view === "front" ? "" : encodeURIComponent(view);
  window.scrollTo({ top: 0 });
}

async function handleSync(kind) {
  if (kind === "export") {
    const payload = { v: 1, learn: S.learn, weights: S.weights, votes: S.votes, saved: S.saved };
    const code = btoa(unescape(encodeURIComponent(JSON.stringify(payload))));
    try { await navigator.clipboard.writeText(code); toast("Copied. Open ΚΟΣΜΟΣ on the other device and choose “Paste preferences”."); }
    catch (e) { window.prompt("Copy this code:", code); }
  } else if (kind === "import") {
    const code = window.prompt("Paste the preferences code:");
    if (!code) return;
    try {
      const p = JSON.parse(decodeURIComponent(escape(atob(code.trim()))));
      Object.assign(S, { learn: p.learn || S.learn, weights: p.weights || {}, votes: p.votes || {}, saved: Object.assign({}, S.saved, p.saved || {}) });
      saveState(); render(); toast("Preferences imported.");
    } catch (e) { toast("That code didn't work — copy it again and retry."); }
  } else if (kind === "reset") {
    if (!window.confirm("Forget everything the edition has learned? Your saved stories are kept.")) return;
    S.learn = { topic: {}, source: {}, term: {} }; S.weights = {}; S.votes = {};
    saveState(); render(); toast("Starting fresh.");
  }
}

function onMainInput(e) {
  if (e.target.id === "q") {
    searchQuery = e.target.value;
    listLimit = 40;
    const q = nrm(searchQuery.trim());
    const items = q.length < 2 ? [] : ranked().filter((a) => nrm(`${a.title} ${a.summary} ${a.source}`).includes(q));
    $("#results").innerHTML = q.length < 2 ? "" : `<p class="lede">${items.length} result${items.length === 1 ? "" : "s"}</p>` + listHtml(items);
  }
  const w = e.target.dataset.weight;
  if (w) {
    S.weights[w] = parseFloat(e.target.value);
    $(`#val-${CSS.escape(w)}`).textContent = weightLabel(S.weights[w]);
    saveState();
  }
}

/* ------------------------------------------------------------------ start */

function trackVisit() {
  const now = new Date();
  if (!S.lastVisit || now - new Date(S.lastVisit) > 30 * 60000) S.prevVisit = S.lastVisit;
  S.lastVisit = now.toISOString();
  saveState();
}

async function start() {
  trackVisit();
  updateClock();
  const main = $("#main");
  main.addEventListener("click", onMainClick);
  main.addEventListener("input", onMainInput);
  main.addEventListener("error", (e) => { if (e.target.tagName === "IMG") e.target.closest("a")?.remove(); }, true);
  $("#nav").addEventListener("click", (e) => { const b = e.target.closest("[data-nav]"); if (b) go(b.dataset.nav); });
  $("#refresh").addEventListener("click", () => checkForUpdate(true));
  $("#banner-load").addEventListener("click", () => {
    if (pendingData) useData(pendingData);
    pendingData = null;
    $("#banner").hidden = true;
    render();
    window.scrollTo({ top: 0, behavior: "smooth" });
  });
  window.addEventListener("hashchange", render);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && Date.now() - lastCheck > CHECK_EVERY_MIN * 60000) checkForUpdate();
  });
  setInterval(updateClock, 60000);
  setInterval(() => checkForUpdate(), CHECK_EVERY_MIN * 60000);

  try {
    useData(await fetchData());
    lastCheck = Date.now();
    render();
  } catch (e) {
    main.innerHTML = '<div class="empty">The news could not be loaded right now. Please try again in a few minutes.</div>';
  }
}

start();
