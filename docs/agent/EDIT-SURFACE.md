# Agent edit surface

What the agent can create and edit, what it leaves to the user, and what the API itself cannot do yet. The ruling of
2026-10-31 says editing is first class and that a missing ability goes here, not into a claim. `tests/test_agent_surface.py`
reads the route table below: it fails if a route is missing or a tool does not exist.

## By subject

| Subject | The agent can | The API cannot yet |
|---|---|---|
| Script | write, store, change and delete a draft; narrate given text | |
| Scenes | choose template and transition when it starts a video | reorder scenes, replace or remake one scene after render (VS-08-004) |
| Captions | change words, timing and the look of all captions; style, font and icons at start; caption and cut an upload, including pause pace, bad-take removal, zoom style, hook template, aspect and B-roll | change one caption's look alone |
| Effects | turn the template's effects on or off at start | change effects on a finished video: make a new one |
| Voice | choose voice and speed, or narrate with an audio upload, at start | change the voice of a finished video: make a new one (the edit reuses the narration) |
| Visuals | choose AI or stock at start; read the cost of each; automatic or placed B-roll on uploads | swap visuals on a finished video (VS-08-004) |
| Saved defaults | pass a channel profile, preset or brand kit id to `create_job` | list or edit presets, channels or publications from chat |
| Exports | vertical, square, landscape; 9:16, 4:5, 1:1, 16:9 or original at upload caption start | 4:5 on generated jobs, 60 fps, GIF, VTT (VS-08-009) |
| Trim | cut pauses, filler words and bad takes of an upload at start | trim or split any finished video (VS-08-002, VS-08-005) |
| Upload-made videos | caption and cut once | edit or export them afterward: the API answers 409 |
| Studio projects | transcribe; edit by words (delete, keep, move, fillers, silences); undo; render, clip, clean the sound, say a phrase again, make an animated video from a topic | upload or import media, and export a timeline file: the user does these |

To restyle only, `edit_job` still needs one caption named, because `POST /v1/jobs/{id}/edits` requires one. The tool tells
the model to send that caption's present words.

## Routes

`/v1/agent/*` is the user's control of the agent and is never a tool, so the model cannot change its own grants or limits.

| Route | Tool | Why none |
|---|---|---|
| `POST /v1/jobs` | `create_job`, `caption_upload` | |
| `POST /v1/jobs/estimate` | none | read-only price and quota preview; people and agents use the CLI or MCP estimate before starting a job |
| `GET /v1/jobs` | `list_jobs` | |
| `GET /v1/jobs/{job_id}` | `get_job` | |
| `GET /v1/jobs/{job_id}/events` | none | clients stream progress; the agent reads status with get_job |
| `POST /v1/jobs/{job_id}/cancel` | `cancel_job` | |
| `POST /v1/jobs/{job_id}/edits` | `edit_job` | |
| `POST /v1/jobs/{job_id}/exports` | `export_job` | |
| `POST /v1/jobs/{job_id}/translations` | none | not yet: translation child jobs have no agent tool yet |
| `POST /v1/jobs/{job_id}/purge` | `purge_job` | |
| `GET /v1/jobs/{job_id}/files` | `list_job_files` | |
| `GET /v1/jobs/{job_id}/webhook` | none | webhook set-up stays with the user |
| `GET /v1/jobs/dead-letter` | none | operator dead-letter inspection; the user handles quarantined jobs |
| `GET /v1/jobs/dead-letter/{job_id}` | none | operator dead-letter inspection; the user handles quarantined jobs |
| `POST /v1/jobs/{job_id}/requeue` | none | requeuing quarantined jobs stays with the user or operator |
| `GET /v1/media/{token}` | none | a download link works for anyone who holds it |
| `POST /v1/scripts` | `write_script` | |
| `POST /v1/drafts` | `create_draft` | |
| `GET /v1/drafts` | `list_drafts` | |
| `GET /v1/drafts/{draft_id}` | `get_draft` | |
| `PATCH /v1/drafts/{draft_id}` | `update_draft` | |
| `DELETE /v1/drafts/{draft_id}` | `delete_draft` | |
| `POST /v1/drafts/{draft_id}/render` | `render_draft` | |
| `POST /v1/uploads` | none | only the user sends a file |
| `GET /v1/uploads` | `list_uploads` | |
| `GET /v1/uploads/{upload_id}` | `get_upload` | |
| `PATCH /v1/uploads/{upload_id}` | none | only the user sends a file |
| `POST /v1/uploads/{upload_id}/complete` | none | only the user sends a file |
| `DELETE /v1/uploads/{upload_id}` | `delete_upload` | |
| `GET /v1/caption-styles` | `list_caption_styles` | |
| `GET /v1/caption-styles/{style_id}/preview.png` | none | a picture; the model reads text |
| `POST /v1/caption-fonts` | none | only the user sends a file |
| `GET /v1/caption-fonts` | `list_caption_fonts` | |
| `GET /v1/caption-fonts/{font_id}` | none | `list_caption_fonts` returns the same fields |
| `DELETE /v1/caption-fonts/{font_id}` | `delete_caption_font` | |
| `GET /v1/templates` | `list_templates` | |
| `GET /v1/transitions` | `list_transitions` | |
| `GET /v1/visuals` | `list_visuals` | |
| `GET /v1/voices` | `list_voices` | |
| `GET /v1/voices/{voice_id}/preview` | none | audio; the model reads text |
| `POST /v1/batches` | none | not yet: the cost view links one job to one tool call, so a batch's money would not count as the agent's. `create_job` once per topic works, inside the per-run limit |
| `GET /v1/batches/{batch_id}` | `get_batch` | |
| `POST /v1/experiments` | none | not yet: same reason as batches |
| `POST /v1/experiments/{experiment_id}/observations` | none | not yet: these numbers steer later template advice, and a fooled model must not write them |
| `GET /v1/experiments/{experiment_id}` | `get_experiment` | |
| `GET /v1/recommendations` | `get_recommendation` | |
| `GET /v1/analytics` | `get_analytics` | |
| `GET /v1/account` | `get_account` | |
| `GET /v1/keys` | none | API keys are the tenant's credentials; key management stays with the user |
| `POST /v1/keys` | none | a secret must not reach the model |
| `POST /v1/keys/{key_id}/revoke` | none | API keys are the tenant's credentials; key management stays with the user |
| `POST /v1/keys/{key_id}/rotate` | none | a secret must not reach the model |
| `GET /v1/integrations/voicebox` | none | holds a private address; the user's set-up |
| `PUT /v1/integrations/voicebox` | none | makes the server call an address; the user's set-up |
| `DELETE /v1/integrations/voicebox` | none | the user's set-up |
| `POST /v1/integrations/voicebox/test` | none | makes the server call an address |
| `POST /v1/webhooks/secret` | none | a secret must not reach the model |
| `GET /v1/webhooks/secret` | none | webhook set-up stays with the user |
| `GET /v1/webhooks/config` | none | webhook set-up stays with the user |
| `PUT /v1/webhooks/config` | none | webhook set-up stays with the user |
| `POST /v1/billing/checkout` | none | money: the user's act |
| `POST /v1/billing/portal` | none | money: the user's act |
| `POST /v1/billing/webhook` | none | called by Stripe |
| `POST /v1/clips/suggest` | none | not yet: clip scoring has no agent tool yet |
| `POST /v1/research` | none | not yet: standalone web research is not exposed to the chat model |
| `POST /v1/assets` | none | only the user sends a file |
| `GET /v1/assets` | `list_broll_assets` | |
| `DELETE /v1/assets/{name}` | none | not yet: asset library deletion stays on the dashboard |
| `POST /v1/creative/elements` | none | publishing a revision records asset selections and license information supplied by the caller |
| `GET /v1/creative/elements` | `list_creative_elements` | |
| `GET /v1/creative/elements/{library_id}/{design_id}/{revision}` | `get_creative_element` | |
| `POST /v1/creative/elements/{library_id}/{design_id}/{revision}/resolve` | none | template authoring clients preview bindings through the API |
| `POST /v1/creative/renders` | `submit_creative_render` | |
| `POST /v1/creative/renders/estimate` | `estimate_creative_render` | |
| `POST /v1/creative/renders/benchmark` | none | operator/developer Chromium chunk-render benchmark exposed via `video-studio renders benchmark` |
| `POST /v1/creative/batches` | `submit_creative_batch` | |
| `GET /v1/creative/batches` | `list_creative_batches` | |
| `GET /v1/creative/batches/{batch_id}` | `get_creative_batch` | |
| `POST /v1/creative/batches/{batch_id}/cancel` | `cancel_creative_batch` | |
| `POST /v1/presets` | none | not yet: presets and brand kits are managed on the dashboard; `create_job` accepts their ids |
| `GET /v1/presets` | none | not yet: presets and brand kits are managed on the dashboard |
| `GET /v1/presets/{preset_id}` | none | not yet: presets and brand kits are managed on the dashboard |
| `PATCH /v1/presets/{preset_id}` | none | not yet: presets and brand kits are managed on the dashboard |
| `DELETE /v1/presets/{preset_id}` | none | not yet: presets and brand kits are managed on the dashboard |
| `POST /v1/channels` | none | channel set-up stays with the user; `create_job` accepts `channel_id` |
| `GET /v1/channels` | none | not yet: channel management stays on the dashboard |
| `GET /v1/channels/{profile_id}` | none | not yet: channel management stays on the dashboard |
| `PATCH /v1/channels/{profile_id}` | none | channel set-up stays with the user |
| `GET /v1/channels/{profile_id}/versions/{version}` | none | not yet: channel history stays on the dashboard |
| `PUT /v1/channels/{profile_id}/credential` | none | a credential must not pass through the model |
| `DELETE /v1/channels/{profile_id}/credential` | none | credential set-up stays with the user |
| `POST /v1/commissioning/runs` | none | not yet: commissioning starts from the dashboard or CLI until its approval gate has agent controls |
| `GET /v1/commissioning/commissions` | none | not yet: commission review stays with the user |
| `GET /v1/commissioning/commissions/{commission_id}` | none | not yet: commission review stays with the user |
| `POST /v1/commissioning/commissions/{commission_id}/decisions` | none | approving a concept is a human decision and must not run from the model |
| `POST /v1/commissioning/commissions/{commission_id}/revisions/{revision}/submit` | none | sends a reviewed revision for a human decision, so it stays with the user |
| `GET /v1/commissioning/commissions/{commission_id}/brief` | none | not yet: briefs are read on the dashboard |
| `POST /v1/commissioning/commissions/{commission_id}/dispatch` | none | starts paid production from an approved brief, so it stays with the user |
| `GET /v1/commissioning/receipts/{receipt_id}` | none | not yet: receipts are read on the dashboard |
| `POST /v1/publications` | none | publishing to outside platforms stays with the user |
| `GET /v1/publications` | none | not yet: publication queue stays on the dashboard |
| `GET /v1/publications/{pub_id}` | none | not yet: publication queue stays on the dashboard |
| `PATCH /v1/publications/{pub_id}` | none | publishing metadata stays with the user |
| `POST /v1/publications/{pub_id}/approve` | none | only a human approves a publication |
| `POST /v1/publications/{pub_id}/submit` | none | publishing to outside platforms stays with the user |
| `POST /v1/publications/{pub_id}/cancel` | none | publication control stays with the user |
| `POST /v1/publications/{pub_id}/reconcile` | none | operator reconciliation stays with the user |
| `POST /v1/publications/{pub_id}/resolve` | none | operator resolution stays with the user |
| `GET /v1/fish-agent/status` | none | voice phone-agent status is for the browser widget |
| `POST /v1/fish-agent/session` | none | live voice sessions are started by the user |
| `POST /v1/fish-agent/action` | none | called by the Fish voice session bridge |
| `POST /v1/fish-agent/webhooks/inbound` | none | called by Fish Audio |
| `POST /v1/fish-agent/webhooks/events` | none | called by Fish Audio |
| `POST /v1/descript/edit_in_descript/schema` | none | An approved partner issues a private link for a recipient to accept. |
| `POST /v1/descript/jobs/publish` | none | A workspace member chooses the access level and publishes a rendered cut. |
| `GET /v1/descript/published_projects/{publishedProjectSlug}` | none | A workspace member reads publication details and edited VTT. |
| `GET /v1/studio/shared/{slug}` | none | A visitor opens a public or unlisted cut by its share link. |
| `POST /v1/studio/projects/{project_id}/private-publications` | none | A workspace member publishes a chosen finished render. |
| `POST /v1/descript/jobs/agent` | none | Edit a private project or create a private, silent vertical title card from a quoted line or topic. The creation turn uses one bounded model design and a local render. |
| `GET /v1/descript/agent/models` | none | Clients use the catalog to select the configured editing model for a workspace. |
| `GET /v1/descript/status` | none | Compatibility clients use this route to identify the workspace associated with their key. |
| `GET /v1/descript/projects` | `list_projects` | |
| `GET /v1/descript/projects/{project_id}` | `get_project` | |
| `POST /v1/descript/export/transcript` | none | The caller downloads a formatted document. The agent reads words with its transcript tool. |
| `POST /v1/descript/jobs/import/project_media` | none | The caller chooses source URLs and can add originals to an existing upload-backed project. |
| `GET /v1/descript/search` | none | Client search returns links to the matching projects and files. The agent searches its own project list. |
| `GET /v1/descript/jobs` | `list_jobs` | |
| `GET /v1/descript/jobs/{job_id}` | `get_job` | |
| `DELETE /v1/descript/jobs/{job_id}` | `cancel_job` | |
| `POST /v1/studio/media` | none | only the user sends a file |
| `POST /v1/studio/media/import` | none | a link makes the server fetch from the network; only the user names one |
| `POST /v1/studio/projects` | none | a project is made from an upload the user sent, or from a finished video: the user picks which |
| `GET /v1/studio/projects` | `list_projects` | |
| `GET /v1/studio/folders` | none | a folder is where the user files a project; every project in the list shows its folder |
| `GET /v1/studio/project-folders/{folder_id}` | none | The owner opens a project folder and browses its direct members. |
| `POST /v1/descript/jobs/import/drive_media` | none | A key holder attests the rights to each submitted media file. |
| `GET /v1/studio/drive-media/imports/{job_id}/assets` | none | The owner retrieves the import manifest. |
| `GET /v1/studio/drive-media/folders/{folder_id}` | none | The owner opens a folder in the workspace media library. |
| `GET /v1/studio/drive-media/assets/{asset_id}` | none | The owner reads verified library metadata. |
| `GET /v1/studio/drive-media/assets/{asset_id}/content` | none | The owner downloads original media. |
| `GET /v1/studio/projects/{project_id}` | `get_project` | |
| `GET /v1/studio/projects/{project_id}/markers` | none | Reviewers read the source-anchored editorial notes. |
| `PUT /v1/studio/projects/{project_id}/markers` | none | Reviewers own the marker list and replace it using the current revision. |
| `GET /v1/studio/projects/{project_id}/sources/{asset_id}` | none | The dashboard opens the selected original file from a media search result. |
| `PATCH /v1/studio/projects/{project_id}` | none | renaming and moving are the user's filing |
| `DELETE /v1/studio/projects/{project_id}` | `delete_project` | |
| `PUT /v1/studio/projects/{project_id}/editing-workflow` | `start_editing_workflow` | |
| `GET /v1/studio/projects/{project_id}/editing-workflow` | `get_editing_workflow` | |
| `POST /v1/studio/projects/{project_id}/editing-workflow/stages` | `record_editing_stage` | |
| `POST /v1/studio/projects/{project_id}/editing-workflow/stages/{stage}/approve` | `request_editing_review` | |
| `GET /v1/studio/projects/{project_id}/editing-workflow/previews/{stage_hash}/{name}` | none | the user views the authenticated preview; the workflow tool returns its path |
| `GET /v1/studio/audio-effects` | `list_audio_effects` | |
| `POST /v1/studio/projects/{project_id}/transcribe` | `transcribe_project` | |
| `GET /v1/studio/projects/{project_id}/transcript` | `get_transcript` | |
| `POST /v1/studio/projects/{project_id}/edits` | `edit_transcript` | |
| `GET /v1/studio/projects/{project_id}/edits` | `list_edits` | |
| `POST /v1/studio/projects/{project_id}/edits/undo` | `undo_edit` | |
| `POST /v1/studio/projects/{project_id}/instructions` | none | it starts another agent conversation; the agent is already in one and has the edit tools |
| `POST /v1/studio/projects/{project_id}/compositions` | none | The user selects the original videos and their order for a new editable project. |
| `POST /v1/studio/projects/{project_id}/compositions/{composition_id}/render` | — | The API accepts a saved named composition ID for a private file export. The chat render tool selects the default cut. |
| `POST /v1/studio/projects/{project_id}/render` | `render_project` | |
| `POST /v1/studio/projects/{project_id}/clips` | `make_clips` | |
| `POST /v1/studio/projects/{project_id}/cleanup` | `clean_audio` | |
| `POST /v1/studio/projects/{project_id}/revoice` | `revoice_phrase` | |
| `GET /v1/studio/projects/{project_id}/timeline` | none | a timeline file is for a desktop editor; the user downloads it, and a render job also writes it |
| `POST /v1/studio/animations` | `make_animated_video` | |
| `GET /v1/studio/usage` | `get_studio_usage` | |
| `GET /v1/studio/capabilities` | `get_studio_capabilities` | |
| `GET /v1/graphql` | none | GraphQL wraps the same handlers; the agent calls the named tools directly |
| `POST /v1/graphql` | none | GraphQL wraps the same handlers and `/v1/agent/*`; the agent calls the named tools directly |
| `GET /v1/catalog/models` | none | not yet: the style gallery is browsed by people; the agent picks models itself |
| `GET /v1/catalog/types` | none | not yet: the style gallery is browsed by people; the agent picks video types itself |
| `GET /v1/catalog/types/{id}` | none | not yet: the style gallery is browsed by people; the agent picks video types itself |
| `POST /v1/catalog/types/{id}/make-like` | none | not yet: make-like writes a prompt for a person to send to the agent |
| `GET /v1/tools` | none | Single-purpose media tools are exposed via the CLI and MCP (`tools_list`), outside the conversational agent's tool set. |
| `GET /v1/tools/{name}` | none | Single-purpose media tool schemas are inspected via the CLI and MCP (`tools_list`). |
| `POST /v1/tools/{name}/runs` | none | Single-purpose media tool runs are invoked via the CLI and MCP (`tools_run`), which enforce external consent/rights attestations. |
| `GET /v1/tools/runs/{job_id}/files/{filename}` | none | Binary media file download; callers fetch outputs via signed job file links. |
| `GET /v1/model3d/status` | none | 3D engine availability probe is exposed via the CLI and MCP (`model3d_status`). |
| `POST /v1/model3d/eval` | none | Sculta-Pipe 3D modeling is invoked via the CLI and MCP (`model3d_eval`). |
| `POST /v1/model3d/shot` | none | Three.js 3D camera shot rendering is invoked via the CLI and MCP (`model3d_shot`). |
| `POST /v1/style-bibles` | none | Style bibles are managed via the CLI and MCP (`create_style_bible`). |
| `GET /v1/style-bibles` | none | Style bibles are listed via the CLI and MCP (`list_style_bibles`). |
| `GET /v1/style-bibles/active` | none | Active style bible lookup is exposed via the CLI and MCP (`get_style_bible`). |
| `GET /v1/style-bibles/{bible_ref}` | none | Style bible inspection is exposed via the CLI and MCP (`get_style_bible`). |
| `PATCH /v1/style-bibles/{bible_ref}` | none | Style bible edits are managed via the CLI and MCP (`edit_style_bible`). |
| `POST /v1/style-bibles/{bible_ref}/use` | none | Style bible activation is managed via the CLI and MCP (`use_style_bible`). |
| `DELETE /v1/style-bibles/{bible_ref}` | none | Destructive style bible deletion stays on the CLI and HTTP API. |
| `GET /v1/films/styles` | none | Film animation style catalog is browsed via the CLI and MCP (`list_film_styles`). |
| `POST /v1/films/style-test` | none | Side-by-side film style tests are launched via the CLI and MCP (`run_film_style_test`). |
| `POST /v1/films/ideas` | none | Film idea generation is driven via the CLI and MCP (`generate_film_ideas`). |
| `GET /v1/films` | none | Film manifest listing is exposed via the CLI and HTTP API. |
| `POST /v1/films/plan` | none | Approval-gated film planning is driven via the CLI and MCP (`plan_film`). |
| `GET /v1/films/{film_id}` | none | Film manifest inspection is exposed via the CLI and MCP (`get_film`). |
| `POST /v1/films/{film_id}/approve` | none | Human-in-the-loop film plan approval is driven via the CLI and MCP (`approve_film`). |
| `POST /v1/films/{film_id}/revise` | none | Film scene-plan revision is driven via the CLI and MCP (`revise_film`). |
| `POST /v1/films/{film_id}/render` | none | Approved film rendering is driven via the CLI and MCP (`render_film`). |
| `POST /v1/films/{film_id}/fix` | none | Film fix iterations are driven via the CLI and MCP (`fix_film`). |
| `POST /v1/films/{film_id}/export` | none | Final film mastering export is driven via the CLI and MCP (`export_film`). |
| `POST /v1/films/{film_id}/thumbnails` | none | Film thumbnail generation is driven via the CLI and MCP (`generate_film_thumbnails`). |
| `POST /v1/films/{film_id}/titles` | none | Film title generation is driven via the CLI and MCP (`generate_film_titles`). |
| `POST /v1/films/shots/preview` | none | Shot reference-frame previews are driven via the CLI and MCP (`preview_shot_frame`). |
| `GET /v1/films/shots/{gate_id}` | none | Shot gate inspection is exposed via the CLI and HTTP API. |
| `GET /v1/films/shots/{gate_id}/frame` | none | Binary PNG preview download for human or client inspection. |
| `POST /v1/films/shots/{gate_id}/approve` | none | Shot reference-frame approval is driven via the CLI and MCP (`approve_shot_frame`). |
| `POST /v1/films/shots/{gate_id}/reject` | none | Shot reference-frame rejection is driven via the CLI and HTTP API. |
| `POST /v1/films/shots/{gate_id}/render` | none | Approved shot rendering is driven via the CLI and MCP (`render_shot_from_gate`). |
| `GET /v1/localize/languages` | none | Localization language catalog is exposed via the CLI and MCP (`list_localize_languages`). |
| `GET /v1/glossaries` | none | Glossary reads are exposed via the CLI and MCP (`get_glossary`). |
| `PUT /v1/glossaries` | none | Full glossary replacement stays on the CLI and HTTP API. |
| `POST /v1/glossaries/terms` | none | Glossary term upserts are exposed via the CLI and MCP (`upsert_glossary_terms`). |
| `DELETE /v1/glossaries/terms/{src}` | none | Glossary term deletion is exposed via the CLI and MCP (`delete_glossary_term`). |
| `POST /v1/subtitles/validate` | none | Raw subtitle validation is exposed via the CLI and MCP (`validate_subtitles`). |
| `POST /v1/jobs/{job_id}/subtitles/validate` | none | Job subtitle validation is exposed via the CLI and MCP (`validate_subtitles`). |
| `GET /v1/jobs/{job_id}/subtitles` | none | Job subtitle export is exposed via the CLI and MCP (`export_subtitles`). |
| `POST /v1/jobs/{job_id}/subtitles/optimize` | none | Job subtitle optimization is exposed via the CLI and MCP (`optimize_subtitles`). |
| `POST /v1/jobs/{job_id}/dub` | none | Video dubbing (and speaker voice-match consent attestation) is invoked via the CLI and MCP (`dub_job`). |
| `GET /v1/schemas/render-spec/1` | none | Published JSON Schema for declarative render specs is fetched via the CLI (`renders schema`) and HTTP API. |
| `POST /v1/renders/validate` | none | Declarative render-spec validation is exposed via the CLI (`renders validate`) and MCP (`validate_render_spec`). |
| `POST /v1/renders/estimate` | none | Declarative render-spec quota/cost estimation is exposed via the CLI (`renders estimate`) and MCP (`estimate_render_spec`). |
| `POST /v1/renders` | none | Declarative timeline rendering is invoked via the CLI (`renders create`) and MCP (`create_render`). |
| `GET /v1/renders/{render_id}` | none | Render job status and signed download URLs are read via the CLI (`renders show`) and HTTP API. |
| `GET /v1/renders/{render_id}/frame` | none | Binary single-frame PNG preview is fetched via the CLI (`renders frame`) and HTTP API for inspection. |
| `GET /v1/budget/summary` | none | Provider budget reservation summary is an operator/CLI surface (`budget summary`), outside the chat edit tools. |
| `GET /v1/budget/reservations` | none | Listing persistent provider budget reservations is an operator/CLI surface (`budget list`). |
| `GET /v1/budget/reservations/{reservation_id}` | none | Inspecting a single provider budget reservation is an operator/CLI surface (`budget show`). |
| `POST /v1/budget/reservations/{reservation_id}/reconcile` | none | Reconciling uncertain provider spend requires explicit operator confirmation via the CLI (`budget reconcile`) or HTTP API. |
| `POST /v1/auth/signup` | none | Account creation is a self-serve human/CLI bootstrap action (`signup`), never called by an in-session chat agent. |
| `POST /v1/auth/verify-email` | none | Email verification consumes an out-of-band token delivered to the account owner (`auth verify-email`). |
| `POST /v1/auth/login` | none | Credential login and session/key issuance belong to the account owner (`login --email`), not the chat agent. |
| `POST /v1/auth/logout` | none | Session revocation belongs to the account owner (`logout`), not the chat agent. |
| `POST /v1/auth/password-reset/request` | none | Password reset requests belong to the account owner (`auth reset-request`), not the chat agent. |
| `POST /v1/auth/password-reset/confirm` | none | Password reset confirmation consumes a private out-of-band token (`auth reset-confirm`), not the chat agent. |
| `GET /v1/auth/me` | none | Account/session identity inspection is an auth/CLI surface (`auth me`), outside the chat edit tools. |
| `GET /v1/billing/plans` | none | Public subscription plan catalog is a billing/CLI surface (`billing plans`), outside the chat edit tools. |
| `GET /v1/billing/status` | none | Subscription entitlement status is a billing/CLI surface (`billing status`), outside the chat edit tools. |
| `GET /v1/account/spend` | none | Unified monthly USD spend and CPU quota breakdown is an account/CLI surface (`account spend`), outside the chat edit tools. |
| `POST /v1/ingest/transforms` | none | Media ingest transcodes (CFR proxy, WAV audio, thumbnail, contact sheet) are driven via the CLI (`ingest transform`) and MCP (`create_ingest_transform`). |
| `GET /v1/serve/assets` | none | Durable Serve asset listing is exposed via the CLI (`serve list`) and MCP (`list_serve_assets`). |
| `GET /v1/serve/assets/{asset_id}` | none | Durable Serve asset inspection is exposed via the CLI (`serve show`) and MCP (`get_serve_asset`). |
| `DELETE /v1/serve/assets/{asset_id}` | none | Deleting durable Serve assets is driven via the CLI (`serve delete`) and MCP (`delete_serve_asset`). |
| `GET /v1/serve/renders/{render_id}` | none | Inspecting durable Serve assets and delivery receipts for a render is exposed via the CLI (`serve render`) and MCP (`get_serve_render_assets`). |
| `GET /v1/serve/media/{token}` | none | A signed Serve media download link works for anyone who holds it. |
| `GET /v1/destinations` | none | Tenant delivery destination listing is exposed via the CLI (`destinations list`) and MCP (`list_destinations`). |
| `POST /v1/destinations` | none | Configuring encrypted external delivery destinations holds credentials and is driven via the CLI (`destinations create`) and MCP (`create_destination`). |
| `GET /v1/destinations/{destination_id}` | none | Tenant delivery destination inspection is exposed via the CLI (`destinations show`) and MCP (`get_destination`). |
| `PATCH /v1/destinations/{destination_id}` | none | Updating tenant delivery destinations and credentials stays on the CLI (`destinations update`) and HTTP API. |
| `DELETE /v1/destinations/{destination_id}` | none | Deleting tenant delivery destinations is driven via the CLI (`destinations delete`) and MCP (`delete_destination`). |
| `GET /v1/destinations/{destination_id}/deliveries` | none | Listing destination delivery receipts is exposed via the CLI (`destinations deliveries`) and MCP (`list_destination_deliveries`). |
| `GET /v1/destinations/deliveries/{delivery_id}` | none | Inspecting a destination delivery receipt stays on the CLI (`destinations delivery`) and HTTP API. |
| `POST /v1/destinations/deliveries/{delivery_id}/retry` | none | Retrying a destination delivery is driven via the CLI (`destinations retry`) and MCP (`retry_destination_delivery`). |
| `POST /v1/render-templates` | none | Creating parameterized RenderSpec merge templates is driven via the CLI (`render-templates create`) and MCP (`create_render_template`). |
| `GET /v1/render-templates` | none | Listing parameterized RenderSpec merge templates is exposed via the CLI (`render-templates list`) and MCP (`list_render_templates`). |
| `GET /v1/render-templates/{template_id}` | none | Inspecting one parameterized RenderSpec template is exposed via the CLI (`render-templates show`) and MCP (`get_render_template`). |
| `PATCH /v1/render-templates/{template_id}` | none | Updating a parameterized RenderSpec template is driven via the CLI (`render-templates update`) and MCP (`update_render_template`). |
| `DELETE /v1/render-templates/{template_id}` | none | Deleting a parameterized RenderSpec template is driven via the CLI (`render-templates delete`) and MCP (`delete_render_template`). |
| `POST /v1/render-templates/{template_id}/preview` | none | Dry-run merge preview and RenderSpec validation is driven via the CLI (`render-templates preview`) and MCP (`preview_render_template`). |
| `POST /v1/render-templates/{template_id}/render` | none | Stamping one deterministic render from a template is driven via the CLI (`render-templates render`) and MCP (`render_from_template`). |
| `POST /v1/render-templates/{template_id}/batch` | none | Stamping a JSON/CSV batch of renders from a template is driven via the CLI (`render-templates batch`) and MCP (`batch_render_from_template`). |
| `GET /v1/illustrated/styles` | none | Illustrated-explainer style profile and shot-vocabulary catalog is driven via the CLI (`illustrated styles`) and HTTP API. |
| `GET /v1/illustrated/styles/{style_id}` | none | Illustrated-explainer style profile inspection is driven via the CLI (`illustrated style`) and HTTP API. |
| `POST /v1/illustrated/plan` | none | Reference-profile beat planning for 16:9 illustrated explainers is driven via the CLI (`illustrated plan`) and HTTP API. |
| `POST /v1/illustrated/validate` | none | Pre-render plan checking (sentence coverage, cue words, shot length bounds, character lock) is driven via the CLI (`illustrated validate`). |
| `POST /v1/illustrated/character-check` | none | Structural SVG character-sheet lock and calibrated vision check are driven via the CLI (`illustrated character-check`). |
| `POST /v1/illustrated/contact-sheet` | none | Mid-frame contact sheet preview generation is driven via the CLI (`illustrated contact-sheet`) before full render. |
| `POST /v1/illustrated/render` | none | Per-shot cached 16:9 illustrated-explainer rendering is driven via the CLI (`illustrated render`) and HTTP API. |
| `GET /v1/illustrated/episodes` | none | Tenant-scoped illustrated-explainer episode listing is driven via the CLI (`illustrated list`) and HTTP API. |
| `GET /v1/illustrated/episodes/{episode_id}` | none | Tenant-scoped illustrated-explainer episode inspection is driven via the CLI (`illustrated show`) and HTTP API. |
| `GET /v1/jobs/{job_id}/scorecard` | none | Reading a finished job's quality scorecard and publish-gate status is driven via the CLI (`scorecard show`) and MCP (`get_scorecard`). |
| `POST /v1/jobs/{job_id}/scorecard` | none | Computing a finished job's quality scorecard against its reference profile is driven via the CLI (`scorecard run`) and MCP (`run_scorecard`). |
| `POST /v1/jobs/{job_id}/scorecard/verdict` | none | Recording a human acceptance/rejection verdict on a quality scorecard is driven via the CLI (`scorecard verdict`) and MCP (`set_scorecard_verdict`). |
| `GET /v1/channels/{profile_id}/platforms` | none | Listing connected social accounts for a channel is exposed via the CLI (`social accounts list`) and MCP (`list_social_accounts`). |
| `GET /v1/channels/{profile_id}/platforms/{platform}` | none | Inspecting a channel's connected social account is exposed via the CLI (`social accounts list`) and HTTP API. |
| `PUT /v1/channels/{profile_id}/platforms/{platform}` | none | Connecting a TikTok or Instagram Reels platform token holds credentials and stays on the CLI (`social accounts connect`) and HTTP API. |
| `DELETE /v1/channels/{profile_id}/platforms/{platform}` | none | Disconnecting a channel's social platform account stays on the CLI (`social accounts disconnect`) and HTTP API. |
| `GET /v1/audio-polish/capabilities` | none | Audio polish backend availability probe is exposed via the CLI (`audio capabilities`) and MCP (`audio_polish_capabilities`). |
| `POST /v1/audio-polish/measure` | none | EBU R128 loudness measurement is exposed via the CLI (`audio measure`) and MCP (`audio_polish_measure`). |
| `POST /v1/audio-polish/normalize` | none | Two-pass EBU R128 loudness normalization is driven via the CLI (`audio normalize`) and MCP (`audio_polish_normalize`). |
| `POST /v1/audio-polish/denoise` | none | Process-isolated speech noise removal is driven via the CLI (`audio denoise`) and MCP (`audio_polish_denoise`). |
| `POST /v1/audio-polish/waveform` | none | Audio-led waveform overlay MP4 rendering is driven via the CLI (`audio waveform`) and MCP (`audio_polish_waveform`). |
| `GET /v1/audio-polish/jobs/{job_id}/verify` | none | Reading audio-polish `verify.json` loudnorm telemetry is exposed via the CLI (`audio verify`) and MCP (`audio_polish_verify`). |
| `GET /v1/audio-polish/jobs/{job_id}/files/{filename}` | none | Binary audio-polish artifact download stays on the CLI (`audio download`) and HTTP API. |
| `POST /v1/media` | none | Uploading reusable tenant media library assets requires human rights attestation and file bytes via the CLI (`media upload`) and MCP (`upload_library_media`). |
| `GET /v1/media` | none | Listing reusable tenant media library assets is exposed via the CLI (`media list`) and MCP (`list_library_media`). |
| `GET /v1/media/items/{media_id}` | none | Inspecting one reusable tenant media library asset is exposed via the CLI (`media show`) and MCP (`get_library_media`). |
| `GET /v1/media/items/{media_id}/content` | none | Binary tenant media library download stays on the CLI (`media download`) and MCP (`download_library_media`). |
| `DELETE /v1/media/items/{media_id}` | none | Deleting reusable tenant media library assets is driven via the CLI (`media delete`) and MCP (`delete_library_media`). |
| `POST /v1/clips` | none | Magic Clips long-video-to-shorts generation is driven via the CLI (`magic-clips create`) and MCP (`create_magic_clips`). |
| `GET /v1/clips` | none | Listing Magic Clips child jobs sorted by score is exposed via the CLI (`magic-clips list`) and MCP (`list_magic_clips`). |
| `GET /v1/clips/{batch_id}` | none | Inspecting a Magic Clips batch and its child jobs is exposed via the CLI (`magic-clips show`) and MCP (`get_magic_clips_batch`). |
| `GET /v1/reframe/status` | none | Auto-reframe detector and FFmpeg availability probe is exposed via the CLI (`reframe status`) and MCP (`reframe_status`). |
| `POST /v1/reframe` | none | Face-tracking 9:16 auto-reframe job creation is driven via the CLI (`reframe create`) and MCP (`create_reframe`). |
| `GET /v1/reframe` | none | Listing tenant auto-reframe jobs is exposed via the CLI (`reframe list`) and MCP (`list_reframes`). |
| `GET /v1/reframe/{job_id}` | none | Inspecting one auto-reframe job and its telemetry is exposed via the CLI (`reframe show`) and MCP (`get_reframe`). |
| `GET /v1/reframe/{job_id}/verify` | none | Reading auto-reframe `verify.json` telemetry is exposed via the CLI (`reframe verify`) and MCP (`get_reframe_verify`). |
| `GET /v1/reframe/{job_id}/files/{filename}` | none | Binary auto-reframe artifact download stays on the CLI (`reframe download`) and HTTP API. |
| `GET /v1/transcript-cuts/fillers` | none | Inspecting per-language default filler word lexicons is exposed via the CLI (`transcript-cuts fillers`) and MCP (`list_filler_words`). |
| `GET /v1/jobs/{job_id}/transcript` | none | Inspecting a finished upload job's indexed words and cut status is exposed via the CLI (`transcript-cuts show`) and MCP (`get_job_transcript`). |
| `POST /v1/jobs/{job_id}/transcript/cuts/preview` | none | Dry-run previewing transcript word and filler cuts is driven via the CLI (`transcript-cuts preview`) and MCP (`preview_transcript_cuts`). |
| `POST /v1/jobs/{job_id}/transcript/cuts` | none | Queuing a frame-synced transcript-cut child job is driven via the CLI (`transcript-cuts apply`) and MCP (`create_transcript_cut_job`). |
| `POST /v1/brand-kits` | none | Creating tenant brand kits is driven via the CLI (`brand-kits create`) and MCP (`create_brand_kit`). |
| `GET /v1/brand-kits` | none | Listing tenant brand kits is exposed via the CLI (`brand-kits list`) and MCP (`list_brand_kits`). |
| `GET /v1/brand-kits/default` | none | Reading the tenant's default brand kit is exposed via the CLI (`brand-kits default`) and MCP (`get_default_brand_kit`). |
| `GET /v1/brand-kits/{kit_id}` | none | Inspecting one tenant brand kit is exposed via the CLI (`brand-kits show`) and MCP (`get_brand_kit`). |
| `PATCH /v1/brand-kits/{kit_id}` | none | Updating tenant brand kit settings is driven via the CLI (`brand-kits update`) and MCP (`update_brand_kit`). |
| `DELETE /v1/brand-kits/{kit_id}` | none | Deleting a tenant brand kit is driven via the CLI (`brand-kits delete`) and MCP (`delete_brand_kit`). |
| `PUT /v1/brand-kits/{kit_id}/logo` | none | Uploading a binary RGBA logo image for a brand kit stays on the CLI (`brand-kits set-logo`) and MCP (`upload_brand_kit_logo`). |
| `PUT /v1/brand-kits/{kit_id}/font` | none | Uploading a binary `.ttf`/`.otf` font file for a brand kit stays on the CLI (`brand-kits set-font`) and MCP (`upload_brand_kit_font`). |
| `PUT /v1/brand-kits/{kit_id}/intro` | none | Uploading a binary intro bumper video clip for a brand kit stays on the CLI (`brand-kits set-intro`) and MCP (`upload_brand_kit_intro`). |
| `PUT /v1/brand-kits/{kit_id}/outro` | none | Uploading a binary outro bumper video clip for a brand kit stays on the CLI (`brand-kits set-outro`) and MCP (`upload_brand_kit_outro`). |
