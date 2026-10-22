import { notFound } from "next/navigation";
import { api } from "@/lib/api";
import type { Job } from "@/lib/types";
import { JobDetail } from "../../components/JobDetail";

export const dynamic = "force-dynamic";

export default async function JobPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  const res = await api(`/v1/jobs/${id}`);
  if (res.status === 404) notFound();
  if (!res.ok) throw new Error(`API error ${res.status}`);
  const job: Job = await res.json();
  return <JobDetail initial={job} />;
}
