import Link from "next/link";
import { getJobs, getTemplates } from "@/lib/server";
import { Icon } from "../../components/Icon";
import { LibraryGrid } from "../../components/LibraryGrid";
import { Notice, PageHeader, button } from "../../components/ui";

export const dynamic = "force-dynamic";
export const metadata = { title: "Library" };

export default async function LibraryPage() {
  const [jobs, templates] = await Promise.all([getJobs(50), getTemplates()]);
  return (
    <div className="space-y-8">
      <PageHeader
        title="Library"
        description="Every video you have made, newest first."
        actions={
          <Link href="/" className={button.primary}>
            <Icon name="create" className="size-[18px]" />
            New video
          </Link>
        }
      />
      {jobs === null ? (
        <Notice title="The library could not be loaded">
          The API did not answer. Refresh the page in a moment; your videos are not affected.
        </Notice>
      ) : (
        <LibraryGrid initial={jobs} templates={templates} />
      )}
    </div>
  );
}
