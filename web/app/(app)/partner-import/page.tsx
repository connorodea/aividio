"use client";

import Link from "next/link";
import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { button, card, input, Notice, PageHeader } from "@/app/components/ui";
import { preview, redeem } from "./requests";

type LinkState = { nonce: string; name: string; drive_id: string; drive_name: string };

function watchLink(change: () => void) {
  window.addEventListener("hashchange", change);
  return () => window.removeEventListener("hashchange", change);
}

export default function PartnerImportPage() {
  const hash = useSyncExternalStore(watchLink, () => window.location.hash, () => null);
  return (
    <div className="mx-auto w-full max-w-xl space-y-6">
      <PageHeader title="Import project" />
      {hash === null ? <p role="status" className="text-sm text-muted">Opening import link…</p> :
        <ImportForm key={hash} hash={hash} />}
    </div>
  );
}

function ImportForm({ hash }: { hash: string }) {
  const mounted = useRef(false);
  const [source, setSource] = useState<LinkState | null>(null);
  const [error, setError] = useState("");
  const [login, setLogin] = useState("");
  const [folder, setFolder] = useState("/");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let current = true;
    mounted.current = true;
    const nonce = /^#partner_import=([A-Za-z0-9_-]{43})$/.exec(hash)?.[1];
    async function load() {
      if (!nonce) {
        setError("This import link is incomplete. Ask the sender for a new link.");
        return;
      }
      try {
        const result = await preview(nonce);
        if (!current || window.location.hash !== hash) return;
        if ("data" in result) setSource({ ...result.data, nonce });
        else {
          setError(result.error);
          if (result.login) setLogin(`/login${hash}`);
        }
      } catch {
        if (current && window.location.hash === hash) setError("Studio could not open the import. Reload this page to try again.");
      }
    }
    void load();
    return () => { current = false; mounted.current = false; };
  }, [hash]);

  async function confirm(event: React.FormEvent) {
    event.preventDefault();
    if (!source || busy || window.location.hash !== hash) return;
    setBusy(true);
    setError("");
    try {
      const result = await redeem(source.nonce, source.drive_id, folder);
      if (!mounted.current || window.location.hash !== hash) return;
      if ("data" in result) {
        // Replace the consumed capability so Back does not reopen it.
        window.location.replace(`/projects/${result.data.project_id}`);
      } else {
        setError(result.error);
        if (result.login) setLogin(`/login${window.location.hash}`);
      }
    } catch {
      if (mounted.current && window.location.hash === hash) setError("Studio could not confirm the import. Check your projects before retrying.");
    } finally {
      if (mounted.current && window.location.hash === hash) setBusy(false);
    }
  }

  return (
    <>
      {error && <Notice>{error}{login && <> <Link href={login} className="underline">Log in</Link></>}</Notice>}
      {!source && !error && <p role="status" className="text-sm text-muted">Opening import link…</p>}
      {source && (
        <form onSubmit={confirm} className={`${card} space-y-5 p-5 sm:p-6`}>
          <dl className="space-y-3">
            <div><dt className="text-sm text-muted">File</dt><dd className="break-words font-medium">{source.name}</dd></div>
            <div><dt className="text-sm text-muted">Workspace</dt><dd className="break-words font-medium">{source.drive_name}</dd></div>
          </dl>
          <div>
            <label htmlFor="folder" className="mb-2 block text-sm font-medium">Project folder</label>
            <input id="folder" className={input} maxLength={200} value={folder} onChange={(e) => setFolder(e.target.value)} />
          </div>
          <button className={button.primary} type="submit" disabled={busy}>{busy ? "Importing…" : "Import project"}</button>
        </form>
      )}
    </>
  );
}
