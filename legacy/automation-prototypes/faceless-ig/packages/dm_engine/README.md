# dm_engine

Listens for trigger comments on our posts → sends affiliate-link DM to the commenter. Highest-leverage layer in the funnel; click-through 5–15× bio-link.

## Flow

```
post goes live (poster/)
        │
        ▼
poll our_post.comments every 5–10 min (instagrapi)
        │
        ▼
filter: comment text matches niche.trigger_words (e.g. "link", "info", "yes")
        │
        ▼
send DM via instagrapi  →  if 4xx, fall back to instagram_private_api
        │
        ▼
log to dms table: account, post, target_username, trigger_word, sent_at
        │
        ▼
DM body includes bio_router URL with attribution params:
   https://bio.example.com/r/{slug}?a={account}&p={post}&u={username}
```

## Why two libraries

`instagrapi` is primary. When IG patches break its DM endpoint (happens
every few months), `ping/instagram_private_api` usually still works for
its lower-level `direct_thread_send_*` calls. We never use both for the
same account in the same run — only as fallback.

## Trigger words

Set per niche in `config/niches.yml`:

```yaml
niches:
  stoicism:
    trigger_words: ["LINK", "INFO", "YES", "MEN"]
```

Case-insensitive substring match. Keep short — long words feel scripted.

## Rate limits

- 10 DMs/hour/account max (IG flags higher rates)
- 200 ms jitter between sends
- Skip if same user already DM'd in last 30 days (table-level check)
