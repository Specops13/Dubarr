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
    if (!r.series || !r.series.length) return emptyRow(tb, 5, r.warning ? "Nothing to show yet." : "No series match.");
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
      cell(tr, s.title + (s.year ? " (" + s.year + ")" : "") + (s.monitored ? "" : " · not monitored in Sonarr"));
      cell(tr, s.series_type === "anime" ? "Anime" : s.series_type === "daily" ? "Daily" : "Standard");
      cell(tr, String(s.episode_file_count));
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
  $("series-anime").addEventListener("change", () => loadSeries(false));
  $("series-watched").addEventListener("change", () => loadSeries(false));
  $("series-refresh").addEventListener("click", () => loadSeries(true));

  // ---------------------------------------------------------------- settings
  async function loadSettings() {
    if (me.role !== "admin") return;
    const r = await getJSON("/api/settings");
    const s = r.settings || {};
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

  const TABS = ["series", "settings", "users", "account"];
  function showTab(name) {
    for (const b of document.querySelectorAll("#nav button")) b.classList.toggle("on", b.dataset.tab === name);
    for (const t of TABS) $("tab-" + t).classList.toggle("hide", name !== t);
    if (name === "series") loadSeries(false);
    if (name === "settings") loadSettings();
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

  refresh().then(() => showTab("series"));
})();
