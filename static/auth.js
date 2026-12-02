/* Admin sign-in, shared by the app and the Settings page.
   Every request that changes something needs a session cookie (the server's
   require_admin). This watches all fetches: a 401 that says "login" or "setup"
   opens the sign-in sheet instead of failing silently, so a write from any
   corner of the app (rating, progress, a delete) leads to the same place. */
(() => {
  let open = null;            // the pending sheet, so ten failed calls show one
  let readsNeedAuth = true;   // from /api/auth/me: is watching gated too?

  const PASS_MIN = 10;
  const realFetch = window.fetch.bind(window);

  window.fetch = async (...args) => {
    const res = await realFetch(...args);
    if (res.status === 401) {
      const body = await res.clone().json().catch(() => ({}));
      if (body.auth === "login" || body.auth === "setup") show(body.auth);
    }
    return res;
  };

  function el(html) {
    const t = document.createElement("template");
    t.innerHTML = html.trim();
    return t.content.firstElementChild;
  }

  function show(mode) {
    if (open) return open.promise;
    const setup = mode === "setup";
    const intro = setup
      ? `Welcome. Enter the setup code from the server log
         (<code>docker compose logs larder</code>) and choose a password of at
         least ${PASS_MIN} characters.`
      : readsNeedAuth
        ? "Sign in to open your pantry."
        : "Watching works without it. Changing things needs the password.";
    const box = el(`
      <div class="overlay authwrap" role="dialog" aria-modal="true" aria-labelledby="auth-t">
        <form class="sheet authbox" autocomplete="on">
          <div class="authk"><img src="/static/logo.svg" alt="" width="22" height="22"> Larder</div>
          <h2 id="auth-t">${setup ? "Set up Larder" : "Sign in"}</h2>
          <p class="hint">${intro}</p>
          <input type="text" name="username" value="admin" autocomplete="username" hidden>
          ${setup ? `<input type="text" id="auth-code" autocomplete="one-time-code" spellcheck="false"
                       placeholder="Setup code, e.g. ABCD-EFGH-JKLM" required>` : ""}
          <input type="password" id="auth-p" autocomplete="${setup ? "new-password" : "current-password"}"
                 placeholder="${setup ? "New password" : "Password"}" required>
          ${setup ? `<input type="password" id="auth-p2" autocomplete="new-password" placeholder="Same again" required>` : ""}
          <div class="err hidden" id="auth-err"></div>
          <div class="authacts">
            ${readsNeedAuth || setup ? "" : `<button type="button" class="ghost" id="auth-later">Not now</button>`}
            <button type="submit" id="auth-go">${setup ? "Set password" : "Sign in"}</button>
          </div>
          ${setup ? "" : `<p class="hint authforgot">Forgot it? Run <code>python app.py reset-admin</code>
            inside the app's container, then set a new one here.</p>`}
        </form>
      </div>`);
    document.body.appendChild(box);
    const err = box.querySelector("#auth-err");
    const go = box.querySelector("#auth-go");
    let done;
    const promise = new Promise((r) => (done = r));
    open = { promise };
    const close = (ok) => { box.remove(); open = null; done(ok); };

    box.querySelector("#auth-later")?.addEventListener("click", () => close(false));
    box.querySelector("form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const pw = box.querySelector("#auth-p").value;
      err.classList.add("hidden");
      if (setup) {
        if (pw.length < PASS_MIN) return fail(`Use at least ${PASS_MIN} characters.`);
        if (pw !== box.querySelector("#auth-p2").value) return fail("The two passwords differ.");
      }
      go.disabled = true;
      try {
        const res = await realFetch(setup ? "/api/auth/setup" : "/api/auth/login", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(setup
            ? { password: pw, code: box.querySelector("#auth-code").value }
            : { password: pw }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) return fail(data.detail || `failed (${res.status})`);
        close(true);
        // with watching gated, nothing on the page loaded yet: start over
        if (readsNeedAuth) { location.reload(); return; }
        document.dispatchEvent(new CustomEvent("ytdl:signedin"));
      } catch (_) {
        fail("Could not reach the server.");
      } finally {
        go.disabled = false;
      }
    });
    function fail(msg) { err.textContent = msg; err.classList.remove("hidden"); }
    setTimeout(() => box.querySelector(setup ? "#auth-code" : "#auth-p").focus(), 30);
    return promise;
  }

  async function me() {
    try {
      const res = await realFetch("/api/auth/me", { cache: "no-store" });
      const m = res.ok ? await res.json() : null;
      if (m && typeof m.reads_need_auth === "boolean") readsNeedAuth = m.reads_need_auth;
      return m;
    } catch (_) {
      return null;            // offline: the app shows what is on the device
    }
  }

  /* On page open: a fresh install asks for the password at once; a signed-out
     device is asked once per tab, then left alone until it tries to change
     something. */
  async function gate(required = false) {
    const m = await me();
    if (!m || m.signed_in) return !!m;
    let asked = false;
    try { asked = sessionStorage.getItem("ytdl-auth-asked") === "1"; } catch (_) {}
    if (m.setup_needed || required || readsNeedAuth || !asked) {
      try { sessionStorage.setItem("ytdl-auth-asked", "1"); } catch (_) {}
      return show(m.setup_needed ? "setup" : "login");
    }
    return false;
  }

  async function signOut(everywhere = false) {
    await realFetch("/api/auth/logout", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ everywhere }),
    }).catch(() => {});
    // Signed out means nothing private stays on this device: the cached
    // library lists and anything saved for offline go with the session.
    try {
      if (window.caches) for (const name of await caches.keys())
        if (/^(data|media)-v/.test(name)) await caches.delete(name);
    } catch (_) {}
    try {
      for (const k of Object.keys(localStorage)) if (k.startsWith("ytdl.")) localStorage.removeItem(k);
    } catch (_) {}
  }

  window.ytdlAuth = { me, gate, show, signOut, reads: () => readsNeedAuth };
})();
