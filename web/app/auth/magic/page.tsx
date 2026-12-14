"use client";

import Link from "next/link";
import { Suspense, useEffect, useState } from "react";
import { useSearchParams } from "next/navigation";
import { AuthFrame } from "../../components/AuthFrame";
import { Icon } from "../../components/Icon";
import { button } from "../../components/ui";

function MagicVerifyInner() {
  const params = useSearchParams();
  const token = (params.get("token") ?? "").trim();
  const [state, setState] = useState<"verifying" | "error">(token ? "verifying" : "error");
  const [error, setError] = useState<string | null>(token ? null : "Sign-in token is missing.");

  useEffect(() => {
    if (!token) return;
    let cancelled = false;
    async function verify() {
      try {
        const res = await fetch("/api/auth/magic-link/verify", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ token }),
        });
        const body = (await res.json().catch(() => ({}))) as { active?: boolean; error?: string };
        if (!res.ok) {
          if (!cancelled) {
            setError(typeof body.error === "string" ? body.error : "This sign-in link is invalid or has expired.");
            setState("error");
          }
          return;
        }
        window.location.assign(body.active === false ? "/pricing" : "/");
      } catch {
        if (!cancelled) {
          setError("Could not reach AIVIDIO right now. Try again in a moment.");
          setState("error");
        }
      }
    }
    void verify();
    return () => {
      cancelled = true;
    };
  }, [token]);

  return (
    <div className="w-full max-w-sm space-y-5">
      <div className="flex items-center gap-3">
        <span
          className={`grid size-10 place-items-center rounded-xl ${
            state === "verifying" ? "bg-info-soft text-info" : "bg-danger-soft text-danger"
          }`}
        >
          <Icon name={state === "verifying" ? "check" : "alert"} className="size-5" />
        </span>
        <h1 className="font-display text-2xl font-semibold tracking-tight">
          {state === "verifying" ? "Signing you in…" : "Sign-in link expired"}
        </h1>
      </div>
      <p className="text-[15px] text-muted">
        {state === "verifying"
          ? "Verifying your one-time magic link and opening your AIVIDIO workspace."
          : error}
      </p>
      {state === "error" ? (
        <div className="flex flex-col gap-2">
          <Link href="/login" className={`${button.primary} w-full`}>
            Request a new magic link
          </Link>
          <Link href="/pricing" className={`${button.secondary} w-full`}>
            Back to pricing
          </Link>
        </div>
      ) : null}
    </div>
  );
}

export default function MagicLoginPage() {
  return (
    <AuthFrame>
      <Suspense fallback={<p className="text-sm text-muted">Signing you in…</p>}>
        <MagicVerifyInner />
      </Suspense>
    </AuthFrame>
  );
}
