(() => {
  "use strict";

  /* =====================================================================
     Small helpers
     ===================================================================== */
  const $ = (id) => document.getElementById(id);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  // Build DOM nodes without innerHTML, so text from other people can never inject HTML.
  function el(tag, props = {}, ...kids) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props)) {
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = value;
      else if (key.startsWith("on") && typeof value === "function") node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value);
    }
    kids.forEach((kid) => { if (kid) node.append(kid); });
    return node;
  }

  const BOOT = JSON.parse($("boot").textContent);
  const DATA = window.SPIN_DATA;

  const store = {
    get(key, fallback) {
      try {
        const raw = localStorage.getItem("spin." + key);
        return raw === null ? fallback : JSON.parse(raw);
      } catch (e) { return fallback; }
    },
    set(key, value) {
      try { localStorage.setItem("spin." + key, JSON.stringify(value)); } catch (e) { /* storage unavailable */ }
    },
  };

  const state = {
    inApp: false,       // camera/text chat screen is open
    connected: false,   // paired with a stranger right now
    mode: "video",
    partner: null,      // {nick, country, account, interests}
    shared: [],
    profile: null,      // what we sent when we started looking
    filter: "none",
    autoBlur: true,
    blurred: false,     // the stranger's video is currently hidden
    blurSkip: false,    // user chose "Show anyway" for this stranger
    theme: store.get("theme", "dark"),
    sound: store.get("sound", true),
  };

  let rawStream = null;   // camera + microphone
  let pc = null;          // current WebRTC connection
  let signalChain = Promise.resolve();

  const socket = io();

  /* =====================================================================
     Theme and sound
     ===================================================================== */
  function applyTheme() {
    document.documentElement.dataset.theme = state.theme;
    $$(".js-theme").forEach((b) => { b.textContent = state.theme === "dark" ? "🌙" : "☀️"; });
  }
  function applySound() {
    $$(".js-sound").forEach((b) => { b.textContent = state.sound ? "🔊" : "🔇"; });
  }
  $$(".js-theme").forEach((b) => b.addEventListener("click", () => {
    state.theme = state.theme === "dark" ? "light" : "dark";
    store.set("theme", state.theme);
    applyTheme();
  }));
  $$(".js-sound").forEach((b) => b.addEventListener("click", () => {
    state.sound = !state.sound;
    store.set("sound", state.sound);
    applySound();
    if (state.sound) sfx.react();
  }));
  applyTheme();
  applySound();

  // Sound effects are synthesised, so there are no audio files to download.
  let audioCtx = null;
  function unlockAudio() {
    try {
      audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
      if (audioCtx.state === "suspended") audioCtx.resume();
    } catch (e) { /* no audio support */ }
  }
  function beep(freq, duration, delay = 0, type = "sine", volume = 0.08) {
    if (!state.sound || !audioCtx) return;
    try {
      const t = audioCtx.currentTime + delay;
      const osc = audioCtx.createOscillator();
      const gain = audioCtx.createGain();
      osc.type = type;
      osc.frequency.value = freq;
      gain.gain.setValueAtTime(volume, t);
      gain.gain.exponentialRampToValueAtTime(0.0001, t + duration);
      osc.connect(gain).connect(audioCtx.destination);
      osc.start(t);
      osc.stop(t + duration);
    } catch (e) { /* ignore */ }
  }
  const sfx = {
    connect() { beep(520, 0.12); beep(780, 0.18, 0.12); },
    message() { beep(660, 0.09, 0, "triangle"); },
    left() { beep(500, 0.12); beep(330, 0.2, 0.12); },
    react() { beep(880, 0.07); },
    alert() { beep(440, 0.15, 0, "square", 0.05); },
  };

  /* =====================================================================
     Toasts, pop-ups, flags
     ===================================================================== */
  function toast(text, { actions = [], ms = 4500, kind = "info" } = {}) {
    const node = el("div", { class: "toast " + kind }, el("span", { text }));
    actions.forEach((a) => node.append(el("button", {
      type: "button",
      class: "toast-btn" + (a.quiet ? " quiet" : ""),
      text: a.label,
      onclick: () => { node.remove(); if (a.onClick) a.onClick(); },
    })));
    $("toasts").append(node);
    if (ms) setTimeout(() => node.remove(), ms);
    return node;
  }

  const openModals = new Set();
  function openModal(id) { $(id).classList.remove("hidden"); openModals.add(id); }
  function closeModal(id) { $(id).classList.add("hidden"); openModals.delete(id); }
  $$(".modal").forEach((modal) => {
    modal.addEventListener("click", (e) => { if (e.target === modal) closeModal(modal.id); });
    $$("[data-close]", modal).forEach((b) => b.addEventListener("click", () => closeModal(modal.id)));
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") Array.from(openModals).forEach(closeModal);
  });

  function countryName(code) {
    const hit = DATA.countries.find((c) => c[0] === code);
    return hit ? hit[1] : code;
  }
  function flagNode(code) {
    if (!code) return el("span", { title: "Country not shown", text: "🌍" });
    return el("img", {
      class: "flag", alt: code, title: countryName(code), width: "24", height: "18", loading: "lazy",
      src: "https://flagcdn.com/24x18/" + code.toLowerCase() + ".png",
      onerror() { this.replaceWith(el("span", { class: "flag-code", title: countryName(code), text: code })); },
    });
  }

  /* =====================================================================
     Accounts (log in / sign up / friends list)
     ===================================================================== */
  async function api(path, options = {}) {
    const res = await fetch(path, {
      credentials: "same-origin",
      ...options,
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    });
    let body = {};
    try { body = await res.json(); } catch (e) { /* not JSON */ }
    if (!res.ok) throw new Error(body.error || "Something went wrong (" + res.status + ").");
    return body;
  }

  function renderAccount() {
    const bar = $("account-bar");
    bar.replaceChildren();
    if (BOOT.user) {
      bar.append(
        el("span", { class: "hello", text: "Hi, " + BOOT.user.username }),
        el("button", { type: "button", class: "btn-link", text: "👥 Friends", onclick: openFriends }),
        el("button", { type: "button", class: "btn-link", text: "Log out", onclick: logout }),
      );
    } else {
      bar.append(el("button", { type: "button", class: "btn-link", text: "Log in / Sign up", onclick: () => openAuth("login") }));
    }
    $("btn-friend").title = BOOT.user ? "Ask to be friends" : "Log in to add friends";
  }

  async function logout() {
    try { await api("/api/logout", { method: "POST", body: "{}" }); } catch (e) { /* ignore */ }
    location.reload();   // reconnect the socket as a guest
  }

  let authTab = "login";
  function setAuthTab(tab) {
    authTab = tab;
    $("auth-title").textContent = tab === "login" ? "Log in" : "Create an account";
    $("auth-submit").textContent = tab === "login" ? "Log in" : "Sign up";
    $("auth-hint").classList.toggle("hidden", tab === "login");
    $("auth-pass").autocomplete = tab === "login" ? "current-password" : "new-password";
    $("auth-error").textContent = "";
    $$('input[name="auth-tab"]').forEach((r) => { r.checked = r.value === tab; });
  }
  function openAuth(tab) {
    setAuthTab(tab);
    $("google-btn").classList.toggle("hidden", !BOOT.googleEnabled);
    openModal("auth-modal");
    $("auth-user").focus();
  }
  $$('input[name="auth-tab"]').forEach((r) => r.addEventListener("change", () => setAuthTab(r.value)));
  $("auth-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("auth-error").textContent = "";
    $("auth-submit").disabled = true;
    try {
      await api(authTab === "login" ? "/api/login" : "/api/register", {
        method: "POST",
        body: JSON.stringify({ username: $("auth-user").value, password: $("auth-pass").value }),
      });
      location.reload();   // reconnect the socket as this user
    } catch (err) {
      $("auth-error").textContent = err.message;
      $("auth-submit").disabled = false;
    }
  });
  if (new URLSearchParams(location.search).get("login") === "failed") {
    toast("Google sign-in didn't work. Please try again.", { kind: "warn" });
  }

  async function openFriends() {
    if (!BOOT.user) { openAuth("login"); return; }
    openModal("friends-modal");
    await refreshFriends();
  }
  async function refreshFriends() {
    const list = $("friends-list");
    try {
      const { friends } = await api("/api/friends");
      list.replaceChildren();
      $("friends-empty").classList.toggle("hidden", friends.length > 0);
      friends.forEach((f) => {
        const status = f.in_chat ? "in a chat" : f.online ? "online" : "offline";
        const row = el("li", {},
          el("span", { class: "dot" + (f.online ? " on" : "") }),
          el("span", { class: "name", text: f.username }),
          el("span", { class: "status", text: status }),
        );
        if (f.in_chat && state.inApp) {
          row.append(el("button", { type: "button", class: "invite", text: "Invite",
            onclick: () => { socket.emit("invite", { username: f.username }); } }));
        }
        row.append(el("button", { type: "button", text: "Remove", onclick: async () => {
          await api("/api/friends/" + encodeURIComponent(f.username), { method: "DELETE" });
          refreshFriends();
        } }));
        list.append(row);
      });
    } catch (err) {
      list.replaceChildren(el("li", { text: err.message }));
    }
  }
  setInterval(() => { if (openModals.has("friends-modal")) refreshFriends(); }, 8000);

  /* =====================================================================
     Start form
     ===================================================================== */
  const countrySelect = $("country");
  countrySelect.append(el("option", { value: "", text: "Prefer not to say" }));
  DATA.countries.forEach(([code, name]) => countrySelect.append(el("option", { value: code, text: name })));
  const langSelect = $("lang");
  langSelect.append(el("option", { value: "", text: "Not set" }));
  DATA.languages.forEach(([code, name]) => langSelect.append(el("option", { value: code, text: name })));

  // Interests as little tags
  let interests = [];
  function renderTags() {
    $$("#tags .tag").forEach((n) => n.remove());
    interests.forEach((tag, i) => {
      const chip = el("span", { class: "tag" }, tag, el("button", {
        type: "button", "aria-label": "Remove " + tag, text: "×",
        onclick: () => { interests.splice(i, 1); renderTags(); saveForm(); },
      }));
      $("tags").insertBefore(chip, $("tag-input"));
    });
    $("tag-input").disabled = interests.length >= 5;
    $("tag-input").placeholder = interests.length ? "" : "music, football, anime...";
  }
  function addTag(raw) {
    const tag = raw.toLowerCase().replace(/[^\p{L}\p{N}_ +#-]/gu, "").replace(/\s+/g, " ").trim().slice(0, 20);
    if (!tag || interests.includes(tag) || interests.length >= 5) return;
    interests.push(tag);
    renderTags();
    saveForm();
  }
  $("tag-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === ",") {
      e.preventDefault();
      addTag($("tag-input").value);
      $("tag-input").value = "";
    } else if (e.key === "Backspace" && !$("tag-input").value && interests.length) {
      interests.pop();
      renderTags();
      saveForm();
    }
  });
  $("tag-input").addEventListener("blur", () => { addTag($("tag-input").value); $("tag-input").value = ""; });
  $("tags").addEventListener("click", () => $("tag-input").focus());

  function readForm() {
    return {
      mode: document.querySelector('input[name="mode"]:checked').value,
      nick: $("nick").value.trim(),
      country: $("country").value,
      interests: interests.slice(),
      lang: $("lang").value,
      lang_only: $("lang-only").checked,
      gender: $("gender").value,
      looking: $("looking").value,
      autoBlur: $("autoblur").checked,
    };
  }
  function saveForm() { store.set("form", { ...readForm(), age: $("age").checked }); }
  function loadForm() {
    const saved = store.get("form", null);
    const locale = (navigator.language || "en-US").split("-");
    if (saved) {
      const radio = document.querySelector('input[name="mode"][value="' + saved.mode + '"]');
      if (radio) radio.checked = true;
      $("nick").value = saved.nick || "";
      $("country").value = saved.country || "";
      interests = Array.isArray(saved.interests) ? saved.interests.slice(0, 5) : [];
      $("lang").value = saved.lang || "";
      $("lang-only").checked = !!saved.lang_only;
      $("gender").value = saved.gender || "";
      $("looking").value = saved.looking || "any";
      $("autoblur").checked = saved.autoBlur !== false;
      $("age").checked = !!saved.age;
    } else {
      // First visit: guess country and language from the browser.
      if (locale[1] && DATA.countries.some((c) => c[0] === locale[1].toUpperCase())) $("country").value = locale[1].toUpperCase();
      if (DATA.languages.some((l) => l[0] === locale[0])) $("lang").value = locale[0];
    }
    if (!$("nick").value && BOOT.user) $("nick").value = BOOT.user.username;
    renderTags();
    $("start").disabled = !$("age").checked;
  }
  $("start-form").addEventListener("change", saveForm);
  $("start-form").addEventListener("input", saveForm);
  $("age").addEventListener("change", () => { $("start").disabled = !$("age").checked; });
  $$('input[name="mode"]').forEach((r) => r.addEventListener("change", () => { document.body.dataset.mode = r.value; }));

  /* =====================================================================
     Camera, microphone and video effects
     ===================================================================== */
  function cameraError(err) {
    if (!navigator.mediaDevices) {
      return "Camera access needs a secure page. Use http://localhost:5000 on this computer, or start the server with HTTPS=1 for other devices. You can also pick Text only.";
    }
    switch (err && err.name) {
      case "NotAllowedError": return "Camera or microphone was blocked. Allow access in your browser's address bar and try again, or pick Text only.";
      case "NotFoundError": return "No camera or microphone was found. You can still use Text only.";
      case "NotReadableError": return "Your camera is being used by another app or tab. Close it and try again, or pick Text only.";
      default: return "Couldn't start the camera: " + ((err && err.message) || err);
    }
  }

  async function startCamera() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) throw new Error("no-mediadevices");
    rawStream = await navigator.mediaDevices.getUserMedia({
      video: { width: { ideal: 640 }, height: { ideal: 480 }, facingMode: "user" },
      audio: true,
    });
    $("local").srcObject = rawStream;
  }

  function stopCamera() {
    stopFx();
    if (rawStream) rawStream.getTracks().forEach((t) => t.stop());
    rawStream = null;
    $("local").srcObject = null;
  }

  // Effects: the camera picture is redrawn onto a canvas with a filter, and the canvas is what we send.
  const FILTERS = {
    none: { label: "No effect" },
    mono: { label: "Black & white", css: "grayscale(1) contrast(1.1)" },
    sepia: { label: "Vintage", css: "sepia(.9) contrast(1.05) saturate(1.2)" },
    neon: { label: "Neon", css: "saturate(2.6) hue-rotate(80deg) contrast(1.2)" },
    invert: { label: "Alien", css: "invert(1) hue-rotate(180deg)" },
    soft: { label: "Soft blur (privacy)", css: "blur(7px)" },
    pixel: { label: "Pixelated", pixel: 14 },
  };
  const canFilter = typeof CanvasRenderingContext2D !== "undefined" && "filter" in CanvasRenderingContext2D.prototype;
  Object.entries(FILTERS).forEach(([key, f]) => {
    if (key === "none" || canFilter || f.pixel) $("filter").append(el("option", { value: key, text: "✨ " + f.label }));
  });

  const fx = { video: null, canvas: null, ctx: null, small: null, sctx: null, timer: null, stream: null, track: null };

  function startFx() {
    if (fx.timer) return fx.track;
    fx.video = fx.video || el("video", { muted: "", playsinline: "", autoplay: "",
      style: "position:fixed;left:0;top:0;width:2px;height:2px;opacity:0;pointer-events:none" });
    fx.video.muted = true;
    document.body.append(fx.video);
    fx.video.srcObject = new MediaStream(rawStream.getVideoTracks());
    fx.video.play().catch(() => {});
    fx.canvas = fx.canvas || document.createElement("canvas");
    fx.ctx = fx.canvas.getContext("2d");
    fx.small = fx.small || document.createElement("canvas");
    fx.sctx = fx.small.getContext("2d");
    const settings = rawStream.getVideoTracks()[0].getSettings();
    fx.canvas.width = settings.width || 640;
    fx.canvas.height = settings.height || 480;
    fx.timer = setInterval(drawFx, 1000 / 24);
    fx.stream = fx.canvas.captureStream(24);
    fx.track = fx.stream.getVideoTracks()[0];
    return fx.track;
  }

  function drawFx() {
    const v = fx.video;
    if (!v || v.readyState < 2 || !v.videoWidth) return;
    const w = v.videoWidth, h = v.videoHeight;
    if (fx.canvas.width !== w || fx.canvas.height !== h) { fx.canvas.width = w; fx.canvas.height = h; }
    const f = FILTERS[state.filter] || FILTERS.none;
    if (f.pixel) {
      const sw = Math.max(8, Math.round(w / f.pixel)), sh = Math.max(6, Math.round(h / f.pixel));
      if (fx.small.width !== sw || fx.small.height !== sh) { fx.small.width = sw; fx.small.height = sh; }
      fx.sctx.drawImage(v, 0, 0, sw, sh);
      fx.ctx.imageSmoothingEnabled = false;
      fx.ctx.drawImage(fx.small, 0, 0, sw, sh, 0, 0, w, h);
    } else {
      fx.ctx.filter = f.css || "none";
      fx.ctx.drawImage(v, 0, 0, w, h);
      fx.ctx.filter = "none";
    }
  }

  function stopFx() {
    if (fx.timer) clearInterval(fx.timer);
    fx.timer = null;
    if (fx.track) fx.track.stop();
    fx.track = null;
    fx.stream = null;
    if (fx.video) { fx.video.srcObject = null; fx.video.remove(); }
  }

  async function setFilter(name) {
    if (!FILTERS[name]) name = "none";
    state.filter = name;
    $("filter").value = name;
    if (!rawStream) return;
    const rawTrack = rawStream.getVideoTracks()[0];
    const track = name === "none" ? rawTrack : startFx();
    $("local").srcObject = name === "none" ? rawStream : fx.stream;
    const sender = pc && pc.getSenders().find((s) => s.track && s.track.kind === "video");
    if (sender && sender.track !== track) await sender.replaceTrack(track);
    if (name === "none") stopFx();
  }
  $("filter").addEventListener("change", () => setFilter($("filter").value));

  function currentVideoTrack() {
    return state.filter !== "none" && fx.track ? fx.track : rawStream.getVideoTracks()[0];
  }

  // Mic and camera on/off
  function toggleTrack(kind, button, label) {
    const track = rawStream && rawStream.getTracks().find((t) => t.kind === kind);
    if (!track) return;
    track.enabled = !track.enabled;
    button.textContent = label + (track.enabled ? " on" : " off");
    button.classList.toggle("off", !track.enabled);
  }
  $("mic").addEventListener("click", () => toggleTrack("audio", $("mic"), "Mic"));
  $("cam").addEventListener("click", () => toggleTrack("video", $("cam"), "Camera"));
  function resetControls() {
    $("mic").textContent = "Mic on"; $("mic").classList.remove("off");
    $("cam").textContent = "Camera on"; $("cam").classList.remove("off");
  }

  /* =====================================================================
     Entering and leaving the chat screen
     ===================================================================== */
  $("start-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!$("age").checked) return;
    $("landing-error").textContent = "";
    unlockAudio();
    const form = readForm();
    saveForm();
    if (form.mode === "video") {
      try { await startCamera(); } catch (err) { $("landing-error").textContent = cameraError(err); return; }
    }
    state.mode = form.mode;
    state.autoBlur = form.autoBlur;
    state.profile = {
      mode: form.mode, nick: form.nick, country: form.country, interests: form.interests,
      lang: form.lang, lang_only: form.lang_only, gender: form.gender, looking: form.looking,
    };
    document.body.dataset.mode = form.mode;
    updateBlurButton();
    resetControls();
    state.filter = "none";
    $("filter").value = "none";
    $("landing").classList.add("hidden");
    $("app").classList.remove("hidden");
    state.inApp = true;
    search();
  });

  $("stop").addEventListener("click", () => {
    state.inApp = false;
    closePeer();
    socket.emit("stop");
    stopCamera();
    $("app").classList.add("hidden");
    $("landing").classList.remove("hidden");
    document.body.dataset.mode = document.querySelector('input[name="mode"]:checked').value;
  });

  /* =====================================================================
     Finding strangers
     ===================================================================== */
  function setStatus(text, spinning = true) {
    if (state.mode === "video") {
      $("overlay").classList.remove("hidden");
      $("status").textContent = text;
      $("overlay").querySelector(".spinner").style.display = spinning ? "" : "none";
    } else {
      $("text-status").textContent = text;
      $("text-spinner").style.display = spinning ? "" : "none";
    }
  }

  function setConnectedUI(on) {
    state.connected = on;
    $("chat-input").disabled = !on;
    $("send").disabled = !on;
    $("btn-friend").disabled = !on;
    $("btn-report").disabled = !on;
    $$("#react-bar button").forEach((b) => { b.disabled = !on; });
    if (on) $("chat-input").focus();
  }

  function renderPartner() {
    const targets = [$("partner-chip"), $("text-partner")];
    targets.forEach((t) => t.replaceChildren());
    const p = state.partner;
    $("partner-chip").classList.toggle("hidden", !p);
    $("text-partner").classList.toggle("hidden", !p);
    if (!p) return;
    targets.forEach((t) => {
      t.append(flagNode(p.country), el("strong", { text: p.nick }));
      if (p.account) t.append(el("span", { class: "verified", title: "Has an account", text: "✔" }));
      if (state.shared.length) t.append(el("span", { class: "shared", text: "You both like: " + state.shared.join(", ") }));
    });
  }

  function closePeer() {
    if (pc) {
      pc.ontrack = pc.onicecandidate = pc.onconnectionstatechange = null;
      pc.close();
      pc = null;
    }
    $("remote").srcObject = null;
    resetBlur(true);
    state.partner = null;
    state.shared = [];
    renderPartner();
    $("typing").textContent = "";
    setConnectedUI(false);
  }

  function search(message = "Looking for someone to talk to...") {
    closePeer();
    clearLog();
    setStatus(message);
    socket.emit("find", state.profile);
  }

  function createPeer() {
    pc = new RTCPeerConnection({ iceServers: BOOT.iceServers });
    rawStream.getAudioTracks().forEach((t) => pc.addTrack(t, rawStream));
    pc.addTrack(currentVideoTrack(), rawStream);

    pc.ontrack = (e) => {
      $("remote").srcObject = e.streams[0];
      $("overlay").classList.add("hidden");
    };
    pc.onicecandidate = (e) => { if (e.candidate) socket.emit("signal", { candidate: e.candidate }); };
    pc.onconnectionstatechange = () => {
      if (pc && pc.connectionState === "failed") search("The connection failed. Finding someone new...");
    };
  }

  socket.on("matched", async (m) => {
    if (!state.inApp) return;
    closePeer();
    clearLog();
    state.partner = m.partner;
    state.shared = m.shared || [];
    renderPartner();
    setConnectedUI(true);
    sfx.connect();
    addSystem(state.shared.length
      ? "You're connected to " + m.partner.nick + ". You both like " + state.shared.join(", ") + "!"
      : "You're connected to " + m.partner.nick + ". Say hi!");
    if (state.mode === "video") {
      setStatus("Found someone! Connecting...");
      createPeer();
      if (m.initiator) {
        const offer = await pc.createOffer();
        await pc.setLocalDescription(offer);
        socket.emit("signal", { sdp: pc.localDescription });
      }
    } else {
      setStatus("Connected to " + m.partner.nick + ". Say hi in the chat!", false);
    }
  });

  async function handleSignal(data) {
    if (!pc) return;
    if (data.sdp) {
      await pc.setRemoteDescription(data.sdp);
      if (data.sdp.type === "offer") {
        const answer = await pc.createAnswer();
        await pc.setLocalDescription(answer);
        socket.emit("signal", { sdp: pc.localDescription });
      }
    } else if (data.candidate) {
      try { await pc.addIceCandidate(data.candidate); } catch (e) { /* stale candidate */ }
    }
  }
  // Handle signals one at a time and in order, so a candidate never beats the offer it belongs to.
  socket.on("signal", (data) => { signalChain = signalChain.then(() => handleSignal(data)).catch(console.error); });

  socket.on("partner_left", () => {
    if (!state.inApp) return;
    sfx.left();
    search("The stranger left. Finding someone new...");
  });

  // A short pause stops accidental double-clicks from skipping two people.
  function cooldown() {
    $("next").disabled = true;
    $("btn-report").disabled = true;
    setTimeout(() => { $("next").disabled = false; $("btn-report").disabled = !state.connected; }, 800);
  }
  $("next").addEventListener("click", () => { cooldown(); search(); });
  $("btn-blur-next").addEventListener("click", () => { cooldown(); search(); });

  /* =====================================================================
     Text chat, typing indicator, reactions
     ===================================================================== */
  function clearLog() { $("log").replaceChildren(); }
  function scrollLog() { $("log").scrollTop = $("log").scrollHeight; }
  function addSystem(text) {
    $("log").append(el("div", { class: "sys", text }));
    scrollLog();
  }

  socket.on("chat", (m) => {
    const meta = el("div", { class: "meta" });
    if (!m.mine) meta.append(flagNode(m.country));
    meta.append(el("span", { text: (m.mine ? "You" : m.nick) + " · " + m.time }));
    $("log").append(el("div", { class: "bubble" + (m.mine ? " mine" : "") }, meta, el("div", { text: m.text })));
    scrollLog();
    if (!m.mine) { $("typing").textContent = ""; sfx.message(); }
  });

  $("chat-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const text = $("chat-input").value.trim();
    if (!text || !state.connected) return;
    socket.emit("chat", { text });
    stopTyping();
    $("chat-input").value = "";
  });

  let typingSent = false;
  let typingIdle = null;
  function stopTyping() {
    clearTimeout(typingIdle);
    if (typingSent) { typingSent = false; socket.emit("typing", false); }
  }
  $("chat-input").addEventListener("input", () => {
    if (!state.connected) return;
    if (!typingSent) { typingSent = true; socket.emit("typing", true); }
    clearTimeout(typingIdle);
    typingIdle = setTimeout(stopTyping, 1500);
  });
  socket.on("typing", (on) => {
    $("typing").textContent = on && state.partner ? state.partner.nick + " is typing..." : "";
  });

  const EMOJI = { laugh: "😂", heart: "❤️", up: "👍", fire: "🔥", wave: "👋", wow: "😮" };
  function floatEmoji(id) {
    const span = el("span", { class: "float-emoji", text: EMOJI[id] || "✨" });
    span.style.left = 8 + Math.random() * 70 + "%";
    span.addEventListener("animationend", () => span.remove());
    $("reactions").append(span);
  }
  $$("#react-bar button").forEach((b) => b.addEventListener("click", () => {
    if (!state.connected) return;
    socket.emit("reaction", { emoji: b.dataset.react });
    floatEmoji(b.dataset.react);
    sfx.react();
  }));
  socket.on("reaction", (d) => { floatEmoji(d.emoji); sfx.react(); });

  /* =====================================================================
     Auto-blur for explicit video (nsfwjs + TensorFlow.js, runs in your browser)
     ===================================================================== */
  // The detector bundle already contains TensorFlow.js. The model is split into two script files.
  // They download once (about 6 MB) the first time auto-blur is needed, then the browser caches them.
  const NSFW_BASE = "https://cdn.jsdelivr.net/npm/nsfwjs@4.2.1/dist/";
  const NSFW_SCRIPTS = [
    NSFW_BASE + "models/mobilenet_v2/model.min.js",
    NSFW_BASE + "models/mobilenet_v2/group1-shard1of1.min.js",
    NSFW_BASE + "browser/nsfwjs.min.js",
  ];
  let nsfwModel = null;
  let nsfwLoading = null;
  let nsfwFailed = false;
  let nsfwBusy = false;

  function loadScript(src) {
    return new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = src;
      s.async = true;
      s.onload = resolve;
      s.onerror = () => reject(new Error("Couldn't load " + src));
      document.head.append(s);
    });
  }

  function getNsfwModel() {
    if (nsfwModel) return Promise.resolve(nsfwModel);
    if (nsfwFailed) return Promise.resolve(null);
    if (!nsfwLoading) {
      nsfwLoading = (async () => {
        for (const src of NSFW_SCRIPTS) await loadScript(src);   // in order: model, weights, library
        nsfwModel = await window.nsfwjs.load();
        return nsfwModel;
      })().catch((err) => {
        console.warn("Auto-blur unavailable:", err);
        nsfwFailed = true;
        toast("Auto-blur couldn't load (are you offline?). Use Report if you see something bad.", { kind: "warn", ms: 7000 });
        return null;
      });
    }
    return nsfwLoading;
  }

  function updateBlurButton() {
    $("btn-blur").textContent = state.autoBlur ? "🛡️ Auto-blur on" : "🛡️ Auto-blur off";
    $("btn-blur").classList.toggle("off", !state.autoBlur);
  }
  $("btn-blur").addEventListener("click", () => {
    state.autoBlur = !state.autoBlur;
    updateBlurButton();
    if (!state.autoBlur) resetBlur(false);
    else getNsfwModel();
  });

  function blurRemote() {
    state.blurred = true;
    $("remote").classList.add("blurred");
    $("blur-note").classList.remove("hidden");
    sfx.alert();
  }
  function resetBlur(newStranger) {
    state.blurred = false;
    if (newStranger) state.blurSkip = false;
    $("remote").classList.remove("blurred");
    $("blur-note").classList.add("hidden");
  }
  $("btn-show-blur").addEventListener("click", () => { state.blurSkip = true; resetBlur(false); });

  // Decide from the model's scores whether to hide the video. Kept separate so it can be tested.
  function handleNsfwScores(predictions) {
    const p = {};
    predictions.forEach((x) => { p[x.className] = x.probability; });
    const explicit = (p.Porn || 0) + (p.Hentai || 0);
    if (explicit >= 0.4 || (p.Sexy || 0) >= 0.8) blurRemote();
  }

  async function nsfwTick() {
    if (nsfwBusy || !state.inApp || !state.connected || state.mode !== "video" || !state.autoBlur || state.blurred || state.blurSkip) return;
    const v = $("remote");
    if (!v.srcObject || !v.videoWidth || v.paused) return;
    const model = await getNsfwModel();
    if (!model) return;
    nsfwBusy = true;
    try {
      const predictions = await model.classify(v, 5);
      state.nsfwScans = (state.nsfwScans || 0) + 1;   // counters let tests confirm the scanner is really running
      state.lastNsfw = predictions;
      handleNsfwScores(predictions);
    } catch (e) { /* skip this frame */ } finally { nsfwBusy = false; }
  }
  setInterval(nsfwTick, 1500);

  /* =====================================================================
     Friends and invites
     ===================================================================== */
  $("btn-friend").addEventListener("click", () => {
    if (!BOOT.user) { openAuth("register"); return; }
    socket.emit("friend_request");
  });
  $("btn-friends").addEventListener("click", openFriends);

  socket.on("friend_requested", (d) => {
    sfx.alert();
    toast(d.nick + " wants to be friends.", {
      ms: 25000,
      actions: [
        { label: "Accept", onClick: () => socket.emit("friend_request") },
        { label: "No thanks", quiet: true },
      ],
    });
  });
  socket.on("friend_added", (d) => {
    toast("You and " + d.username + " are now friends! 🎉", { kind: "ok", ms: 7000 });
    if (openModals.has("friends-modal")) refreshFriends();
  });
  socket.on("invite", (d) => {
    sfx.alert();
    toast(d.from + " invites you to chat.", {
      ms: 30000,
      actions: [
        { label: "Accept", onClick: () => socket.emit("invite_response", { id: d.id, accept: true }) },
        { label: "Decline", quiet: true, onClick: () => socket.emit("invite_response", { id: d.id, accept: false }) },
      ],
    });
  });
  socket.on("toast", (d) => toast(d.text, { kind: d.kind || "info" }));

  /* =====================================================================
     Reporting
     ===================================================================== */
  function snapshot() {
    const v = $("remote");
    if (!v.videoWidth) return null;
    const scale = Math.min(1, 640 / v.videoWidth);
    const c = document.createElement("canvas");
    c.width = Math.round(v.videoWidth * scale);
    c.height = Math.round(v.videoHeight * scale);
    c.getContext("2d").drawImage(v, 0, 0, c.width, c.height);   // raw frame, ignores the on-screen blur
    return c.toDataURL("image/jpeg", 0.6);
  }

  $("btn-report").addEventListener("click", () => {
    if (!state.connected) return;
    $("report-error").textContent = "";
    $("report-submit").disabled = false;
    openModal("report-modal");
  });
  $("report-form").addEventListener("submit", (e) => {
    e.preventDefault();
    $("report-submit").disabled = true;
    const payload = {
      reason: $("report-reason").value,
      include_chat: $("report-chat").checked,
      shot: state.mode === "video" && $("report-shot").checked ? snapshot() : null,
    };
    socket.emit("report", payload, (res) => {
      if (res && res.ok) {
        closeModal("report-modal");
        toast("Thanks. Your report was sent to the moderators.", { kind: "ok" });
        cooldown();
        search("Finding someone new...");
      } else {
        $("report-error").textContent = (res && res.error) || "Couldn't send the report.";
        $("report-submit").disabled = false;
      }
    });
  });

  /* =====================================================================
     Fullscreen
     ===================================================================== */
  if (!document.fullscreenEnabled) $("btn-fs").classList.add("hidden");
  $("btn-fs").addEventListener("click", () => {
    if (document.fullscreenElement) document.exitFullscreen();
    else $("stage").requestFullscreen().catch(() => {});
  });

  /* =====================================================================
     Connection, bans, rate limits
     ===================================================================== */
  socket.on("online", (n) => { $("online-count").textContent = n; });

  function showBan(info) {
    state.inApp = false;
    closePeer();
    stopCamera();
    $("landing").classList.add("hidden");
    $("app").classList.add("hidden");
    $("ban-reason").textContent = info && info.reason ? "Reason: " + info.reason : "";
    $("ban-until").textContent = info && info.until
      ? "Your ban ends on " + new Date(info.until * 1000).toLocaleString() + "."
      : "This ban does not expire.";
    $("ban-screen").classList.remove("hidden");
  }
  socket.on("banned", showBan);
  socket.on("connect_error", (err) => {
    if (err.message === "banned") { showBan(err.data || {}); socket.disconnect(); }
    else if (err.message === "rate_limited") { toast("Too many connections from your network. Please wait a minute.", { kind: "warn" }); }
  });
  socket.on("rate_limited", (d) => {
    if (d && d.event === "chat") toast("You're sending messages too fast.", { kind: "warn", ms: 2500 });
    else if (d && d.event === "find") toast("Slow down a little before skipping again.", { kind: "warn", ms: 2500 });
    else toast("You're doing that too fast.", { kind: "warn", ms: 2500 });
  });

  socket.on("disconnect", (reason) => {
    // If the server kicked us (for example after a ban), reconnecting shows the ban message.
    if (reason === "io server disconnect") socket.connect();
    if (!state.inApp) return;
    closePeer();
    setStatus("Lost connection to the server. Reconnecting...");
  });
  socket.on("connect", () => { if (state.inApp) search(); });

  /* =====================================================================
     Go
     ===================================================================== */
  renderAccount();
  loadForm();
  document.body.dataset.mode = document.querySelector('input[name="mode"]:checked').value;

  // Handy hooks for automated tests (harmless in normal use).
  window.__spin = { state, handleNsfwScores, setFilter, floatEmoji };
})();
