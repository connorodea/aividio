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
| `GET /v1/channels/presets` | none | Starter channel presets are browsed on the dashboard or HTTP API before a user imports one. |
| `POST /v1/channels/presets/{preset_key}/import` | none | Importing a starter channel preset creates a paused, unbound channel profile on the dashboard or HTTP API. |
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
| `GET /v1/billing/plans` | none | Public subscription plan, top-up pack, and license catalog is exposed via the CLI (`billing plans`) and MCP (`list_billing_plans`), outside the chat edit tools. |
| `GET /v1/billing/status` | none | Subscription entitlement status is exposed via the CLI (`billing status`) and MCP (`get_billing_status`), outside the chat edit tools. |
| `GET /v1/billing/usage` | none | Render quota, AI credit allowance, and top-up ledger inspection is exposed via the CLI (`billing usage`) and MCP (`get_billing_usage`), outside the chat edit tools. |
| `POST /v1/billing/topup` | none | money: starting a one-time credit top-up checkout belongs to the account owner via the CLI (`billing topup`) or dashboard, never the chat agent. |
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
| `GET /v1/media/resolve` | none | Resolving a reusable tenant media library asset by name, kind, tag, or id stays on the CLI and HTTP API. |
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
| `PUT /v1/brand-kits/{kit_id}/watermark` | none | Uploading a binary RGBA watermark image for a brand kit stays on the CLI and HTTP API. |
| `POST /v1/brand-kits/import-yaml` | none | Importing a brand kit from inline YAML configuration stays on the CLI and HTTP API. |
| `POST /v1/jobs/{job_id}/preset` | none | Saving a finished job's creative settings as a reusable preset is driven via the CLI (`presets save-from-job`) and MCP (`save_preset_from_job`). |
| `GET /v1/templates/{template_id}` | none | Inspecting a built-in or tenant custom template is exposed via the CLI (`custom-templates show`) and MCP (`get_template`). |
| `POST /v1/templates` | none | Creating a tenant-owned custom video template is driven via the CLI (`custom-templates create`) and MCP (`create_custom_template`). |
| `PATCH /v1/templates/{template_id}` | none | Updating a tenant-owned custom video template is driven via the CLI (`custom-templates update`) and MCP (`update_custom_template`). |
| `DELETE /v1/templates/{template_id}` | none | Deleting a tenant-owned custom video template is driven via the CLI (`custom-templates delete`) and MCP (`delete_custom_template`). |
| `GET /v1/templates/{template_id}/preview.png` | none | Binary PNG template preview download stays on the CLI (`custom-templates preview`) and MCP (`download_template_preview`). |
| `GET /v1/visual-styles` | none | Listing built-in and tenant custom visual styles and quality tiers is exposed via the CLI (`visual-styles list`/`tiers`) and MCP (`list_visual_styles`). |
| `GET /v1/visual-styles/{style_id}` | none | Inspecting one built-in or tenant custom visual style is exposed via the CLI (`visual-styles show`) and MCP (`get_visual_style`). |
| `POST /v1/visual-styles` | none | Creating a tenant custom visual style preset is driven via the CLI (`visual-styles create`) and MCP (`create_visual_style`). |
| `PATCH /v1/visual-styles/{style_id}` | none | Updating a tenant custom visual style preset is driven via the CLI (`visual-styles update`) and MCP (`update_visual_style`). |
| `DELETE /v1/visual-styles/{style_id}` | none | Deleting a tenant custom visual style preset is driven via the CLI (`visual-styles delete`) and MCP (`delete_visual_style`). |
| `GET /v1/broll/layouts` | none | Listing supported auto B-roll layouts and aliases is exposed via the CLI (`broll layouts`) and MCP (`list_broll_layouts`). |
| `POST /v1/broll/plan` | none | Dry-run planning of automatic B-roll cutaways is driven via the CLI (`broll plan`) and MCP (`plan_broll_inserts`). |
| `POST /v1/broll/jobs` | none | Queuing an asynchronous multi-layout B-roll compositor job is driven via the CLI (`broll compose`) and MCP (`create_broll_job`). |
| `GET /v1/broll/jobs/{job_id}/manifest` | none | Reading the B-roll manifest and timeline provenance for a finished job is exposed via the CLI (`broll manifest`) and MCP (`get_broll_manifest`). |
| `GET /v1/jobs/{job_id}/scenes` | none | Listing a finished job's scenes, timings, and assets is exposed via the CLI (`scene-editor list`) and MCP (`list_job_scenes`). |
| `POST /v1/jobs/{job_id}/scenes` | none | Reordering, replacing, or regenerating scenes into a new child job is driven via the CLI (`scene-editor edit`) and MCP (`edit_job_scenes`). |
| `GET /v1/jobs/{job_id}/versions` | none | Inspecting a job's scene-edit version lineage is exposed via the CLI (`scene-editor versions`) and MCP (`list_job_versions`). |
| `GET /v1/team/workspace` | none | Workspace summary and RBAC status are exposed via the CLI (`team workspace`) and MCP (`get_team_workspace`); workspace administration stays outside the editing agent. |
| `GET /v1/team/members` | none | Listing workspace members is exposed via the CLI (`team members list`) and MCP (`list_team_members`); workspace administration stays outside the editing agent. |
| `GET /v1/team/members/{user_id}` | none | Inspecting one workspace member is exposed via the CLI (`team members show`) and MCP (`get_team_member`); workspace administration stays outside the editing agent. |
| `PATCH /v1/team/members/{user_id}` | none | Changing member roles is workspace RBAC administration exposed via the CLI (`team members set-role`) and MCP (`update_team_member_role`). |
| `DELETE /v1/team/members/{user_id}` | none | Removing workspace members is workspace RBAC administration exposed via the CLI (`team members remove`) and MCP (`remove_team_member`). |
| `POST /v1/team/invites` | none | Issuing single-use workspace invite tokens is credential/access management kept on the CLI (`team invites create`) and dashboard. |
| `GET /v1/team/invites` | none | Listing workspace invites is exposed via the CLI (`team invites list`) and MCP (`list_team_invites`). |
| `GET /v1/team/invites/{invite_id}` | none | Inspecting a workspace invite is exposed via the CLI (`team invites show`) and MCP (`get_team_invite`). |
| `DELETE /v1/team/invites/{invite_id}` | none | Revoking a workspace invite is exposed via the CLI (`team invites revoke`) and MCP (`revoke_team_invite`). |
| `POST /v1/auth/invites/accept` | none | Accepting an invite token and minting a session is human onboarding kept on the CLI (`team invites accept`) and web auth flow. |
| `POST /v1/auth/sessions` | none | Minting server-side `vs_session` cookies is session/credential management kept on the CLI (`team sessions create`) and web auth flow. |
| `GET /v1/auth/sessions` | none | Listing active workspace sessions is exposed via the CLI (`team sessions list`) and MCP (`list_auth_sessions`). |
| `DELETE /v1/auth/sessions/{session_id}` | none | Revoking a workspace session is exposed via the CLI (`team sessions revoke`) and MCP (`revoke_auth_session`). |
| `POST /v1/auth/sessions/revoke-all` | none | Bulk session revocation is credential/security management kept on the CLI (`team sessions revoke-all`) and dashboard. |
| `POST /v1/auth/sessions/switch` | none | Switching the active browser session workspace is interactive session management kept on the web auth flow and CLI. |
| `GET /v1/auth/workspaces` | none | Listing memberships across workspaces is account navigation kept on the CLI (`team workspaces`) and dashboard. |
| `GET /v1/team/sso/oidc` | none | Reading non-secret OIDC SSO configuration is exposed via the CLI (`team sso show`) and MCP (`get_team_oidc_config`). |
| `PUT /v1/team/sso/oidc` | none | Configuring OIDC SSO client secrets is credential management kept on the CLI (`team sso set`) and dashboard. |
| `DELETE /v1/team/sso/oidc` | none | Deleting OIDC SSO configuration is security/credential management kept on the CLI (`team sso delete`) and dashboard. |
| `POST /v1/auth/oidc/{slug}/start` | none | Starting an OIDC PKCE login flow is interactive authentication kept on the CLI (`team sso start`) and browser login. |
| `POST /v1/auth/oidc/{slug}/callback` | none | Completing an OIDC PKCE callback and minting a session cookie is interactive authentication kept on the browser login flow. |
| `GET /v1/analytics/posts` | none | Per-post analytics across YouTube, TikTok, and Instagram are exposed via the CLI (`post-analytics stats`) and MCP (`get_post_analytics`). |
| `GET /v1/analytics/posts/{publication_id}` | none | Single-publication analytics breakdown is exposed via the CLI (`post-analytics show`) and MCP (`get_publication_analytics`). |
| `POST /v1/analytics/posts/sync` | none | Approval-gated live platform analytics sync is driven via the CLI (`post-analytics sync`) and MCP (`sync_post_analytics`). |
| `GET /v1/analytics/youtube` | `list_youtube_analytics` | |
| `GET /v1/analytics/youtube/summary` | `get_youtube_analytics_summary` | |
| `GET /v1/analytics/youtube/definitions` | `get_youtube_analytics_definitions` | |
| `GET /v1/analytics/youtube/jobs/{job_id}` | `get_youtube_job_analytics` | |
| `GET /v1/analytics/youtube/records/{record_id}` | `get_youtube_analytics_record` | |
| `POST /v1/analytics/youtube/ingest` | none | Approval-gated live YouTube Analytics API v2 ingestion is driven via the CLI (`youtube-analytics ingest`) and MCP (`ingest_youtube_analytics`). |
| `GET /v1/experiments/{experiment_id}/publications` | none | Listing publications bound to an A/B experiment is exposed via the CLI (`post-analytics list-experiment`) and MCP (`list_experiment_publications`). |
| `POST /v1/experiments/{experiment_id}/publications` | none | Binding a published post to an experiment variant is driven via the CLI (`post-analytics bind`) and MCP (`bind_experiment_publication`). |
| `POST /v1/experiments/{experiment_id}/sync-analytics` | none | Syncing experiment variant metrics is approval-gated and driven via the CLI (`post-analytics sync-experiment`) and MCP (`sync_experiment_analytics`). |
| `POST /v1/demo-captures/fixture` | none | Building deterministic synthetic Playwright demo fixtures is exposed via the CLI (`demo-capture fixture`) and MCP (`demo_capture_fixture`). |
| `POST /v1/demo-captures/script` | none | Generating Playwright `.mjs` demo capture runner scripts is exposed via the CLI (`demo-capture script`) and MCP (`demo_capture_script`). |
| `POST /v1/demo-captures/plan-crop` | none | Planning control-tracked 9:16 vertical crop windows is exposed via the CLI (`demo-capture plan-crop`). |
| `POST /v1/demo-captures/runs` | none | Running a repeatable synthetic Playwright demo capture is driven via the CLI (`demo-capture run`) and MCP (`demo_capture_run`). |
| `GET /v1/demo-captures/runs` | none | Listing tenant demo capture runs is exposed via the CLI (`demo-capture list`) and MCP (`list_demo_capture_runs`). |
| `GET /v1/demo-captures/runs/{run_id}` | none | Inspecting a demo capture run is exposed via the CLI (`demo-capture show`) and MCP (`get_demo_capture_run`). |
| `GET /v1/demo-captures/runs/{run_id}/timeline` | none | Reading canonical `Timeline` JSON with `Asset` `Provenance` for a demo run is exposed via the CLI (`demo-capture timeline`) and MCP (`get_demo_capture_timeline`). |
| `GET /v1/demo-captures/runs/{run_id}/verify` | none | Reading ffprobe/audio/caption/framing verification for a demo run is exposed via the CLI (`demo-capture verify`) and MCP (`get_demo_capture_verify`). |
| `GET /v1/demo-captures/runs/{run_id}/artifacts/{artifact_name}` | none | Binary artifact download for demo capture runs is served via the CLI (`demo-capture download`). |
| `POST /v1/research/sources/fetch` | none | Fetching approved public HTTPS web pages and RSS/Atom feeds makes outbound network requests and is driven via the CLI (`sources fetch`) and MCP (`fetch_research_sources`). |
| `GET /v1/research/sources` | none | Listing stored tenant research sources is exposed via the CLI (`sources list`) and MCP (`list_research_sources`). |
| `GET /v1/research/sources/{source_ref}` | none | Inspecting a stored research source and its SHA-256 checksum is exposed via the CLI (`sources show`) and MCP (`get_research_source`). |
| `DELETE /v1/research/sources/{source_ref}` | none | Deleting a stored research source is exposed via the CLI (`sources delete`) and MCP (`delete_research_source`). |
| `POST /v1/research/claims/verify` | none | Verifying claim-to-source links with excerpts and checksums is exposed via the CLI (`sources verify-claims`) and MCP (`verify_research_claims`). |
| `POST /v1/research/originality/check` | none | Running channel-history repetition and verbatim source-copy originality checks is exposed via the CLI (`sources check-originality`) and MCP (`check_research_originality`). |
| `POST /v1/researched-scripts/generate` | none | Generating cited researched scripts with scholarly sources, strict verification, and structure rubrics is exposed via the CLI (`researched-scripts generate`) and MCP (`generate_researched_script`). |
| `POST /v1/researched-scripts/rubric` | none | Evaluating a researched script against a reference outline structure rubric is exposed via the CLI (`researched-scripts rubric`) and MCP (`evaluate_researched_script_rubric`). |
| `GET /v1/researched-scripts` | none | Listing tenant researched script runs is exposed via the CLI (`researched-scripts list`) and MCP (`list_researched_scripts`). |
| `GET /v1/researched-scripts/{run_id}` | none | Inspecting a tenant researched script run, its citations, and rubric is exposed via the CLI (`researched-scripts show`) and MCP (`get_researched_script`). |
| `DELETE /v1/researched-scripts/{run_id}` | none | Deleting a tenant researched script run is exposed via the CLI (`researched-scripts delete`) and MCP (`delete_researched_script`). |
| `POST /v1/researched-scripts/{run_id}/render` | none | Rendering a verified researched script run into a video job is exposed via the CLI (`researched-scripts render`) and MCP (`render_researched_script`). |
| `GET /v1/dialogues/voices` | none | Listing valid speaker voices and presets for multi-speaker dialogue/news scripts is exposed via the CLI (`dialogues voices`) and MCP (`list_dialogue_voices`). |
| `POST /v1/dialogues` | none | Creating a multi-speaker dialogue or source-cited AI news script is driven via the CLI (`dialogues create`) and MCP (`create_dialogue`). |
| `GET /v1/dialogues` | none | Listing tenant dialogue and AI news scripts is exposed via the CLI (`dialogues list`) and MCP (`list_dialogues`). |
| `GET /v1/dialogues/{dialogue_id}` | none | Inspecting a tenant dialogue script is exposed via the CLI (`dialogues show`) and MCP (`get_dialogue`). |
| `PATCH /v1/dialogues/{dialogue_id}` | none | Updating a tenant dialogue script is driven via the CLI (`dialogues edit`) and MCP (`update_dialogue`). |
| `DELETE /v1/dialogues/{dialogue_id}` | none | Deleting a tenant dialogue script is driven via the CLI (`dialogues delete`) and MCP (`delete_dialogue`). |
| `POST /v1/dialogues/{dialogue_id}/render` | none | Queuing a multi-speaker video render from a dialogue script is driven via the CLI (`dialogues render`) and MCP (`render_dialogue`). |
| `GET /v1/exports/capabilities` | none | Inspecting plan-scoped export resolutions (1080p/1440p/2160p), frame rates, presets, and duration caps is exposed via the CLI (`exports capabilities`) and MCP (`export_capabilities`). |
| `GET /v1/motion-graphics/templates` | none | Listing bundled motion-graphics templates is exposed via the CLI (`motion-graphics templates`) and MCP (`list_motion_graphics_templates`). |
| `GET /v1/motion-graphics/templates/{template_id}` | none | Inspecting one motion-graphics template schema and variants is exposed via the CLI (`motion-graphics template`) and MCP (`get_motion_graphics_template`). |
| `POST /v1/motion-graphics/validate` | none | Validating a declarative motion-graphics scene spec is driven via the CLI (`motion-graphics validate`) and MCP (`validate_motion_graphics_spec`). |
| `POST /v1/motion-graphics/scenes` | none | Creating a tenant-owned motion-graphics scene is driven via the CLI (`motion-graphics create`) and MCP (`create_motion_graphics_scene`). |
| `GET /v1/motion-graphics/scenes` | none | Listing tenant motion-graphics scenes is exposed via the CLI (`motion-graphics list`) and MCP (`list_motion_graphics_scenes`). |
| `GET /v1/motion-graphics/scenes/{scene_id}` | none | Inspecting one tenant motion-graphics scene is exposed via the CLI (`motion-graphics show`) and MCP (`get_motion_graphics_scene`). |
| `PATCH /v1/motion-graphics/scenes/{scene_id}` | none | Updating a tenant motion-graphics scene is driven via the CLI (`motion-graphics update`) and MCP (`update_motion_graphics_scene`). |
| `DELETE /v1/motion-graphics/scenes/{scene_id}` | none | Deleting a tenant motion-graphics scene and its artifacts is driven via the CLI (`motion-graphics delete`) and MCP (`delete_motion_graphics_scene`). |
| `POST /v1/motion-graphics/scenes/{scene_id}/preview` | none | Rendering a PNG preview frame for a motion-graphics scene is driven via the CLI (`motion-graphics preview`) and MCP (`preview_motion_graphics_scene`). |
| `POST /v1/motion-graphics/scenes/{scene_id}/render` | none | Rendering an H.264+AAC MP4 for a motion-graphics scene is driven via the CLI (`motion-graphics render`) and MCP (`render_motion_graphics_scene`). |
| `GET /v1/motion-graphics/scenes/{scene_id}/artifacts/{filename}` | none | Binary motion-graphics artifact download (`output.mp4`, `preview.png`) stays on the CLI (`motion-graphics download`) and HTTP API. |
| `GET /v1/gallery/samples` | none | Listing first-party curated example gallery samples is exposed via the CLI (`gallery list`) and MCP (`list_gallery_samples`). |
| `GET /v1/gallery/samples/{sample_id}` | none | Inspecting one curated example gallery sample and its provenance is exposed via the CLI (`gallery show`) and MCP (`get_gallery_sample`). |
| `GET /v1/gallery/samples/{sample_id}/poster.png` | none | Binary PNG gallery sample poster download stays on the CLI (`gallery poster`) and HTTP API. |
| `GET /v1/gallery/samples/{sample_id}/video` | none | Binary MP4 gallery sample video download stays on the CLI (`gallery video`) and HTTP API. |
| `POST /v1/gallery/samples/{sample_id}/prefill` | none | Building a 'Use this' job prefill payload from a gallery sample is exposed via the CLI (`gallery use`) and MCP (`prefill_gallery_sample`). |
| `POST /v1/gallery/remixes` | none | Creating a tenant-isolated remix project from a gallery sample is driven via the CLI (`gallery remix create`) and MCP (`create_gallery_remix`). |
| `GET /v1/gallery/remixes` | none | Listing tenant gallery remixes is exposed via the CLI (`gallery remix list`) and MCP (`list_gallery_remixes`). |
| `GET /v1/gallery/remixes/{remix_id}` | none | Inspecting one tenant gallery remix is exposed via the CLI (`gallery remix show`) and MCP (`get_gallery_remix`). |
| `PATCH /v1/gallery/remixes/{remix_id}` | none | Updating a tenant gallery remix is driven via the CLI (`gallery remix update`) and MCP (`update_gallery_remix`). |
| `DELETE /v1/gallery/remixes/{remix_id}` | none | Deleting a tenant gallery remix is driven via the CLI (`gallery remix delete`) and MCP (`delete_gallery_remix`). |
| `POST /v1/gallery/remixes/{remix_id}/render` | none | Rendering a verified 1080x1920 MP4 for a tenant gallery remix is driven via the CLI (`gallery remix render`) and MCP (`render_gallery_remix`). |
| `GET /v1/gallery/remixes/{remix_id}/video` | none | Binary MP4 gallery remix download stays on the CLI (`gallery remix download`) and HTTP API. |
| `GET /v1/gallery/remixes/{remix_id}/verify` | none | Reading verification and provenance reports for a rendered gallery remix is exposed via the CLI (`gallery remix verify`) and MCP (`get_gallery_remix_verify`). |
| `GET /v1/integrations/connectors` | none | Listing Zapier, Make, and n8n connector metadata is exposed via the CLI (`integrations connectors`) and MCP (`list_integration_connectors`). |
| `GET /v1/integrations/connectors/{connector}` | none | Exporting one Zapier, Make, or n8n connector bundle is exposed via the CLI (`integrations export`) and MCP (`get_integration_connector`). |
| `POST /v1/integrations/connectors/validate` | none | Validating automation connector bundles against live OpenAPI routes is driven via the CLI (`integrations validate`) and MCP (`validate_integration_connectors`). |
| `POST /v1/integrations/webhooks/verify` | none | Verifying an `X-VS-Signature` HMAC webhook header is an integration utility kept on the CLI (`integrations verify-webhook`) and HTTP API. |
| `POST /v1/webhooks/subscriptions` | none | Registering a REST Hook subscription for Zapier/Make/n8n is driven via the CLI (`integrations subscriptions create`) and MCP (`create_webhook_subscription`). |
| `GET /v1/webhooks/subscriptions` | none | Listing tenant REST Hook subscriptions is exposed via the CLI (`integrations subscriptions list`) and MCP (`list_webhook_subscriptions`). |
| `GET /v1/webhooks/subscriptions/{subscription_id}` | none | Inspecting one tenant REST Hook subscription is exposed via the CLI (`integrations subscriptions show`) and MCP (`get_webhook_subscription`). |
| `DELETE /v1/webhooks/subscriptions/{subscription_id}` | none | Deleting a tenant REST Hook subscription is driven via the CLI (`integrations subscriptions delete`) and MCP (`delete_webhook_subscription`). |
| `GET /v1/webhooks/subscriptions/{subscription_id}/deliveries` | none | Listing delivery history for a REST Hook subscription is exposed via the CLI (`integrations subscriptions deliveries`) and MCP (`list_webhook_subscription_deliveries`). |
| `POST /v1/webhooks/subscriptions/{subscription_id}/test` | none | Sending a signed synthetic test event to a REST Hook subscription is driven via the CLI (`integrations subscriptions test`) and MCP (`test_webhook_subscription`). |
| `POST /v1/intel/trends` | none | Running official YouTube Data API v3 trend and topic research is driven via the CLI (`intel trends suggest`) and MCP (`research_trends`). |
| `GET /v1/intel/trends` | none | Listing saved tenant trend research reports is exposed via the CLI (`intel trends list`) and MCP (`list_trend_reports`). |
| `GET /v1/intel/trends/{report_id}` | none | Inspecting one saved trend research report is exposed via the CLI (`intel trends show`) and MCP (`get_trend_report`). |
| `DELETE /v1/intel/trends/{report_id}` | none | Deleting a saved trend research report is driven via the CLI (`intel trends delete`) and MCP (`delete_trend_report`). |
| `POST /v1/intel/outliers` | none | Discovering YouTube breakout outlier videos via official APIs is driven via the CLI (`intel outliers discover`) and MCP (`discover_outliers`). |
| `GET /v1/intel/outliers` | none | Listing saved tenant outlier reports is exposed via the CLI (`intel outliers list`) and MCP (`list_outlier_reports`). |
| `GET /v1/intel/outliers/{report_id}` | none | Inspecting one saved outlier report is exposed via the CLI (`intel outliers show`) and MCP (`get_outlier_report`). |
| `DELETE /v1/intel/outliers/{report_id}` | none | Deleting a saved outlier report is driven via the CLI (`intel outliers delete`) and MCP (`delete_outlier_report`). |
| `GET /v1/intel/reference` | none | Inspecting a YouTube reference video's metadata and chapters is exposed via the CLI (`intel reference`) and MCP (`inspect_reference_video`). |
| `GET /v1/intel/quota` | none | Reading daily YouTube Data API quota usage and key source is exposed via the CLI (`intel quota`) and MCP (`get_research_quota`). |
| `PUT /v1/intel/youtube-key` | none | Storing or clearing a sealed tenant YouTube Data API key is credential management kept on the CLI (`intel youtube-key set` and `intel youtube-key clear`) and dashboard. |
| `GET /v1/public-tools` | none | Listing zero-login free public tools is exposed via the CLI (`public-tools catalog`) and MCP (`list_public_tools`). |
| `POST /v1/public-tools/script` | none | Generating a zero-login free script is exposed via the CLI (`public-tools script`) and MCP (`generate_public_script`). |
| `POST /v1/public-tools/hooks` | none | Generating zero-login free hooks is exposed via the CLI (`public-tools hooks`) and MCP (`generate_public_hooks`). |
| `POST /v1/public-tools/safe-zone/check` | none | Running the 9:16 safe-zone overlay checker is exposed via the CLI (`public-tools safe-zone`) and MCP (`check_public_safe_zones`). |
| `POST /v1/public-tools/safe-zone/guide.png` | none | Binary PNG safe-zone guide download stays on the CLI (`public-tools safe-zone-guide`) and HTTP API. |
| `POST /v1/public-tools/subtitles/convert` | none | Converting SRT/VTT/TXT subtitles is exposed via the CLI (`public-tools subtitles`) and MCP (`convert_public_subtitles`). |
| `POST /v1/public-tools/artifacts` | none | Promoting a public-tool output into a tenant workspace artifact is exposed via the CLI (`public-tools artifacts save`) and MCP (`save_public_tool_artifact`). |
| `GET /v1/public-tools/artifacts` | none | Listing saved tenant public-tool artifacts is exposed via the CLI (`public-tools artifacts list`) and MCP (`list_public_tool_artifacts`). |
| `GET /v1/public-tools/artifacts/{artifact_id}` | none | Inspecting a tenant public-tool artifact is exposed via the CLI (`public-tools artifacts show`) and MCP (`get_public_tool_artifact`). |
| `DELETE /v1/public-tools/artifacts/{artifact_id}` | none | Deleting a tenant public-tool artifact is exposed via the CLI (`public-tools artifacts delete`) and MCP (`delete_public_tool_artifact`). |
| `GET /v1/music-videos/capabilities` | none | Inspecting librosa beat-sync and ASR lyric-sync music-video capabilities is exposed via the CLI (`music-videos capabilities`) and MCP (`music_video_capabilities`). |
| `GET /v1/music-videos` | none | Listing tenant music-video projects is exposed via the CLI (`music-videos list`) and MCP (`list_music_videos`). |
| `POST /v1/music-videos` | none | Creating a rights-attested beat-synced music-video project is driven via the CLI (`music-videos create`) and MCP (`create_music_video`). |
| `GET /v1/music-videos/{music_video_id}` | none | Inspecting one tenant music-video project is exposed via the CLI (`music-videos show`) and MCP (`get_music_video`). |
| `PATCH /v1/music-videos/{music_video_id}` | none | Updating music-video beat/caption options is driven via the CLI (`music-videos update`) and MCP (`update_music_video`). |
| `DELETE /v1/music-videos/{music_video_id}` | none | Deleting a tenant music-video project is driven via the CLI (`music-videos delete`) and MCP (`delete_music_video`). |
| `POST /v1/music-videos/{music_video_id}/analyze` | none | Running librosa beat detection and beat-aligned cut planning is driven via the CLI (`music-videos analyze`) and MCP (`analyze_music_video`). |
| `POST /v1/music-videos/{music_video_id}/sync-lyrics` | none | Running ASR word-level lyric transcription is driven via the CLI (`music-videos sync-lyrics`) and MCP (`sync_music_video_lyrics`). |
| `GET /v1/music-videos/{music_video_id}/beats` | none | Reading beat timestamps and frame-alignment metrics is exposed via the CLI (`music-videos beats`) and MCP (`get_music_video_beats`). |
| `GET /v1/music-videos/{music_video_id}/lyrics` | none | Exporting synced lyrics in JSON/SRT/VTT is exposed via the CLI (`music-videos lyrics`) and MCP (`get_music_video_lyrics`). |
| `POST /v1/music-videos/{music_video_id}/render` | none | Queueing a beat-synced music-video render job is driven via the CLI (`music-videos render`) and MCP (`render_music_video`). |
| `POST /v1/gdrive/oauth/authorize-url` | none | Building a least-privilege `drive.file` Google OAuth authorize URL is credential management kept on the CLI (`gdrive authorize-url`) and dashboard. |
| `POST /v1/gdrive/connections` | none | Storing an encrypted Google Drive OAuth connection is credential management kept on the CLI (`gdrive connections create --token-file`) and dashboard. |
| `GET /v1/gdrive/connections` | none | Listing tenant Google Drive connections is exposed via the CLI (`gdrive connections list`) and MCP (`list_gdrive_connections`). |
| `GET /v1/gdrive/connections/{connection_id}` | none | Inspecting one Google Drive connection (metadata only) is exposed via the CLI (`gdrive connections show`) and MCP (`get_gdrive_connection`). |
| `PATCH /v1/gdrive/connections/{connection_id}` | none | Rotating or updating Google Drive OAuth credentials is credential management kept on the CLI (`gdrive connections update`) and dashboard. |
| `DELETE /v1/gdrive/connections/{connection_id}` | none | Deleting a Google Drive OAuth connection stays on the CLI (`gdrive connections delete`) and dashboard. |
| `POST /v1/gdrive/watches` | none | Creating a Google Drive watched-folder automation rule is driven via the CLI (`gdrive watches create`) and MCP (`create_gdrive_watch`). |
| `GET /v1/gdrive/watches` | none | Listing Google Drive watched-folder rules is exposed via the CLI (`gdrive watches list`) and MCP (`list_gdrive_watches`). |
| `GET /v1/gdrive/watches/{watch_id}` | none | Inspecting one Google Drive watched-folder rule is exposed via the CLI (`gdrive watches show`) and MCP (`get_gdrive_watch`). |
| `PATCH /v1/gdrive/watches/{watch_id}` | none | Updating or pausing a Google Drive watch is driven via the CLI (`gdrive watches update`) and MCP (`update_gdrive_watch`). |
| `DELETE /v1/gdrive/watches/{watch_id}` | none | Deleting a Google Drive watch is driven via the CLI (`gdrive watches delete`) and MCP (`delete_gdrive_watch`). |
| `POST /v1/gdrive/watches/{watch_id}/sync` | none | Polling a watched Drive folder into rights-attested media and render jobs is driven via the CLI (`gdrive watches sync`) and MCP (`sync_gdrive_watch`). |
| `GET /v1/gdrive/items` | none | Listing Google Drive synced items is exposed via the CLI (`gdrive items list`) and MCP (`list_gdrive_items`). |
| `GET /v1/gdrive/items/{item_id}` | none | Inspecting one Google Drive synced item is exposed via the CLI (`gdrive items show`) and MCP (`get_gdrive_item`). |
| `POST /v1/gdrive/items/{item_id}/writeback` | none | Approval-gated multipart upload of rendered outputs back to Drive is driven via the CLI (`gdrive items writeback`) and MCP (`writeback_gdrive_item`). |
| `GET /v1/characters/rigs` | none | Listing shipped commercial-safe VS-14 SVG character rigs is exposed via the CLI (`characters rigs`) and MCP (`list_character_rigs`). |
| `POST /v1/characters` | none | Creating a consistent character (rig, doodle, or consented photo) is driven via the CLI (`characters create`) and MCP (`create_character`). |
| `GET /v1/characters` | none | Listing tenant consistent characters is exposed via the CLI (`characters list`) and MCP (`list_characters`). |
| `GET /v1/characters/{character_id}` | none | Inspecting one consistent character is exposed via the CLI (`characters show`) and MCP (`get_character`). |
| `PATCH /v1/characters/{character_id}` | none | Updating a consistent character is driven via the CLI (`characters update`) and MCP (`update_character`). |
| `DELETE /v1/characters/{character_id}` | none | Deleting a consistent character is driven via the CLI (`characters delete`) and MCP (`delete_character`). |
| `PUT /v1/characters/{character_id}/references` | none | Uploading a character reference image is driven via the CLI (`characters add-reference`) and MCP (`upload_character_reference`). |
| `PUT /v1/characters/{character_id}/rig` | none | Uploading a custom SVG character rig and manifest stays on the CLI (`characters set-rig`) and HTTP API. |
| `POST /v1/characters/{character_id}/train` | none | Training a consistent character pose sheet and identity hash is driven via the CLI (`characters train`) and MCP (`train_character`). |
| `GET /v1/characters/{character_id}/pose-sheet` | none | Binary PNG character pose-sheet download stays on the CLI (`characters pose-sheet`) and HTTP API. |
| `GET /v1/photo-effects/presets` | none | Listing photo-to-effect animation presets is exposed via the CLI (`photo-effects presets`) and MCP (`list_photo_effect_presets`). |
| `POST /v1/photo-effects` | none | Rendering a photo-to-effect clip from a library media item or trained character is driven via the CLI (`photo-effects create`) and MCP (`create_photo_effect`). |
| `POST /v1/photo-effects/upload` | none | Direct binary image upload for a photo-to-effect clip stays on the CLI (`photo-effects create --file`) and HTTP API. |
| `GET /v1/photo-effects` | none | Listing tenant photo-to-effect clips is exposed via the CLI (`photo-effects list`) and MCP (`list_photo_effects`). |
| `GET /v1/photo-effects/{clip_id}` | none | Inspecting one photo-to-effect clip is exposed via the CLI (`photo-effects show`) and MCP (`get_photo_effect`). |
| `DELETE /v1/photo-effects/{clip_id}` | none | Deleting a photo-to-effect clip is driven via the CLI (`photo-effects delete`) and MCP (`delete_photo_effect`). |
| `GET /v1/photo-effects/{clip_id}/files/{filename}` | none | Binary MP4/JSON photo-to-effect artifact download stays on the CLI (`photo-effects download`) and HTTP API. |
| `POST /v1/intel/reference-profiles` | `profile_reference` | |
| `GET /v1/intel/reference-profiles` | `list_reference_profiles` | |
| `GET /v1/intel/reference-profiles/{profile_id}` | `get_reference_profile` | |
| `DELETE /v1/intel/reference-profiles/{profile_id}` | `delete_reference_profile` | |
| `POST /v1/intel/format-profiles` | `analyze_reference_format` | |
| `GET /v1/intel/format-profiles` | `list_format_profiles` | |
| `GET /v1/intel/format-profiles/{profile_id}` | `get_format_profile` | |
| `POST /v1/intel/topic-demand` | `topic_demand` | |
| `POST /v1/intel/niche` | `research_niche` | |
| `GET /v1/longform/policy` | none | Reading plan long-form 16:9 policy and duration caps is exposed via the CLI (`longform policy`) and MCP (`get_longform_policy`). |
| `GET /v1/longform/templates` | none | Listing 16:9 long-form templates (built-in and tenant custom) is exposed via the CLI (`longform templates`) and MCP (`list_longform_templates`). |
| `POST /v1/longform/validate` | none | Dry-run validating long-form orientation, template, and plan quotas is exposed via the CLI (`longform validate`) and MCP (`validate_longform_job`). |
| `POST /v1/longform/jobs` | none | Queueing a multi-minute 16:9 long-form job is driven via the CLI (`longform create`) and MCP (`create_longform_job`). |
| `GET /v1/longform/jobs` | none | Listing tenant long-form 16:9 jobs is exposed via the CLI (`longform list`) and MCP (`list_longform_jobs`). |
| `GET /v1/longform/jobs/{job_id}` | none | Inspecting one tenant long-form 16:9 job is exposed via the CLI (`longform show`) and MCP (`get_longform_job`). |
| `POST /v1/longform/jobs/{job_id}/cancel` | none | Cancelling a queued or running long-form 16:9 job is driven via the CLI (`longform cancel`) and MCP (`cancel_longform_job`). |
| `GET /v1/longform/jobs/{job_id}/verify` | none | Reading `verify.json` for a succeeded long-form 16:9 job is exposed via the CLI (`longform verify`) and MCP (`get_longform_verify`). |
| `GET /v1/longform/jobs/{job_id}/files/{filename}` | none | Binary MP4/subtitle/report download for a long-form job stays on the CLI (`longform download`) and HTTP API. |
| `GET /v1/avatars/stock` | none | Listing commercially licensed stock AI avatar presenters is exposed via the CLI (`avatars stock`) and MCP (`list_stock_avatars`). |
| `GET /v1/avatars/stock/{avatar_id}` | none | Inspecting one stock AI avatar presenter is exposed via the CLI (`avatars stock-show`) and MCP (`get_stock_avatar`). |
| `GET /v1/avatars/providers` | none | Listing commercial lip-sync providers and tenant configuration status is exposed via the CLI (`avatars providers`) and MCP (`list_avatar_providers`). |
| `PUT /v1/avatars/providers/{provider}` | none | Storing an encrypted tenant lip-sync provider credential is credential management kept on the CLI (`avatars provider-set`) and dashboard. |
| `DELETE /v1/avatars/providers/{provider}` | none | Removing a tenant lip-sync provider credential is credential management kept on the CLI (`avatars provider-delete`) and dashboard. |
| `POST /v1/avatars/custom` | none | Creating a consented tenant-private custom avatar presenter is driven via the CLI (`avatars custom-create`) and MCP (`create_custom_avatar`). |
| `GET /v1/avatars/custom` | none | Listing tenant-private custom avatar presenters is exposed via the CLI (`avatars custom-list`) and MCP (`list_custom_avatars`). |
| `GET /v1/avatars/custom/{avatar_id}` | none | Inspecting one tenant-private custom avatar presenter is exposed via the CLI (`avatars custom-show`) and MCP (`get_custom_avatar`). |
| `DELETE /v1/avatars/custom/{avatar_id}` | none | Deleting a tenant-private custom avatar presenter is driven via the CLI (`avatars custom-delete`) and MCP (`delete_custom_avatar`). |
| `POST /v1/avatars/scenes` | none | Creating a talking AI avatar presenter scene is driven via the CLI (`avatars create`) and MCP (`create_avatar_scene`). |
| `GET /v1/avatars/scenes` | none | Listing tenant talking avatar presenter scenes is exposed via the CLI (`avatars list`) and MCP (`list_avatar_scenes`). |
| `GET /v1/avatars/scenes/{scene_id}` | none | Inspecting one talking avatar presenter scene is exposed via the CLI (`avatars show`) and MCP (`get_avatar_scene`). |
| `PATCH /v1/avatars/scenes/{scene_id}` | none | Updating a talking avatar presenter scene is driven via the CLI (`avatars update`) and MCP (`update_avatar_scene`). |
| `DELETE /v1/avatars/scenes/{scene_id}` | none | Deleting a talking avatar presenter scene is driven via the CLI (`avatars delete`) and MCP (`delete_avatar_scene`). |
| `POST /v1/avatars/scenes/{scene_id}/render` | none | Rendering a talking avatar presenter scene with AI-generated disclosure is driven via the CLI (`avatars render`) and MCP (`render_avatar_scene`). |
| `GET /v1/avatars/scenes/{scene_id}/disclosure` | none | Reading AI-generated disclosure and provenance metadata for an avatar scene is exposed via the CLI (`avatars disclosure`) and MCP (`get_avatar_scene_disclosure`). |
| `GET /v1/avatars/scenes/{scene_id}/artifacts/{filename}` | none | Binary avatar scene artifact download stays on the CLI (`avatars download`) and HTTP API. |
| `GET /v1/voice-studio/models` | none | Listing commercial-licensed voice cloning/design/changer models is exposed via the CLI (`voice-studio models`) and MCP (`list_voice_studio_models`). |
| `GET /v1/voice-studio/consent-phrase` | none | Issuing a signed self-only voice cloning consent phrase is exposed via the CLI (`voice-studio consent-phrase`) and MCP (`get_voice_consent_phrase`). |
| `GET /v1/voice-studio/voices` | none | Listing tenant-private cloned and designed voices is exposed via the CLI (`voice-studio list`) and MCP (`list_custom_voices`). |
| `GET /v1/voice-studio/voices/{voice_id}` | none | Inspecting one tenant-private custom voice is exposed via the CLI (`voice-studio show`) and MCP (`get_custom_voice`). |
| `POST /v1/voice-studio/voices/clone` | none | Cloning the account holder's own voice with recorded consent is driven via the CLI (`voice-studio clone`) and MCP (`clone_voice`). |
| `POST /v1/voice-studio/voices/design` | none | Creating a synthetic commercial-licensed designed voice is driven via the CLI (`voice-studio design`) and MCP (`design_voice`). |
| `PATCH /v1/voice-studio/voices/{voice_id}` | none | Updating metadata on a tenant-private custom voice is driven via the CLI (`voice-studio update`) and MCP (`update_custom_voice`). |
| `DELETE /v1/voice-studio/voices/{voice_id}` | none | Permanently deleting a custom voice and scrubbing its files is driven via the CLI (`voice-studio delete`) and MCP (`delete_custom_voice`). |
| `GET /v1/voice-studio/voices/{voice_id}/preview` | none | Binary WAV preview download for a custom voice stays on the CLI (`voice-studio preview`) and HTTP API. |
| `POST /v1/voice-studio/voices/{voice_id}/synthesize` | none | Synthesizing watermarked speech from a custom voice is driven via the CLI (`voice-studio synthesize`) and MCP (`synthesize_custom_voice`). |
| `POST /v1/voice-studio/change` | none | Running a consented voice-changer conversion on uploaded media is driven via the CLI (`voice-studio change`) and MCP (`change_voice`). |
| `GET /v1/voice-studio/changes` | none | Listing tenant voice-changer conversion runs is exposed via the CLI (`voice-studio changes`) and MCP (`list_voice_changes`). |
| `GET /v1/voice-studio/changes/{run_id}` | none | Inspecting one voice-changer conversion run is exposed via the CLI (`voice-studio change-show`) and MCP (`get_voice_change`). |
| `GET /v1/voice-studio/changes/{run_id}/output` | none | Binary WAV/MP4 download for a voice-changer run stays on the CLI (`voice-studio change-download`) and HTTP API. |
| `DELETE /v1/voice-studio/changes/{run_id}` | none | Deleting a voice-changer run and scrubbing its output is driven via the CLI (`voice-studio change-delete`) and MCP (`delete_voice_change`). |
| `GET /v1/self-avatars/consent-template` | none | Reading the self-only custom avatar consent template and recording policy is exposed via the CLI (`self-avatars consent-template`) and MCP (`get_self_avatar_consent_template`). |
| `POST /v1/self-avatars` | none | Enrolling an account holder's own custom avatar with recorded consent is driven via the CLI (`self-avatars create`) and MCP (`create_self_avatar`). |
| `GET /v1/self-avatars` | none | Listing tenant custom self-avatars is exposed via the CLI (`self-avatars list`) and MCP (`list_self_avatars`). |
| `GET /v1/self-avatars/{avatar_id}` | none | Inspecting one custom self-avatar is exposed via the CLI (`self-avatars show`) and MCP (`get_self_avatar`). |
| `PATCH /v1/self-avatars/{avatar_id}` | none | Updating metadata on a custom self-avatar is driven via the CLI (`self-avatars update`) and MCP (`update_self_avatar`). |
| `DELETE /v1/self-avatars/{avatar_id}` | none | Purging a custom self-avatar, recordings, and all renders on request is driven via the CLI (`self-avatars delete`) and MCP (`delete_self_avatar`). |
| `GET /v1/self-avatars/{avatar_id}/consent` | none | Inspecting the recorded consent attestation for a custom self-avatar is exposed via the CLI (`self-avatars consent`) and MCP (`get_self_avatar_consent`). |
| `GET /v1/self-avatars/{avatar_id}/media/{kind}` | none | Binary source-video/portrait/consent-recording download stays on the CLI (`self-avatars media`) and HTTP API. |
| `POST /v1/self-avatars/{avatar_id}/renders` | none | Rendering a talking-head MP4 from a custom self-avatar is driven via the CLI (`self-avatars render`) and MCP (`render_self_avatar`). |
| `GET /v1/self-avatars/{avatar_id}/renders` | none | Listing rendered videos for a custom self-avatar is exposed via the CLI (`self-avatars renders`) and MCP (`list_self_avatar_renders`). |
| `GET /v1/self-avatars/{avatar_id}/renders/{render_id}` | none | Inspecting one custom self-avatar render is exposed via the CLI (`self-avatars render-show`) and MCP (`get_self_avatar_render`). |
| `GET /v1/self-avatars/{avatar_id}/renders/{render_id}/provenance` | none | Reading AI-generated disclosure and provenance metadata for a self-avatar render is exposed via the CLI (`self-avatars provenance`) and MCP (`get_self_avatar_render_provenance`). |
| `GET /v1/self-avatars/{avatar_id}/renders/{render_id}/artifacts/{filename}` | none | Binary artifact download for a custom self-avatar render stays on the CLI (`self-avatars download`) and HTTP API. |
| `DELETE /v1/self-avatars/{avatar_id}/renders/{render_id}` | none | Deleting one custom self-avatar render and its artifacts is driven via the CLI (`self-avatars render-delete`) and MCP (`delete_self_avatar_render`). |
| `GET /v1/schemas/storyboard/1` | none | Published JSON Schema for Storyboard v1; exposed via CLI (`storyboard schema`) and MCP (`get_storyboard_schema`). |
| `POST /v1/storyboards/validate` | none | Stateless storyboard validation is exposed via CLI (`storyboard validate --file`) and MCP (`validate_storyboard`). |
| `POST /v1/storyboards/draft` | `draft_storyboard` | |
| `POST /v1/storyboards/import` | none | Importing a 7-column Markdown or CSV table is exposed via CLI (`storyboard import`) and MCP (`import_storyboard`). |
| `POST /v1/storyboards` | none | Direct raw storyboard JSON creation is exposed via CLI (`storyboard create`) and MCP (`create_storyboard`); conversational agents use `draft_storyboard`. |
| `GET /v1/storyboards` | `list_storyboards` | |
| `GET /v1/storyboards/{storyboard_id}` | `get_storyboard` | |
| `PATCH /v1/storyboards/{storyboard_id}` | none | Editing raw storyboard specs is exposed via CLI and MCP (`update_storyboard`). |
| `DELETE /v1/storyboards/{storyboard_id}` | none | Deleting a storyboard stays on the CLI (`storyboard delete`) and MCP (`delete_storyboard`). |
| `POST /v1/storyboards/{storyboard_id}/validate` | `validate_storyboard` | |
| `POST /v1/storyboards/{storyboard_id}/approve` | none | Human editorial approval stays with the user via CLI (`storyboard approve`) or API so agents cannot self-approve storyboards. |
| `POST /v1/storyboards/{storyboard_id}/compile` | `compile_storyboard` | |
| `POST /v1/storyboards/{storyboard_id}/render` | `render_storyboard` | |
| `GET /v1/storyboards/{storyboard_id}/export` | none | Exporting 7-column Markdown/CSV/JSON tables is exposed via CLI (`storyboard export`) and MCP (`export_storyboard`). |
| `GET /v1/analytics/retention/definitions` | `get_retention_timeline_definitions` | |
| `GET /v1/analytics/retention/format-specs` | `list_retention_format_specs` | |
| `GET /v1/analytics/retention/format-specs/{format_key}` | `get_retention_format_spec` | |
| `PUT /v1/analytics/retention/format-specs/{format_key}` | none | Configuring per-format hook and opening-segment window specs is driven via the CLI (`retention-timeline format-specs set`), GraphQL, and MCP (`upsert_retention_format_spec`). |
| `DELETE /v1/analytics/retention/format-specs/{format_key}` | none | Deleting a per-format retention window spec is driven via the CLI (`retention-timeline format-specs delete --yes`), GraphQL, and MCP (`delete_retention_format_spec`). |
| `POST /v1/analytics/retention/timeline/map` | none | Writing mapped retention-at-timeline-events snapshots is driven via the CLI (`retention-timeline map`), GraphQL, and MCP (`map_retention_timeline`). |
| `GET /v1/analytics/retention/timeline` | `list_retention_timeline_snapshots` | |
| `GET /v1/analytics/retention/timeline/{snapshot_id}` | `get_retention_timeline_snapshot` | |
| `GET /v1/analytics/retention/timeline/jobs/{job_id}` | `get_job_retention_timeline` | |
| `DELETE /v1/analytics/retention/timeline/{snapshot_id}` | none | Deleting a stored retention timeline snapshot is driven via the CLI (`retention-timeline delete --yes`), GraphQL, and MCP (`delete_retention_timeline_snapshot`). |
| `POST /v1/auth/magic-link/request` | none | Self-serve passwordless email login request belongs to the web auth flow, never an editing agent tool. |
| `POST /v1/auth/magic-link/verify` | none | Redeeming a single-use magic-link login token sets a browser session cookie and belongs to the web auth flow. |
| `POST /v1/auth/welcome/exchange` | none | Exchanging a completed Polar checkout session for a first-run browser session belongs to the web onboarding funnel. |
| `POST /v1/billing/public-checkout` | none | Starting a public Polar checkout session belongs to the web pricing funnel, never an editing agent tool. |
| `POST /v1/billing/polar/webhook` | none | Inbound signed Polar Standard Webhook endpoint called by Polar, never an agent tool. |
| `PUT /v1/intel/format-envelopes/{format_name}` | none | Configuring format cost envelopes for opportunity ranking is driven via the CLI (`opportunities envelopes set`), GraphQL, and MCP (`upsert_format_envelope`). |
| `GET /v1/intel/format-envelopes` | none | Listing tenant format cost envelopes is exposed via the CLI (`opportunities envelopes list`), GraphQL, and MCP (`list_format_envelopes`). |
| `GET /v1/intel/format-envelopes/{format_name}` | none | Inspecting one format cost envelope is exposed via the CLI (`opportunities envelopes show`), GraphQL, and MCP (`get_format_envelope`). |
| `DELETE /v1/intel/format-envelopes/{format_name}` | none | Deleting a format cost envelope is driven via the CLI (`opportunities envelopes delete --yes`), GraphQL, and MCP (`delete_format_envelope`). |
| `POST /v1/intel/opportunities/rank` | none | Running the opportunity ranker is driven via the CLI (`opportunities rank`), GraphQL, and MCP (`rank_opportunities`). |
| `GET /v1/intel/opportunities` | none | Listing saved opportunity ranking reports is exposed via the CLI (`opportunities list`), GraphQL, and MCP (`list_opportunity_reports`). |
| `GET /v1/intel/opportunities/{report_id}` | none | Inspecting one opportunity ranking report is exposed via the CLI (`opportunities show`), GraphQL, and MCP (`get_opportunity_report`). |
| `DELETE /v1/intel/opportunities/{report_id}` | none | Deleting a saved opportunity ranking report is driven via the CLI (`opportunities delete --yes`), GraphQL, and MCP (`delete_opportunity_report`). |
| `GET /v1/music/models` | none | Listing commercial-licensed AI music models, license summaries, and quotas is exposed via the CLI (`music models`), GraphQL, and MCP (`list_music_models`). |
| `POST /v1/music/estimate` | none | Estimating AI music generation spend is exposed via the CLI (`music estimate`), GraphQL, and MCP (`estimate_music`). |
| `POST /v1/music/tracks` | none | Generating an original AI music track is driven via the CLI (`music generate`), GraphQL, and MCP (`generate_music_track`). |
| `GET /v1/music/tracks` | none | Listing tenant-owned AI music tracks is exposed via the CLI (`music list`), GraphQL, and MCP (`list_music_tracks`). |
| `GET /v1/music/tracks/{track_id}` | none | Inspecting one AI music track is exposed via the CLI (`music show`), GraphQL, and MCP (`get_music_track`). |
| `GET /v1/music/tracks/{track_id}/audio` | none | Binary WAV download for an AI music track stays on the CLI (`music download`) and HTTP API. |
| `POST /v1/music/tracks/{track_id}/save-to-library` | none | Promoting a generated music track to the tenant media library is exposed via the CLI (`music save-to-library`) and MCP (`save_music_track_to_library`). |
| `POST /v1/music/tracks/{track_id}/render` | none | Rendering a video with a generated AI music soundtrack is driven via the CLI (`music render`) and MCP (`render_video_with_music_track`). |
| `DELETE /v1/music/tracks/{track_id}` | none | Deleting an owned AI music track is driven via the CLI (`music delete --yes`), GraphQL, and MCP (`delete_music_track`). |
| `GET /v1/link-imports/platforms` | none | Listing supported link-import platforms and policy limits is exposed via the CLI (`link-imports platforms`), GraphQL, and MCP (`list_link_import_platforms`). |
| `POST /v1/link-imports/inspect` | none | Inspecting a candidate link before attested import is exposed via the CLI (`link-imports inspect`), GraphQL, and MCP (`inspect_link_import`). |
| `POST /v1/link-imports` | none | Creating an owner-attested link import requires explicit human rights attestation via the CLI (`link-imports create`), GraphQL, or MCP (`create_link_import`). |
| `GET /v1/link-imports` | none | Listing tenant link imports is exposed via the CLI (`link-imports list`), GraphQL, and MCP (`list_link_imports`). |
| `GET /v1/link-imports/{import_id}` | none | Inspecting one link import is exposed via the CLI (`link-imports show`), GraphQL, and MCP (`get_link_import`). |
| `GET /v1/link-imports/{import_id}/provenance` | none | Reading stored rights attestation provenance for a link import is exposed via the CLI (`link-imports provenance`), GraphQL, and MCP (`get_link_import_provenance`). |
| `POST /v1/link-imports/{import_id}/caption` | none | Queueing a 9:16 captioned render of an imported link is driven via the CLI (`link-imports caption`), GraphQL, and MCP (`caption_link_import`). |
| `DELETE /v1/link-imports/{import_id}` | none | Soft-deleting an owned link import is driven via the CLI (`link-imports delete --yes`), GraphQL, and MCP (`delete_link_import`). |
| `POST /v1/clips/sources/search` | `clip_source_search` | |
| `POST /v1/clips/sources/fetch` | `clip_source_fetch` | |
| `GET /v1/clips/sources` | `clip_source_list` | |
| `GET /v1/clips/sources/{clip_id}` | none | Inspecting one sourced clip record is exposed via the CLI (`clips list` / `show`) and MCP (`clip_source_get`). |
| `POST /v1/clips/sources/takedown` | `clip_source_takedown` | |
| `GET /v1/clips/takedowns` | none | Listing per-tenant takedown records is exposed via the CLI (`clips takedown list`) and MCP (`clip_takedowns_list`). |
| `GET /v1/clips/blocked-sources` | none | Listing blocked sources is exposed via the CLI (`clips takedown blocked`) and MCP (`clip_blocked_sources_list`). |
| `POST /v1/clips/blocked-sources` | none | Blocking a URL, domain, or channel is driven via the CLI (`clips takedown block`) and MCP (`clip_blocked_sources_add`). |
| `DELETE /v1/clips/blocked-sources/{block_id}` | none | Removing a blocked-source rule is driven via the CLI (`clips takedown unblock --yes`) and MCP (`clip_blocked_sources_delete`). |
| `GET /v1/clips/policy` | none | Reading tenant fair-use guardrail policy is exposed via the CLI (`clips policy show`) and MCP (`clip_policy_get`). |
| `PUT /v1/clips/policy` | none | Updating tenant fair-use guardrail policy is a tenant governance change kept on the CLI (`clips policy set`) and MCP (`clip_policy_update`). |
| `GET /v1/clips/policy/audit` | none | Reading the immutable guardrail policy audit trail is exposed via the CLI (`clips policy audit`) and MCP (`clip_policy_audit`). |
| `POST /v1/clips/validate` | none | Dry-run fair-use validation of a storyboard or RenderSpec is exposed via the CLI (`clips plan validate`) and MCP (`clip_guardrails_validate`). |
| `POST /v1/clips/plans` | `clip_source_plan` | |
| `POST /v1/clips/plans/realtime` | `clip_source_realtime` | |
| `GET /v1/clips/plans` | none | Listing clip-sourced storyboard drafts is exposed via the CLI (`clips plan list`). |
| `GET /v1/clips/plans/{plan_id}` | none | Inspecting one clip-sourced storyboard draft is exposed via the CLI (`clips plan show`). |
| `POST /v1/clips/plans/{plan_id}/approve` | none | Human approval of a clip-sourced commentary plan stays with the user via the CLI (`clips plan approve`) and MCP (`clip_plan_approve`) so agents cannot self-approve. |
| `POST /v1/clips/plans/{plan_id}/reject` | none | Rejecting a clip-sourced commentary plan stays with the human reviewer via the CLI (`clips plan reject`). |
| `POST /v1/templates/from-url` | none | Queueing a Style-from-URL extraction job is exposed via the CLI (`templates from-url`), web UI, and MCP (`create_template_from_url`). |
| `GET /v1/templates/from-url` | none | Listing Style-from-URL extraction jobs is exposed via the CLI (`templates from-url-list`) and MCP (`list_templates_from_url`). |
| `GET /v1/templates/from-url/{style_job_id}` | none | Inspecting one Style-from-URL job is exposed via the CLI (`templates from-url-show`) and MCP (`get_template_from_url`). |
| `GET /v1/templates/from-url/{style_job_id}/events` | none | Reading resumable stage progress events is exposed via the CLI (`templates from-url-events`) and MCP (`get_template_from_url_events`). |
| `GET /v1/templates/from-url/{style_job_id}/report` | none | Reading the measurement-cited style report is exposed via the CLI (`templates from-url-report`) and MCP (`get_template_from_url_report`). |
| `GET /v1/templates/from-url/{style_job_id}/preview.png` | none | Binary PNG preview download stays on the CLI (`templates from-url-download`) and HTTP API. |
| `GET /v1/templates/from-url/{style_job_id}/sample.mp4` | none | Binary placeholder sample MP4 download stays on the CLI (`templates from-url-download --sample`) and HTTP API. |
| `PATCH /v1/templates/from-url/{style_job_id}` | none | Editing a Style-from-URL draft before saving is exposed via the CLI (`templates from-url-edit`) and MCP (`update_template_from_url`). |
| `POST /v1/templates/from-url/{style_job_id}/save` | none | Saving an edited draft as a VS-08-008 custom template is exposed via the CLI (`templates from-url-save`) and MCP (`save_template_from_url`). |
| `POST /v1/templates/from-url/{style_job_id}/rerun` | none | Re-running a Style-from-URL job from a specific stage is exposed via the CLI (`templates from-url-rerun`) and MCP (`rerun_template_from_url`). |
| `DELETE /v1/templates/from-url/{style_job_id}` | none | Deleting a Style-from-URL job and cached artifacts is driven via the CLI (`templates from-url-delete --yes`) and MCP (`delete_template_from_url`). |
| `POST /v1/channel-studio/wizard/research-niches` | none | Evaluating candidate faceless channel niches is exposed via the CLI (`channel-studio wizard research`) and MCP (`channel_studio_research_niches`). |
| `POST /v1/channel-studio/wizard/style-frame` | none | Generating a Channel Studio candidate style frame is exposed via the CLI (`channel-studio wizard style-frame`) and MCP (`channel_studio_style_frame`). |
| `GET /v1/channel-studio/wizard/style-frames/{frame_id}` | none | Binary style-frame image download stays on the CLI and HTTP API. |
| `POST /v1/channel-studio/wizard/voice-samples` | none | Generating Channel Studio narrator voice samples is exposed via the CLI (`channel-studio wizard voice-samples`) and MCP (`channel_studio_voice_samples`). |
| `GET /v1/channel-studio/wizard/voice-samples/{sample_id}` | none | Binary voice-sample WAV download stays on the CLI and HTTP API. |
| `POST /v1/channel-studio/channels` | none | Creating a persistent Channel Studio channel brain is exposed via the CLI (`channel-studio create`) and MCP (`create_channel_studio`). |
| `GET /v1/channel-studio/channels` | none | Listing Channel Studio channels is exposed via the CLI (`channel-studio list`) and MCP (`list_channel_studios`). |
| `GET /v1/channel-studio/channels/{channel_id}` | none | Inspecting one Channel Studio channel brain is exposed via the CLI (`channel-studio show`) and MCP (`get_channel_studio`). |
| `PATCH /v1/channel-studio/channels/{channel_id}` | none | Updating a Channel Studio channel brain is exposed via the CLI (`channel-studio update`). |
| `DELETE /v1/channel-studio/channels/{channel_id}` | none | Deleting a Channel Studio channel is driven via the CLI (`channel-studio delete --yes`). |
| `GET /v1/channel-studio/channels/{channel_id}/style-frame` | none | Binary channel style-frame image download stays on the CLI and HTTP API. |
| `POST /v1/channel-studio/channels/{channel_id}/art` | none | Generating Channel Studio profile and banner art is exposed via the CLI (`channel-studio art`) and MCP (`generate_channel_studio_art`). |
| `GET /v1/channel-studio/channels/{channel_id}/art/{kind}` | none | Binary channel art download stays on the CLI and HTTP API. |
| `POST /v1/channel-studio/channels/{channel_id}/episodes` | none | Producing one Channel Studio episode is exposed via the CLI (`channel-studio episode create`) and MCP (`create_channel_studio_episode`). |
| `GET /v1/channel-studio/episodes` | none | Listing Channel Studio episodes is exposed via the CLI (`channel-studio episode list`) and MCP (`list_channel_studio_episodes`). |
| `GET /v1/channel-studio/episodes/{episode_id}` | none | Inspecting one Channel Studio episode is exposed via the CLI (`channel-studio episode show`). |
| `GET /v1/channel-studio/episodes/{episode_id}/files/{filename}` | none | Binary episode artifact download stays on the CLI (`channel-studio episode download`) and HTTP API. |
| `POST /v1/channel-studio/episodes/{episode_id}/approve` | none | Human editorial approval of a Channel Studio episode stays with the user via the CLI (`channel-studio episode approve`) and MCP (`approve_channel_studio_episode`). |
| `POST /v1/channel-studio/episodes/{episode_id}/reject` | none | Human rejection of a Channel Studio episode stays with the user via the CLI (`channel-studio episode reject`). |
| `POST /v1/channel-studio/episodes/{episode_id}/packaging` | none | Generating episode titles, descriptions, and phone-legible thumbnails is exposed via the CLI (`channel-studio episode packaging`) and MCP (`generate_channel_studio_packaging`). |
| `POST /v1/channel-studio/episodes/{episode_id}/packaging/edit-region` | none | Applying a region-targeted thumbnail edit is exposed via the CLI (`channel-studio episode edit-region`) and MCP (`edit_channel_studio_thumbnail_region`). |
| `POST /v1/channel-studio/channels/{channel_id}/batches` | none | Producing a batch of Channel Studio episodes is exposed via the CLI (`channel-studio batch create`) and MCP (`create_channel_studio_batch`). |
| `GET /v1/channel-studio/batches` | none | Listing Channel Studio batches is exposed via the CLI (`channel-studio batch list`). |
| `GET /v1/channel-studio/batches/{batch_id}` | none | Inspecting one Channel Studio batch is exposed via the CLI (`channel-studio batch show`). |
| `POST /v1/channel-studio/thumbnails/legibility` | none | Running the phone-size thumbnail legibility check is exposed via the CLI (`channel-studio legibility`). |
| `GET /v1/colab/status` | none | Inspecting owner-only Colab GPU compute status is exposed via the CLI (`colab status`) and MCP (`colab_status`). |
| `GET /v1/colab/models` | none | Listing commercially licensed Colab GPU models is exposed via the CLI (`colab models`) and MCP (`list_colab_models`). |
| `GET /v1/colab/usage` | none | Inspecting Colab compute-unit ledger usage is exposed via the CLI (`colab usage`) and MCP (`colab_usage`). |
| `GET /v1/colab/jobs` | none | Listing owner-only Colab GPU jobs is exposed via the CLI (`colab jobs`). |
| `GET /v1/colab/jobs/{job_id}` | none | Inspecting one owner-only Colab GPU job is exposed via the CLI (`colab job`). |
| `POST /v1/colab/jobs/comfyui-image` | none | Running a ComfyUI image job on owner-only Colab GPU compute is exposed via the CLI (`colab comfyui-image`) and MCP (`run_colab_comfyui_image`). |
| `POST /v1/colab/jobs/comfyui-video` | none | Running a ComfyUI video job on owner-only Colab GPU compute is exposed via the CLI (`colab comfyui-video`). |
| `POST /v1/colab/jobs/blender-render` | none | Running a Blender render job on owner-only Colab GPU compute is exposed via the CLI (`colab blender-render`). |
| `POST /v1/colab/sessions/{session_id}/disconnect` | none | Disconnecting and deleting a Colab GPU session is exposed via the CLI (`colab disconnect`) and MCP (`colab_disconnect_session`). |
| `POST /v1/director/runs` | none | Starting an Agentic Director production run with per-plan spend cap is exposed via the CLI (`director run`) and MCP (`director_run`). |
| `GET /v1/director/runs` | none | Listing tenant Agentic Director runs is exposed via the CLI (`director list`) and MCP (`list_director_runs`). |
| `GET /v1/director/runs/{run_id}` | none | Inspecting one Agentic Director run's status, task list, and budget is exposed via the CLI (`director status`) and MCP (`director_status`). |
| `GET /v1/director/runs/{run_id}/events` | none | Streaming or cursor-polling Agentic Director run events is exposed via the CLI (`director status --events`) and MCP (`director_events`). |
| `GET /v1/director/runs/{run_id}/log` | none | Inspecting one Agentic Director run's full production log (factcheck, critiques, costs, not_verified) is exposed via the CLI (`director log`) and MCP (`director_log`). |
| `POST /v1/director/runs/{run_id}/approve` | none | Human editorial approval, rejection, or revision of an Agentic Director run stays with the user via the CLI (`director approve`) and MCP (`director_approve`). |
| `GET /v1/director/runs/{run_id}/files/{filename}` | none | Binary publish-kit artifact download stays on the CLI (`director download`) and HTTP API. |
