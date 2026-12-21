const CHECK_TIMEOUT_MS = 10_000;
const RETRY_DELAY_MS = 20_000;
const DOWN_THRESHOLD = 2;

async function checkOnce(url) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), CHECK_TIMEOUT_MS);
  try {
    const res = await fetch(url, {
      method: "GET",
      redirect: "follow",
      headers: { "User-Agent": "video-studio-uptime/1.0" },
      signal: controller.signal,
    });
    let body = null;
    let jsonError = null;
    try {
      body = await res.json();
    } catch (e) {
      jsonError = `non-JSON body: ${e.message}`;
    }
    const healthy = res.status === 200 && body && body.status === "ok";
    return {
      healthy,
      detail: healthy
        ? null
        : `status=${res.status}${body ? ` json_status=${JSON.stringify(body.status)}` : jsonError ? ` ${jsonError}` : ""}`,
    };
  } catch (e) {
    return { healthy: false, detail: `error: ${e.name === "AbortError" ? "timeout" : e.message}` };
  } finally {
    clearTimeout(timer);
  }
}

async function checkWithRetry(url) {
  const first = await checkOnce(url);
  if (first.healthy) return first;
  await new Promise((r) => setTimeout(r, RETRY_DELAY_MS));
  const second = await checkOnce(url);
  return second.healthy ? second : { healthy: false, detail: `${first.detail}; retry: ${second.detail}` };
}

async function getState(STATE) {
  const raw = await STATE.get("status");
  if (raw) return JSON.parse(raw);
  return null;
}

async function putState(STATE, state) {
  await STATE.put("status", JSON.stringify(state));
}

async function sendEmail(env, subject, body) {
  const res = await fetch("https://api.resend.com/emails", {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.RESEND_API_KEY}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      from: env.ALERT_FROM,
      to: env.ALERT_TO.split(",").map((s) => s.trim()).filter(Boolean),
      subject,
      text: body,
    }),
  });
  if (!res.ok) {
    console.error(`resend failed: ${res.status} ${await res.text()}`);
  }
}

function formatDuration(ms) {
  const mins = Math.round(ms / 60000);
  if (mins < 60) return `${mins}m`;
  const hours = Math.floor(mins / 60);
  return `${hours}h ${mins % 60}m`;
}

const HEARTBEAT_STALE_MS = 15 * 60 * 1000;

// Dead-man's switch for the server's own monitoring: Alertmanager posts its always-firing Watchdog alert to
// /heartbeat every 5 minutes. If those stop, Prometheus or Alertmanager (or the box) is down, so say so.
async function checkHeartbeat(env, now) {
  const last = await env.STATE.get("heartbeat");
  const raw = await env.STATE.get("heartbeat_state");
  const state = raw ? JSON.parse(raw) : { stale: false };
  if (!last) return; // never armed yet: nothing to compare against
  const age = now.getTime() - new Date(last).getTime();
  const stale = age > HEARTBEAT_STALE_MS;
  if (stale && !state.stale) {
    await sendEmail(env, "MONITORING SILENT: no Alertmanager heartbeat",
      `The server's monitoring stopped reporting.\nLast heartbeat: ${last} (${formatDuration(age)} ago).\n` +
      "Prometheus, Alertmanager or the whole server may be down; check: ssh HetznerVS 'docker ps'.\n");
  } else if (!stale && state.stale) {
    await sendEmail(env, "MONITORING RECOVERED: heartbeat is back", `Heartbeat received at ${last}.\n`);
  }
  if (stale !== state.stale) await env.STATE.put("heartbeat_state", JSON.stringify({ stale }));
}

export async function scheduled(event, env, ctx) {
  await checkHeartbeat(env, new Date());
  const result = await checkWithRetry(env.TARGET_URL);
  const now = new Date();
  const prev = await getState(env.STATE);
  // Consecutive failures carry over between cron runs; a healthy check resets them.
  let failures = prev ? prev.failures || 0 : 0;
  let since = prev ? prev.since : now.toISOString();

  if (!result.healthy) {
    failures += 1;
    let next;
    if (prev && prev.state === "down") {
      next = { state: "down", since: prev.since, failures };
    } else if (failures >= DOWN_THRESHOLD) {
      next = { state: "down", since: now.toISOString(), failures };
      await sendEmail(
        env,
        `DOWN: ${env.TARGET_URL}`,
        `Site is DOWN.\nTarget: ${env.TARGET_URL}\nDetail: ${result.detail}\nDetected at: ${now.toISOString()}\nPrevious up since: ${since}\n`
      );
    } else {
      next = { state: "up", since: prev ? prev.since : now.toISOString(), failures };
    }
    await putState(env.STATE, next);
    return;
  }

  failures = 0;
  if (prev && prev.state === "down") {
    const downtime = formatDuration(Date.now() - new Date(prev.since).getTime());
    await sendEmail(
      env,
      `RECOVERED: ${env.TARGET_URL}`,
      `Site is back UP.\nTarget: ${env.TARGET_URL}\nRecovered at: ${now.toISOString()}\nDowntime: ${downtime} (since ${prev.since})\n`
    );
    await putState(env.STATE, { state: "up", since: now.toISOString(), failures });
  } else if (!prev) {
    await putState(env.STATE, { state: "up", since: now.toISOString(), failures });
  } else {
    await putState(env.STATE, { state: "up", since: prev.since, failures });
  }
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (request.method === "POST" && url.pathname === "/heartbeat") {
      const auth = request.headers.get("Authorization") || "";
      if (!env.HEARTBEAT_TOKEN || auth !== `Bearer ${env.HEARTBEAT_TOKEN}`) {
        return new Response("Unauthorized\n", { status: 401 });
      }
      await env.STATE.put("heartbeat", new Date().toISOString());
      return new Response(null, { status: 204 });
    }
    if (request.method === "GET" && url.pathname === "/status") {
      const state = await getState(env.STATE);
      const heartbeat = await env.STATE.get("heartbeat");
      return new Response(
        JSON.stringify({ ...(state ?? { state: "unknown", since: null, failures: 0 }), heartbeat }),
        {
          status: 200,
          headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
        }
      );
    }
    return new Response("Not Found\n", { status: 404 });
  },
  scheduled,
};
