# Instagram publishing and affiliate operating requirements

Reviewed October 26, 2026, America/Denver. These notes describe the official API integration implemented in `faceless_ig/publisher.py`. No account was connected or published to while building or testing this package.

## Account and login choice

Use an Instagram professional account: Business or Creator. Personal accounts are not the publishing target. Configure a Meta application, obtain permissions for the account, and set the API version explicitly from the application's supported versions. Do not assume that a token for one login method works with the other.

| Route | API host | Publishing scopes | Configuration implication |
| --- | --- | --- | --- |
| Instagram Login | `graph.instagram.com` | `instagram_business_basic`, `instagram_business_content_publish` | Does not require a linked Facebook Page. This package uses it for editorial posts only. |
| Facebook Login | `graph.facebook.com` | `instagram_basic`, `instagram_content_publish`, `pages_read_engagement` | Use a linked Facebook Page and the relevant account/Page authorization. This package uses this route for affiliate posts requiring the paid-partnership label. |

Additional permissions can be needed for discovering Pages and accounts or for obtaining insights; those are distinct from posting a known account ID. Development-mode access and access for accounts outside your app roles differ; complete Meta's applicable access/review requirements when onboarding other people's accounts. Instagram Login's get-started guide identifies the logged-in account using the `user_id,username` fields. [1][2][3]

The v0.2 identity read now follows those route-specific fields: Instagram Login requests `user_id,username`; Facebook Login requests `id,username`. Both return a normalized `{id, username}` record to the orchestrator. The configured account ID and expected username must agree with the returned identity before publication.

## Affiliate posts need both forms of disclosure

Instagram's help pages say posts featuring affiliate links should use the Paid partnership label; a tagged business partner is not required. The publishing guide documents `is_paid_partnership=true` for a label-only post. Meta's changelog identifies branded-content publishing parameters as Facebook Login-specific. Accordingly, the client blocks `is_affiliate=True` for Instagram Login and sets the paid-partnership parameter on the Facebook Login route. Enable branded-content tools and confirm account eligibility. An account rejection is a configuration issue to resolve, not a reason to silently drop the label. [4][5][6]

The caption should also disclose the commission near its beginning, before any truncation. Example: **“Ad — I may earn a commission if you buy through the link in my bio.”** An endorsement in the image should carry a visible ad disclosure in the image as well. FTC guidance says disclosures belong with the endorsement, should be easy to understand, and should not depend on opening the “more” text. A platform label alone is not a substitute for a clear disclosure. Do not invent personal product experience or unsupported performance, health, or earnings claims. [7]

## Image and publishing lifecycle

This package targets JPEG feed cards at 1080 × 1350 pixels, a 4:5 ratio. Official media specifications allow feed ratios from 4:5 through 1.91:1, list a maximum image size of 8 MB, and require sRGB. JPEG is supported; do not give the API an HTML page or a PNG renamed `.jpg`. The source must be retrievable on a public server when Meta fetches it. Keep the asset available throughout processing; protect private source files separately. Captions have a 2,200-character limit. [4][8]

1. Create a container with `POST /{ig_user_id}/media`, sending `image_url` and `caption`.
2. Persist the returned container ID before taking another action.
3. Read `GET /{container_id}?fields=status_code`. `FINISHED` is ready to publish; `IN_PROGRESS` requires waiting; `PUBLISHED` means it is already live. `ERROR` or `EXPIRED` is not ready.
4. Persist publish intent, then call `POST /{ig_user_id}/media_publish` with `creation_id` once.
5. Persist the published media ID. After a timeout or ambiguous response, read container status and recent account media before any further write. [4][9][10]

Containers expire if not published within 24 hours. Do not create one days ahead and assume it will remain valid. The client has no automatic POST retries. A transport failure, server failure, truncated response, or missing write ID raises `PublishUncertain`. The orchestrator must retain this uncertainty and reconcile it; not finding a match in the latest 100 posts does not prove that the publish failed. [9]

### Structured failures and backoff in v0.2

`PublisherError` exposes `http_status`, `api_code`, `api_subcode`, `retryable`, and `retry_after` without retaining API response messages, signed URLs or tokens. `retry_after` is a parsed number of seconds, bounded to one day. HTTP 429, documented request-limit codes and transient read failures can trigger the orchestrator's cooldown. An explicit authorization/expired-token rejection requires configuration repair. A definite HTTP 400 rejection is different from an uncertain write outcome. [18]

`PublishUncertain` remains non-retryable even when caused by a transient server failure: the server may already have committed the publication. Reconciliation must precede any further publishing action. Each method performs one request attempt; the client does not sleep, loop, refresh tokens or retry a write itself.

## Quotas and analytics

The current publishing guide contains inconsistent limits in different sections: 100 API posts per rolling day in the general description and 50 in a carousel section. The implementation therefore queries `/{ig_user_id}/content_publishing_limit?fields=quota_usage,config` and reads the account's actual `quota_total` and `quota_duration`. No global posting allowance is hardcoded. [4][11]

For measurement, separate content metrics from money: reach, saves, shares and views are content signals; tracked outbound clicks, affiliate conversions and approved commissions determine commercial results. Instagram does not report affiliate revenue. Some account insights are unavailable below 100 followers, and unavailable data can be an empty dataset rather than zero. Do not turn missing metrics into zero or assume unsupported metric names. Store dated snapshots because the account insight history available through the API is limited. `instagram_business_manage_insights` applies to the Instagram Login route; Facebook Login uses its own insight permissions. [12][13]

### Read-only measurement methods in v0.2

| Method | Behavior |
| --- | --- |
| `media_details(media_id)` | Requests the media ID, caption, permalink, timestamp, media type, surface, owner/username and target-media like/comment counts. Hidden or omitted counts stay `None`. No verifiable owner means the read fails closed. |
| `media_insights(media_id, metrics=None)` | Defaults to `reach`, `saved`, `shares`. Queries each requested metric separately using `period=lifetime`; returns `metrics`, `available`, `unavailable`, `unavailable_reasons`, `media_id`, `period`, and a UTC `fetched_at`. |

The optional explicitly supported insight names are `total_views`, `total_likes`, and `total_comments`. Current Meta documentation distinguishes these wider-scope totals from target-media fields such as `like_count` and `comments_count`; a total can include other surfaces or promoted distribution. The client does not silently translate `views`, `impressions`, `plays`, or another old metric name to one of these totals. Availability still depends on API version, account, content type and permissions. [12][13][19]

An empty metric dataset is unavailable, not zero. A measured `0` is preserved as zero. The client accepts a single lifetime aggregate from `values[0].value` or `total_value.value`; it never sums an arbitrary time series or presents a daily figure as a lifetime total. Unsupported optional metric parameters can be recorded as unavailable, while authorization errors, a missing/inaccessible media object, rate limiting and transport errors are raised to the scheduler. Partial results from a request sequence that later hits a rate limit are not returned as a complete snapshot.

For image/feed measurements, request the applicable insight permissions in addition to basic access:

| Login route | Insight permissions |
| --- | --- |
| Instagram Login | `instagram_business_basic`, `instagram_business_manage_insights` |
| Facebook Login | `instagram_basic`, `instagram_manage_insights`, `pages_read_engagement` |

Check permissions and the owning professional account during commissioning. A successful publishing call does not prove that insight permissions were granted. A successful read of a public media ID does not by itself establish that the media belongs to the configured page. Meta documents that `owner` is returned for the requesting creator and otherwise `username` is returned; the application must compare all present ownership fields with its verified account before associating a media ID with a local post. [12][19]

The measurement adapter was validated using realistic API envelopes and simulated failure responses. No live account was queried during this development run.

Instagram Login long-lived tokens are documented as lasting 60 days; refresh requires a token at least 24 hours old that has not expired. The stateless publisher accepts the token supplied by the application and does not refresh or persist tokens. Set up secret rotation/refresh appropriate to the chosen login method before unattended publishing. [14][15]

## Starter commercial fit

An AI/productivity page with practical workflow examples is a reasonable starting choice for this project because posts can lead directly to relevant software trials and templates. This is a design judgment, not a claim about assured audience growth or revenue. n8n and Make both publish affiliate-program pages, so the product category has actual offers available; joining a program and obtaining an approved tracking URL are separate steps. Never fabricate an affiliate ID or mark an unapproved offer as active. Current program terms and attribution rules should be captured when the offer is added and periodically rechecked. [16][17]

## Source links and retrieval limitations

The sources below are primary platform, regulator, or vendor pages. FTC and vendor content was accessible directly. Several Meta documentation pages could not be opened by the research tool; the relevant statements were verified through the search engine's indexed official-page excerpts. The account-specific live integration remains untested until credentials and a public media host are configured.

1. [Instagram API with Instagram Login](https://developers.facebook.com/documentation/instagram-platform/instagram-api-with-instagram-login)
2. [Get started with Instagram Login](https://developers.facebook.com/documentation/instagram-platform/instagram-api-with-instagram-login/get-started)
3. [Instagram Platform overview](https://developers.facebook.com/documentation/instagram-platform/overview)
4. [Content publishing](https://developers.facebook.com/documentation/instagram-platform/content-publishing)
5. [About labels on paid partnership posts](https://help.instagram.com/1317960375957564/)
6. [Instagram Platform changelog](https://developers.facebook.com/documentation/instagram-platform/changelog)
7. [FTC: Disclosures 101 for Social Media Influencers](https://www.ftc.gov/business-guidance/resources/disclosures-101-social-media-influencers)
8. [IG User Media](https://developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-user/media)
9. [IG Container](https://developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-container)
10. [IG User Media Publish](https://developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-user/media_publish)
11. [IG User Content Publishing Limit](https://developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-user/content_publishing_limit)
12. [Instagram Platform insights](https://developers.facebook.com/documentation/instagram-platform/insights)
13. [Instagram Media Insights](https://developers.facebook.com/documentation/instagram-platform/reference/instagram-media/insights)
14. [Exchange access token](https://developers.facebook.com/documentation/instagram-platform/reference/access_token)
15. [Refresh access token](https://developers.facebook.com/documentation/instagram-platform/reference/refresh_access_token)
16. [n8n affiliate program](https://n8n.io/affiliates/)
17. [Make affiliate program](https://www.make.com/affiliate)
18. [Graph API rate limits](https://developers.facebook.com/docs/graph-api/overview/rate-limiting/)
19. [IG Media object fields and ownership](https://developers.facebook.com/documentation/instagram-platform/reference/instagram-media)
20. [Meta-owned Postman collection: media insights](https://www.postman.com/meta/instagram/request/23987686-0089d9e0-6141-4f69-a967-9d4c1c277ec9)
