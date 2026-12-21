import * as React from "react";

// Adapted from the local shadcn/ui new-york-v4 Card registry component.
export function SettingsCard({ className, ...props }: React.ComponentProps<"section">) {
  return (
    <section
      data-slot="card"
      className={[
        "flex flex-col gap-6 rounded-xl border border-line bg-surface py-6 text-ink shadow-sm",
        className,
      ]
        .filter(Boolean)
        .join(" ")}
      {...props}
    />
  );
}
