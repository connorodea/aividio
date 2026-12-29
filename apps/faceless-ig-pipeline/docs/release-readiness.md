# Offline release readiness — Faceless Instagram Engine

**Scope:** v0.3.1 plus the S05–S13 engineering checkpoints. This is a
**software verification record**, not production approval.

## Repeatable offline gate

From the repository root, in a virtual environment with dependencies installed:

```bash
python -m unittest discover -s tests -q
python scripts/verify_offline_release.py
```

The release script runs eight real CLI operations in an isolated temporary
directory: nine-layout demo rendering, offline doctor, a disabled worker tick,
status, validated backup, archive inspection, paused restore and an empty-data
report. Every demo image is decoded and checked as a 1080 × 1350 RGB JPEG.
A child-process Python socket guard is installed **and tested**, and provider
credentials are removed from the child environment. The script neither uses a
real account nor touches an existing `config.json` or `data/` directory.
See `verification-s13.json` for the executed evidence and limitations.

This gate does **not** prove that feeds and provider APIs are reachable, images
are accessible from Meta's infrastructure, captions are consistently verified
by real models, real accounts are eligible, or affiliate redirects convert.
Mocked unit tests and simulated WSGI responses cannot prove those conditions.

## Live commissioning requirements (not executed during this sprint)

1. Install and verify dependencies, Docker/image builds, persistent data volume,
   HTTPS origin, safe reverse proxy configuration, backup/restore and monitoring
   on the intended host. The provided Compose files have not been deployed.
2. Supply credentials only through the runtime secret environment. Bind each
   page ID to the intended Instagram professional account and exact username;
   run read-only diagnostics and verify permissions, login method, available
   quota and current Meta API version. Never rebind an existing ID to a
   different account.
3. Render an actual saved post, host its JPEG over public HTTPS and run
   `probe-media POST_ID`. The probe must see original bytes, content type
   and dimensions; a successful probe from the host still does not guarantee
   Meta can fetch the URL.
4. Keep both publication switches disabled until a responsible operator verifies
   actual remote eligibility, copy/source checks, publication grace handling,
   official API behavior and recovery from an uncertain write. **Do not retry
   ambiguous submissions blindly.**
5. For promotional content, configure only reviewed, approved, nonexpired offers
   with program-permitted redirects/sub-IDs, appropriate disclosures and tested
   destination allowlists. Do not treat the sample offer configuration as
   affiliate enrollment.
6. Start with explicit operational monitoring. Check worker heartbeat, failed
   generations, unknown publication states, public media failures and metrics
   coverage. Differentiate observed zeros from unrequested, stale or
   unavailable measurements. Do not infer sales, attribution or template
   winners without real data.

**Current go/no-go:** Offline gate only. Production publication remains **NO-GO**
until the live items above are independently commissioned. The daily
content-drafting automation is separate and remains draft-only. No sprint
step authorizes Instagram posts, deployment, purchases or outreach.
