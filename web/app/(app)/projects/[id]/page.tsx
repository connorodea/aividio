import { revalidatePath } from "next/cache";
import { notFound, redirect } from "next/navigation";
import { api, isJobId } from "@/lib/api";
import { formatClock } from "@/lib/format";
import { projectLoginReturn } from "@/lib/projectLoginReturn";
import { Notice, PageHeader, card } from "@/app/components/ui";
import { RenameProject } from "./RenameProject";

export const metadata = { title: "Project" };

type Project = {
  name: string;
  folder: string;
  edited_duration_ms: number | null;
  active_edits: number;
  status: "needs_transcript" | "ready";
};

async function Transcript({ path, status, login }: { path: string; status: Project["status"]; login: string }) {
  if (status === "ready") {
    const result = await api(`${path}/transcript?format=txt&edited=true`).catch(() => null);
    if (result?.status === 401) redirect(login);
    if (result?.status === 404) notFound();
    if (result?.ok) {
      const text = (await result.text()).trim();
      return text ? (
        <p className="max-w-prose whitespace-pre-wrap break-words leading-relaxed">{text}</p>
      ) : (
        <p className="text-sm text-muted">This composition has no spoken words.</p>
      );
    }
    if (result?.status !== 409) {
      return <Notice title="The transcript could not be loaded.">Reload the page to try again.</Notice>;
    }
  }
  return <p className="text-sm text-muted">This project has no transcript yet.</p>;
}

type ProjectPageProps = {
  params: Promise<{ id: string }>;
  searchParams: Promise<{ composition?: string | string[]; asset?: string | string[] }>;
};

export default async function ProjectPage({ params, searchParams }: ProjectPageProps) {
  const [{ id }, { composition, asset }] = await Promise.all([params, searchParams]);
  if (!isJobId(id)) notFound();
  const primary = id.toLowerCase();
  if (composition !== undefined) {
    if (typeof composition !== "string" || ![primary, primary.slice(0, 5)].includes(composition.toLowerCase())) {
      notFound();
    }
  }

  if (asset !== undefined && (typeof asset !== "string" || !isJobId(asset))) notFound();
  const query = new URLSearchParams();
  if (asset) query.set("asset", asset);
  if (typeof composition === "string") query.set("composition", composition);
  const loginParams = projectLoginReturn(id, query);
  const login = loginParams ? `/login?${loginParams}` : "/login";

  const path = `/v1/studio/projects/${id}`;
  const result = await api(path);
  if (result.status === 401) redirect(login);
  if (result.status === 404) notFound();
  if (!result.ok) throw new Error("The project could not be loaded.");
  const project: Project = await result.json();
  let selectedFile: string | undefined;
  if (asset !== undefined) {
    const detail = await api(`${path}/sources/${asset}`);
    if (detail.status === 401) redirect(login);
    if (detail.status === 404) notFound();
    if (!detail.ok) throw new Error("The source file could not be loaded.");
    selectedFile = (await detail.json()).name;
  }

  async function rename(_previous: string, data: FormData): Promise<string> {
    "use server";
    const value = data.get("name");
    const name = typeof value === "string" ? value.trim() : "";
    if (!name || name.length > 200) return "Enter a name between 1 and 200 characters.";
    const saved = await api(path, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    }).catch(() => null);
    if (saved?.status === 401) redirect(login);
    if (saved?.status === 404) notFound();
    if (!saved?.ok) return "The name could not be saved. Try again.";
    revalidatePath(`/projects/${id}`);
    return "Project renamed.";
  }

  return (
    <div className="mx-auto max-w-3xl space-y-6">
      <div className="break-words">
        <PageHeader title={project.name} />
      </div>
      {selectedFile && (
        <section aria-labelledby="selected-media-title" className={`${card} border-s-4 border-info p-5 sm:p-6`}>
          <h2 id="selected-media-title" className="font-display text-lg font-semibold">Selected media</h2>
          <p className="mt-2 break-words">{selectedFile}</p>
        </section>
      )}
      <section aria-labelledby="composition-title" className={`${card} space-y-4 p-5 sm:p-6`}>
        <h2 id="composition-title" className="font-display text-lg font-semibold">Primary composition</h2>
        <dl className="grid grid-cols-2 gap-4 text-sm sm:grid-cols-3">
          <div>
            <dt className="text-muted">Duration</dt>
            <dd className="mt-1 tabular">{project.edited_duration_ms === null ? "Unknown" : formatClock(project.edited_duration_ms)}</dd>
          </div>
          <div>
            <dt className="text-muted">Active edits</dt>
            <dd className="mt-1 tabular">{project.active_edits}</dd>
          </div>
          <div className="min-w-0">
            <dt className="text-muted">Folder</dt>
            <dd className="mt-1 break-words">{project.folder === "/" ? "Workspace root" : project.folder}</dd>
          </div>
        </dl>
        <RenameProject name={project.name} action={rename} />
      </section>
      <section aria-labelledby="transcript-title" className={`${card} space-y-4 p-5 sm:p-6`}>
        <h2 id="transcript-title" className="font-display text-lg font-semibold">Edited transcript</h2>
        <Transcript path={path} status={project.status} login={login} />
      </section>
    </div>
  );
}
