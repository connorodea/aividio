import type { Metadata } from "next";
import { notFound, redirect } from "next/navigation";
import { cache } from "react";
import { api, apiUrl } from "@/lib/api";
import { Notice, PageHeader, card } from "@/app/components/ui";

type Props = { params: Promise<{ slug: string }> };
type Playback = {
  title: string;
  duration_formatted: string;
  privacy: "private" | "unlisted" | "public";
  publish_type: "video" | "audio";
  revision: string;
};

const load = cache(async (slug: string): Promise<Playback | null> => {
  if (!/^[a-f0-9]{32}$/.test(slug)) notFound();
  const shared = await fetch(apiUrl(`/v1/studio/shared/${slug}`), { cache: "no-store" }).catch(() => null);
  if (shared?.ok) {
    const revision = shared.headers.get("x-studio-playback-revision");
    return revision ? { ...(await shared.json()), revision } : null;
  }
  if (shared?.status !== 404) return null;
  const owned = await api(`/v1/descript/published_projects/${slug}`).catch(() => null);
  if (owned?.status === 401) redirect(`/login?publication=${slug}`);
  if (owned?.status === 404) notFound();
  if (!owned?.ok) return null;
  const revision = owned.headers.get("x-studio-playback-revision");
  if (!revision) return null;
  const { metadata, privacy, publish_type } = await owned.json();
  return { title: metadata.title, duration_formatted: metadata.duration_formatted, privacy, publish_type, revision };
});

export async function generateMetadata({ params }: Props): Promise<Metadata> {
  const page = await load((await params).slug);
  return { title: page?.title ?? "Publication", robots: { index: page?.privacy === "public", follow: false }, referrer: "no-referrer" };
}

export default async function PublishedPage({ params }: Props) {
  const { slug } = await params;
  const page = await load(slug);
  if (!page) return <Notice>Studio could not open this publication.</Notice>;
  const scope = page.privacy === "private" ? "" : "&shared=1";
  const src = `/published/${slug}/media?revision=${encodeURIComponent(page.revision)}${scope}`;
  const visibility = { private: "Private", unlisted: "Unlisted", public: "Public" }[page.privacy];
  return (
    <main className="mx-auto w-full max-w-4xl space-y-5 px-4 py-8 sm:px-6">
      <PageHeader title={page.title} />
      <div className={`${card} space-y-4 p-4 sm:p-6`}>
        {page.publish_type === "video"
          ? <video controls preload="metadata" className="w-full rounded-lg" src={src} aria-label={page.title}>
              <track kind="captions" src={`${src}&captions=1`} label="Captions" />
            </video>
          : <audio controls preload="metadata" className="w-full" src={src} aria-label={page.title} />}
        <p className="text-sm text-muted">{visibility} · {page.duration_formatted}</p>
      </div>
    </main>
  );
}
