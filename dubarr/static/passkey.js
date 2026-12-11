// Shared passkey helpers: convert between WebAuthn's ArrayBuffers and base64url JSON.
"use strict";
const Passkey = (() => {
  const toBuf = (s) => {
    const b = atob(s.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((s.length + 3) % 4));
    return Uint8Array.from(b, (c) => c.charCodeAt(0)).buffer;
  };
  const toB64 = (buf) => {
    if (!buf) return null;
    let s = "";
    for (const b of new Uint8Array(buf)) s += String.fromCharCode(b);
    return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  };
  const supported = () => !!(window.PublicKeyCredential && navigator.credentials && window.isSecureContext);
  async function post(url, body) {
    const r = await fetch(url, {method: "POST", headers: {"Content-Type": "application/json"},
                                body: JSON.stringify(body || {}), credentials: "same-origin"});
    let data = {};
    try { data = await r.json(); } catch (e) { data = {error: "Unexpected reply (" + r.status + ")"}; }
    if (!r.ok && !data.error) data.error = "Request failed (" + r.status + ")";
    return data;
  }
  function friendly(e) {
    if (e && e.name === "NotAllowedError") return "Passkey request was cancelled or timed out.";
    if (e && e.name === "InvalidStateError") return "This device already has a passkey for Dubarr.";
    if (e && e.name === "SecurityError") return "Passkeys need Dubarr's HTTPS address.";
    return (e && e.message) || String(e);
  }
  async function create(options) {
    const pk = options.publicKey;
    pk.challenge = toBuf(pk.challenge);
    pk.user.id = toBuf(pk.user.id);
    pk.excludeCredentials = (pk.excludeCredentials || []).map((c) => ({...c, id: toBuf(c.id)}));
    const cred = await navigator.credentials.create({publicKey: pk});
    return {id: cred.id, rawId: toB64(cred.rawId), type: cred.type,
            response: {clientDataJSON: toB64(cred.response.clientDataJSON),
                       attestationObject: toB64(cred.response.attestationObject),
                       transports: cred.response.getTransports ? cred.response.getTransports() : []}};
  }
  async function get(options) {
    const pk = options.publicKey;
    pk.challenge = toBuf(pk.challenge);
    pk.allowCredentials = (pk.allowCredentials || []).map((c) => ({...c, id: toBuf(c.id)}));
    const cred = await navigator.credentials.get({publicKey: pk});
    return {id: cred.id, rawId: toB64(cred.rawId), type: cred.type,
            response: {clientDataJSON: toB64(cred.response.clientDataJSON),
                       authenticatorData: toB64(cred.response.authenticatorData),
                       signature: toB64(cred.response.signature),
                       userHandle: toB64(cred.response.userHandle)}};
  }
  return {supported, post, create, get, friendly};
})();
