import { notFound } from "next/navigation";
import { api, isJobId } from "@/lib/api";
import { getTemplates } from "@/lib/server";
import type { Job } from "@/lib/types";
import { JobDetail } from "../../../components/JobDetail";

export const dynamic = "force-dynamic";

export default async function JobPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  if (!isJobId(id)) notFound();
  const [res, templates] = await Promise.all([api(`/v1/jobs/${id}`), getTemplates()]);
  if (res.status === 404 || res.status === 422) notFound();
  if (!res.ok) throw new Error(`API error ${res.status}`);
  const job: Job = await res.json();
  return <JobDetail initial={job} template={templates.find((t) => t.id === (job.template ?? "bold"))} />;
}
