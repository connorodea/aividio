# Integration Runbook
1. Import video_studio_tracker.xlsx into Google Sheets (native conversion). Keep tab names and canonical Task IDs.
2. Create Linear project Video Studio. Create issues from tasks_import.csv or plan.json. Prefix titles with IDs. Create phase labels P0-P5. Store Linear issue IDs in Tasks tab.
3. Create Todoist project Video Studio - Next Actions. Only create personal reviews, approvals and reminders; reference canonical IDs.
4. Run a self-hosted scheduled sync worker (cron/Celery beat; never GitHub Actions). Use Linear GraphQL API, Google Sheets API and Todoist REST API.
5. Linear is authoritative for task status, owner and engineering evidence. Sheets is authoritative for budget and risks. Todoist is authoritative for personal due dates.
6. Persist ID mappings (task_id, linear_id, todoist_id, last_sync, checksum). Use idempotent upserts, pagination, rate limit backoff, retries, dry-run, and audit logs. Never automatically delete tasks.
7. Sync Linear -> Sheets every 30 minutes; only items explicitly tagged personal-action -> Todoist. Resolve conflicts by field ownership.
8. Daily review blocked P0 tasks. Weekly review milestones, unit cost per render, security and license gates.
