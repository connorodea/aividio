type Result<T> = { data: T } | { error: string; login?: boolean };
type Preview = { name: string; drive_id: string; drive_name: string };

async function post<T>(action: "preview" | "import", data: Record<string, string>): Promise<Result<T>> {
  const res = await fetch(`/api/partner-import/${action}`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
    credentials: "same-origin", cache: "no-store", redirect: "error",
  });
  if (res.ok) return { data: await res.json() as T };
  switch (res.status) {
    case 401: return { error: "Log in to open this import link.", login: true };
    case 404: return { error: "This import link has expired or has already been used." };
    case 400: return { error: "Check the folder name or ask the sender for a new link." };
    case 409: return { error: "Your workspace changed. Reload this page to confirm the destination." };
    case 429: return { error: "Your workspace has reached its import limit. Try again later." };
    default: return { error: "Studio could not open the import. Try again." };
  }
}

export function preview(nonce: string) {
  return post<Preview>("preview", { nonce });
}

export function redeem(nonce: string, driveId: string, folder: string) {
  return post<{ project_id: string }>("import", { nonce, drive_id: driveId, folder });
}
