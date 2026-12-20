// Headless frame capture for video_studio.graphics. Driven by render.py; not a standalone tool.
//
//   node capture.mjs --probe <playwright index.mjs>   exit 0 when Chromium launches and renders a probe page
//   node capture.mjs <config.json>                    streams frames to stdout, or writes config.still.path
//
// Everything diagnostic goes to stderr, so stdout carries only frame bytes.
import fs from "node:fs";
import { pathToFileURL } from "node:url";

const CHROMIUM_ARGS = [
  "--use-gl=angle",
  "--use-angle=swiftshader",
  "--enable-unsafe-swiftshader",
  "--ignore-gpu-blocklist",
  "--disable-dev-shm-usage",
  "--font-render-hinting=none",
  "--disable-lcd-text",
  "--hide-scrollbars",
  "--mute-audio",
  "--disable-background-timer-throttling",
  "--disable-renderer-backgrounding",
  "--disable-backgrounding-occluded-windows",
  "--disable-features=Translate,MediaRouter,OptimizationHints,WebRtcHideLocalIpsWithMdns",
  // Network & WebRTC egress blackhole: even 127.0.0.1/::1 is forced into an unresolvable proxy.
  "--host-resolver-rules=MAP * ~NOTFOUND",
  "--proxy-server=socks5://sandbox.invalid:1",
  "--proxy-bypass-list=<-loopback>",
  "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
  "--enforce-webrtc-ip-handling-policy",
];

const MAX_CONSOLE_ERRORS = 32;
const CAPTURE_SURFACE_ERROR = "page.screenshot: Protocol error (Page.captureScreenshot): Unable to capture screenshot";
let activeBrowser = null;
let closing = false;

const fail = (message, code) => {
  closing = true;
  process.stderr.write(`capture: ${message}\n`);
  const b = activeBrowser;
  activeBrowser = null;
  if (b && typeof b.close === "function") {
    Promise.race([b.close().catch(() => {}), new Promise((r) => setTimeout(r, 200))]).finally(() => {
      process.exit(code);
    });
    return;
  }
  process.exit(code);
};

async function loadChromium(entry) {
  const mod = await import(pathToFileURL(entry).href);
  const playwright = mod.chromium ? mod : mod.default;
  if (!playwright || !playwright.chromium) {
    throw new Error(`no chromium export in ${entry}`);
  }
  return playwright.chromium;
}

function writeFrame(png) {
  const header = Buffer.alloc(4);
  header.writeUInt32BE(png.length, 0);
  return new Promise((resolve, reject) => {
    process.stdout.write(Buffer.concat([header, png]), (error) => (error ? reject(error) : resolve()));
  });
}

async function capturePng(page, options) {
  try {
    return await page.screenshot(options);
  } catch (error) {
    const reason = error?.message?.split("\n", 1)[0];
    if (reason !== CAPTURE_SURFACE_ERROR || page.isClosed()) {
      throw error;
    }
    // Retry only the capture. A second seek would run the scene's frame callbacks twice.
    return page.screenshot(options);
  }
}

function withTimeout(promise, ms, label) {
  let timer = null;
  return Promise.race([
    promise.finally(() => {
      if (timer !== null) {
        clearTimeout(timer);
      }
    }),
    new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(`${label} timed out after ${ms} ms`)), ms);
    }),
  ]);
}

const [, , first, second, executable] = process.argv;
if (!first) {
  fail("usage: capture.mjs <config.json> | --probe <playwright entry> [chromium executable]", 2);
}

if (first === "--probe") {
  const probeWatchdog = setTimeout(() => fail("probe timed out", 3), 15_000);
  let browser = null;
  try {
    const chromium = await loadChromium(second);
    browser = await chromium.launch({
      headless: true, args: CHROMIUM_ARGS, timeout: 15_000,
      ...(executable ? { executablePath: executable } : {}),
    });
    activeBrowser = browser;
    browser.on("disconnected", () => {
      if (!closing) {
        fail("Chromium disconnected during probe", 4);
      }
    });
    const context = await browser.newContext({
      viewport: { width: 16, height: 16 },
      deviceScaleFactor: 1,
      serviceWorkers: "block",
      acceptDownloads: false,
    });
    context.setDefaultTimeout(10_000);
    context.setDefaultNavigationTimeout(10_000);
    const page = await withTimeout(context.newPage(), 10_000, "probe newPage");
    page.on("crash", () => {
      if (!closing) {
        fail("Chromium page crashed during probe", 4);
      }
    });
    await page.setContent("<!doctype html><p>ok</p>", { waitUntil: "load", timeout: 10_000 });
    await capturePng(page, { type: "png", scale: "css" });
  } catch (error) {
    closing = true;
    clearTimeout(probeWatchdog);
    activeBrowser = null;
    if (browser) {
      await browser.close().catch(() => {});
    }
    fail(error?.message || String(error), 1);
  }
  closing = true;
  clearTimeout(probeWatchdog);
  activeBrowser = null;
  await browser.close().catch(() => {});
  process.stdout.write("ok\n");
  process.exit(0);
}

const cfg = JSON.parse(fs.readFileSync(first, "utf8"));
const startFrame = cfg.still ? 0 : (cfg.startFrame ?? 0);
const frameCount = cfg.still ? 1 : (cfg.frameCount ?? cfg.frames);
if (!Number.isInteger(startFrame) || startFrame < 0) {
  fail(`invalid startFrame: ${startFrame}`, 2);
}
if (!Number.isInteger(frameCount) || frameCount < 1) {
  fail(`invalid frameCount: ${frameCount}`, 2);
}
if (cfg.still) {
  // Playwright's synchronous exit handler kills its detached Chromium process group, including during launch.
  process.once("SIGTERM", () => process.exit(3));
}
const chromium = await loadChromium(cfg.playwright);
const watchdog = setTimeout(() => fail(`wall-clock limit ${cfg.timeoutMs} ms exceeded`, 3), cfg.timeoutMs + 1000);
let runError = null;
const launchArgs = [...CHROMIUM_ARGS];
if (cfg.workDir) {
  launchArgs.push(`--vs-work-dir=${cfg.workDir}`);
}
if (cfg.still) {
  launchArgs.push("--js-flags=--max-old-space-size=128");
}
const browser = await chromium.launch({
  headless: true,
  args: launchArgs,
  timeout: cfg.timeoutMs,
  handleSIGTERM: !cfg.still,
  ...(cfg.chromiumExecutable ? { executablePath: cfg.chromiumExecutable } : {}),
});
activeBrowser = browser;
browser.on("disconnected", () => {
  if (!closing) {
    fail("Chromium browser disconnected unexpectedly", 4);
  }
});

try {
  const context = await browser.newContext({
    viewport: { width: cfg.width, height: cfg.height },
    deviceScaleFactor: 1,
    colorScheme: "light",
    reducedMotion: "no-preference",
    serviceWorkers: "block",
    acceptDownloads: false,
  });
  context.setDefaultTimeout(cfg.timeoutMs);
  context.setDefaultNavigationTimeout(cfg.timeoutMs);
  context.on("page", (p) => {
    p.on("crash", () => {
      if (!closing) {
        fail("Chromium page crashed", 4);
      }
    });
  });

  if (!cfg.still) {
    await context.addInitScript({ content: cfg.initScript });
  }
  // Sandbox: the scene is inlined, so only data: URLs may load; blob:, file:, http(s): and ws(s): are aborted.
  await context.route("**/*", (route) => {
    const url = route.request().url();
    if (url.startsWith("data:")) {
      return route.continue();
    }
    return route.abort("blockedbyclient");
  });
  if (typeof context.routeWebSocket === "function") {
    await context.routeWebSocket("**/*", (ws) => {
      ws.close({ code: 1008, reason: "Blocked by graphics sandbox" });
    });
  }

  const startupMs = Math.min(cfg.timeoutMs, 30_000);
  const page = await withTimeout(context.newPage(), startupMs, "Chromium newPage");
  page.on("crash", () => {
    if (!closing) {
      fail("Chromium page crashed", 4);
    }
  });
  page.on("dialog", (dialog) => {
    dialog.dismiss().catch(() => {});
  });

  let firstPageError = null;
  let consoleErrors = 0;
  page.on("pageerror", (error) => {
    const msg = (error?.message || String(error)).slice(0, 500);
    if (firstPageError === null) {
      firstPageError = msg;
    }
    process.stderr.write(`page error: ${msg}\n`);
  });
  page.on("console", (message) => {
    if (message.type() === "error" && consoleErrors < MAX_CONSOLE_ERRORS) {
      consoleErrors += 1;
      process.stderr.write(`console.error: ${message.text().slice(0, 500)}\n`);
    }
  });

  await page.setContent(cfg.html, { waitUntil: "load", timeout: cfg.timeoutMs });
  if (firstPageError !== null) {
    throw new Error(`uncaught page error: ${firstPageError}`);
  }
  if (cfg.transparent) {
    await page.addStyleTag({ content: "html,body{background:transparent !important}" });
  }
  await page.evaluate(() => document.fonts.ready.then(() => true));

  for (let offset = 0; offset < frameCount; offset += 1) {
    const frame = startFrame + offset;
    if (!cfg.still) {
      await page.evaluate((t) => window.__vsSeekFrame(t), frame / cfg.fps);
    }
    if (firstPageError !== null) {
      throw new Error(`uncaught page error: ${firstPageError}`);
    }
    const png = await capturePng(page, {
      type: "png",
      omitBackground: cfg.transparent,
      scale: "css",
      caret: "hide",
    });
    if (cfg.still) {
      if (png.length > cfg.still.maxBytes) {
        throw new Error(`PNG exceeds ${cfg.still.maxBytes} byte limit`);
      }
      await fs.promises.writeFile(cfg.still.path, png);
    } else {
      await writeFrame(png);
    }
  }
} catch (error) {
  runError = error;
} finally {
  closing = true;
  clearTimeout(watchdog);
  activeBrowser = null;
  await browser.close().catch(() => {});
}
if (runError !== null) {
  fail(runError?.message || String(runError), 1);
}
process.exit(0);
