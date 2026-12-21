# warm

Account-warming bot. Runs a real Chrome via **Selenium-Wire** routed through scrape.do, mimicking human behavior on a fresh IG account for 5–7 days before any automated posting begins.

## Why this is its own package

The first week of an IG account's life sets its trust score. Bot-style API logins from `instagrapi` on day 1 = swift shadowban or checkpoint. A real Chrome session that scrolls reels, taps stories, likes a few posts, follows a handful of accounts — through the *same* sticky residential IP the account will later post from — looks like a human discovering Instagram for the first time.

After warming, the account graduates to `poster/` (instagrapi) for production posting.

## What it does

```
day 1:  open Chrome, login (manual or saved cookie), scroll feed 5 min, exit
day 2:  scroll feed 8 min, like 3 posts, view 5 stories
day 3:  follow 5 niche accounts, view their stories, like 6 posts
day 4:  scroll reels for 10 min, save 2 posts, comment "🔥" on 1 (be sparing)
day 5:  view 1 video DM (none yet — visit Explore instead), like 8 posts
day 6:  post 1 story (a non-affiliate photo — establishes credibility)
day 7:  graduate to poster/
```

Per-day routines live in `routines.yml`. Sleep jitter between every action (1–4s) is non-negotiable.

## CLI

```bash
warm provision --account stoicfuel       # set up Chrome profile + saved-cookies dir
warm run --account stoicfuel --day 1     # run day-1 routine
warm graduate --account stoicfuel        # mark warmed, hand off to poster/
```

## Headed vs headless

Default = **headed** (visible Chrome window) on day 1 so you can solve any login captcha by hand. Days 2-7 can run headless.

## Per-account Chrome profile

Each account has its own `~/.faceless-ig/chrome-profiles/<account>/` so cookies, local storage, and history persist across days. Same scrape.do session id = same residential IP. Together, it looks like a single user on a single device with a stable home network.
