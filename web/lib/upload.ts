/** Browser side of the resumable upload protocol (POST /v1/uploads, PATCH chunks at Upload-Offset, complete). */

export interface UploadInfo {
  id: string;
  status: "pending" | "completing" | "ready" | "rejected" | "deleted";
  received_bytes: number;
  size_bytes: number;
  chunk_size: number;
  max_bytes: number;
  max_duration_s: number;
  duration_ms: number | null;
  width: number | null;
  height: number | null;
  error: string | null;
}

export class UploadError extends Error {
  constructor(
    message: string,
    readonly status?: number,
  ) {
    super(message);
  }
}

function detail(body: unknown, status: number): string {
  if (body && typeof body === "object") {
    const b = body as Record<string, unknown>;
    if (typeof b.detail === "string") return b.detail;
    if (typeof b.error === "string") return b.error;
  }
  return `The server answered with error ${status}.`;
}

async function call(url: string, init?: RequestInit): Promise<UploadInfo> {
  const res = await fetch(url, init);
  const body = await res.json().catch(() => null);
  if (!res.ok) throw new UploadError(detail(body, res.status), res.status);
  return body as UploadInfo;
}

/** PATCH one chunk with XHR, which (unlike fetch) reports upload progress. Resolves with the server's offset. */
function sendChunk(
  id: string,
  offset: number,
  chunk: Blob,
  onBytes: (sent: number) => void,
  signal?: AbortSignal,
): Promise<number> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("PATCH", `/api/uploads/${id}`);
    xhr.setRequestHeader("Upload-Offset", String(offset));
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.upload.onprogress = (e) => onBytes(e.loaded);
    xhr.onerror = () => reject(new UploadError("network"));
    xhr.onabort = () => reject(new UploadError("cancelled", 0));
    xhr.onload = () => {
      let body: unknown = null;
      try {
        body = JSON.parse(xhr.responseText);
      } catch {
        // non-JSON error page
      }
      const expected = xhr.getResponseHeader("Upload-Offset");
      if (xhr.status === 409 && expected && /^\d+$/.test(expected)) return resolve(Number(expected));
      if (xhr.status >= 200 && xhr.status < 300) return resolve((body as UploadInfo).received_bytes);
      reject(new UploadError(detail(body, xhr.status), xhr.status));
    };
    signal?.addEventListener("abort", () => xhr.abort(), { once: true });
    xhr.send(chunk);
  });
}

/**
 * Upload `file` in chunks and return the checked upload. Network failures retry from the server's offset
 * (up to 5 times in a row), so a flaky connection resumes instead of starting over.
 */
export async function uploadFile(
  file: File,
  onProgress: (sent: number, total: number) => void,
  signal?: AbortSignal,
): Promise<UploadInfo> {
  const created = await call("/api/uploads", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ filename: file.name, size_bytes: file.size, content_type: file.type || null }),
  });
  let offset = 0;
  let failures = 0;
  while (offset < file.size) {
    if (signal?.aborted) throw new UploadError("cancelled", 0);
    const end = Math.min(file.size, offset + created.chunk_size);
    try {
      const base = offset;
      offset = await sendChunk(created.id, offset, file.slice(offset, end), (n) => onProgress(base + n, file.size), signal);
      failures = 0;
      onProgress(offset, file.size);
    } catch (err) {
      if (!(err instanceof UploadError) || err.message !== "network" || ++failures > 5) throw err;
      await new Promise((r) => setTimeout(r, Math.min(8000, 500 * 2 ** failures)));
      offset = (await call(`/api/uploads/${created.id}`)).received_bytes;
    }
  }
  return call(`/api/uploads/${created.id}/complete`, { method: "POST" });
}
