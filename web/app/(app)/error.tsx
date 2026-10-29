"use client";

import Link from "next/link";
import { Icon } from "../components/Icon";
import { button } from "../components/ui";

export default function AppError({ error, reset }: { error: Error & { digest?: string }; reset: () => void }) {
  return (
    <div role="alert" className="mx-auto flex max-w-md flex-col items-center py-20 text-center">
      <span className="grid size-12 place-items-center rounded-xl bg-danger-soft text-danger">
        <Icon name="alert" className="size-6" />
      </span>
      <h1 className="mt-4 font-display text-2xl font-semibold">This page did not load</h1>
      <p className="mt-2 text-sm text-muted">
        The dashboard could not get an answer from the API. Your videos are safe. Try again, or come back in a minute.
      </p>
      {error.digest ? <p className="mt-2 font-mono text-xs text-faint">Reference {error.digest}</p> : null}
      <div className="mt-6 flex gap-2">
        <button type="button" onClick={reset} className={button.primary}>
          <Icon name="refresh" className="size-4" />
          Try again
        </button>
        <Link href="/" className={button.secondary}>
          Go to Create
        </Link>
      </div>
    </div>
  );
}
