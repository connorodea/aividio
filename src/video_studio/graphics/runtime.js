// Injected into every scene before any page script runs (see render.py). Makes time, randomness, timers and CSS/Web
// Animations a pure function of the integer frame index, so the same scene renders pixel-identical frames across
// serial and parallel frame-range chunk workers, and locks down browser network, WebRTC and worker APIs as defense in
// depth behind Chromium/Playwright network isolation.
//
// Chunk-determinism contract:
//   - Virtual time is derived strictly from integer frame addressing: virtualMs = (frame * 1000) / fps.
//   - Date.now(), new Date(), and performance.now() read virtualMs relative to EPOCH_MS (never wall-clock time).
//   - Page-load Math.random() runs from a fixed mulberry32 seed (1) so setup randomness is identical in every chunk.
//   - Per-frame Math.random() is deterministically re-seeded from the integer frame index on each __vsSeekFrame(frame, fps)
//     call, and window.__vsRandom(seed) exposes a pure stateless seeded PRNG safe for arbitrary chunk boundaries.
(() => {
  const EPOCH_MS = 1767225600000; // 2026-01-01T00:00:00Z: fixed so Date output is reproducible
  let virtualMs = 0;
  let nextId = 1;
  let rafQueue = [];

  const queueBlockedError = (target) => {
    queueMicrotask(() => {
      try {
        const err = new Event("error");
        if (typeof target.onerror === "function") {
          target.onerror(err);
        }
        target.dispatchEvent(err);
      } catch {}
    });
  };

  class BlockedWebSocket extends EventTarget {
    static CONNECTING = 0;
    static OPEN = 1;
    static CLOSING = 2;
    static CLOSED = 3;
    constructor(url) {
      super();
      this.CONNECTING = 0;
      this.OPEN = 1;
      this.CLOSING = 2;
      this.CLOSED = 3;
      this.url = String(url ?? "");
      this.readyState = 3;
      this.bufferedAmount = 0;
      this.extensions = "";
      this.protocol = "";
      this.binaryType = "blob";
      this.onopen = null;
      this.onmessage = null;
      this.onerror = null;
      this.onclose = null;
      queueMicrotask(() => {
        try {
          const err = new Event("error");
          if (typeof this.onerror === "function") {
            this.onerror(err);
          }
          this.dispatchEvent(err);
          const close = typeof CloseEvent === "function" ? new CloseEvent("close", { code: 1006 }) : new Event("close");
          if (typeof this.onclose === "function") {
            this.onclose(close);
          }
          this.dispatchEvent(close);
        } catch {}
      });
    }
    send() {}
    close() {}
  }

  class BlockedEventSource extends EventTarget {
    static CONNECTING = 0;
    static OPEN = 1;
    static CLOSED = 2;
    constructor(url) {
      super();
      this.CONNECTING = 0;
      this.OPEN = 1;
      this.CLOSED = 2;
      this.url = String(url ?? "");
      this.readyState = 2;
      this.withCredentials = false;
      this.onopen = null;
      this.onmessage = null;
      this.onerror = null;
      queueBlockedError(this);
    }
    close() {}
  }

  class BlockedWorker extends EventTarget {
    constructor() {
      super();
      this.onmessage = null;
      this.onmessageerror = null;
      this.onerror = null;
      queueBlockedError(this);
    }
    postMessage() {}
    terminate() {}
  }

  class BlockedSharedWorker extends EventTarget {
    constructor() {
      super();
      this.onerror = null;
      const port = new EventTarget();
      port.postMessage = () => {};
      port.start = () => {};
      port.close = () => {};
      port.onmessage = null;
      port.onmessageerror = null;
      this.port = port;
      queueBlockedError(this);
    }
  }

  class BlockedRTCPeerConnection extends EventTarget {
    constructor() {
      super();
      this.connectionState = "closed";
      this.iceConnectionState = "closed";
      this.iceGatheringState = "complete";
      this.signalingState = "closed";
      this.localDescription = null;
      this.remoteDescription = null;
    }
    createDataChannel(label) {
      const ch = new EventTarget();
      ch.label = String(label ?? "");
      ch.readyState = "closed";
      ch.send = () => {};
      ch.close = () => {};
      return ch;
    }
    createOffer() {
      return Promise.reject(new DOMException("WebRTC is disabled in graphics sandbox", "SecurityError"));
    }
    createAnswer() {
      return Promise.reject(new DOMException("WebRTC is disabled in graphics sandbox", "SecurityError"));
    }
    setLocalDescription() {
      return Promise.reject(new DOMException("WebRTC is disabled in graphics sandbox", "SecurityError"));
    }
    setRemoteDescription() {
      return Promise.reject(new DOMException("WebRTC is disabled in graphics sandbox", "SecurityError"));
    }
    addIceCandidate() {
      return Promise.resolve();
    }
    addTrack() {
      throw new DOMException("WebRTC is disabled in graphics sandbox", "SecurityError");
    }
    close() {}
  }

  class BlockedWebTransport {
    constructor() {
      const err = new DOMException("WebTransport is disabled in graphics sandbox", "SecurityError");
      this.ready = Promise.reject(err);
      this.ready.catch(() => {});
      this.closed = Promise.reject(err);
      this.closed.catch(() => {});
    }
    close() {}
  }

  const lockProp = (obj, key, value) => {
    if (!obj) {
      return;
    }
    try {
      Object.defineProperty(obj, key, { value, writable: false, configurable: false });
    } catch {}
  };

  const lockdownWindow = (win) => {
    if (!win || typeof win !== "object") {
      return;
    }
    lockProp(win, "WebSocket", BlockedWebSocket);
    lockProp(win, "EventSource", BlockedEventSource);
    lockProp(win, "Worker", BlockedWorker);
    lockProp(win, "SharedWorker", BlockedSharedWorker);
    lockProp(win, "RTCPeerConnection", BlockedRTCPeerConnection);
    lockProp(win, "webkitRTCPeerConnection", BlockedRTCPeerConnection);
    lockProp(win, "WebTransport", BlockedWebTransport);
    lockProp(win, "open", () => null);
    if (win.Navigator && win.Navigator.prototype) {
      lockProp(win.Navigator.prototype, "sendBeacon", () => false);
    }
    if (win.navigator) {
      lockProp(win.navigator, "sendBeacon", () => false);
      if (win.navigator.serviceWorker) {
        lockProp(win.navigator.serviceWorker, "register", () =>
          Promise.reject(new DOMException("ServiceWorker is disabled in graphics sandbox", "SecurityError")),
        );
      }
    }
    if (win.HTMLIFrameElement && win.HTMLIFrameElement.prototype) {
      const desc = Object.getOwnPropertyDescriptor(win.HTMLIFrameElement.prototype, "contentWindow");
      if (desc && typeof desc.get === "function" && desc.configurable) {
        Object.defineProperty(win.HTMLIFrameElement.prototype, "contentWindow", {
          get() {
            const child = desc.get.call(this);
            if (child) {
              try {
                lockdownWindow(child);
              } catch {}
            }
            return child;
          },
          configurable: false,
        });
      }
    }
  };

  lockdownWindow(window);

  const origSetTimeout =
    typeof window.__vsOrigSetTimeout === "function"
      ? window.__vsOrigSetTimeout
      : (window.__vsOrigSetTimeout = window.setTimeout.bind(window));

  Object.defineProperty(performance, "now", { value: () => virtualMs, configurable: true, writable: true });

  const RealDate = window.__vsRealDate || Date;
  window.__vsRealDate = RealDate;
  class VirtualDate extends RealDate {
    constructor(...args) {
      if (args.length === 0) {
        super(EPOCH_MS + virtualMs);
      } else {
        super(...args);
      }
    }
    static now() {
      return EPOCH_MS + virtualMs;
    }
  }
  Object.defineProperty(window, "Date", { value: VirtualDate, writable: true, configurable: true });

  // mulberry32 with a fixed seed: Math.random is reproducible across runs and chunks.
  // Page-load draws start from seed = 1; per-frame seeks re-seed deterministically from integer frame index.
  const _mulberry32Step = (state) => {
    let s = (state + 0x6d2b79f5) | 0;
    let t = Math.imul(s ^ (s >>> 15), 1 | s);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return [s, ((t ^ (t >>> 14)) >>> 0) / 4294967296];
  };

  const _hashSeed = (input) => {
    const str = String(input ?? "");
    let h = 2166136261 >>> 0;
    for (let i = 0; i < str.length; i += 1) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 16777619) >>> 0;
    }
    return h | 0;
  };

  const _frameSeed = (frame) => {
    let x = ((frame | 0) + 1) | 0;
    x = Math.imul(x ^ (x >>> 16), 0x45d9f3b) | 0;
    x = Math.imul(x ^ (x >>> 16), 0x45d9f3b) | 0;
    return (x ^ (x >>> 16)) | 0;
  };

  let seed = 1;
  Math.random = function () {
    const [nextSeed, value] = _mulberry32Step(seed);
    seed = nextSeed;
    return value;
  };

  // Pure stateless seeded PRNG for scenes and compositions (safe across any chunk partition).
  lockProp(window, "__vsRandom", (seedInput) => _mulberry32Step(_hashSeed(seedInput))[1]);

  // Frame callbacks run only when the renderer seeks, never on a wall-clock tick.
  window.requestAnimationFrame = (cb) => {
    const id = nextId++;
    rafQueue.push([id, cb]);
    return id;
  };
  window.cancelAnimationFrame = (id) => {
    rafQueue = rafQueue.filter(([queued]) => queued !== id);
  };
  // Timers never fire on their own. Scenes draw from __vsSeek(t) instead.
  window.setTimeout = () => nextId++;
  window.setInterval = () => nextId++;
  window.clearTimeout = () => {};
  window.clearInterval = () => {};

  // Deterministic CSS @keyframes, CSS transitions, Web Animations (Element.animate) and SVG SMIL timelines.
  const animBirthMs = new WeakMap();
  const scenePausedAnims = new WeakSet();

  const registerAnimation = (anim) => {
    if (!anim || animBirthMs.has(anim)) {
      return;
    }
    animBirthMs.set(anim, virtualMs);
    if (anim.playState === "paused") {
      scenePausedAnims.add(anim);
      if (virtualMs === 0) {
        try {
          anim.currentTime = 0;
        } catch {}
      }
      return;
    }
    try {
      anim.pause();
      anim.currentTime = 0;
    } catch {}
  };

  if (typeof Element !== "undefined" && Element.prototype && typeof Element.prototype.animate === "function") {
    const origAnimate =
      Element.prototype.__vsOrigAnimate || (Element.prototype.__vsOrigAnimate = Element.prototype.animate);
    Element.prototype.animate = function (...args) {
      const anim = origAnimate.apply(this, args);
      registerAnimation(anim);
      return anim;
    };
  }

  const syncAnimations = () => {
    if (typeof document === "undefined" || typeof document.getAnimations !== "function") {
      return [];
    }
    if (document.documentElement) {
      void document.documentElement.offsetHeight;
    }
    const active = [];
    for (const anim of document.getAnimations({ subtree: true })) {
      try {
        if (!animBirthMs.has(anim)) {
          registerAnimation(anim);
        }
        if (scenePausedAnims.has(anim)) {
          continue;
        }
        if (anim.playState !== "paused") {
          anim.pause();
        }
        const birth = animBirthMs.get(anim) ?? 0;
        const rate = typeof anim.playbackRate === "number" ? anim.playbackRate : 1;
        anim.currentTime = Math.max(0, (virtualMs - birth) * rate);
        const target = anim.effect && typeof anim.effect.target === "object" ? anim.effect.target : null;
        if (target && target.nodeType === 1) {
          void getComputedStyle(target).transform;
          void getComputedStyle(target).opacity;
        }
        active.push(anim);
      } catch {}
    }
    if (typeof document.querySelectorAll === "function") {
      for (const svg of document.querySelectorAll("svg")) {
        try {
          if (typeof svg.pauseAnimations === "function" && typeof svg.setCurrentTime === "function") {
            svg.pauseAnimations();
            svg.setCurrentTime(virtualMs / 1000);
          }
        } catch {}
      }
    }
    if (document.documentElement) {
      void document.documentElement.offsetHeight;
    }
    return active;
  };

  const syncAnimationsAsync = async () => {
    const active = syncAnimations();
    const readyPromises = [];
    for (const anim of active) {
      if (anim && anim.ready && typeof anim.ready.then === "function") {
        readyPromises.push(anim.ready.catch(() => {}));
      }
    }
    if (readyPromises.length > 0) {
      await Promise.race([
        Promise.all(readyPromises),
        new Promise((resolve) => origSetTimeout(resolve, 50)),
      ]);
      syncAnimations();
    }
  };

  const attachLifecycleListeners = () => {
    window.addEventListener("animationstart", syncAnimations, true);
    window.addEventListener("transitionstart", syncAnimations, true);
    window.addEventListener("DOMContentLoaded", syncAnimations, true);
    window.addEventListener("load", syncAnimations, true);
    if (typeof document !== "undefined" && document) {
      document.addEventListener("readystatechange", syncAnimations, true);
    }
  };

  attachLifecycleListeners();

  if (typeof Document !== "undefined" && Document.prototype && typeof Document.prototype.open === "function") {
    const origOpen = Document.prototype.__vsOrigOpen || (Document.prototype.__vsOrigOpen = Document.prototype.open);
    Document.prototype.open = function (...args) {
      const result = origOpen.apply(this, args);
      try {
        attachLifecycleListeners();
      } catch {}
      return result;
    };
  }

  // Called by capture.mjs once per frame with tSeconds = frame / fps, or explicitly with (frame, fps).
  window.__vsCurrentFrame = 0;
  window.__vsFps = __VS_FPS__;
  window.__vsSeekFrame = async (frameOrSeconds, fps) => {
    let frame = null;
    let tSeconds;
    if (typeof fps === "number" && Number.isFinite(fps) && fps > 0) {
      frame = Math.trunc(frameOrSeconds);
      virtualMs = (frame * 1000) / fps;
      tSeconds = frame / fps;
      window.__vsCurrentFrame = frame;
      window.__vsFps = fps;
      seed = _frameSeed(frame);
    } else if (typeof window.__vsFps === "number" && Number.isFinite(window.__vsFps) && window.__vsFps > 0) {
      const candidate = Math.round(frameOrSeconds * window.__vsFps);
      if (Math.abs(candidate / window.__vsFps - frameOrSeconds) <= 1e-9) {
        frame = candidate;
        virtualMs = (frame * 1000) / window.__vsFps;
        tSeconds = frame / window.__vsFps;
        window.__vsCurrentFrame = frame;
        seed = _frameSeed(frame);
      } else {
        tSeconds = frameOrSeconds;
        virtualMs = tSeconds * 1000;
      }
    } else {
      tSeconds = frameOrSeconds;
      virtualMs = tSeconds * 1000;
    }
    const queued = rafQueue;
    rafQueue = [];
    for (const [, cb] of queued) {
      cb(virtualMs);
    }
    if (frame !== null && typeof window.__vsRenderFrame === "function") {
      await window.__vsRenderFrame(frame);
    }
    if (typeof window.__vsSeek === "function") {
      await window.__vsSeek(tSeconds);
    }
    await syncAnimationsAsync();
  };

  window.__vsParams = __VS_PARAMS__;
  window.__vsTransparent = __VS_TRANSPARENT__;
})();
