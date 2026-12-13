"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { AuthFrame } from "../components/AuthFrame";
import { Icon } from "../components/Icon";
import { button, input } from "../components/ui";

export default function SignupPage() {
  const router = useRouter();
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submittedNotice, setSubmittedNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const res = await fetch("/api/auth/signup", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          email: email.trim(),
          password,
          ...(name.trim() ? { name: name.trim() } : {}),
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(typeof body.error === "string" ? body.error : "signup failed");
        return;
      }
      if (body.authenticated === true) {
        router.push("/pricing");
        router.refresh();
        return;
      }
      setSubmittedNotice(
        typeof body.detail === "string"
          ? body.detail
          : "Check your email to verify your account, then sign in to choose your plan.",
      );
    } catch {
      setError("API unreachable");
    } finally {
      setBusy(false);
    }
  }

  if (submittedNotice) {
    return (
      <AuthFrame>
        <div className="w-full max-w-sm space-y-5">
          <div>
            <h1 className="font-display text-[28px] font-semibold leading-tight tracking-[-0.02em]">
              Check your email
            </h1>
            <p className="mt-2 text-[15px] text-muted">{submittedNotice}</p>
          </div>
          <Link href="/login" className={`${button.primary} inline-flex w-full justify-center`}>
            Continue to sign in
          </Link>
        </div>
      </AuthFrame>
    );
  }

  return (
    <AuthFrame>
      <form onSubmit={submit} className="w-full max-w-sm space-y-5">
        <div>
          <h1 className="font-display text-[28px] font-semibold leading-tight tracking-[-0.02em]">Create your account</h1>
          <p className="mt-2 text-[15px] text-muted">
            Sign up now, then choose a subscription plan to unlock the studio and CLI.
          </p>
        </div>

        <div>
          <label htmlFor="signup-name" className="block text-sm font-medium">
            Workspace name <span className="font-normal text-muted">(optional)</span>
          </label>
          <input
            id="signup-name"
            type="text"
            autoComplete="organization"
            maxLength={200}
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="Acme Video"
            className={`${input} mt-2 h-11`}
          />
        </div>

        <div>
          <label htmlFor="signup-email" className="block text-sm font-medium">
            Email
          </label>
          <input
            id="signup-email"
            type="email"
            autoComplete="email"
            required
            autoFocus
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            placeholder="you@company.com"
            className={`${input} mt-2 h-11`}
          />
        </div>

        <div>
          <label htmlFor="signup-password" className="block text-sm font-medium">
            Password
          </label>
          <input
            id="signup-password"
            type="password"
            autoComplete="new-password"
            required
            minLength={8}
            maxLength={128}
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            placeholder="At least 8 characters"
            className={`${input} mt-2 h-11`}
          />
        </div>

        {error ? (
          <div role="alert" className="flex gap-3 rounded-xl bg-danger-soft px-4 py-3 text-sm text-danger">
            <Icon name="alert" className="mt-0.5 size-4 shrink-0" />
            <p className="font-semibold">{error}</p>
          </div>
        ) : null}

        <button
          type="submit"
          disabled={busy || !email.trim() || password.length < 8}
          className={`${button.primary} w-full`}
        >
          {busy ? "Creating account…" : "Continue to plans"}
        </button>

        <p className="text-sm text-muted">
          Already have an account?{" "}
          <Link href="/login" className="font-medium text-ink underline underline-offset-4">
            Sign in
          </Link>
        </p>
      </form>
    </AuthFrame>
  );
}
