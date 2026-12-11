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

  async function loadMe() {
    const me = await getJSON("/api/me");
    if (!me.username) return;
    $("who").textContent = me.username;
    $("pw-banner").classList.toggle("hide", !me.must_change_password);
    $("nologin-banner").classList.toggle("hide", me.login_enabled);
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

  function refresh() { loadMe(); loadPasskeys(); loadSessions(); loadSecurity(); }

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

  refresh();
})();
