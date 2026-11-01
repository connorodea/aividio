import { cookies } from "next/headers";
import Link from "next/link";
import { api, apiUrl } from "@/lib/api";
import { getVoiceboxConnection } from "@/lib/server";
import { ApiKeyField } from "../../components/ApiKeyField";
import { Icon } from "../../components/Icon";
import { ThemePicker } from "../../components/ThemePicker";
import { VoiceboxModes } from "../../components/VoiceboxModes";
import { PageHeader, button, card } from "../../components/ui";

export const dynamic = "force-dynamic";
export const metadata = { title: "Settings" };

async function json(url: string): Promise<Record<string, unknown> | null> {
  try {
    const res = await fetch(url, { cache: "no-store", signal: AbortSignal.timeout(4000) });
    const body = await res.json().catch(() => null);
    return typeof body === "object" && body !== null ? { ...body, _status: res.status } : { _status: res.status };
  } catch {
    return null;
  }
}

async function usage(): Promise<{ jobs: number; rendered: number } | null> {
  try {
    const res = await api("/v1/analytics?days=30");
    if (!res.ok) return null;
    const d = (await res.json()) as { jobs_total?: number; rendered_seconds?: number };
    return { jobs: d.jobs_total ?? 0, rendered: d.rendered_seconds ?? 0 };
  } catch {
    return null;
  }
}

function Dot({ ok }: { ok: boolean | null }) {
  return (
    <span
      aria-hidden
      className={`inline-block size-2 rounded-full ${ok === null ? "bg-faint" : ok ? "bg-success" : "bg-danger"}`}
    />
  );
}

function Section({ title, description, children }: { title: string; description: string; children: React.ReactNode }) {
  return (
    <section className={`${card} grid gap-5 p-5 sm:p-6 md:grid-cols-[240px_1fr] md:gap-8`}>
      <div>
        <h2 className="font-semibold">{title}</h2>
        <p className="mt-1 text-sm text-muted">{description}</p>
      </div>
      <div className="min-w-0">{children}</div>
    </section>
  );
}

export default async function SettingsPage() {
  const key = (await cookies()).get("vs_key")?.value ?? "";
  const [health, ready, use, voicebox] = await Promise.all([
    json(apiUrl("/health")),
    json(apiUrl("/ready")),
    usage(),
    getVoiceboxConnection(),
  ]);

  const healthy = health ? health.status === "ok" : false;
  const version = typeof health?.version === "string" ? health.version : null;
  const deps = ["database", "redis", "storage"].map((name) => ({
    name,
    ok: ready && typeof ready[name] === "string" ? ready[name] === "ok" : null,
  }));

  return (
    <div className="space-y-8">
      <PageHeader
        title="Settings"
        description="Your API key, connected services, the server you are connected to, and how the app looks."
      />

      <div className="space-y-4">
        <Section title="API key" description="This key signs you in here and works with the API and CLI. Keep it private.">
          <ApiKeyField apiKey={key} />
          <p className="mt-3 text-sm text-muted">
            To use it from a terminal, run <code className="rounded bg-sunken px-1.5 py-0.5 font-mono text-[13px]">video-studio login</code>{" "}
            and paste the key.{" "}
            <Link href="/help" className="font-medium text-ink underline underline-offset-4">
              How keys work
            </Link>
          </p>
        </Section>

        <Section title="Usage" description="Videos you started in the last 30 days.">
          {use ? (
            <div className="space-y-4">
              <div className="flex flex-wrap gap-8">
                <div>
                  <p className="tabular font-display text-3xl font-semibold">{use.jobs.toLocaleString()}</p>
                  <p className="text-sm text-muted">videos</p>
                </div>
                <div>
                  <p className="tabular font-display text-3xl font-semibold">{(use.rendered / 60).toFixed(1)}</p>
                  <p className="text-sm text-muted">minutes rendered</p>
                </div>
              </div>
              <p className="text-sm text-muted">
                Your plan&apos;s monthly limit is not shared with the dashboard yet. When you reach it, new videos are refused
                with a clear message until the next billing month.
              </p>
              <Link href="/stats" className={button.secondary}>
                <Icon name="stats" className="size-4" />
                Open usage charts
              </Link>
            </div>
          ) : (
            <p className="text-sm text-muted">Usage could not be loaded right now.</p>
          )}
        </Section>

        <div id="integrations" className="scroll-mt-24 space-y-4">
          <h2 className="px-1 text-sm font-semibold uppercase tracking-wide text-muted">Integrations</h2>
          <Section
            title="Voicebox"
            description="Narrate videos with the voices on your own Voicebox: presets, clones and designed voices. Run it on this computer or on a server. We never host it; your voice samples stay with you."
          >
            <VoiceboxModes initial={voicebox} />
            <p className="mt-4 text-sm text-muted">
              <a
                href="https://github.com/jamiepine/voicebox"
                target="_blank"
                rel="noreferrer"
                className="font-medium text-ink underline underline-offset-4"
              >
                Get Voicebox
              </a>{" "}
              (free, open source). Setup guide: docs/VOICEBOX.md in the Video Studio repository.
            </p>
          </Section>
        </div>

        <Section title="Server" description="The Video Studio API this dashboard talks to.">
          <dl className="grid gap-x-8 gap-y-4 sm:grid-cols-2">
            <div>
              <dt className="text-sm text-muted">Status</dt>
              <dd className="mt-1 flex items-center gap-2 font-medium" data-testid="server-status">
                <Dot ok={health ? healthy : false} />
                {health ? (healthy ? "Online" : "Degraded") : "Unreachable"}
              </dd>
            </div>
            <div>
              <dt className="text-sm text-muted">API version</dt>
              <dd className="tabular mt-1 font-mono font-medium" data-testid="server-version">
                {version ?? "—"}
              </dd>
            </div>
            {deps.map((d) => (
              <div key={d.name}>
                <dt className="text-sm capitalize text-muted">{d.name}</dt>
                <dd className="mt-1 flex items-center gap-2 font-medium">
                  <Dot ok={d.ok} />
                  {d.ok === null ? "Unknown" : d.ok ? "Ready" : "Not ready"}
                </dd>
              </div>
            ))}
          </dl>
        </Section>

        <Section title="Appearance" description="Follow your system, or pick light or dark.">
          <ThemePicker />
        </Section>

        <Section title="Session" description="Log out removes the key from this browser only. The key itself stays valid.">
          <form action="/logout" method="post">
            <button type="submit" className={button.secondary}>
              <Icon name="logout" className="size-4" />
              Log out of this browser
            </button>
          </form>
        </Section>
      </div>
    </div>
  );
}
