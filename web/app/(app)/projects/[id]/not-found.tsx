import Link from "next/link";
import { EmptyState, button } from "@/app/components/ui";

export default function MissingProject() {
  return (
    <EmptyState icon="film" title="Project not found" action={<Link href="/library" className={button.secondary}>Open library</Link>}>
      Check the project link and the workspace you used to sign in.
    </EmptyState>
  );
}
