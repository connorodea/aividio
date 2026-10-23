const MEDIA_PATH = /^\/v1\/media\/([A-Za-z0-9_.-]+)$/;

/**
 * Rewrites signed media links that point at another origin to the dashboard's /api/media pass-through.
 * Links already on the dashboard's own origin (production behind nginx) are returned unchanged.
 */
export function localizeMediaLinks(files: Record<string, string>, publicOrigin: string): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [name, href] of Object.entries(files)) {
    let url: URL;
    try {
      url = new URL(href);
    } catch {
      out[name] = href;
      continue;
    }
    const m = MEDIA_PATH.exec(url.pathname);
    out[name] = url.origin !== publicOrigin && m ? `/api/media/${m[1]}` : href;
  }
  return out;
}
