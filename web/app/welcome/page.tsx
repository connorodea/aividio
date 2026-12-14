import { cookies } from "next/headers";
import Link from "next/link";
import { KEY_COOKIE, SESSION_COOKIE, api } from "@/lib/api";
import { LogoMark } from "../components/Logo";
import { WelcomeClient } from "./WelcomeClient";

export const dynamic = "force-dynamic";
export const metadata = {
  title: "Welcome to AIVIDIO",
  description: "Your AIVIDIO workspace is active. Render your first 9:16 short in three quick steps.",
};

interface InitialAccount {
  email: string | null;
  plan: string;
  active: boolean;
}

async function loadInitialAccount(): Promise<InitialAccount | null> {
  const jar = await cookies();
  if (!jar.get(KEY_COOKIE)?.value && !jar.get(SESSION_COOKIE)?.value) return null;
  try {
    const res = await api("/v1/auth/me");
    if (!res.ok) return null;
    const data = (await res.json()) as { email?: string | null; plan?: string; active?: boolean };
    return {
      email: typeof data.email === "string" ? data.email : null,
      plan: typeof data.plan === "string" ? data.plan : "pro",
      active: data.active === true,
    };
  } catch {
    return null;
  }
}

export default async function WelcomePage({
  searchParams,
}: {
  searchParams: Promise<{ checkout_id?: string | string[] }>;
}) {
  const params = await searchParams;
  const rawCheckout = Array.isArray(params.checkout_id) ? params.checkout_id[0] : params.checkout_id;
  const checkoutId = typeof rawCheckout === "string" ? rawCheckout.trim() : "";
  const initialAccount = await loadInitialAccount();

  return (
    <div className="dark min-h-dvh bg-[#0b0c0e] text-[#f3f4f6]">
      <header className="border-b border-[#2a2e36] bg-[#0b0c0e]/90 backdrop-blur-md">
        <div className="mx-auto flex max-w-5xl items-center justify-between gap-4 px-4 py-3.5 sm:px-8">
          <Link
            href="/"
            className="flex items-center gap-2.5 rounded-lg font-display text-sm font-semibold tracking-tight text-white"
          >
            <LogoMark onDark className="size-7" />
            <span>AIVIDIO</span>
          </Link>
          <div className="flex items-center gap-3 text-sm">
            <Link href="/" className="text-[#adb2bd] hover:text-white">
              Skip to full studio →
            </Link>
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-5xl px-4 py-8 sm:px-8 sm:py-12">
        <WelcomeClient checkoutId={checkoutId} initialAccount={initialAccount} />
      </main>
    </div>
  );
}
