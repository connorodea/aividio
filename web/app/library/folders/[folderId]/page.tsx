import Link from "next/link";
import { notFound, redirect } from "next/navigation";
import { PageHeader, card } from "@/app/components/ui";
import { api, isJobId } from "@/lib/api";

type Entry = { id: string; name: string };
type Folder = { path: string; folders: Entry[]; files: Entry[] };

export const dynamic = "force-dynamic";
export const metadata = { title: "Media library folder", robots: { index: false } };

export default async function LibraryFolderPage({ params }: { params: Promise<{ folderId: string }> }) {
  const { folderId } = await params;
  if (!isJobId(folderId)) notFound();
  const res = await api(`/v1/studio/drive-media/folders/${folderId}`);
  if (res.status === 401) redirect(`/login?folder=${folderId}`);
  if (res.status === 404) notFound();
  if (!res.ok) throw new Error("The media library folder could not be loaded.");
  const folder: Folder = await res.json();
  return (
    <main className="mx-auto max-w-3xl space-y-6 p-6 sm:p-10">
      <div className="break-words"><PageHeader title={folder.path} /></div>
      {folder.folders.length + folder.files.length === 0 && <p className="text-muted">This folder is empty.</p>}
      {[
        { label: "Folders", entries: folder.folders, base: "/library/folders" },
        { label: "Files", entries: folder.files, base: "/library" },
      ].map(({ label, entries, base }) => entries.length > 0 && (
        <section key={label} aria-label={label} className={`${card} p-5`}>
          <h2 className="font-display text-lg font-semibold">{label}</h2>
          <ul className="mt-2 divide-y divide-line">
            {entries.map(entry => (
              <li key={entry.id}>
                <Link href={`${base}/${entry.id}`} className="block break-words py-3 underline underline-offset-4">
                  {entry.name}
                </Link>
              </li>
            ))}
          </ul>
        </section>
      ))}
    </main>
  );
}
