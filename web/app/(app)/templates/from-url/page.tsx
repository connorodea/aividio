import { StyleFromUrlFlow } from "../../../components/StyleFromUrlFlow";
import { PageHeader } from "../../../components/ui";

export const dynamic = "force-dynamic";
export const metadata = { title: "Style from URL" };

export default function StyleFromUrlPage() {
  return (
    <div className="space-y-8">
      <PageHeader
        title="Style from URL"
        description="Paste a YouTube or video URL to analyze its pacing, captions, color palette, audio energy, and structure into an editable custom template."
      />
      <StyleFromUrlFlow />
    </div>
  );
}
