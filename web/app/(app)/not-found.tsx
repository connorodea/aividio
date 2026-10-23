import Link from "next/link";
import { EmptyState, button } from "../components/ui";

export default function NotFound() {
  return (
    <EmptyState icon="film" title="Video not found" action={<Link href="/library" className={button.primary}>Open library</Link>}>
      It may belong to another workspace, or the link is wrong.
    </EmptyState>
  );
}
