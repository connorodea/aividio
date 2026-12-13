import { cookies } from "next/headers";
import { KEY_COOKIE, SESSION_COOKIE } from "@/lib/api";
import { maskKey } from "@/lib/format";
import { AppShell } from "../components/AppShell";

export default async function AppLayout({ children }: { children: React.ReactNode }) {
  const jar = await cookies();
  const key = jar.get(KEY_COOKIE)?.value ?? "";
  const hasSession = Boolean(jar.get(SESSION_COOKIE)?.value);
  const hint = key ? `${key.slice(0, 3)}…${key.slice(-4)}` : hasSession ? "Signed in" : maskKey("");
  return <AppShell keyHint={hint}>{children}</AppShell>;
}
