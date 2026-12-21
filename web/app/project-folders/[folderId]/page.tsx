import Link from "next/link";
import { projectFolderCursor } from "@/lib/projectFolderCursor";
import { notFound, redirect } from "next/navigation";
import { PageHeader, card } from "@/app/components/ui";
import { api, isJobId } from "@/lib/api";

type Entry = { id: string; name: string };
type Folder = Entry & {
  path: string;
  folders: (Entry & { path: string })[];
  projects: Entry[];
  next_cursor: string | null;
};
type Props = {
  params: Promise<{ folderId: string }>;
  searchParams: Promise<{ cursor?: string | string[] }>;
};

export const dynamic = "force-dynamic";
export const metadata = { title: "Project folder", robots: { index: false } };

export default async function ProjectFolderPage({ params, searchParams }: Props) {
  const [{ folderId }, { cursor }] = await Promise.all([params, searchParams]);
  if (!isJobId(folderId)) notFound();

  const path = `/project-folders/${folderId}`;
  const query = typeof cursor === "string" ? `?${new URLSearchParams({ cursor })}` : "";
  const res = await api(`/v1/studio/project-folders/${folderId}${query}`);
  if (res.status === 401) {
    const login = new URLSearchParams({ projectFolder: folderId });
    const continuation = projectFolderCursor(cursor);
    if (continuation) login.set("cursor", continuation);
    redirect(`/login?${login}`);
  }
  if (res.status === 404) notFound();
  const invalidCursor = cursor !== undefined && (res.status === 400 || res.status === 422);
  if (!res.ok && !invalidCursor) throw new Error("The project folder could not be loaded.");

  if (invalidCursor || Array.isArray(cursor)) {
    return (
      <main className="mx-auto max-w-3xl space-y-4 p-6 sm:p-10">
        <PageHeader title="Invalid folder page" />
        <Link href={path} className="underline underline-offset-4">Open the first page</Link>
      </main>
    );
  }

  const folder: Folder = await res.json();
  return (
    <main className="mx-auto max-w-3xl space-y-6 p-6 sm:p-10">
      <div className="break-words">
        <PageHeader title={folder.name} description={folder.path !== folder.name ? folder.path : undefined} />
      </div>
      {[
        { label: "Folders", entries: folder.folders, base: "/project-folders" },
        { label: "Projects", entries: folder.projects, base: "/projects" },
      ].map(({ label, entries, base }) => entries.length > 0 && (
        <section key={label} aria-label={label} className={`${card} p-5`}>
          <h2 className="font-display text-lg font-semibold">{label}</h2>
          <ul className="mt-2 divide-y divide-line">
            {entries.map(entry => (
              <li key={entry.id}>
                <Link href={`${base}/${entry.id}`} prefetch={false} className="block break-words py-3 underline underline-offset-4">
                  {entry.name}
                </Link>
              </li>
            ))}
          </ul>
        </section>
      ))}
      {!folder.folders.length && !folder.projects.length && (
        <p className="text-muted">{cursor ? "No more items." : "This folder is empty."}</p>
      )}
      {folder.next_cursor && (
        <Link href={`${path}?${new URLSearchParams({ cursor: folder.next_cursor })}`} prefetch={false} className="inline-flex py-2 underline underline-offset-4">
          Next page
        </Link>
      )}
    </main>
  );
}
