import Link from "next/link";
import { AuthFrame } from "../components/AuthFrame";
import { Icon } from "../components/Icon";
import { button } from "../components/ui";

export const metadata = {
  title: "Get AIVIDIO",
  description: "No account form before paying. Pick a plan on Polar for instant passwordless access.",
};

export default function SignupPage() {
  return (
    <AuthFrame>
      <div className="w-full max-w-sm space-y-6">
        <div>
          <h1 className="font-display text-[28px] font-semibold leading-tight tracking-[-0.02em]">
            No signup form required
          </h1>
          <p className="mt-2 text-[15px] text-muted">
            Skip passwords and onboarding forms. Pick your AIVIDIO plan on Polar checkout and land directly inside the
            studio the moment payment succeeds.
          </p>
        </div>

        <ul className="space-y-2.5 text-sm text-ink">
          <li className="flex items-center gap-2.5">
            <Icon name="check" className="size-4 text-success" />
            <span>One dark Polar checkout page — email + card only</span>
          </li>
          <li className="flex items-center gap-2.5">
            <Icon name="check" className="size-4 text-success" />
            <span>Instant workspace activation on /welcome</span>
          </li>
          <li className="flex items-center gap-2.5">
            <Icon name="check" className="size-4 text-success" />
            <span>Magic sign-in link emailed automatically for next time</span>
          </li>
        </ul>

        <div className="space-y-2.5">
          <Link href="/pricing" className={`${button.primary} w-full`}>
            Choose a plan &amp; get instant access →
          </Link>
          <Link href="/login" className={`${button.secondary} w-full`}>
            Already paid? Sign in with a magic link
          </Link>
        </div>
      </div>
    </AuthFrame>
  );
}
