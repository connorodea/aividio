import Link from "next/link";
import { parseMagicClipsList } from "@/lib/acceptance";
import { api, isJobId } from "@/lib/api";
import { ClipsList } from "../../components/ClipsList";
import { Icon } from "../../components/Icon";
import { EmptyState, Notice, PageHeader, button } from "../../components/ui";

export const dynamic = "force-dynamic";
export const metadata = { title: "Clips" };

export default async function ClipsPage({
  searchParams,
}: {
  searchParams: Promise<{ upload_id?: string; batch_id?: string }>;
}) {
  const { upload_id, batch_id } = await searchParams;

  const params = new URLSearchParams();
  let badFilter: string | null = null;
  if (upload_id) {
    if (isJobId(upload_id)) params.set("upload_id", upload_id);
    else badFilter = "Invalid upload filter.";
  }
  if (batch_id) {
    if (isJobId(batch_id)) params.set("batch_id", batch_id);
    else badFilter = "Invalid batch filter.";
  }

  const header = (
    <PageHeader
      title="Clips"
      description="Vertical shorts cut from your long videos, sorted highest score first."
      actions={
        upload_id || batch_id ? (
          <Link href="/clips" className={button.secondary}>
            All clips
          </Link>
        ) : (
          <Link href="/" className={button.primary}>
            <Icon name="create" className="size-[18px]" />
            New video
          </Link>
        )
      }
    />
  );

  if (badFilter) {
    return (
      <div className="space-y-8">
        {header}
        <Notice title="Invalid filter">{badFilter}</Notice>
      </div>
    );
  }

  const query = params.toString();
  const res = await api(`/v1/clips${query ? `?${query}` : ""}`).catch(() => null);

  if (!res) {
    return (
      <div className="space-y-8">
        {header}
        <Notice title="Clips are unavailable right now">
          Could not reach the clips API. Please refresh in a moment.
        </Notice>
      </div>
    );
  }

  if (res.status === 404) {
    return (
      <div className="space-y-8">
        {header}
        <EmptyState
          icon="film"
          title="No matching clips found"
          action={
            <Link href="/clips" className={button.secondary}>
              View all clips
            </Link>
          }
        >
          That upload or clip batch does not exist in this workspace.
        </EmptyState>
      </div>
    );
  }

  const parsed = res.ok ? parseMagicClipsList(await res.json().catch(() => null)) : null;
  if (!parsed) {
    return (
      <div className="space-y-8">
        {header}
        <Notice title="Clips are unavailable right now">
          The clips API returned an invalid response (status {res.status}). Please try again later.
        </Notice>
      </div>
    );
  }

  return (
    <div className="space-y-8">
      {header}
      <ClipsList initial={parsed.clips} />
    </div>
  );
}
