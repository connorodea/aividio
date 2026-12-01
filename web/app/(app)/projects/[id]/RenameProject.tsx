"use client";

import { useActionState } from "react";
import { button, input } from "@/app/components/ui";

export function RenameProject({
  name,
  action,
}: {
  name: string;
  action: (previous: string, data: FormData) => Promise<string>;
}) {
  const [message, submit, pending] = useActionState(action, "");
  return (
    <details className="border-t border-line pt-3">
      <summary className="w-fit cursor-pointer rounded py-1 text-sm font-medium">Rename project</summary>
      <form action={submit} className="mt-3 space-y-2">
        <label htmlFor="project-name" className="block text-sm font-medium">Project name</label>
        <div className="flex flex-wrap items-center gap-2">
          <input id="project-name" name="name" defaultValue={name} maxLength={200} required className={`${input} min-w-0 flex-1 basis-48`} />
          <button className={button.secondary} type="submit" disabled={pending}>{pending ? "Saving…" : "Save name"}</button>
        </div>
        <p role="status" className="text-sm text-muted">{message}</p>
      </form>
    </details>
  );
}
