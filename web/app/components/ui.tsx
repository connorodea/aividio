import type { ReactNode } from "react";
import { STATUS_LABEL, STATUS_STYLES, type JobStatus } from "@/lib/types";
import { Icon, type IconName } from "./Icon";

const BASE =
  "inline-flex items-center justify-center gap-2 rounded-lg font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-50 whitespace-nowrap";

export const button = {
  primary: `${BASE} h-11 px-5 text-[15px] bg-accent text-on-accent hover:bg-accent-hover shadow-[inset_0_-2px_0_rgb(0_0_0/0.12)]`,
  secondary: `${BASE} h-10 px-4 text-sm bg-surface text-ink ring-1 ring-line-strong hover:bg-raised`,
  ghost: `${BASE} h-10 px-3 text-sm text-muted hover:text-ink hover:bg-sunken`,
  danger: `${BASE} h-10 px-4 text-sm bg-danger text-white hover:opacity-90 dark:text-[#12141a]`,
  icon: `${BASE} size-10 text-muted hover:text-ink hover:bg-sunken`,
};

export const card = "rounded-2xl bg-surface ring-1 ring-line";

export const input =
  "w-full rounded-lg bg-surface px-3 py-2 text-sm text-ink ring-1 ring-line-strong placeholder:text-faint focus:outline-none focus-visible:ring-2 focus-visible:ring-ring";

export function StatusChip({ status, purged = false }: { status: JobStatus; purged?: boolean }) {
  const tone = purged ? "bg-sunken text-muted ring-line-strong" : STATUS_STYLES[status];
  return (
    <span className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-xs font-medium ring-1 ring-inset ${tone}`}>
      <span
        aria-hidden
        className={`size-1.5 rounded-full bg-current ${status === "running" && !purged ? "animate-pulse motion-reduce:animate-none" : ""}`}
      />
      {purged ? "Deleted" : STATUS_LABEL[status]}
    </span>
  );
}

export function PageHeader({ title, description, actions }: { title: string; description?: ReactNode; actions?: ReactNode }) {
  return (
    <div className="flex flex-wrap items-end justify-between gap-4">
      <div className="min-w-0">
        <h1 className="font-display text-[28px] font-semibold leading-tight tracking-[-0.02em] sm:text-[32px]">{title}</h1>
        {description ? <p className="mt-1.5 max-w-prose text-[15px] text-muted">{description}</p> : null}
      </div>
      {actions ? <div className="flex items-center gap-2">{actions}</div> : null}
    </div>
  );
}

export function Notice({
  tone = "danger",
  title,
  children,
  icon,
}: {
  tone?: "danger" | "warn" | "info" | "success";
  title?: string;
  children?: ReactNode;
  icon?: IconName;
}) {
  const tones = {
    danger: "bg-danger-soft text-danger",
    warn: "bg-warn-soft text-warn",
    info: "bg-info-soft text-info",
    success: "bg-success-soft text-success",
  } as const;
  const fallback: Record<typeof tone, IconName> = { danger: "alert", warn: "alert", info: "info", success: "check" };
  return (
    <div role={tone === "danger" ? "alert" : "status"} className={`flex gap-3 rounded-xl px-4 py-3 text-sm ${tones[tone]}`}>
      <Icon name={icon ?? fallback[tone]} className="mt-0.5 size-4 shrink-0" />
      <div className="min-w-0 space-y-1">
        {title ? <p className="font-semibold">{title}</p> : null}
        {children ? <div className="text-ink/80">{children}</div> : null}
      </div>
    </div>
  );
}

export function EmptyState({
  icon,
  title,
  children,
  action,
}: {
  icon: IconName;
  title: string;
  children?: ReactNode;
  action?: ReactNode;
}) {
  return (
    <div className={`${card} flex flex-col items-center px-6 py-14 text-center`}>
      <span className="grid size-12 place-items-center rounded-xl bg-sunken text-muted">
        <Icon name={icon} className="size-6" />
      </span>
      <h2 className="mt-4 text-lg font-semibold">{title}</h2>
      {children ? <p className="mt-1 max-w-sm text-sm text-muted">{children}</p> : null}
      {action ? <div className="mt-6">{action}</div> : null}
    </div>
  );
}

export function Skeleton({ className = "" }: { className?: string }) {
  return <div aria-hidden className={`skeleton rounded-lg ${className}`} />;
}
