import Link from "next/link";
import { AuthFrame } from "../components/AuthFrame";
import { Icon } from "../components/Icon";
import { button } from "../components/ui";

export const metadata = { title: "API keys" };

export default function HelpPage() {
  return (
    <AuthFrame>
      <article className="w-full max-w-md space-y-6">
        <div>
          <h1 className="font-display text-[28px] font-semibold leading-tight tracking-[-0.02em]">How API keys work</h1>
          <p className="mt-2 text-[15px] text-muted">
            Every workspace has its own key. The key is your login for this dashboard, the CLI and the API.
          </p>
        </div>
        <ol className="space-y-4">
          {[
            ["Ask your admin", "The person who runs this Video Studio server creates workspaces and sends each one its key."],
            [
              "Running your own server?",
              "Create a workspace on the server with: video-studio create-tenant \"My team\". It prints the key once.",
            ],
            ["Paste it on the login page", "The key is stored as a secure cookie in this browser for 7 days."],
          ].map(([title, body], i) => (
            <li key={title} className="flex gap-4">
              <span className="grid size-7 shrink-0 place-items-center rounded-full bg-sunken text-sm font-semibold">{i + 1}</span>
              <div>
                <p className="font-semibold">{title}</p>
                <p className="mt-0.5 text-sm text-muted">{body}</p>
              </div>
            </li>
          ))}
        </ol>
        <div className="rounded-xl bg-sunken px-4 py-3 text-sm text-muted">
          Lost your key? Ask your admin for a new one. Keys cannot be shown again after they are created.
        </div>
        <Link href="/login" className={`${button.primary} w-full`}>
          <Icon name="key" className="size-4" />
          Back to log in
        </Link>
      </article>
    </AuthFrame>
  );
}
