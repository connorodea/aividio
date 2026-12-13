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
