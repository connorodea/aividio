import { cookies } from "next/headers";
import { maskKey } from "@/lib/format";
import { AppShell } from "../components/AppShell";

export default async function AppLayout({ children }: { children: React.ReactNode }) {
  const key = (await cookies()).get("vs_key")?.value ?? "";
  const hint = key ? `${key.slice(0, 3)}…${key.slice(-4)}` : maskKey("");
  return <AppShell keyHint={hint}>{children}</AppShell>;
}
