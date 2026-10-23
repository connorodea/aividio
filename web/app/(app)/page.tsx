import Link from "next/link";
import { getJobs, getTemplates } from "@/lib/server";
import { CreateForm } from "../components/CreateForm";
import { RecentStrip } from "../components/LibraryGrid";
import { Notice, PageHeader } from "../components/ui";

export const dynamic = "force-dynamic";

export default async function CreatePage() {
  const [templates, jobs] = await Promise.all([getTemplates(), getJobs(5)]);

  return (
    <div className="space-y-14">
      <div className="space-y-8">
        <PageHeader title="Make a video" description="From a topic to a narrated, captioned 9:16 video in about a minute." />
        <CreateForm initialTemplates={templates} />
      </div>

      <section aria-labelledby="recent-heading" className="space-y-5">
        <div className="flex items-end justify-between gap-4">
          <h2 id="recent-heading" className="font-display text-xl font-semibold tracking-[-0.01em]">
            Recent jobs
          </h2>
          {jobs && jobs.length > 0 ? (
            <Link href="/library" className="text-sm font-medium text-muted underline-offset-4 hover:text-ink hover:underline">
              Open library
            </Link>
          ) : null}
        </div>
        {jobs === null ? (
          <Notice tone="warn" title="Your recent videos could not be loaded">
            The API did not answer. Creating a video may still work; refresh the page in a moment.
          </Notice>
        ) : jobs.length === 0 ? (
          <p className="rounded-2xl border border-dashed border-line-strong px-6 py-10 text-center text-sm text-muted">
            Your videos will show up here as soon as you generate the first one.
          </p>
        ) : (
          <RecentStrip initial={jobs} templates={templates} />
        )}
      </section>
    </div>
  );
}
