"use client";

import Link from "next/link";
import { projectFolderCursor } from "@/lib/projectFolderCursor";
import { projectAfterLogin } from "@/lib/projectLoginReturn";
import { useState } from "react";
import { AuthFrame } from "../components/AuthFrame";
import { Icon } from "../components/Icon";
import { button, input } from "../components/ui";

const HELP: Record<string, string> = {
  "API key not recognised": "Check that you pasted the whole key, with no spaces. Keys start with vs_.",
  "invalid API key": "That does not look like a key. It should be one line of letters, numbers, - and _.",
  "API unreachable": "The server did not answer. It may be restarting; try again in a minute.",
};

type Mode = "email" | "key" | "reset";

function resolvePostLoginDestination(active: boolean): string {
  if (!active) return "/pricing";
  const hash = window.location.hash;
  const params = new URLSearchParams(window.location.search);
  const publication = params.get("publication") ?? "";
  const asset = params.get("asset") ?? "";
  const folder = params.get("folder") ?? "";
  const projectFolder = params.get("projectFolder") ?? "";
  const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
  const cursor = projectFolderCursor(params.getAll("cursor"));
  const folderQuery = cursor ? `?${new URLSearchParams({ cursor })}` : "";
  return /^#partner_import=[A-Za-z0-9_-]{43}$/.test(hash)
    ? `/partner-import${hash}`
    : /^[a-f0-9]{32}$/.test(publication)
      ? `/published/${publication}`
      : params.has("project")
        ? (projectAfterLogin(params) ?? "/")
        : uuid.test(asset)
          ? `/library/${asset}`
          : uuid.test(folder)
            ? `/library/folders/${folder}`
            : uuid.test(projectFolder)
              ? `/project-folders/${projectFolder}${folderQuery}`
              : "/";
}

export default function LoginPage() {
  const [mode, setMode] = useState<Mode>("email");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [key, setKey] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [shown, setShown] = useState(false);

  async function submitEmail(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await fetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: email.trim(), password }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(typeof body.error === "string" ? body.error : "login failed");
        return;
      }
      window.location.assign(resolvePostLoginDestination(body.active !== false));
    } catch {
      setError("API unreachable");
    } finally {
      setBusy(false);
    }
  }

  async function submitKey(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await fetch("/api/auth", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ api_key: key.trim() }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(typeof body.error === "string" ? body.error : "login failed");
        return;
      }
      window.location.assign(resolvePostLoginDestination(body.active !== false));
    } catch {
      setError("API unreachable");
    } finally {
      setBusy(false);
    }
  }

  async function submitReset(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await fetch("/api/auth/password-reset", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: email.trim() }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(typeof body.error === "string" ? body.error : "could not request reset");
        return;
      }
      setNotice(
        typeof body.detail === "string"
          ? body.detail
          : "If an account exists for that email, a password reset link has been sent.",
      );
    } catch {
      setError("API unreachable");
    } finally {
      setBusy(false);
    }
  }

  return (
    <AuthFrame>
      <div className="w-full max-w-sm space-y-6">
        <div>
          <h1 className="font-display text-[28px] font-semibold leading-tight tracking-[-0.02em]">
            {mode === "reset" ? "Reset password" : "Sign in to Video Studio"}
          </h1>
          <p className="mt-2 text-[15px] text-muted">
            {mode === "email"
              ? "Sign in with your account email and password."
              : mode === "key"
                ? "Paste an API key for agent or CLI workspace access. It stays in this browser only."
                : "Enter your account email and we will send a password reset link."}
          </p>
        </div>

        <div role="tablist" aria-label="Sign-in method" className="grid grid-cols-2 gap-1 rounded-xl bg-sunken p-1">
          <button
            type="button"
            role="tab"
            aria-selected={mode !== "key"}
            onClick={() => {
              setMode("email");
              setError(null);
              setNotice(null);
            }}
            className={`h-9 rounded-lg text-sm font-medium transition-colors ${
              mode !== "key" ? "bg-surface text-ink shadow-xs" : "text-muted hover:text-ink"
            }`}
          >
            Email
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={mode === "key"}
            onClick={() => {
              setMode("key");
              setError(null);
              setNotice(null);
            }}
            className={`h-9 rounded-lg text-sm font-medium transition-colors ${
              mode === "key" ? "bg-surface text-ink shadow-xs" : "text-muted hover:text-ink"
            }`}
          >
            API key
          </button>
        </div>

        {mode === "email" ? (
          <form onSubmit={submitEmail} className="space-y-4">
            <div>
              <label htmlFor="login-email" className="block text-sm font-medium">
                Email
              </label>
              <input
                id="login-email"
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
              <div className="flex items-center justify-between">
                <label htmlFor="login-password" className="block text-sm font-medium">
                  Password
                </label>
                <button
                  type="button"
                  onClick={() => {
                    setMode("reset");
                    setError(null);
                    setNotice(null);
                  }}
                  className="text-xs font-medium text-muted underline underline-offset-4 hover:text-ink"
                >
                  Forgot password?
                </button>
              </div>
              <input
                id="login-password"
                type="password"
                autoComplete="current-password"
                required
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="••••••••"
                className={`${input} mt-2 h-11`}
              />
            </div>

            {error ? (
              <div id="login-error" role="alert" className="flex gap-3 rounded-xl bg-danger-soft px-4 py-3 text-sm text-danger">
                <Icon name="alert" className="mt-0.5 size-4 shrink-0" />
                <p className="font-semibold">{error}</p>
              </div>
            ) : null}

            <button type="submit" disabled={busy || !email.trim() || !password} className={`${button.primary} w-full`}>
              {busy ? "Signing in…" : "Sign in"}
            </button>
          </form>
        ) : mode === "reset" ? (
          <form onSubmit={submitReset} className="space-y-4">
            <div>
              <label htmlFor="reset-email" className="block text-sm font-medium">
                Email
              </label>
              <input
                id="reset-email"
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
            {error ? (
              <div role="alert" className="flex gap-3 rounded-xl bg-danger-soft px-4 py-3 text-sm text-danger">
                <Icon name="alert" className="mt-0.5 size-4 shrink-0" />
                <p className="font-semibold">{error}</p>
              </div>
            ) : null}
            {notice ? (
              <div role="status" className="flex gap-3 rounded-xl bg-success-soft px-4 py-3 text-sm text-success">
                <Icon name="check" className="mt-0.5 size-4 shrink-0" />
                <p>{notice}</p>
              </div>
            ) : null}
            <button type="submit" disabled={busy || !email.trim()} className={`${button.primary} w-full`}>
              {busy ? "Sending…" : "Send reset link"}
            </button>
            <button
              type="button"
              onClick={() => {
                setMode("email");
                setError(null);
                setNotice(null);
              }}
              className={`${button.ghost} w-full`}
            >
              Back to sign in
            </button>
          </form>
        ) : (
          <form onSubmit={submitKey} className="space-y-4">
            <div>
              <label htmlFor="api-key" className="block text-sm font-medium">
                API key
              </label>
              <div className="mt-2 flex items-center rounded-xl bg-surface ring-1 ring-line-strong focus-within:ring-2 focus-within:ring-ring">
                <input
                  id="api-key"
                  type={shown ? "text" : "password"}
                  autoComplete="off"
                  spellCheck={false}
                  required
                  autoFocus
                  value={key}
                  onChange={(e) => setKey(e.target.value)}
                  placeholder="vs_…"
                  aria-invalid={error ? true : undefined}
                  aria-describedby={error ? "login-error" : undefined}
                  className="h-12 min-w-0 flex-1 rounded-xl bg-transparent px-4 font-mono text-sm text-ink placeholder:text-faint outline-none focus-visible:outline-none"
                />
                <button
                  type="button"
                  onClick={() => setShown((s) => !s)}
                  aria-label={shown ? "Hide key" : "Show key"}
                  className="mr-1.5 inline-flex size-9 items-center justify-center rounded-lg text-muted hover:bg-sunken hover:text-ink"
                >
                  <Icon name={shown ? "eyeOff" : "eye"} className="size-[18px]" />
                </button>
              </div>
            </div>
            {error ? (
              <div id="login-error" role="alert" className="flex gap-3 rounded-xl bg-danger-soft px-4 py-3 text-sm text-danger">
                <Icon name="alert" className="mt-0.5 size-4 shrink-0" />
                <div>
                  <p className="font-semibold">{error}</p>
                  {HELP[error] ? <p className="mt-0.5 text-ink/80">{HELP[error]}</p> : null}
                </div>
              </div>
            ) : null}
            <button type="submit" disabled={busy || key.trim().length === 0} className={`${button.primary} w-full`}>
              {busy ? "Checking key…" : "Log in with API key"}
            </button>
          </form>
        )}

        <div className="flex flex-wrap items-center justify-between gap-2 text-sm text-muted">
          <span>
            New here?{" "}
            <Link href="/signup" className="font-medium text-ink underline underline-offset-4">
              Create an account
            </Link>
          </span>
          <Link href="/pricing" className="font-medium text-ink underline underline-offset-4">
            View plans
          </Link>
        </div>
      </div>
    </AuthFrame>
  );
}
