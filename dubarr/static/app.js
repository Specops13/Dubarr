// Dubarr single-page app. Untrusted text is always set with textContent, never innerHTML.
"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  let toastTimer = 0;

  function toast(text, bad) {
    const t = $("toast");
    t.textContent = text;
    t.className = "toast " + (bad ? "bad" : "good");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => t.classList.add("hide"), 4000);
  }
  const say = (r) => toast(r.error || r.message || "Done", !!r.error);

  async function getJSON(url) {
    const r = await fetch(url, {credentials: "same-origin"});
    if (r.status === 401) { location.assign("/login"); return {}; }
    return r.json();
  }
  const post = Passkey.post;

  function when(iso) {
    if (!iso) return "never";
    const d = new Date(iso);
    return isNaN(d) ? iso : d.toLocaleString();
  }
  function cell(row, text, cls) {
    const td = document.createElement("td");
    td.textContent = text;
    if (cls) td.className = cls;
    row.appendChild(td);
    return td;
  }
  function emptyRow(tbody, cols, text) {
    const tr = document.createElement("tr");
    const td = cell(tr, text, "muted");
    td.colSpan = cols;
    tbody.appendChild(tr);
  }
  function device(ua) {
    if (!ua) return "Unknown device";
    const os = /Android/.test(ua) ? "Android" : /iPhone|iPad/.test(ua) ? "iOS" : /Windows/.test(ua) ? "Windows"
      : /Mac OS/.test(ua) ? "macOS" : /Linux/.test(ua) ? "Linux" : "";
    const br = /Edg\//.test(ua) ? "Edge" : /Firefox\//.test(ua) ? "Firefox" : /Chrome\//.test(ua) ? "Chrome"
      : /Safari\//.test(ua) ? "Safari" : "";
    return [br, os].filter(Boolean).join(" on ") || ua.slice(0, 60);
  }

  let me = {};
  async function loadMe() {
    me = await getJSON("/api/me");
    if (!me.username) return;
    $("who").textContent = me.username + (me.role === "viewer" ? " (viewer)" : "");
    if (!$("un-new").dataset.edited) $("un-new").value = me.username;
    $("un-role").textContent = "(" + me.role + ")";
    $("nav-users").classList.toggle("hide", me.role !== "admin");
    $("nav-settings").classList.toggle("hide", me.role !== "admin");
    $("series-refresh").classList.toggle("hide", me.role !== "admin");
    $("check-now").classList.toggle("hide", me.role !== "admin");
    for (const el of document.querySelectorAll(".admin-only")) el.classList.toggle("hide", me.role !== "admin");
    $("sec-card").classList.toggle("hide", me.role !== "admin");
    $("pw-banner").classList.toggle("hide", !me.must_change_password);
    $("nologin-banner").classList.toggle("hide", me.login_enabled);
    $("proxy-banner").classList.toggle("hide", !me.untrusted_proxy);
    $("proxy-ip").textContent = $("proxy-ip2").textContent = me.untrusted_proxy || "";
    $("logout-form").classList.toggle("hide", !me.login_enabled);
    $("tfa-badge").textContent = me.totp_enabled ? "On" : "Off";
    $("tfa-badge").className = "b " + (me.totp_enabled ? "b-ok" : "b-off");
    $("tfa-on").classList.toggle("hide", !me.totp_enabled);
    $("tfa-off").classList.toggle("hide", me.totp_enabled);
    $("tfa-setup").classList.add("hide");
  }

  async function loadPasskeys() {
    const r = await getJSON("/api/account/passkeys");
    const tb = $("pk-list");
    tb.replaceChildren();
    if (!r.passkeys || !r.passkeys.length) return emptyRow(tb, 5, "No passkeys yet.");
    for (const p of r.passkeys) {
      const tr = document.createElement("tr");
      cell(tr, p.name + (p.synced ? " (synced)" : ""));
      cell(tr, when(p.created_at));
      cell(tr, when(p.last_used_at));
      cell(tr, p.site, "mono");
      const td = cell(tr, "");
      const b = document.createElement("button");
      b.className = "sm red";
      b.type = "button";
      b.textContent = "Remove";
      b.addEventListener("click", async () => {
        if (!confirm("Remove the passkey “" + p.name + "”? You can't sign in with it after this.")) return;
        say(await post("/api/account/passkeys/" + p.id + "/delete"));
        refresh();
      });
      td.appendChild(b);
      tb.appendChild(tr);
    }
  }

  async function loadSessions() {
    const r = await getJSON("/api/account/sessions");
    const tb = $("sess-list");
    tb.replaceChildren();
    if (!r.sessions || !r.sessions.length) return emptyRow(tb, 4, "No signed-in sessions.");
    for (const s of r.sessions) {
      const tr = document.createElement("tr");
      cell(tr, device(s.user_agent) + (s.current ? " (this one)" : ""));
      cell(tr, s.ip || "", "mono");
      cell(tr, when(s.created_at));
      cell(tr, when(s.last_seen_at));
      tb.appendChild(tr);
    }
  }

  async function loadSecurity() {
    if (me.role !== "admin") return;
    const r = await getJSON("/api/activity?kind=security&limit=50");
    const tb = $("sec-list");
    tb.replaceChildren();
    if (!r.activity || !r.activity.length) return emptyRow(tb, 2, "Nothing yet.");
    for (const a of r.activity) {
      const tr = document.createElement("tr");
      cell(tr, when(a.ts));
      cell(tr, a.message);
      tb.appendChild(tr);
    }
  }

  function button(label, cls, onClick) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "sm " + (cls || "sec");
    b.textContent = label;
    b.addEventListener("click", onClick);
    return b;
  }

  async function loadUsers() {
    if (me.role !== "admin") return;
    const r = await getJSON("/api/users");
    const tb = $("user-list");
    tb.replaceChildren();
    for (const u of r.users || []) {
      const tr = document.createElement("tr");
      cell(tr, u.username + (u.you ? " (you)" : ""));
      const roleTd = cell(tr, "");
      const sel = document.createElement("select");
      for (const role of ["admin", "viewer"]) {
        const o = document.createElement("option");
        o.value = role; o.textContent = role === "admin" ? "Admin" : "Viewer";
        o.selected = u.role === role;
        sel.appendChild(o);
      }
      sel.addEventListener("change", async () => {
        const res = await post("/api/users/" + u.id, {role: sel.value});
        say(res); refresh();
      });
      roleTd.appendChild(sel);
      const bits = [];
      if (u.must_change_password) bits.push("temporary password");
      if (u.totp_enabled) bits.push("2FA");
      if (u.passkeys) bits.push(u.passkeys + " passkey" + (u.passkeys > 1 ? "s" : ""));
      cell(tr, bits.join(", ") || "password");
      cell(tr, when(u.last_seen));
      const act = document.createElement("div");
      act.className = "row";
      cell(tr, "").appendChild(act);
      act.appendChild(button("Rename", "sec", async () => {
        const name = prompt("New username for " + u.username, u.username);
        if (!name || name === u.username) return;
        say(await post("/api/users/" + u.id, {username: name.trim()})); refresh();
      }));
      if (!u.you) {
        act.appendChild(button("Reset sign-in", "sec", async () => {
          const pw = prompt("Temporary password for " + u.username + " (at least 10 characters).\n" +
            "This also turns off their two-factor, removes their passkeys and signs them out.");
          if (!pw) return;
          say(await post("/api/users/" + u.id + "/reset", {password: pw})); refresh();
        }));
        act.appendChild(button("Remove", "red", async () => {
          if (!confirm("Remove " + u.username + "? They won't be able to sign in.")) return;
          say(await post("/api/users/" + u.id + "/delete")); refresh();
        }));
      }
      tb.appendChild(tr);
    }
  }

  // ---------------------------------------------------------------- series
  let seriesTimer = 0;
  async function loadSeries(refresh) {
    const params = new URLSearchParams();
    if ($("series-q").value.trim()) params.set("q", $("series-q").value.trim());
    if ($("series-anime").checked) params.set("anime", "1");
    if ($("series-watched").checked) params.set("watched", "1");
    if (refresh) params.set("refresh", "1");
    const r = await getJSON("/api/series?" + params);
    $("series-warning").textContent = r.warning || "";
    $("series-warning").classList.toggle("hide", !r.warning);
    const tb = $("series-list");
    tb.replaceChildren();
    if (!r.series || !r.series.length) {
      if (r.hidden_by_anime_filter) return emptyRow(tb, 6, r.hidden_by_anime_filter + " series match but aren't anime by Sonarr's series type or original language. Untick \u201cAnime only\u201d to see them.");
      return emptyRow(tb, 6, r.warning ? "Nothing to show yet." : "No series match.");
    }
    for (const s of r.series) {
      const tr = document.createElement("tr");
      const pc = cell(tr, "");
      if (s.poster_url) {
        const img = document.createElement("img");
        img.className = "poster"; img.loading = "lazy"; img.alt = ""; img.referrerPolicy = "no-referrer";
        img.src = s.poster_url;
        img.addEventListener("error", () => img.replaceWith(Object.assign(document.createElement("div"), {className: "poster none"})));
        pc.appendChild(img);
      } else {
        pc.appendChild(Object.assign(document.createElement("div"), {className: "poster none"}));
      }
      const tc = cell(tr, "");
      const a = document.createElement("a");
      a.className = "series-link"; a.href = "#"; a.textContent = s.title + (s.year ? " (" + s.year + ")" : "");
      a.addEventListener("click", (ev) => { ev.preventDefault(); openSeries(s.sonarr_id); });
      tc.appendChild(a);
      if (!s.monitored) tc.appendChild(document.createTextNode(" · not monitored in Sonarr"));
      cell(tr, s.series_type === "anime" ? "Anime" : s.series_type === "daily" ? "Daily" : "Standard");
      cell(tr, String(s.episode_file_count));
      cell(tr, s.last_checked_at ? String(s.missing_english_files) : "not checked yet", s.last_checked_at ? "" : "muted");
      const wc = cell(tr, "");
      const lab = document.createElement("label");
      lab.className = "switch";
      const box = document.createElement("input");
      box.type = "checkbox"; box.checked = !!s.watched; box.disabled = me.role !== "admin";
      box.setAttribute("aria-label", "Watch " + s.title);
      box.addEventListener("change", async () => {
        const res = await post("/api/series/" + s.sonarr_id + "/watch", {watched: box.checked});
        if (res.error) box.checked = !box.checked;
        say(res);
      });
      lab.appendChild(box);
      lab.appendChild(document.createTextNode(s.watched ? "Watching" : ""));
      box.addEventListener("change", () => { lab.lastChild.textContent = box.checked ? "Watching" : ""; });
      wc.appendChild(lab);
      tb.appendChild(tr);
    }
  }
  $("series-q").addEventListener("input", () => { clearTimeout(seriesTimer); seriesTimer = setTimeout(() => loadSeries(false), 250); });
  // Remember the filter ticks in this browser (storage can be unavailable; then use defaults).
  for (const id of ["series-anime", "series-watched"]) {
    try { const v = localStorage.getItem("dubarr." + id); if (v !== null) $(id).checked = v === "1"; } catch (e) { /* defaults */ }
    $(id).addEventListener("change", () => {
      try { localStorage.setItem("dubarr." + id, $(id).checked ? "1" : "0"); } catch (e) { /* not saved */ }
      loadSeries(false);
    });
  }
  $("series-refresh").addEventListener("click", () => loadSeries(true));

  // ---------------------------------------------------------------- settings
  async function loadSettings() {
    if (me.role !== "admin") return;
    const r = await getJSON("/api/settings");
    const s = r.settings || {};
    renderRules(s);
    renderDiscord(s);
    if (!$("set-sonarr-url").dataset.edited) $("set-sonarr-url").value = s.sonarr_url || "";
    $("set-sonarr-key").placeholder = s.sonarr_api_key && s.sonarr_api_key.set
      ? "•••••• saved (type a new key to replace it)" : "From Sonarr > Settings > General";
    $("set-sonarr-key-help").textContent = s.sonarr_api_key && s.sonarr_api_key.set
      ? "A key is saved. It's stored encrypted and never shown again." : "";
  }
  $("set-sonarr-url").addEventListener("input", () => { $("set-sonarr-url").dataset.edited = "1"; });
  function result(r) {
    $("set-sonarr-result").textContent = r.error || r.message || "";
    $("set-sonarr-result").className = "help " + (r.error ? "err" : "ok");
  }
  $("set-sonarr-test").addEventListener("click", async () => {
    $("set-sonarr-result").textContent = "Testing…"; $("set-sonarr-result").className = "help";
    result(await post("/api/settings/test-sonarr", {sonarr_url: $("set-sonarr-url").value.trim(),
                                                    sonarr_api_key: $("set-sonarr-key").value.trim()}));
  });
  $("set-sonarr-save").addEventListener("click", async () => {
    const r = await api("PUT", "/api/settings", {settings: {sonarr_url: $("set-sonarr-url").value.trim(),
                                                           sonarr_api_key: $("set-sonarr-key").value.trim()}});
    say(r);
    if (!r.error) { $("set-sonarr-key").value = ""; delete $("set-sonarr-url").dataset.edited; loadSettings(); }
  });

  // ---------------------------------------------------------------- helpers
  function badge(text, cls) {
    const b = document.createElement("span");
    b.className = "b s-" + cls;
    b.textContent = text;
    return b;
  }
  const STATUS = {pending: "Waiting", approved: "Approved, sending", grabbed: "Sent to Sonarr", importing: "Downloading",
    import_blocked: "Import blocked", imported: "Imported", failed: "Failed", rejected: "Rejected", expired: "Expired",
    ok: "OK", upgraded: "Upgraded", candidate: "Needs a dub", searching: "Searching", not_found: "No dub yet",
    skipped: "Skipped", english: "English", no_english: "No English", unknown: "Unknown",
    unmonitored: "Not monitored"};
  function gb(bytes) { return bytes ? (bytes / 1e9).toFixed(1) + " GB" : ""; }
  function epCode(e) { return "S" + String(e.season ?? e.season_number ?? 0).padStart(2, "0") + "E" + String(e.episode ?? e.episode_number ?? 0).padStart(2, "0"); }
  function el(tag, cls, text) { const x = document.createElement(tag); if (cls) x.className = cls; if (text != null) x.textContent = text; return x; }

  // ---------------------------------------------------------------- dashboard
  let pollTimer = 0;
  async function loadDashboard() {
    const st = await getJSON("/api/status");
    if (st.watched_series == null) return;
    $("st-watched").textContent = st.watched_series;
    $("st-missing").textContent = st.missing_english;
    $("st-pending").textContent = st.pending;
    $("st-progress").textContent = st.in_progress;
    $("st-blocked").textContent = st.import_blocked;
    $("st-imported").textContent = st.imported;
    setBadge(st.pending);
    const w = $("dash-warnings");
    w.replaceChildren();
    for (const x of st.warnings || []) {
      const d = el("div", "warn", x.message + " ");
      if (x.wiki) { const l = el("a", null, "Sonarr wiki"); l.href = x.wiki; l.target = "_blank"; l.rel = "noopener noreferrer"; d.appendChild(l); }
      if (x.action === "fix_profile" && me.role === "admin") d.appendChild(button("Fix it", "", () => { showTab("settings"); setTimeout(() => $("sp-card").scrollIntoView({behavior: "smooth"}), 300); }));
      w.appendChild(d);
    }
    const lr = st.last_run;
    $("last-run").textContent = lr ? "Last check " + when(lr.finished_at) + ": " + (lr.summary || "") : "No checks yet.";
    $("next-run").textContent = st.next_run_at ? "Next scheduled check: " + when(st.next_run_at) : "";
    $("approval-mode").textContent = st.require_approval
      ? "Approval is on: finds wait on the Pending tab until an admin approves them."
      : "Approval is off: Dubarr sends finds to Sonarr straight away.";
    if (st.running) pollRun();
  }
  function setBadge(n) {
    $("pending-badge").textContent = n;
    $("pending-badge").classList.toggle("hide", !n);
  }
  async function pollRun() {
    clearTimeout(pollTimer);
    const r = await getJSON("/api/runs/current");
    const p = r.progress;
    $("run-box").classList.toggle("hide", !r.running);
    $("check-now").disabled = !!r.running;
    if (r.running && p) {
      const total = Math.max(p.series_total, 1);
      let pct = p.phase === "searching" ? 50 + 50 * Math.min(p.searches / Math.max(Math.min(p.candidates, p.max_searches), 1), 1)
        : 50 * p.series_done / total;
      $("run-bar").style.width = Math.round(pct) + "%";
      $("run-text").textContent = (p.phase === "searching"
        ? "Searching " + p.searches + " of up to " + Math.min(p.candidates, p.max_searches)
        : "Checking series " + Math.min(p.series_done + 1, p.series_total) + " of " + p.series_total)
        + (p.current ? ": " + p.current : "") + (p.finds ? " · " + p.finds + " found" : "");
      pollTimer = setTimeout(pollRun, 2000);
    } else if (pollTimer !== -1) {
      if (p && p.phase) loadDashboardSoon();
    }
  }
  let dashSoon = 0;
  function loadDashboardSoon() { clearTimeout(dashSoon); dashSoon = setTimeout(() => { loadDashboard(); loadPendingCount(); }, 100); }
  $("check-now").addEventListener("click", async () => {
    const r = await post("/api/runs", {series_id: null});
    if (r.error) return say(r);
    toast("Check started");
    pollRun();
  });
  async function loadPendingCount() {
    const st = await getJSON("/api/status");
    if (st.pending != null) setBadge(st.pending);
  }

  // ---------------------------------------------------------------- pending
  async function loadPending() {
    const r = await getJSON("/api/finds?status=pending");
    const box = $("pend-list");
    box.replaceChildren();
    setBadge((r.finds || []).length);
    if (!r.finds || !r.finds.length) { box.appendChild(el("p", "empty", "Nothing waiting. Finds appear here after a check.")); return; }
    for (const f of r.finds) {
      const row = el("div", "find");
      const cb = document.createElement("input");
      cb.type = "checkbox"; cb.dataset.id = f.id; cb.className = "pend-cb";
      cb.disabled = me.role !== "admin" || (f.sonarr_rejections || []).length > 0;
      row.appendChild(cb);
      if (f.poster_url) {
        const img = el("img", "poster"); img.src = f.poster_url; img.alt = ""; img.loading = "lazy"; img.referrerPolicy = "no-referrer";
        img.addEventListener("error", () => img.replaceWith(el("div", "poster none")));
        row.appendChild(img);
      } else row.appendChild(el("div", "poster none"));
      const mid = el("div");
      mid.appendChild(el("h3", null, f.label));
      const cur = f.episodes.length === 1 ? f.episodes[0] : null;
      mid.appendChild(el("div", "meta", cur
        ? "Now: " + (cur.quality || "?") + ", audio " + (cur.audio || "unknown")
        : "Now: " + f.episodes.length + " episodes without English (" + f.episodes.map(epCode).join(", ") + ")"));
      mid.appendChild(el("div", "rel", f.release_title));
      mid.appendChild(el("div", "meta", [f.quality_name, gb(f.size), f.indexer, (f.languages || []).join("/"),
        f.protocol === "torrent" && f.seeders != null ? f.seeders + " seeders" : "", "found " + when(f.created_at)].filter(Boolean).join(" · ")));
      mid.appendChild(el("div", "meta", "Why: " + (f.reason || "") + " · score " + f.score));
      if ((f.sonarr_rejections || []).length) mid.appendChild(el("div", "rej", "Sonarr rejects it: " + f.sonarr_rejections.join("; ") + ". Fix your Sonarr profile (Settings) or use Grab anyway."));
      if (f.error) mid.appendChild(el("div", "rej", f.error));
      row.appendChild(mid);
      const acts = el("div", "acts");
      if (me.role === "admin") {
        if (!(f.sonarr_rejections || []).length) acts.appendChild(button("Approve", "", async () => { say(await post("/api/finds/" + f.id + "/approve")); loadPending(); }));
        else acts.appendChild(button("Grab anyway", "", () => previewChange("grab_anyway", {find_id: f.id}, loadPending)));
        acts.appendChild(button("Reject", "sec", async () => { say(await post("/api/finds/" + f.id + "/reject")); loadPending(); }));
        acts.appendChild(button("Skip episode" + (f.episodes.length > 1 ? "s" : ""), "sec", async () => {
          for (const e of f.episodes) await post("/api/episodes/" + e.id + "/skip");
          toast("Skipped"); loadPending();
        }));
      }
      row.appendChild(acts);
      box.appendChild(row);
    }
  }
  function selectedFinds() { return [...document.querySelectorAll(".pend-cb:checked")].map((c) => Number(c.dataset.id)); }
  $("pend-approve-sel").addEventListener("click", async () => { const ids = selectedFinds(); if (!ids.length) return toast("Tick some finds first", true); say(await post("/api/finds/bulk", {action: "approve", ids})); loadPending(); });
  $("pend-reject-sel").addEventListener("click", async () => { const ids = selectedFinds(); if (!ids.length) return toast("Tick some finds first", true); say(await post("/api/finds/bulk", {action: "reject", ids})); loadPending(); });
  $("pend-approve-all").addEventListener("click", async () => { if (!confirm("Approve everything waiting?")) return; say(await post("/api/finds/bulk", {action: "approve", all: true})); loadPending(); });

  // ---------------------------------------------------------------- history
  async function loadHistory() {
    const r = await getJSON("/api/finds?status=history");
    const tb = $("hist-list");
    tb.replaceChildren();
    if (!r.finds || !r.finds.length) return emptyRow(tb, 4, "No history yet.");
    for (const f of r.finds) {
      const tr = document.createElement("tr");
      cell(tr, when(f.resolved_at || f.grabbed_at || f.decided_at || f.created_at));
      cell(tr, f.label);
      const rc = cell(tr, "");
      rc.appendChild(el("div", "mono", f.release_title));
      if (f.error) rc.appendChild(el("div", "err", f.error));
      const sc = cell(tr, "");
      sc.appendChild(badge(STATUS[f.status] || f.status, f.status));
      if (me.role === "admin") {
        const acts = el("div", "row mt12");
        if (f.status === "import_blocked") {
          acts.appendChild(button("Import anyway", "", () => previewChange("manual_import", {find_id: f.id}, loadHistory)));
          acts.appendChild(button("Fix profile", "sec", () => { showTab("settings"); setTimeout(() => $("sp-card").scrollIntoView({behavior: "smooth"}), 300); }));
        }
        if (["expired", "failed"].includes(f.status) && (f.sonarr_rejections || []).length)
          acts.appendChild(button("Grab anyway", "sec", () => previewChange("grab_anyway", {find_id: f.id}, loadHistory)));
        if (acts.childNodes.length) sc.appendChild(acts);
      }
      tb.appendChild(tr);
    }
  }

  // ---------------------------------------------------------------- activity
  async function loadActivity() {
    const k = $("act-kind").value;
    const r = await getJSON("/api/activity?limit=200" + (k ? "&kind=" + k : ""));
    const tb = $("act-list");
    tb.replaceChildren();
    if (!r.activity || !r.activity.length) return emptyRow(tb, 2, "Nothing yet.");
    for (const a of r.activity) { const tr = document.createElement("tr"); cell(tr, when(a.ts)); cell(tr, a.message); tb.appendChild(tr); }
  }
  $("act-kind").addEventListener("change", loadActivity);

  // ---------------------------------------------------------------- series detail
  let openSeriesId = null;
  async function openSeries(id) {
    openSeriesId = id;
    const r = await getJSON("/api/series/" + id);
    if (!r.series) return;
    $("sd-card").classList.remove("hide");
    $("sd-title").textContent = r.series.title;
    const box = $("sd-list");
    box.replaceChildren();
    if (!r.episodes.length) { box.appendChild(el("p", "muted", r.series.watched ? "Not checked yet. Press Check this series." : "Tick Watch and press Check this series to read its files.")); }
    const seasons = {};
    for (const e of r.episodes) (seasons[e.season_number] = seasons[e.season_number] || []).push(e);
    for (const [season, eps] of Object.entries(seasons)) {
      const head = el("div", "season");
      head.appendChild(el("h3", null, Number(season) === 0 ? "Specials" : "Season " + season));
      if (me.role === "admin") {
        head.appendChild(button("Skip season", "sec", async () => { say(await post("/api/series/" + id + "/skip-season", {season: Number(season), skip: true})); openSeries(id); }));
        head.appendChild(button("Unskip season", "sec", async () => { say(await post("/api/series/" + id + "/skip-season", {season: Number(season), skip: false})); openSeries(id); }));
      }
      box.appendChild(head);
      const t = el("table");
      const tb = el("tbody");
      for (const e of eps) {
        const tr = document.createElement("tr");
        cell(tr, epCode(e));
        cell(tr, e.title || "");
        cell(tr, (e.quality || "") + (e.audio_languages_raw ? " · " + e.audio_languages_raw : ""), "muted");
        cell(tr, "").appendChild(badge(STATUS[e.audio_class] || e.audio_class, e.audio_class));
        const sc = cell(tr, "");
        sc.appendChild(badge(STATUS[e.state] || e.state, e.state));
        if (e.state === "not_found" && e.next_search_after) sc.appendChild(el("div", "help", "next try " + when(e.next_search_after)));
        if (e.last_error && e.state !== "ok") sc.appendChild(el("div", "help", e.last_error));
        const ac = cell(tr, "");
        if (me.role === "admin") {
          if (e.state === "skipped") ac.appendChild(button("Unskip", "sec", async () => { say(await post("/api/episodes/" + e.id + "/unskip")); openSeries(id); }));
          else if (e.audio_class !== "english") ac.appendChild(button("Skip", "sec", async () => { say(await post("/api/episodes/" + e.id + "/skip")); openSeries(id); }));
          if (["candidate", "not_found", "failed", "unmonitored"].includes(e.state))
            ac.appendChild(button("Search now", "", () => searchNow(e, id)));
        }
        if (e.has_results) ac.appendChild(button("Results", "sec", () => showResults(e)));
        tb.appendChild(tr);
      }
      t.appendChild(tb);
      box.appendChild(t);
    }
    $("sd-card").scrollIntoView({behavior: "smooth", block: "start"});
  }
  async function searchNow(e, seriesId) {
    const r = await post("/api/episodes/" + e.id + "/search");
    if (r.error) return say(r);
    toast("Searching " + epCode(e) + "… (Sonarr can take up to a minute)");
    const wait = async () => {
      const c = await getJSON("/api/runs/current");
      if (c.running) return setTimeout(wait, 1500);
      await openSeries(seriesId);
      showResults(e);
      loadPendingCount();
    };
    setTimeout(wait, 1500);
  }
  async function showResults(e) {
    const r = await getJSON("/api/episodes/" + e.id + "/results");
    $("rs-title").textContent = "Search results for " + epCode(e) + (e.title ? " " + e.title : "");
    const tb = $("rs-list");
    tb.replaceChildren();
    if (!r.searched) {
      $("rs-sub").textContent = "Not searched yet.";
    } else {
      const ok = r.results.filter((x) => x.ok).length;
      $("rs-sub").textContent = (r.kind === "season" ? "Season pack search " : "Searched ") + when(r.ts) + ": Sonarr returned " +
        r.total + " result" + (r.total === 1 ? "" : "s") + ", " + ok + " usable." +
        (r.total && !ok ? " If one of these is a dub, its title or Sonarr's languages don't say so; adjust the dub pattern in Settings." : "");
      if (!r.results.length) emptyRow(tb, 5, "Sonarr returned nothing. Check your indexers in Sonarr.");
      for (const x of r.results) {
        const tr = document.createElement("tr");
        const t = cell(tr, "");
        t.appendChild(el("div", "mono", x.title || ""));
        t.appendChild(el("div", "help", [x.indexer, (x.languages || []).join("/"), x.full_season ? "season pack" : ""].filter(Boolean).join(" · ")));
        cell(tr, x.quality || ""); cell(tr, gb(x.size)); cell(tr, x.protocol === "torrent" && x.seeders != null ? String(x.seeders) : "");
        const v = cell(tr, x.picked ? "Picked" : x.ok ? "OK, score " + x.score : "Rejected: " + x.reason, x.picked ? "v-picked" : x.ok ? "v-ok" : "v-bad");
        if (x.ok && x.reason) v.appendChild(el("div", "help", x.reason));
        if ((x.sonarr_rejections || []).length) v.appendChild(el("div", "help", "Sonarr: " + x.sonarr_rejections.join("; ")));
        tb.appendChild(tr);
      }
    }
    $("rs").showModal();
  }
  $("rs-close").addEventListener("click", () => $("rs").close());

  $("sd-close").addEventListener("click", () => { $("sd-card").classList.add("hide"); openSeriesId = null; });
  $("sd-check").addEventListener("click", async () => {
    const r = await post("/api/runs", {series_id: openSeriesId});
    if (r.error) return say(r);
    toast("Checking this series…");
    const id = openSeriesId;
    const wait = async () => { const c = await getJSON("/api/runs/current"); if (c.running) return setTimeout(wait, 1500); openSeries(id); loadSeries(false); loadPendingCount(); toast(c.progress ? (c.progress.finds + " found") : "Done"); };
    setTimeout(wait, 1000);
  });
  $("sd-rescan").addEventListener("click", async () => say(await post("/api/series/" + openSeriesId + "/rescan")));

  // ---------------------------------------------------------------- preview and confirm
  let pvToken = null, pvDone = null;
  async function previewChange(action, params, done) {
    const r = await post("/api/sonarr/preview", Object.assign({action}, params || {}));
    if (r.error) return say(r);
    if (r.nothing_to_do) return toast(r.summary);
    pvToken = r.confirm_token; pvDone = done || null;
    $("pv-title").textContent = {create_custom_format: "Create custom format", update_profile: "Change quality profiles",
      undo: "Undo a change", grab_anyway: "Grab anyway", manual_import: "Import anyway"}[action] || "Preview";
    $("pv-summary").textContent = r.summary;
    const tb = $("pv-lines");
    tb.replaceChildren();
    for (const l of r.lines || []) {
      const tr = document.createElement("tr");
      cell(tr, (l.profile ? l.profile + ": " : "") + (l.field || ""));
      const show = (v) => v === true ? "Yes" : v === false ? "No" : String(v ?? "");
      cell(tr, show(l.before), "before");
      const a = cell(tr, show(l.after), "after");
      if (l.note) a.appendChild(el("div", "help", l.note));
      tb.appendChild(tr);
    }
    $("pv-body-box").classList.toggle("hide", !r.body);
    $("pv-body").textContent = r.body ? JSON.stringify(r.body, null, 2) : "";
    $("pv-confirm").disabled = false;
    $("pv").showModal();
  }
  $("pv-cancel").addEventListener("click", () => { pvToken = null; $("pv").close(); });
  $("pv-confirm").addEventListener("click", async () => {
    $("pv-confirm").disabled = true;
    const r = await post("/api/sonarr/confirm", {confirm_token: pvToken});
    pvToken = null;
    $("pv").close();
    say(r);
    if (!r.error && pvDone) pvDone(r);
  });

  // ---------------------------------------------------------------- Sonarr profile section
  async function loadProfiles() {
    if (me.role !== "admin") return;
    const r = await getJSON("/api/sonarr/profiles");
    $("sp-error").classList.toggle("hide", !r.error);
    $("sp-error").textContent = r.error || "";
    const tb = $("sp-list");
    tb.replaceChildren();
    if (!r.error && (!r.profiles || !r.profiles.length)) emptyRow(tb, 8, "No watched series yet, so no profiles to check.");
    for (const p of r.profiles || []) {
      const tr = document.createElement("tr");
      const cb = document.createElement("input"); cb.type = "checkbox"; cb.className = "sp-cb"; cb.dataset.id = p.id; cb.checked = !p.ready;
      cell(tr, "").appendChild(cb);
      cell(tr, p.name); cell(tr, String(p.series)); cell(tr, p.upgrade_allowed ? "Yes" : "No");
      cell(tr, p.dub_format || "none"); cell(tr, String(p.dub_score)); cell(tr, String(p.cutoff_format_score));
      cell(tr, p.ready ? "Ready" : "Needs fix: " + p.reason, p.ready ? "row-ready" : "row-bad");
      tb.appendChild(tr);
    }
    const sel = $("sp-format");
    sel.replaceChildren();
    formatWarnings = {};
    for (const f of r.dub_formats || []) {
      const o = document.createElement("option"); o.value = f.id; o.textContent = f.name; sel.appendChild(o);
      formatWarnings[f.id] = f.warnings || [];
    }
    showFormatWarn();
    if (!(r.dub_formats || []).length) { const o = document.createElement("option"); o.value = ""; o.textContent = "No dub format yet: create one first"; sel.appendChild(o); }
    if (!$("sp-score").value) $("sp-score").value = r.min_score || 100;
    if (!$("sp-name").value) $("sp-name").value = r.format_name || "Dubarr - English Audio";
    loadChanges();
  }
  let formatWarnings = {};
  function showFormatWarn() {
    const w = formatWarnings[$("sp-format").value] || [];
    $("sp-format-warn").textContent = w.length ? "Note: " + w.join(" ") + " Creating Dubarr's format and scoring it too fixes that." : "";
    $("sp-format-warn").classList.toggle("hide", !w.length);
  }
  $("sp-format").addEventListener("change", showFormatWarn);
  async function loadChanges() {
    const r = await getJSON("/api/sonarr/changes");
    const tb = $("sc-list");
    tb.replaceChildren();
    if (!r.changes || !r.changes.length) return emptyRow(tb, 4, "No changes yet.");
    for (const c of r.changes) {
      const tr = document.createElement("tr");
      cell(tr, when(c.ts)); cell(tr, c.user || ""); cell(tr, c.summary + (c.undone_at ? " (undone)" : ""));
      const td = cell(tr, "");
      if (c.can_undo) td.appendChild(button("Undo", "sec", () => previewChange("undo", {change_id: c.id}, loadProfiles)));
      tb.appendChild(tr);
    }
  }
  $("sp-preview").addEventListener("click", () => {
    const ids = [...document.querySelectorAll(".sp-cb:checked")].map((c) => Number(c.dataset.id));
    if (!ids.length) return toast("Tick at least one profile", true);
    if (!$("sp-format").value) return toast("Create a dub format first", true);
    previewChange("update_profile", {profile_ids: ids, format_id: Number($("sp-format").value), score: Number($("sp-score").value),
      enable_upgrades: $("sp-upgrades").checked, raise_cutoff: $("sp-cutoff").checked}, loadProfiles);
  });
  $("sp-create").addEventListener("click", () => previewChange("create_custom_format", {name: $("sp-name").value.trim()}, loadProfiles));

  // ---------------------------------------------------------------- rules settings
  const RULES = [
    ["require_approval", "bool", "Ask before grabbing (approval)", "Finds wait on the Pending tab until an admin approves them."],
    ["check_interval_hours", "int", "Check every (hours)", "24 = once a day at the hour below."],
    ["run_at_hour", "int", "Daily check at (hour, 0-23)", "Local time (TZ)."],
    ["max_searches_per_run", "int", "Most searches per check", "Keeps your indexers happy; the rest wait for the next check."],
    ["search_delay_seconds", "int", "Seconds between searches", ""],
    ["prefer_dual_audio", "bool", "Prefer dual audio", "Keeps the Japanese track as well as English."],
    ["auto_watch_anime", "bool", "Watch all anime automatically", "Ticks every anime in Sonarr (series type Anime or Japanese original language), including new ones. Series you untick stay unticked."],
    ["auto_watch_tags", "list", "Watch series with these Sonarr tags", "Comma separated tag names, e.g. dub. Series you untick stay unticked."],
    ["search_unknown", "bool", "Also search files with unknown audio", "Off: they're only listed on the series page."],
    ["skip_unmonitored", "bool", "Skip episodes Sonarr doesn't monitor", "Also skips whole series that are unmonitored in Sonarr."],
    ["allow_lower_quality", "bool", "Allow lower quality than the current file", ""],
    ["max_size_gb_per_episode", "float", "Max size per episode (GB)", ""],
    ["min_seeders", "int", "Minimum seeders (torrents)", ""],
    ["season_pack_threshold", "int", "Try a season pack when this many episodes need a dub", ""],
    ["retry_days", "int", "Search again after (days)", "When nothing was found. Doubles after 10 tries, up to 60 days."],
    ["pending_expiry_days", "int", "Pending finds expire after (days)", ""],
    ["blocked_qualities", "list", "Blocked qualities", "Comma separated."],
    ["must_not_contain", "list", "Release titles must not contain", "Comma separated, e.g. HEVC, Hi10."],
    ["dub_pattern", "text", "Dub pattern (regular expression)", "Titles matching this count as dubbed."],
  ];
  function renderRules(s) {
    const form = $("rules-form");
    form.replaceChildren();
    for (const [key, kind, label, help] of RULES) {
      const wrap = el("div");
      if (kind === "bool") {
        const lab = el("label", "chk");
        const box = document.createElement("input"); box.type = "checkbox"; box.id = "r-" + key; box.checked = !!s[key];
        lab.appendChild(box); lab.appendChild(document.createTextNode(" " + label));
        wrap.appendChild(lab);
      } else {
        const lab = el("label", null, label); lab.htmlFor = "r-" + key; wrap.appendChild(lab);
        const inp = document.createElement(kind === "text" ? "textarea" : "input");
        inp.id = "r-" + key;
        if (kind !== "text") inp.type = kind === "list" ? "text" : "number";
        if (kind === "float") inp.step = "0.1";
        inp.value = kind === "list" ? (s[key] || []).join(", ") : (s[key] ?? "");
        wrap.appendChild(inp);
      }
      if (help) wrap.appendChild(el("div", "help", help));
      if (key === "dub_pattern") wrap.appendChild(button("Reset to default", "sec", async () => {
        const r = await api("PUT", "/api/settings", {reset: ["dub_pattern"]});
        say(r);
        if (!r.error && r.settings) renderRules(r.settings);
      }));
      form.appendChild(wrap);
    }
  }
  $("rules-save").addEventListener("click", async () => {
    const values = {};
    for (const [key, kind] of RULES) {
      const inp = $("r-" + key);
      values[key] = kind === "bool" ? inp.checked : kind === "int" ? Number(inp.value) : kind === "float" ? Number(inp.value) : inp.value;
    }
    const r = await api("PUT", "/api/settings", {settings: values});
    say(r);
    if (!r.error && r.settings) renderRules(r.settings);
  });

  // ---------------------------------------------------------------- Discord settings
  const DC_EVENTS = [["notify_new_finds", "New finds waiting for approval"], ["notify_grab", "Grab sent to Sonarr"],
    ["notify_imported", "Dub imported"], ["notify_failed", "Grab or import failed"],
    ["notify_import_blocked", "Sonarr won't import a dub"], ["notify_sonarr_status", "Sonarr unreachable or back"],
    ["notify_profile_warning", "Sonarr profile needs a fix"], ["notify_sonarr_changed", "Dubarr changed Sonarr"],
    ["notify_run_summary", "Summary after every check"]];
  function renderDiscord(s) {
    const box = $("dc-events");
    box.replaceChildren(el("h3", null, "Send an alert for"));
    for (const [key, label] of DC_EVENTS) {
      const lab = el("label", "chk");
      const cb = document.createElement("input"); cb.type = "checkbox"; cb.id = "dc-" + key; cb.checked = !!s[key];
      lab.appendChild(cb); lab.appendChild(document.createTextNode(" " + label));
      box.appendChild(lab);
    }
    const set = s.discord_webhook_url && s.discord_webhook_url.set;
    $("dc-url").placeholder = set ? "•••••• saved (paste a new URL to replace it)" : "https://discord.com/api/webhooks/...";
    $("dc-clear").classList.toggle("hide", !set);
    if (!$("dc-mention").dataset.edited) $("dc-mention").value = s.discord_mention || "";
  }
  $("dc-mention").addEventListener("input", () => { $("dc-mention").dataset.edited = "1"; });
  function dcResult(r) { $("dc-result").textContent = r.error || r.message || ""; $("dc-result").className = "help " + (r.error ? "err" : "ok"); }
  $("dc-test").addEventListener("click", async () => {
    $("dc-result").textContent = "Sending…"; $("dc-result").className = "help";
    dcResult(await post("/api/settings/test-discord", {discord_webhook_url: $("dc-url").value.trim(), discord_mention: $("dc-mention").value.trim()}));
  });
  $("dc-save").addEventListener("click", async () => {
    const values = {discord_webhook_url: $("dc-url").value.trim(), discord_mention: $("dc-mention").value.trim()};
    for (const [key] of DC_EVENTS) values[key] = $("dc-" + key).checked;
    const r = await api("PUT", "/api/settings", {settings: values});
    say(r);
    if (!r.error) { $("dc-url").value = ""; delete $("dc-mention").dataset.edited; renderDiscord(r.settings); }
  });
  $("dc-clear").addEventListener("click", async () => {
    if (!confirm("Remove the Discord webhook? Alerts stop until you add one again.")) return;
    const r = await api("PUT", "/api/settings", {clear: ["discord_webhook_url"]});
    say(r);
    if (!r.error) renderDiscord(r.settings);
  });

  const TABS = ["dashboard", "pending", "history", "series", "activity", "settings", "users", "account"];
  function showTab(name) {
    for (const b of document.querySelectorAll("#nav button")) b.classList.toggle("on", b.dataset.tab === name);
    for (const t of TABS) $("tab-" + t).classList.toggle("hide", name !== t);
    if (name === "dashboard") loadDashboard();
    if (name === "pending") loadPending();
    if (name === "history") loadHistory();
    if (name === "activity") loadActivity();
    if (name === "series") loadSeries(false);
    if (name === "settings") { loadSettings(); loadProfiles(); }
  }
  for (const b of document.querySelectorAll("#nav button")) b.addEventListener("click", () => showTab(b.dataset.tab));

  async function refresh() {
    await loadMe();
    loadPasskeys(); loadSessions(); loadSecurity(); loadUsers();
  }
  async function api(method, url, body) {
    const r = await fetch(url, {method, headers: {"Content-Type": "application/json"},
                                body: JSON.stringify(body || {}), credentials: "same-origin"});
    try { return await r.json(); } catch (e) { return {error: "Unexpected reply (" + r.status + ")"}; }
  }

  $("un-new").addEventListener("input", () => { $("un-new").dataset.edited = "1"; });
  $("un-save").addEventListener("click", async () => {
    const r = await post("/api/account/username", {username: $("un-new").value.trim(), password: $("un-pw").value});
    say(r);
    if (!r.error) { $("un-pw").value = ""; delete $("un-new").dataset.edited; refresh(); }
  });
  $("nu-add").addEventListener("click", async () => {
    const r = await post("/api/users", {username: $("nu-name").value.trim(), password: $("nu-pw").value, role: $("nu-role").value});
    say(r);
    if (!r.error) { $("nu-name").value = $("nu-pw").value = ""; refresh(); }
  });

  $("pw-save").addEventListener("click", async () => {
    if ($("pw-new").value !== $("pw-new2").value) return toast("The new passwords don't match", true);
    const r = await post("/api/account/password", {current: $("pw-current").value, new: $("pw-new").value});
    say(r);
    if (!r.error) { for (const id of ["pw-current", "pw-new", "pw-new2"]) $(id).value = ""; refresh(); }
  });

  $("tfa-start").addEventListener("click", async () => {
    const r = await post("/api/account/totp/setup", {password: $("tfa-pw").value});
    if (r.error) return say(r);
    $("tfa-pw").value = "";
    $("tfa-qr").src = r.qr;
    $("tfa-secret").textContent = r.secret;
    $("tfa-off").classList.add("hide");
    $("tfa-setup").classList.remove("hide");
    $("tfa-code").focus();
  });
  $("tfa-enable").addEventListener("click", async () => {
    const r = await post("/api/account/totp/enable", {code: $("tfa-code").value});
    say(r);
    if (!r.error) { $("tfa-code").value = ""; refresh(); }
  });
  $("tfa-disable").addEventListener("click", async () => {
    const r = await post("/api/account/totp/disable", {password: $("tfa-dpw").value, code: $("tfa-dcode").value});
    say(r);
    if (!r.error) { $("tfa-dpw").value = $("tfa-dcode").value = ""; refresh(); }
  });

  if (!Passkey.supported()) {
    $("pk-unsupported").classList.remove("hide");
    $("pk-add").classList.add("hide");
  }
  $("pk-start").addEventListener("click", async () => {
    const btn = $("pk-start");
    btn.disabled = true;
    try {
      const opts = await post("/api/account/passkeys/options", {name: $("pk-name").value, password: $("pk-pw").value});
      if (opts.error) return say(opts);
      $("pk-pw").value = "";
      const credential = await Passkey.create(opts);
      const r = await post("/api/account/passkeys", {credential});
      say(r);
      if (!r.error) { $("pk-name").value = ""; refresh(); }
    } catch (e) {
      toast(Passkey.friendly(e), true);
    } finally {
      btn.disabled = false;
    }
  });

  $("sess-revoke").addEventListener("click", async () => { say(await post("/api/account/sessions/revoke-others")); refresh(); });

  // Links from Discord alerts (/#pending etc.) open that tab.
  function tabFromHash() {
    const t = location.hash.replace("#", "");
    return TABS.includes(t) && !(["settings", "users"].includes(t) && me.role !== "admin") ? t : "dashboard";
  }
  window.addEventListener("hashchange", () => showTab(tabFromHash()));
  refresh().then(() => showTab(tabFromHash()));
  setInterval(() => { if (document.visibilityState === "visible") loadPendingCount(); }, 60000);
})();
