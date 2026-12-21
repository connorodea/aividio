import Link from "next/link";
import { AuthFrame } from "../../components/AuthFrame";
import { Icon } from "../../components/Icon";
import { button } from "../../components/ui";

export const metadata = { title: "Checkout cancelled" };

export default function BillingCancelPage() {
  return (
    <AuthFrame>
      <div className="w-full max-w-sm space-y-5">
        <div className="flex items-center gap-3">
          <span className="grid size-10 place-items-center rounded-xl bg-warn-soft text-warn">
            <Icon name="info" className="size-5" />
          </span>
          <h1 className="font-display text-2xl font-semibold tracking-tight">Checkout cancelled</h1>
        </div>
        <p className="text-[15px] text-muted">
          No charge was made. Your workspace remains in pending payment state until you complete a subscription.
        </p>
        <div className="flex flex-col gap-2">
          <Link href="/pricing" className={`${button.primary} w-full`}>
            Back to plans
          </Link>
          <Link href="/login" className={`${button.secondary} w-full`}>
            Sign in with another account
          </Link>
        </div>
      </div>
    </AuthFrame>
  );
}
