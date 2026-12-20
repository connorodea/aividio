# Video agent upstream review

Status: investigation only. These projects are not integrated or approved for production.
The revisions below were identified on 2026-11-15; recheck them before reuse.

| Project | Revision | License and boundary | Candidate use |
| --- | --- | --- | --- |
| [Herk Edit Kit](https://github.com/nateherkai/herk-edit-kit) | `10511e5af86fc47756ea89803b397422e2d89284` | MIT, with separately licensed pipeline materials and excluded AIS brand assets. Audit each selected file and its dependencies. | Compare its review and editing workflow with Studio's transcript operations. |
| [OpenFilm](https://github.com/openfilm/openfilm) | `0bc08008d933af7d42ef73a53cae384e2f54e6eb` | MIT. Its Studio is a local editor, not a tenant-isolated hosted service. Audit third-party notices. | Evaluate an editable project interchange and browser editor. |
| [OpenMontage](https://github.com/OpenMontageInc/OpenMontage) | `fecb9a1e3cc23ef84de30b272059457a427f16f8` | AGPL-3.0. Do not import code or run as an integrated service until its obligations have been reviewed. | Compare workflow concepts with the existing production pipeline. |
| [HyperFrames](https://github.com/heygen-com/hyperframes) | `a07d4cf738c83eb113b4b2a640ca293ba4b0ce92` | Apache-2.0. Audit dependencies, templates, fonts and assets separately. Some optional services are paid. | Evaluate an optional HTML composition renderer. |

FilmFusion already has transcript-based deletion and movement, filler and silence removal,
and transcript export in `src/video_studio/studio/textedit.py` and `transcript.py`. Verify
their API, render and tenant isolation end to end before calling the overlapping tasks done.

Before adding an upstream renderer, define a typed, tenant-scoped project format and run
untrusted HTML and media in a separate sandbox with explicit network, filesystem, time,
memory and CPU limits. Record source and dependency versions, asset rights and render
provenance. A local editor or a successful demo does not establish those controls.
