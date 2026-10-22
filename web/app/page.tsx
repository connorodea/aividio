import { api } from "@/lib/api";
import type { Job } from "@/lib/types";
import { CreateJobForm } from "./components/CreateJobForm";
import { JobsTable } from "./components/JobsTable";

export const dynamic = "force-dynamic";

export default async function HomePage() {
  const res = await api("/v1/jobs?limit=50");
  const jobs: Job[] = res.ok ? await res.json() : [];

  return (
    <section className="space-y-6">
      <h1 className="text-xl font-semibold">Jobs</h1>
      <div className="rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-800/50">
        <CreateJobForm />
      </div>
      <div className="rounded-lg border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-800/50">
        <JobsTable initial={jobs} />
      </div>
    </section>
  );
}
