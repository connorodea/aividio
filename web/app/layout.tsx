import type { Metadata } from "next";
import Link from "next/link";
import "./globals.css";

export const metadata: Metadata = { title: "Video Studio" };

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body className="min-h-screen antialiased">
        <header className="border-b border-slate-200 dark:border-slate-800">
          <nav className="mx-auto flex max-w-4xl items-center justify-between px-4 py-3">
            <Link href="/" className="text-lg font-semibold">
              Video Studio
            </Link>
            <div className="flex items-center gap-4">
            <Link href="/stats" className="text-sm underline underline-offset-4">
              Stats
            </Link>
            <form action="/logout" method="post">
              <button type="submit" className="text-sm underline underline-offset-4">
                Log out
              </button>
            </form>
            </div>
          </nav>
        </header>
        <main className="mx-auto max-w-4xl px-4 py-6">{children}</main>
      </body>
    </html>
  );
}
