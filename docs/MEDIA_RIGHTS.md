# Media rights and usage rules (VS-01-004)

Plain-language rules for what media may enter a `video_studio` render, who owns what, and what to do
when someone objects. Companion to `docs/P0_LICENSE_AUDIT.md` (license audit) and the provenance rules
in `docs/ARCHITECTURE.md` (timeline records sha256 + provenance for every asset).

## Which media sources are allowed

| Source | Status | What the license lets us do | What we must do |
|---|---|---|---|
| Procedural backgrounds | Allowed (default) | Original work we generated; we hold all rights | Keep generator config simple and documented |
| Pexels stock media | Allowed | Free for commercial use; no attribution required. You may **not** resell unmodified clips or imply Pexels or the creator endorses the product | Record creator name + source URL in the timeline; pass them through to the customer |
| Pixabay stock video (opt-in) | Allowed | Pixabay Content License: free for commercial use; no attribution required. You may **not** sell or distribute unaltered copies or imply endorsement; identifiable people, logos and artworks can carry third-party rights | Record creator name + page URL in the timeline; pass them through to the customer |
| AI images and clips (Replicate: FLUX.1 [schnell], Wan 2.2; fal.ai backup) | Allowed | Apache-2.0 model weights (LTX-Video on fal: OpenRAIL-M); outputs belong to the requester under the provider's terms | Record `replicate:<model>` / `fal:<model>` and the license in the timeline; prompts ask for no text, logos or watermarks |
| Generated narration audio | Allowed | Output of our own pipeline; speech audio is ours (eSpeak/Kokoro licenses don't restrict output; see license audit) | Store text used and voice config as provenance |
| DejaVu Sans Bold font | Allowed | Bitstream Vera + public-domain changes; redistributable and embeddable | Ship `assets/fonts/DejaVu-LICENSE.txt` with the app (it is) |
| Whisper / faster-whisper weights | Allowed | MIT — commercial use fine (correction recorded in the license audit) | Keep pinned revisions in the audit table |
| FilmFusion 2024 effects library (transitions, overlays, SFX, music, LUTs, fonts) | Allowed (effects pack) | Owner attests commercial licenses, 2026-10-24 (`docs/licenses/FILMFUSION_2024_ASSETS.md`) | Use only through the effects pack; each asset has a manifest entry and each job records the ones it used in its timeline |

## Prohibited sources

Users may **not** upload or request:

- Third-party copyrighted video/music (YouTube rips, film/TV clips, commercial music).
- Content scraped without a license that permits redistribution and commercial use.
- Content presenting someone else's work as their own (plagiarism).
- Trademarks, logos, or personalities used to imply endorsement.
- Anything the destination platform's policies forbid (impersonation, medical misinformation, etc.).

We do not accept "royalty-free" claims at face value for user-supplied media. If a customer needs
licensed assets, they must clear the license and upload to their own storage; our pipeline only
consumes Pexels, Pixabay (when enabled), procedural sources, AI images/clips from the providers above and the owner-attested FilmFusion effects pack in this build, plus customer uploads (below).

**Uploaded videos (2026-10-24).** A customer may upload their own footage to be captioned
(`POST /v1/uploads`). By uploading, the customer asserts they own it or hold the rights to edit and publish
it; the prohibited-sources list above applies unchanged. The upload is recorded in the job timeline as
`provenance: {source: "upload", license: "customer-owned"}` with its sha256. We do not scan uploads for
copyrighted content; takedowns follow the process below, and the customer can delete the source at any time
(`DELETE /v1/uploads/{id}`, or by purging the job after download). Test assets used to verify this feature are
public-domain NASA clips listed in `docs/design/upload-captions/README.md`; no media is committed to the repo.

## Provenance recording

Every visual and audio asset in the timeline carries, per asset:

- `sha256` of the exact file bytes,
- source (procedural / pexels / pixabay / tts / font),
- license identifier,
- author/creator name where the source provides one,
- source URL and, where relevant, the fetched revision.

`timeline.py` rejects assets not listed in the timeline, so nothing reaches the renderer without a
provenance record. This makes a finished `output.mp4` auditable: for any frame we can answer
"which asset, from where, under what terms."

## Customer rights and limits

- Customers own their **topics/scripts and the rendered output** produced from them, subject to the
  licenses of the assets that went in (e.g., a Pexels clip stays under the Pexels license inside the render).
- Customers may publish renders on platforms that allow commercial content.
- Customers may **not** resell unmodified stock clips standalone — the Pexels license forbids that,
  and we surface creator + URL so downstream reviewers can check.

## Takedown / objection process

1. **Report.** A rights-holder (or platform) emails the operator with: the job's public URL or signed
   token, the asset URL, and the claimed grounds (copyright, trademark, personality rights, or a
   Pexels-license violation such as implied endorsement).
2. **Verify.** Operator looks up the job, pulls the timeline, and checks the asset's provenance
   record. If provenance is missing or the claim is plausible, the job's download links are revoked
   (stop issuing tokens for that job) within 24 hours.
3. **Fix upstream.** If the source asset is the problem (mislicensed upload on the provider), report
   it to the provider (Pexels has a content-report channel) and blocklist the URL so future renders
   don't fetch it.
4. **Restore or remove.** If the claim is refuted, document why and re-enable. If upheld, mark the
   job's media as not-for-distribution; the customer is responsible for deleting published copies.
5. **Record.** Keep the report, decision, and timeline snapshot for at least a year.

Operators should treat unclear calls as "pull first, litigate later" — rendering is cheap, disputes are not.

## Publishing

Publishing must go through **official platform APIs** (e.g., the YouTube/TikTok Data APIs with OAuth),
never scraping, headless-browser automation, or ToS-violating workarounds. This build does not publish
anything (see `tracker/status.json`), and any future publishing stage must:

- use official SDKs/APIs with per-tenant OAuth tokens stored hashed or in a secrets manager,
- pass the platform's commercial-use rules (music, content ID) — the platform is the arbiter,
- carry no implication that Pexels or any asset creator endorses the published video.

No automated "growth" actions (mass posting, engagement automation). Those violate platform terms and
put every tenant's access at risk.

## FilmFusion effects pack (added 2026-10-24)

Connor O'Dea attests that he holds commercial licenses for his 2024 FilmFusion effects library. The pack built
from it (`scripts/effects_pack.py`) is optional (`VS_EFFECTS_DIR`); with it, templates add transitions, film and
VHS textures, colour grades, caption fonts, SFX and a music bed. Provenance: every pack asset has an entry in
`src/video_studio/assets/effects-manifest.json` (license `attested-by-owner-2026-10-24`, original path, sha256),
and every job's `timeline.json` lists the effect assets it used. Asset files are never committed. Details and
the list of what is used: `docs/licenses/FILMFUSION_2024_ASSETS.md`.

### END ===
