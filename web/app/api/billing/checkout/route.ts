import { cookies } from "next/headers";
import { NextRequest, NextResponse } from "next/server";
import { KEY_COOKIE, SESSION_COOKIE, api, apiUrl, forwardedIpHeaders, verifySameOriginRequest } from "@/lib/api";

export const dynamic = "force-dynamic";

export async function POST(req: NextRequest): Promise<NextResponse> {
  const denied = verifySameOriginRequest(req, { requireJson: true });
  if (denied) return denied;

  const payload = await req.json().catch(() => null);
  const plan = typeof payload?.plan === "string" ? payload.plan : "pro";
  if (plan !== "pro" && plan !== "business") {
    return NextResponse.json({ error: "plan must be pro or business" }, { status: 422 });
  }
  const customerEmail =
    typeof payload?.customer_email === "string" && payload.customer_email.trim()
      ? payload.customer_email.trim()
      : undefined;

  const jar = await cookies();
  const signedIn = Boolean(jar.get(KEY_COOKIE)?.value || jar.get(SESSION_COOKIE)?.value);

  const upstream = signedIn
    ? await api("/v1/billing/checkout", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          plan,
          cancel_path: "/pricing",
        }),
      }).catch(() => null)
    : await fetch(apiUrl("/v1/billing/public-checkout"), {
        method: "POST",
        headers: { "Content-Type": "application/json", ...forwardedIpHeaders(req) },
        body: JSON.stringify({
          plan,
          ...(customerEmail ? { customer_email: customerEmail } : {}),
        }),
        cache: "no-store",
      }).catch(() => null);

  if (!upstream) return NextResponse.json({ error: "API unreachable" }, { status: 502 });
  const body = (await upstream.json().catch(() => ({}))) as Record<string, unknown>;
  if (!upstream.ok) {
    return NextResponse.json(
      { error: typeof body.detail === "string" ? body.detail : `checkout failed (${upstream.status})` },
      { status: upstream.status },
    );
  }
  return NextResponse.json(body);
}
