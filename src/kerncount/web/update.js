"use strict";
// In-app updates (spec §5, D1, D5 gate 1, D12): the banner at the top of every page, Settings › About (#about), the
// progress steps with the streamed uv output, "Restart now". Server side: gui_update.py (/api/update/*). Uses the
// helpers of app.js ($, esc, on, get, post, toast, openModal, closeModal, confirmBox, S).

const U = { st: null, next: 0, run: null, lines: [], timer: null, restarting: false, bannerKey: "", aboutKey: "",
            logShown: -1, releases: null, relErr: "", relLoading: false };
const RELEASE_PAGE = "https://github.com/joe-bones/kerncount/releases/latest";
const extLink = (href, text) => `<a class="link" href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(text)}</a>`;

// ---------------------------------------------------------------- polling

async function updPoll() {
  clearTimeout(U.timer);
  if (U.restarting) return;
  try {
    const st = await get("/api/update/status", { since: U.next, run: U.run == null ? "" : U.run });
    if (st.output.run !== U.run) { U.lines = []; U.run = st.output.run; }
    if (st.output.lines.length) {
      U.lines.push(...st.output.lines);
      if (U.lines.length > 2000) U.lines.splice(0, U.lines.length - 2000);
    }
    U.next = st.output.next;
    U.st = st;
    updRenderBanner();
    if (S.about) updRenderAbout();
  } catch (e) { /* the job log poll already reports lost contact */ }
  const fast = U.st && (U.st.preparing || U.st.check.running);
  U.timer = setTimeout(updPoll, fast ? 1000 : S.about ? 4000 : 60000);
}

// ---------------------------------------------------------------- Markdown (release notes): plain, no HTML passthrough

function mdInline(s) {
  // everything is escaped first, so no tag from the notes can reach the page; then a few Markdown marks
  return esc(s)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
    .replace(/(^|[\s(])\*([^*\s][^*]*)\*/g, "$1<i>$2</i>")
    .replace(/\[([^\]]+)\]\((https:\/\/[^\s)]+)\)/g, (m, t, u) => `<a class="link" href="${u}" target="_blank" rel="noopener noreferrer">${t}</a>`);
}
function mdToHtml(md) {
  const out = [];
  let list = null, para = [], code = null;
  const flushPara = () => { if (para.length) { out.push(`<p>${mdInline(para.join(" "))}</p>`); para = []; } };
  const flushList = () => { if (list) { out.push(`<${list.tag}>${list.items.map(i => `<li>${mdInline(i)}</li>`).join("")}</${list.tag}>`); list = null; } };
  for (const raw of String(md || "").replace(/\r\n?/g, "\n").split("\n")) {
    if (code) {
      if (/^\s*```/.test(raw)) { out.push(`<pre class="text">${esc(code.join("\n"))}</pre>`); code = null; } else code.push(raw);
      continue;
    }
    if (/^\s*```/.test(raw)) { flushPara(); flushList(); code = []; continue; }
    const line = raw.trimEnd();
    let m;
    if (!line.trim()) { flushPara(); flushList(); continue; }
    if ((m = /^(#{1,6})\s+(.*)$/.exec(line))) {
      flushPara(); flushList();
      const lvl = Math.min(6, m[1].length + 3);
      out.push(`<h${lvl}>${mdInline(m[2])}</h${lvl}>`);
      continue;
    }
    if ((m = /^\s*([-*+]|\d+[.)])\s+(.*)$/.exec(line))) {
      flushPara();
      const tag = /\d/.test(m[1]) ? "ol" : "ul";
      if (!list || list.tag !== tag) { flushList(); list = { tag, items: [] }; }
      list.items.push(m[2]);
      continue;
    }
    if (list && /^\s{2,}\S/.test(raw)) { list.items[list.items.length - 1] += " " + line.trim(); continue; }
    flushList();
    para.push(line.trim());
  }
  if (code) out.push(`<pre class="text">${esc(code.join("\n"))}</pre>`);
  flushPara(); flushList();
  return out.join("") || `<p class="muted">No release notes.</p>`;
}

// ---------------------------------------------------------------- small helpers

function fmtAgo(iso) {
  const t = Date.parse(iso);
  if (isNaN(t)) return iso;
  const s = Math.max(0, (Date.now() - t) / 1000);
  if (s < 90) return "just now";
  if (s < 5400) return Math.round(s / 60) + " minutes ago";
  if (s < 129600) return Math.round(s / 3600) + " hours ago";
  return Math.round(s / 86400) + " days ago";
}
const fmtMB = b => b == null ? "" : (b / 1048576).toFixed(b < 10485760 ? 1 : 0) + " MB";
function updDismissed(kind, v) { try { return localStorage.getItem("kc-upd-" + kind) === v; } catch (e) { return false; } }
function updDismiss(kind, v) { try { localStorage.setItem("kc-upd-" + kind, v); } catch (e) { /* private mode */ } U.bannerKey = ""; updRenderBanner(); }
function updAbout() { location.hash = "#about"; }

// ---------------------------------------------------------------- actions

async function updUpdate(v) {
  await post("/api/update/prepare", { version: v });
  U.aboutKey = ""; updPoll();
}
async function updRetry(v) {
  const L = U.st && U.st.latest;
  if (L && L.version === v) return updUpdate(v);
  await post("/api/update/install", { version: v, confirm: true });  // a failed "Install another version"
  U.aboutKey = ""; updPoll();
}
async function updDecline(v) { await post("/api/update/decline", { version: v }); U.aboutKey = ""; updPoll(); }
async function updCancel() { await post("/api/update/cancel", {}); updPoll(); }
async function updCheckNow() { await post("/api/update/check", {}, true); toast("Checking for updates…"); setTimeout(updPoll, 300); }
async function updSetting(key, val) { await post("/api/update/settings", { [key]: val }); U.aboutKey = ""; updPoll(); }
async function updShowLog() {
  const r = await get("/api/update/log");
  openModal(`<div class="modal-head"><span class="title">update.log</span><span class="muted small">${esc(r.path)}</span><span class="spacer"></span>
    <button ${on("click", function () { post("/api/update/open_log", {}) })}>Open</button><button ${on("click", function () { closeModal() })}>Close</button></div>
    <pre class="text" id="updLogText">${esc(r.text || "(empty)")}</pre>`);
  const p = $("updLogText"); if (p) p.scrollTop = p.scrollHeight;
}
function updNotes() {
  const L = U.st && U.st.latest;
  if (!L) return;
  openModal(`<div class="modal-head"><span class="title">What's new in kerncount ${esc(L.version)}</span>
    ${updImpactTag(U.st)}<span class="spacer"></span><button ${on("click", function () { closeModal() })}>Close</button></div>
    <div class="md">${mdToHtml(L.notes_md)}</div>`);
}
function updImpactTag(st) {
  const i = st.impact;
  if (!i) return "";
  return i.value === "none" ? `<span class="tag ok">Results impact: none</span>` : `<span class="tag fail">May change results</span>`;
}
function updLauncherHelp() {
  openModal(`<div class="modal-head"><span class="title">The new kerncount launcher</span><span class="spacer"></span><button ${on("click", function () { closeModal() })}>Close</button></div>
    <p>This update needs a newer kerncount launcher (the program you double-click). Download it from the
      ${extLink(RELEASE_PAGE, "release page")} (<code>kerncount.exe</code> on Windows, <code>kerncount-mac.zip</code> on a Mac),
      put it where the old one is, quit kerncount and start the new launcher. Your projects and settings stay where they are.</p>
    <h3>First start: security prompts</h3>
    <ul><li><b>Windows</b>: "Windows protected your PC" → <b>More info → Run anyway</b>.</li>
      <li><b>Mac</b>: unzip it and move <code>kerncount.app</code> to Applications (or your workspace folder), then double-click it.
        When macOS says it can't verify the developer, click <b>Done</b>, open <b>System Settings → Privacy &amp; Security</b>,
        scroll down and click <b>Open Anyway</b> next to "kerncount", then confirm. Only needed once.
        Don't run it straight from Downloads.</li></ul>`);
}
function updSourceHelpHtml() {
  return `<p>This kerncount runs from a source folder (a git clone or the setup script), so it does not install updates
    itself. To update it:</p>
    <ol><li>In the kerncount folder run <code>git pull</code>.</li>
      <li>Run the setup again: <code>setup.bat</code> (Windows) or <code>setup.command</code> (Mac).</li>
      <li>Start kerncount again.</li></ol>
    <p>Or download the kerncount launcher from the ${extLink(RELEASE_PAGE, "release page")}: it installs kerncount and
    its updates by itself.</p>`;
}
function updSourceHelp() {
  openModal(`<div class="modal-head"><span class="title">How to update kerncount</span><span class="spacer"></span><button ${on("click", function () { closeModal() })}>Close</button></div>${updSourceHelpHtml()}`);
}

// D5 gate 1: what the user sees before an update that may change results
function updGate() {
  const st = U.st, L = st.latest, v = L.version, imp = st.impact || { releases: [], reason: "" }, lp = st.locked_projects || [];
  openModal(`<div class="modal-head"><span class="title">Update to kerncount ${esc(v)}?</span><span class="spacer"></span><button ${on("click", function () { closeModal() })}>Close</button></div>
    <div class="notice err"><span class="tag fail">May change results</span> Results made with kerncount ${esc(v)} may differ from
      results made with the installed version ${esc(st.installed)}, even with the same settings.</div>
    ${imp.releases.length ? `<h3>Releases that may change results</h3><ul>${imp.releases.map(r => `<li><b>kerncount ${esc(r.version)}</b>${r.published ? ` <span class="muted small">(${esc(r.published)})</span>` : ""}
        ${r.detail.length ? `<ul>${r.detail.map(d => `<li>${esc(d)}</li>`).join("")}</ul>` : ""}</li>`).join("")}</ul>`
      : `<p class="small">${esc(imp.reason || "The results impact of this update is not known.")}</p>`}
    ${lp.length ? `<h3>Projects with locked results built on another version</h3>
      <p class="small muted">After the update, their next run stops until you give a reason (logged in <code>lock_log.csv</code> and
      printed in the report), or you install the version that built them (About → Install another version).</p>
      <table class="grid"><thead><tr><th>Project</th><th>Built with</th><th>Plan lock</th></tr></thead><tbody>
      ${lp.map(p => `<tr><td>${esc(p.name)}</td><td>${esc(p.built_with)}</td><td><code>${esc(p.plan_lock)}</code></td></tr>`).join("")}</tbody></table>`
      : `<p class="small muted">No project in this workspace has locked results built on another version.</p>`}
    <details><summary>What's new in ${esc(v)}</summary><div class="md">${mdToHtml(L.notes_md)}</div></details>
    <div class="row" style="margin-top:14px"><button class="primary" ${on("click", function () { closeModal(); updUpdate(v); })}>Update anyway</button>
      <button ${on("click", function () { closeModal(); updDecline(v); })}>Not now</button></div>`);
}

async function updRestart() {
  if (S.running) return toast("A job is running - wait for it to finish (or press Stop) before restarting", true);
  const from = U.st ? U.st.installed : "";
  await post("/api/update/restart", {}, true);
  U.restarting = true;
  clearTimeout(U.timer);
  document.body.innerHTML = `<div class="restarting"><h1>Restarting kerncount…</h1>
    <p class="muted" id="rsMsg">This page reloads by itself when kerncount is back (usually within a minute).</p></div>`;
  const t0 = Date.now();
  let down = false;
  const poll = async () => {
    try {
      const r = await fetch("/api/version", { cache: "no-store" });
      if (r.ok) {
        const j = await r.json();
        if (down || j.version !== from) { location.reload(); return; }
      } else down = true;
    } catch (e) { down = true; }
    if (Date.now() - t0 > 180000) {
      $("rsMsg").textContent = "kerncount did not come back within 3 minutes. Look at the kerncount launcher window, or start " +
        "kerncount again; update.log in the kerncount folder says what happened.";
      return;
    }
    setTimeout(poll, 1000);
  };
  setTimeout(poll, 700);
}

// ---------------------------------------------------------------- the banner (top of every page)

function updBar(level, html, dismiss) {
  return `<div class="upd-bar ${level}">${html}${dismiss ? `<button class="x" title="Hide" ${on("click", function () { updDismiss(dismiss[0], dismiss[1]) })}>×</button>` : ""}</div>`;
}
function updBannerHtml(b, st) {
  const v = esc(b.version), you = `(you have ${esc(st.installed)})`;
  const notes = `<a class="link" ${on("click", function () { updNotes() })}>What's new</a>`;
  const hide = [b.kind, b.version];
  switch (b.kind) {
    case "available":
      return updBar("info", `<span>kerncount ${v} is available ${you}.</span> ${notes} ·
        <button class="small primary" ${on("click", function () { updUpdate(b.version) })}>Update</button>`, hide);
    case "may-change":
      return updBar("warn", `<span>kerncount ${v} is available ${you}.</span> <span class="tag fail">May change results</span> ${notes} ·
        <button class="small primary" ${on("click", function () { updGate() })}>Update…</button>
        <button class="small" ${on("click", function () { updDecline(b.version) })}>Not now</button>`);
    case "preparing":
      return updBar("info", `<span>Preparing kerncount ${v}: ${esc(b.label)}… You can keep working.</span>
        <a class="link" ${on("click", function () { updAbout() })}>Details</a>`);
    case "ready":
      return updBar("ok", `<span>kerncount ${v} is ready.</span>
        ${b.restart ? `<button class="small primary" ${S.running ? `disabled title="A job is running"` : ""} ${on("click", function () { updRestart() })}>Restart now</button>` : ""}
        <button class="small" ${on("click", function () { updDismiss("ready", b.version) })}>Later</button>
        <span class="small muted">It installs the next time kerncount starts.</span>`);
    case "failed":
      return updBar("err", `<span>kerncount ${v} couldn't be installed${b.budget ? " automatically" : ""}${b.message ? ` (${esc(b.message)})` : ""}.</span>
        <button class="small" ${on("click", function () { updRetry(b.version) })}>Try again</button>
        <button class="small" ${on("click", function () { updShowLog() })}>Show log</button>`, hide);
    case "launcher-too-old":
      return updBar("warn", `<span>kerncount ${v} is available ${you}, but this update needs the new kerncount launcher.</span>
        ${extLink(RELEASE_PAGE, "Download the launcher")} · <a class="link" ${on("click", function () { updLauncherHelp() })}>How to open it</a> · ${notes}`, hide);
    case "source":
      return updBar("info", `<span>kerncount ${v} is available ${you}.</span> ${notes} ·
        <a class="link" ${on("click", function () { updSourceHelp() })}>How to update</a>`, hide);
    case "notify-only":
      return updBar("info", `<span>kerncount ${v} is available ${you}.${b.reason ? " " + esc(b.reason) : ""}</span>
        ${extLink(RELEASE_PAGE, "Release page")} · ${notes}`, hide);
  }
  return "";
}
function updRenderBanner() {
  const el = $("updBanner"), st = U.st;
  if (!el || !st) return;
  const shown = (st.notices || []).filter(n => !updDismissed(n.kind, n.version));
  const b = st.banner && !(["available", "failed", "launcher-too-old", "source", "notify-only", "ready"].includes(st.banner.kind)
    && updDismissed(st.banner.kind, st.banner.version)) ? st.banner : null;
  const key = JSON.stringify([shown, b, S.running, st.installed]);
  if (key === U.bannerKey) return;
  U.bannerKey = key;
  el.innerHTML = shown.map(n => updBar(n.level, `<span>${esc(n.text)}</span>${n.log ? ` <button class="small" ${on("click", function () { updShowLog() })}>Show log</button>` : ""}`,
    [n.kind, n.version])).join("") + (b ? updBannerHtml(b, st) : "");
}

// ---------------------------------------------------------------- Settings › About

async function renderAbout(m) {
  m.innerHTML = `<div class="crumb">Settings › <b>About kerncount</b></div><div id="aboutBody"><div class="muted">Loading…</div></div>`;
  U.aboutKey = "";
  if (U.st) updRenderAbout();
  await updPoll();
}
function updStepsHtml(st) {
  const j = st.preparing, keys = st.steps.map(s => s[0]), cur = keys.indexOf(j.step);
  return `<ol class="upd-steps">${st.steps.map(([k, label], i) => `<li class="${i < cur ? "done" : i === cur ? "cur" : ""}">${esc(label)}${
    i === cur && k === "download" && j.done ? ` <span class="small">${fmtMB(j.done)}${j.total ? " of " + fmtMB(j.total) : ""}</span>` : ""}</li>`).join("")}</ol>
    ${j.detail ? `<div class="small muted">${esc(j.detail)}</div>` : ""}`;
}
function updRenderProgress() {
  const st = U.st, p = $("updProg"), L = $("updLog");
  if (p) p.innerHTML = st.preparing ? updStepsHtml(st) : "";
  if (L && U.logShown !== U.lines.length) {
    const end = L.scrollTop + L.clientHeight >= L.scrollHeight - 5;
    L.textContent = U.lines.join("\n");
    U.logShown = U.lines.length;
    if (end) L.scrollTop = L.scrollHeight;
  }
}
function updRenderAbout() {
  const box = $("aboutBody"), st = U.st;
  if (!box || !st) return;
  const key = JSON.stringify({ ...st, output: null, check: { ...st.check, checked_at: st.check.checked_at },
    preparing: st.preparing ? { version: st.preparing.version, user: st.preparing.user } : null,
    rel: U.releases, relErr: U.relErr, relLoading: U.relLoading, running: S.running, lines: U.lines.length > 0 });
  if (key !== U.aboutKey) { U.aboutKey = key; box.innerHTML = updAboutHtml(st); U.logShown = -1; licLoad(); }
  updRenderProgress();
}
function updUpdatesCard(st) {
  const L = st.latest, j = st.preparing, parts = [];
  if (j) {
    parts.push(`<p><b>Preparing kerncount ${esc(j.version)}</b>${j.user ? "" : " (automatically: its results impact is none)"}.
      You can keep working; it is used from the next start.</p><div id="updProg"></div>
      <div class="row"><button class="danger small" ${on("click", function () { updCancel() })}>Cancel</button>
      <span class="small muted">Cancel deletes the unfinished version folder; the installed version is not touched.</span></div>`);
  } else if (st.pending) {
    parts.push(`<div class="notice ok">kerncount ${esc(st.pending)} is ready. It replaces ${esc(st.installed)} the next time kerncount starts.
      ${st.mode === "launcher" ? `<div class="row" style="margin-top:6px"><button class="primary small" ${S.running ? `disabled title="A job is running"` : ""}
        ${on("click", function () { updRestart() })}>Restart now</button>${S.running ? `<span class="small muted">A job is running: restart when it has finished.</span>` : ""}</div>` : ""}</div>`);
  }
  const last = st.last;
  if (!j && last && !last.ok && !last.cancelled) {
    parts.push(`<div class="notice err">${esc(last.message)} <button class="small" ${on("click", function () { updRetry(last.version) })}>Try again</button>
      <button class="small" ${on("click", function () { updShowLog() })}>Show log</button></div>`);
  } else if (!j && st.error && L && st.error.version === L.version && !st.pending) {
    parts.push(`<div class="notice err">The last attempt to prepare kerncount ${esc(st.error.version)} failed: ${esc(st.error.message)}
      <button class="small" ${on("click", function () { updShowLog() })}>Show log</button></div>`);
  }
  if (U.lines.length) parts.push(`<details ${j ? "open" : ""}><summary>Installer output (uv)</summary><pre class="joblog" id="updLog"></pre></details>`);
  if (!L) {
    parts.push(`<p class="muted">${st.check.checked_at ? "No release information yet." : "kerncount has not checked for updates yet."}</p>`);
    return parts.join("");
  }
  parts.push(`<h3>Latest release: kerncount ${esc(L.version)} ${L.published ? `<span class="muted small">(${esc(L.published)})</span>` : ""} ${st.newer ? updImpactTag(st) : ""}</h3>`);
  if (!st.newer) parts.push(`<p>You have the latest version.</p>`);
  else if (st.mode !== "launcher") parts.push(updSourceHelpHtml());
  else if (L.min_launcher > st.launcher) {
    parts.push(`<div class="notice">This update needs the new kerncount launcher. ${extLink(RELEASE_PAGE, "Download it")} ·
      <a class="link" ${on("click", function () { updLauncherHelp() })}>How to open it</a></div>`);
  } else if (st.usable) parts.push(`<div class="notice">${esc(st.usable)} ${extLink(RELEASE_PAGE, "Release page")}</div>`);
  else if (!j && st.pending !== L.version) {
    const may = st.impact && st.impact.value !== "none";
    parts.push(`<div class="row">${may
      ? `<button class="primary" ${on("click", function () { updGate() })}>Update…</button><span class="small muted">This update may change results: you see what changes before it is prepared.${st.declined ? " You chose “Not now” for it." : ""}</span>`
      : `<button class="primary" ${on("click", function () { updUpdate(L.version) })}>Update</button>${st.auto ? `<span class="small muted">Not prepared automatically: ${esc(st.auto)}.</span>` : ""}`}</div>`);
  }
  if (st.newer && st.impact && st.impact.releases.length) {
    parts.push(`<p class="small"><b>May change results:</b> ${st.impact.releases.map(r => `kerncount ${esc(r.version)}${r.detail.length ? " (" + r.detail.map(esc).join("; ") + ")" : ""}`).join(", ")}</p>`);
  }
  parts.push(`<details ${st.newer ? "open" : ""}><summary>Release notes</summary><div class="md">${mdToHtml(L.notes_md)}</div></details>`);
  return parts.join("");
}
function updReleasesCard(st) {
  const rows = U.releases;
  return `<div class="card"><h3>Install another version</h3>
    <p class="small muted">Lists every kerncount release on GitHub (asked only when you press the button). The version you
      choose is prepared like an update and <b>replaces the installed version the next time kerncount starts</b>. Use it to
      reproduce results made with an older version.</p>
    ${st.mode !== "launcher" ? `<p class="small">Only possible when kerncount was started from the kerncount launcher.</p>` : `
    <div class="row"><button ${U.relLoading ? "disabled" : ""} ${on("click", function () { updLoadReleases() })}>${U.relLoading ? "Loading…" : rows ? "Refresh the list" : "Show releases"}</button></div>
    ${U.relErr ? `<div class="notice err" style="margin-top:8px">${esc(U.relErr)}</div>` : ""}
    ${rows ? `<table class="grid" style="margin-top:8px"><thead><tr><th>Version</th><th>Published</th><th></th></tr></thead><tbody>
      ${rows.map(r => `<tr><td>kerncount ${esc(r.version)}</td><td>${esc(r.published)}</td><td>${r.installed ? `<span class="tag ok">installed</span>`
        : r.pending ? `<span class="tag blue">ready, used from the next start</span>`
        : `<button class="small" ${st.preparing ? "disabled" : ""} ${on("click", function () { updInstall(r.version) })}>Install…</button>`}</td></tr>`).join("")}</tbody></table>` : ""}`}</div>`;
}
async function updLoadReleases() {
  U.relLoading = true; U.relErr = ""; updRenderAbout();
  try { U.releases = (await get("/api/update/releases")).releases; } catch (e) { U.relErr = e.message; }
  U.relLoading = false; updRenderAbout();
}
function updInstall(v) {
  const st = U.st, older = cmpVer(v, st.installed) < 0;
  confirmBox(`<b>Install kerncount ${esc(v)}?</b><p>It is downloaded and prepared now, and then <b>replaces the installed version
    ${esc(st.installed)} the next time kerncount starts</b> (or when you press Restart now). Your projects are not changed.</p>
    ${older ? `<p>It is older than the installed version, so automatic updates are not prepared while it is installed; you can update again from here.</p>` : ""}
    <p class="small muted">Results can differ between versions. Projects with locked results built with another version need a reason before their next run.</p>`,
    async () => { await post("/api/update/install", { version: v, confirm: true }); U.aboutKey = ""; updPoll(); }, `Install ${v}`);
}
async function licLoad() {
  if (!U.lic) { try { U.lic = await get("/api/licence"); } catch (e) { U.lic = { error: e.message }; } }
  licRender();
}
function licRender() {
  const box = $("licenceCard"), L = U.lic;
  if (!box || !L) return;
  if (L.error) { box.innerHTML = `<div class="notice err">${esc(L.error)}</div>`; return; }
  box.innerHTML = `<p>kerncount is free software under the <b>${esc(L.licence)} licence</b>. ${extLink(L.repo, "Source on GitHub")}</p>
    <p class="small"><b>How to cite kerncount</b> (with the version you used):</p><pre class="text small">${esc(L.citation)}</pre>
    <p class="small"><b>If you use StarDist</b> (the default nucleus detector), cite the StarDist papers:</p>
    <ol class="small">${L.stardist.map(r => `<li>${esc(r)}</li>`).join("")}</ol>
    <p class="small muted">${esc(L.stardist_model)}</p>
    <div class="row"><button ${on("click", function () { licShowText() })}>Full licence and references</button>
      <button ${on("click", function () { licShowPackages() })}>Libraries and their licences (${L.packages.length})</button></div>`;
}
function licShowText() {
  const L = U.lic;
  openModal(`<div class="modal-head"><span class="title">Licence and references</span><span class="spacer"></span>
    <button ${on("click", function () { closeModal() })}>Close</button></div>
    <pre class="text">${esc(L.text || "The licence file is not in this installation. See " + L.repo + "/blob/main/LICENCE")}</pre>`);
}
function licShowPackages() {
  const L = U.lic;
  openModal(`<div class="modal-head"><span class="title">Libraries in this kerncount installation</span><span class="spacer"></span>
    <button ${on("click", function () { closeModal() })}>Close</button></div>
    <p class="small muted">Read from each library's own package information. They are installed from their official sources, each under its own licence.</p>
    <table class="grid"><thead><tr><th>Library</th><th>Version</th><th>Licence</th></tr></thead><tbody>
    ${L.packages.map(p => `<tr><td>${esc(p.name)}</td><td>${esc(p.version)}</td><td>${esc(p.licence)}</td></tr>`).join("")}</tbody></table>`);
}
function cmpVer(a, b) {
  const pa = String(a).split(".").map(Number), pb = String(b).split(".").map(Number);
  for (let i = 0; i < 3; i++) if ((pa[i] || 0) !== (pb[i] || 0)) return (pa[i] || 0) < (pb[i] || 0) ? -1 : 1;
  return 0;
}
function updAboutHtml(st) {
  const s = st.settings, c = st.check;
  const when = c.checked_at ? esc(fmtAgo(c.checked_at)) + (c.error ? ` <span class="small muted">(${esc(c.error)})</span>` : "")
    : "never" + (c.error ? ` <span class="small muted">(${esc(c.error)})</span>` : "");
  return `
  <div class="card"><h3>kerncount</h3><div class="kv">
    <div><div class="k">Installed version</div><div class="v">${esc(st.installed)}${st.dev ? ` <span class="tag">development build</span>` : ""}</div></div>
    <div><div class="k">Platform</div><div class="v">${esc(st.platform || "unknown")}</div></div>
    <div><div class="k">Launcher protocol</div><div class="v">${st.launcher ? esc(st.launcher) : "none (source install)"}</div></div>
    <div><div class="k">Last check</div><div class="v">${when}</div></div>
    <div><div class="k">Newest release</div><div class="v">${st.latest ? `kerncount ${esc(st.latest.version)}${st.latest.published
      ? `, published ${esc(st.latest.published)}` : ""}` : "unknown"}</div></div></div>
    ${st.latest_stale ? `<p class="small notice">The update information says the newest release is kerncount ${esc(st.latest.version)}
      (published ${esc(st.latest.published || "unknown")}), older than the installed ${esc(st.installed)}. If this persists after
      “Check now”, a proxy may be serving an old copy; ask IT, or compare with the release page.</p>` : ""}
    <div class="row" style="margin-top:10px"><button ${c.running || s.env_disabled ? "disabled" : ""} ${on("click", function () { updCheckNow() })}>${c.running ? "Checking…" : "Check now"}</button>
      ${s.env_disabled ? `<span class="small muted">Update checks are turned off on this computer (KERNCOUNT_NO_UPDATE_CHECK).</span>` : ""}
      ${st.dev ? `<span class="small muted">Development build: you are not told about patch releases.</span>` : ""}</div></div>
  <div class="card"><h3>Updates</h3>${updUpdatesCard(st)}</div>
  <div class="card"><h3>Settings</h3>
    <label class="chk"><input type="checkbox" ${s.check ? "checked" : ""} ${s.env_disabled ? "disabled" : ""} ${on("change", function () { updSetting("check", this.checked) })}> Check for updates automatically</label>
    <label class="chk"><input type="checkbox" ${s.prepare ? "checked" : ""} ${on("change", function () { updSetting("prepare", this.checked) })}> Prepare updates automatically</label>
    <p class="small muted">Checking asks GitHub once a day which kerncount is the newest (only “kerncount/${esc(st.installed)}” is sent).
      Preparing downloads and installs an update whose results impact is none in the background; it is used from the next
      start. An update that may change results always waits for your click. Turn preparing off on slow or metered networks.</p></div>
  ${updReleasesCard(st)}
  <div class="card"><h3>Licence and citing</h3><div id="licenceCard"><div class="muted">Loading…</div></div></div>
  <div class="card"><h3>update.log</h3><p class="small muted">Every check, download, install, switch, rollback and repair: <code>${esc(st.log_path)}</code></p>
    <div class="row"><button ${on("click", function () { updShowLog() })}>Show update.log</button>
      <button ${on("click", function () { post("/api/update/open_log", {}) })}>Open it</button></div></div>`;
}
