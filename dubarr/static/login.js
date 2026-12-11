// Sign-in page: shows the passkey button when the browser can use passkeys here.
"use strict";
(() => {
  const area = document.getElementById("passkey-area");
  const btn = document.getElementById("passkey-btn");
  const msg = document.getElementById("msg");
  const step1 = document.getElementById("step1");
  if (step1.classList.contains("hide")) {
    document.querySelector("#step2 input").focus();
    return;
  }
  if (!Passkey.supported()) return;
  area.classList.remove("hide");
  const say = (text, bad) => { msg.textContent = text; msg.classList.toggle("err", !!bad); };
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    try {
      const opts = await Passkey.post("/api/passkey/login/options");
      if (opts.error) return say(opts.error, true);
      say("Follow your browser's prompt…");
      const credential = await Passkey.get(opts);
      const r = await Passkey.post("/api/passkey/login", {credential});
      if (r.error) return say(r.error, true);
      location.assign(r.redirect || "/");
    } catch (e) {
      say(Passkey.friendly(e), true);
    } finally {
      btn.disabled = false;
    }
  });
})();
