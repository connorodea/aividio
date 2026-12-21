# Content providers and live limitations

## Sources

The starter configuration uses official publisher feeds:

- OpenAI: <https://openai.com/news/rss.xml>
- GitHub: <https://github.blog/feed/>

These endpoints were checked on October 26, 2026. Web retrieval identified the
expected XML MIME types (`text/xml` and `application/rss+xml`), but its parser
does not render XML. OpenAI's [news page](https://openai.com/news/) also exposes
an RSS link. This verifies endpoint identity; it does not constitute a live
end-to-end test of this package from the deployment host.

Discovery fetches each source page, uses its article text rather than RSS copy,
and selects only dated entries within the configured age window. An unavailable,
blocked, future-dated or undated source is skipped. Feeds and article redirects
must stay within the page's `allowed_domains`. No source means no generated post.

`discover` returns articles newest first. The orchestrator should consider more
than one candidate when the first article is unrelated to the page or fails
verification. A single unsuitable article should not block all future slots.

## Text generation

The provider calls an HTTPS OpenAI-compatible `/chat/completions` endpoint.
Configure the model explicitly and store its key in the named environment
variable. The optional `LLM_BASE_URL` environment variable overrides `base_url`.
The API uses JSON mode followed by local validation; JSON mode itself does not
enforce the application's schema. See the
[official endpoint reference](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create).

Each post makes a writer call and a separate verifier call. Article contents are
untrusted data. Source identity, short verbatim evidence, supported numbers,
public-copy length and required fields are checked locally. The verifier checks
the entire public draft against the source and receives the owner-configured
niche. Its decision is another model judgment, not independent proof that a
publisher's claim is true. Unverified claims and ambiguous decisions are rejected.

Optional per-page `topic_tags` provide a controlled vocabulary, for example
`["ai", "automation", "productivity", "developer tools"]`. Generated tags must
belong to that vocabulary when configured. Use matching tags in affiliate offers;
the offer selector compares tags, not semantic similarity.

## Photos

A Pexels key enables portrait photo search. The package retrieves a photo from
`images.pexels.com` and stores the photographer, original photo-page URL and
license URL. The caption credit includes the photo-page link and identifies the
image as illustrative. API and license references:

- <https://www.pexels.com/api/documentation/>
- <https://www.pexels.com/license/>

Stock images should illustrate a topic without implying the pictured person
endorses an affiliate product or has a sensitive condition. Image queries request
neutral objects and workspaces. A stock-search result is not a visual endorsement
or an independently checked depiction of the reported event.

## Deployment checks

No live model or photo-provider call was completed during package construction
because provider credentials were not available. Validate one complete generated
post on the deployment host before enabling automatic publication. Feed access,
provider permissions, model support, network connectivity and API budgets are
deployment requirements. Responses are bounded; private network destinations,
credential-bearing redirects and unsupported photo hosts are rejected.
