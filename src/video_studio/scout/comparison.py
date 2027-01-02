"""Portable Markdown export. Keep commercial hypotheses separate from observed traffic."""

from statistics import median

from video_studio.scout.business import Assumptions, Candidate, analogues, audience, cost, rank, score
from video_studio.scout.collection import Interest, source


def result(receipts: float, expense: float) -> str:
    profit = receipts - expense
    margin = f"{profit / receipts:.1%}" if receipts else "n/a"
    return f"{profit:,.2f} ({margin})"


def channel_notes(sample: dict) -> list[str]:
    rows = sample["videos"]
    recent = [v for v in rows if v["recent"]]

    def typical(items):
        return median(v["views"] for v in items) if items else "unknown"

    return [
        f"## YouTube relevance sample · {sample['query']} · {sample['collected']}",
        "",
        f"{len(rows)} videos across {len({r['channel'] for r in rows})} channels. "
        f"Median cumulative views {typical(rows)}. Channels created within 365 days account for "
        f"{len({r['channel'] for r in recent})} channels and {len(recent)} videos "
        f"with median views {typical(recent)}. Missing creation dates on "
        f"{sum(r['recent'] is None for r in rows)} videos.",
        "One search page. Upload ages and formats vary. This sample cannot establish saturation or typical outcomes.",
        "",
        *[
            f"- [Video]({v['url']}) · {v['views']} views · channel {v['channel']} created {v['created'] or 'unknown'}"
            for v in rows
        ],
        "",
    ]


def report(
    rows: list[Candidate],
    data: dict[str, Interest],
    p: Assumptions,
    sample: dict | None = None,
    variants: list[Candidate] | None = None,
) -> str:
    first = next(iter(data.values()))
    lines = [
        "# Faceless channel research",
        "",
        f"{len(rows)} candidates · USD per month · **Low commercial confidence throughout**",
        "",
        "Treat the leaders as pilot candidates. No customer commitments, verified RPM, sponsor bids or "
        "channel earnings. Audience interest is measured separately and never enters the commercial scores.",
        "",
        f"Estimated cost for {p.videos} original videos includes ${p.hourly:g}/hour labor, "
        f"${p.assets_per_video:g}/video assets and ${p.overhead:g} overhead. Managed work adds "
        f"{p.account_hours:g} hours. Profit is before taxes and acquisition. No probability assigned.",
        "",
        f"Stress multiplies labor by {p.labor_stress:g}. Flat removes competition differences. "
        "Scores are out of 100. Ties favor lower cost then name. See [inputs](model.json) "
        "and [method](../README.md). [Initial business cases](cases.md) cover the original inputs.",
        "",
    ]
    for model in ("owned", "managed"):
        order = rank(rows, p, model)
        stressed = rank(rows, p, model, p.labor_stress)
        flat = rank([c.model_copy(update={"saturation": 3}) for c in rows], p, model)
        flat_ranks = {c.niche: i for i, c in enumerate(flat, 1)}
        revenues = p.owned_receipts if model == "owned" else (p.fee,)
        label = "Owned" if model == "owned" else "Managed"
        lines += [
            f"## {label} · top 10",
            "",
            "Profit (margin) at hypothetical monthly receipts. Cost is the break-even revenue. "
            + (
                "The fee assumes one paying customer. No sale means no fee."
                if model == "managed"
                else "Receipts are stress tests, independent of readership and monetization eligibility."
            ),
            "",
            "|#|Niche|Score|Stress rank|Flat rank|Cost|"
            + "".join(f"At ${r:g}|" for r in revenues)
            + f"Stress cost|Stress profit at ${revenues[len(revenues) // 2]:g}|",
            "|---" * (8 + len(revenues)) + "|",
        ]
        for i, c in enumerate(order[:10], 1):
            base = cost(c, p, model)
            high = cost(c, p, model, p.labor_stress)
            lines.append(
                f"|{i}|{c.niche}|{score(c, p, model):.2f}|{stressed.index(c) + 1}|{flat_ranks[c.niche]}|"
                f"{base:.2f}|"
                + "".join(f"{result(r, base)}|" for r in revenues)
                + f"{high:.2f}|{result(revenues[len(revenues) // 2], high)}|"
            )
        lines += ["", f"### {label} pilot cases", ""]
        for c in order[:3]:
            mean, growth = audience(data[c.article])
            lines += [
                f"**{c.niche}** · {c.hook}. Use a narrated worked example with original diagrams. "
                f"Allow {c.hours:g} hours per episode. Review priority — {c.risk.lower()}. "
                f"Related article averages {mean:,.0f} monthly views ({growth} year over year).",
                "",
            ]
            if model == "owned":
                lines += [
                    f"Test {c.offer.lower()} as a sponsor or referral category. "
                    f"Require ${cost(c, p, model) / p.videos:.2f} in net receipts per new episode on average "
                    "to cover monthly spend without back-catalog income. Verify program eligibility, "
                    "retention and attributable conversions before scaling.",
                    "",
                ]
            else:
                lines += [
                    f"Buyer hypothesis — {c.buyer}. Use a {c.offer.lower()} walkthrough to drive demos. "
                    f"At ${p.fee:g}, {(p.fee - cost(c, p, model)) / p.hourly:.1f} additional labor hours "
                    "remain before break-even (negative means already over budget). Require paid acceptance "
                    "and track qualified leads and revision time before renewal.",
                    "",
                ]
    peers = analogues(data)
    lines += [
        "## All candidates · ordered by observed article interest",
        "",
        f"English Wikipedia user pageviews, 24 months from {first.start}. Mean for the final 12 months "
        "and change from the previous 12. High confidence in recorded counts, low in transfer to video. "
        "Peer is the nearest traffic pattern, useful for checking shared shifts. "
        "YouTube demand, saturation and entrant outcomes remain unknown outside any attached sample.",
        "",
        "|Article and API record|Collected UTC|Monthly|YoY|Traffic peer|Owned rank|Managed rank|"
        f"Owned cost|Owned profit (margin) at ${p.owned_receipts[1]:g}|Managed cost|Managed profit (margin)|",
        "|---" * 11 + "|",
    ]
    own = rank(rows, p, "owned")
    managed = rank(rows, p, "managed")
    for c in sorted(rows, key=lambda c: -audience(data[c.article])[0]):
        d = data[c.article]
        mean, growth = audience(d)
        lines.append(
            f"|[{c.niche}]({source(c.article, d.start)})|{d.collected}|{mean:,.0f}|{growth}|"
            f"{peers.get(c.article, '—').replace('_', ' ')}|{own.index(c) + 1}|{managed.index(c) + 1}|"
            f"{cost(c, p, 'owned'):.2f}|{result(p.owned_receipts[1], cost(c, p, 'owned'))}|"
            f"{cost(c, p, 'managed'):.2f}|{result(p.fee, cost(c, p, 'managed'))}|"
        )
    lines += [
        "",
        "## Commercial assumptions · 1 to 5",
        "",
        "Higher means stronger, including higher competitive pressure under saturation. "
        "Fit is a willingness-to-pay hypothesis. [Full input sheet](candidates.csv).",
        "",
        "|Niche|Ads|Sponsor|Affiliate|Saturation|Automation|Life|Fit|Hours|Buyer|Offer|",
        "|---" * 11 + "|",
    ]
    for c in own:
        lines.append(
            f"|{c.niche}|{c.ads}|{c.sponsor}|{c.affiliate}|{c.saturation}|{c.automation}|"
            f"{c.life}|{c.fit}|{c.hours:g}|{c.buyer}|{c.offer}|"
        )
    if variants:
        lines += ["", "## AI suggestions · inherited scores only, excluded from rankings", ""]
        for c in variants:
            lines.append(
                f"- {c.niche} ({c.article}) · {c.hook} · owned {score(c, p, 'owned')} "
                f"· managed {score(c, p, 'managed')}"
            )
    if sample:
        lines += ["", *channel_notes(sample)]
    return "\n".join(lines) + "\n"
