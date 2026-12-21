import Link from "next/link";
import {
  getAccount,
  getCaptionFonts,
  getCaptionStyles,
  getJobs,
  getTemplates,
  getVisuals,
  getVoices,
} from "@/lib/server";
import { CreateForm } from "../components/CreateForm";
import { CreateTabs } from "../components/CreateTabs";
import { Icon } from "../components/Icon";
import { RecentStrip } from "../components/LibraryGrid";
import { UploadForm } from "../components/UploadForm";
import { button, Notice } from "../components/ui";

export const dynamic = "force-dynamic";

export default async function CreatePage() {
  const [templates, jobs, styles, account, catalog, fonts, visuals] = await Promise.all([
    getTemplates(),
    getJobs(5),
    getCaptionStyles(),
    getAccount(),
    getVoices(),
    getCaptionFonts(),
    getVisuals(),
  ]);

  const active = jobs?.filter(({ status }) => status === "queued" || status === "running").length ?? 0;

  return (
    <div className="space-y-8 pb-10 sm:space-y-10">
      <header className="flex flex-wrap items-end justify-between studio-create-header gap-x-6 gap-y-4 rounded-2xl border border-line px-5 py-6 sm:px-7 sm:py-8">
        <div className="space-y-2">
          <h1 className="font-display text-[clamp(2rem,4vw,3rem)] leading-[1.05] font-semibold tracking-[-0.05em]">
            Video Studio
          </h1>
          <p className="max-w-prose text-sm leading-relaxed text-muted sm:text-base">
            Make a narrated short from a topic or add captions to your footage.
          </p>
        </div>
        <Link href="/library" className={`${button.secondary} bg-surface`}>
          <Icon name="library" className="size-4 text-muted" />
          Library
        </Link>
      </header>

      <section aria-label="Creation Workspace" className="min-w-0">
        <CreateTabs
          topic={
            <CreateForm
              initialTemplates={templates}
              voices={catalog.voices}
              voiceboxError={catalog.voiceboxError}
              captionStyles={styles}
              fonts={fonts}
              visuals={visuals}
            />
          }
          upload={<UploadForm styles={styles} account={account} />}
        />
      </section>

      <section aria-labelledby="recent-heading" className="rounded-xl border border-line bg-surface">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line px-4 py-3.5 sm:px-6">
          <h2 id="recent-heading" className="font-display text-base font-semibold tracking-tight text-ink">
            Recent jobs
          </h2>
          {active > 0 ? (
            <span className="inline-flex items-center gap-2 text-xs font-medium text-info">
              <span aria-hidden className="size-1.5 rounded-full bg-current" />
              {active} active
            </span>
          ) : null}
        </div>
        <div className="p-4 sm:p-6">
          {jobs === null ? (
            <Notice tone="warn" title="Your recent videos could not be loaded">
              Refresh the page to try again.
            </Notice>
          ) : jobs.length === 0 ? (
            <p className="rounded-lg border border-dashed border-line-strong px-4 py-7 text-center text-sm text-muted">
              No videos yet.
            </p>
          ) : (
            <RecentStrip initial={jobs} templates={templates} />
          )}
        </div>
      </section>
    </div>
  );
}
