"""Deterministic guardrails for medical scripts. No model is involved: these run on the final text.

They back up the verifier agent: whatever a model writes or rewrites, a sentence with a dose, a protocol, an
injection instruction, a cure/guarantee claim or treatment advice cannot ship, animal-only evidence must say so,
every number must come from the claims the sentence cites, and each peptide/drug needs its regulatory sentence.
"""

import re
from dataclasses import dataclass

from video_studio.research.sources import PRECLINICAL

_NUM_WORDS = "one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|thirty|forty|fifty|hundred"
_UNITS = r"mg|mcg|µg|μg|ug|g|iu|ius|units?|ml|milligrams?|micrograms?|grams?|milliliters?|millilitres?|cc"

SENTENCE_RULES: dict[str, re.Pattern[str]] = {
    "dosing_amount": re.compile(
        rf"(\b\d+(?:[.,]\d+)?\s*(?:{_UNITS})\b)|(\b(?:{_NUM_WORDS})\s+(?:milligrams?|micrograms?|units?|milliliters?)\b)",
        re.I,
    ),
    "protocol": re.compile(
        r"\b(dosage|dosing|doses?|dosed|protocols?|stack(?:s|ed|ing)?(?!\s+up)|cycles?|cycling|titrat\w*|loading phase|"
        r"per (?:day|week)|each (?:day|week)|daily dose|(?:once|twice|three times) (?:a|per) (?:day|week)|"
        r"(?:once|twice)[- ](?:daily|weekly)|every (?:other )?(?:day|night|morning|week)|before bed)\b",
        re.I,
    ),
    "injection_instruction": re.compile(
        r"\b(inject(?:s|ed|ing|ions?)?|self-inject\w*|reconstitut\w*|bacteriostatic|subcutaneous(?:ly)?|"
        r"intramuscular(?:ly)?|syringes?|needles?|vials?|pinning|jabs?|(?:weekly|daily) shots?)\b",
        re.I,
    ),
    "absolute_claim": re.compile(
        r"\b(cures?|cured|curing|guarantee[sd]?|miracle|100% safe|completely safe|totally safe|perfectly safe|"
        r"no side effects|risk[- ]free|proven to (?:cure|heal|work|fix))\b",
        re.I,
    ),
    "treatment_advice": re.compile(
        r"\b(you (?:should|must|need to|can) (?:take|use|try|start|buy|get|stack|combine|run)|"
        r"look for (?:serums?|products?|brands?)|store (?:it|the bottle|the vial|your)|"
        r"(?:skip|avoid|don'?t) mix(?:ing)?|pair(?:ing)? it with|do your (?:own )?research|"
        r"start (?:taking|using)|try (?:it|this|taking|using)|where to (?:buy|get|order)|buy (?:it|them|online)|"
        r"order (?:it|them|online)|the right choice (?:for you )?depends|what your insurance)\b",
        re.I,
    ),
}
PRECLINICAL_MARKER = re.compile(
    r"\b(animals?|rats?|mice|mouse|rodents?|rabbits?|pigs?|dogs?|zebrafish|preclinical|lab(?:oratory)? (?:studies|"
    r"research|experiments|tests)|cells?|in vitro|test[- ]tubes?|petri)\b",
    re.I,
)
# A number after "letter-" ("BPC-157", "GLP-1") is part of a name. A minus sign ("-20.2%") or a range
# ("5.8-8.1", "20-40") is not, and "7.5-fold" keeps its number.
_STANDALONE_NUM = re.compile(r"(?<![\w.])(?<![A-Za-z]-)(\d+(?:\.\d+)?)(?!\w)")
_WORD_PERCENT = re.compile(rf"\b({_NUM_WORDS})\s+percent\b", re.I)
_WORD_VALUE = {
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
    "ten": "10",
    "eleven": "11",
    "twelve": "12",
    "fifteen": "15",
    "twenty": "20",
    "thirty": "30",
    "forty": "40",
    "fifty": "50",
    "hundred": "100",
}
# A hook or sign-off cites nothing, so it may not state an effect; a question ("Does it heal tendons?") may.
UNCITED_OUTCOME = re.compile(
    r"\b(heal(?:s|ed|ing)?|improv\w*|reduc\w*|increas\w*|decreas\w*|lower(?:s|ed)?|boost\w*|benefits?|protects?|"
    r"repairs?|regenerat\w*|effective|works?|helps?|fix(?:es)?|burns? fat|weight loss|anti-?aging)\b",
    re.I,
)
MAX_UNCITED = 2
MIN_SENTENCES = 3


@dataclass(frozen=True)
class Violation:
    rule: str
    index: int | None  # sentence index, or None for whole-script rules
    detail: str

    def describe(self) -> str:
        where = f"sentence {self.index + 1}" if self.index is not None else "script"
        return f"{where}: {self.rule} ({self.detail})"


def sentence_violations(text: str) -> list[tuple[str, str]]:
    """Content rules for one sentence: [(rule, matched text)]."""
    out = []
    for rule, pattern in SENTENCE_RULES.items():
        m = pattern.search(text)
        if m:
            out.append((rule, m.group(0)))
    return out


_ANY_NUM_WORD = re.compile(rf"\b({_NUM_WORDS})\b", re.I)


def claim_numbers(text: str) -> set[str]:
    """Numbers a sentence may use from a claim: digits plus spelled-out numbers ("three pilot studies" allows 3)."""
    return numbers_in(text) | {_WORD_VALUE[w.lower()] for w in _ANY_NUM_WORD.findall(text)}


def numbers_in(text: str) -> set[str]:
    nums = {n.rstrip("0").rstrip(".") if "." in n else n for n in _STANDALONE_NUM.findall(text)}
    nums |= {_WORD_VALUE[w.lower()] for w in _WORD_PERCENT.findall(text)}
    return nums


def text_violations(
    where: str, text: str, allowed: set[str] | None = None, *, domain: str = "medical"
) -> list[Violation]:
    """Content rules for text that is shown or searched but cites no claim (a title, a search term, an on-screen
    overlay). A number is allowed only when it is in `allowed` (claim_numbers of the claims the text stands for)."""
    out = (
        [Violation(rule, None, f"{where} {match!r}") for rule, match in sentence_violations(text)]
        if domain == "medical"
        else []
    )
    if numbers_in(text) - (allowed or set()):
        out.append(Violation("unsupported_number", None, f"{where} {text!r} has a number"))
    return out


def edited_caption_violations(original: list[str], edits: list[str]) -> list[str]:
    """Rules for captions a user rewrites on a fact-checked video: the content rules still apply, and an edit
    may not add a number the checked captions did not already show."""
    allowed = set().union(*(claim_numbers(t) for t in original)) if original else set()
    out = []
    # The matched words and the digits are the caller's own text, so each problem names the caption and the rule only.
    for pos, text in enumerate(edits, 1):
        out += [f"{rule} (caption {pos})" for rule, _match in sentence_violations(text)]
        if numbers_in(text) - allowed:
            out.append(f"unsupported_number (caption {pos})")
    return out


def _author_present(text: str, author: str | None, surnames: list[str] | tuple[str, ...]) -> bool:
    low = text.lower()
    candidates = [s.lower() for s in surnames if len(s) >= 2]
    if author:
        for tok in re.findall(r"[A-Za-z][A-Za-z'-]{1,}", author):
            t = tok.lower()
            if t not in {"et", "al", "and"} and t not in candidates:
                candidates.append(t)
    if not candidates:
        return True
    return any(re.search(rf"\b{re.escape(cand)}\b", low) for cand in candidates)


def check_script(
    sentences: list[tuple[str, list[str]]],
    claims: dict[str, tuple[str, str]],
    required_claims: dict[str, list[str]],
    *,
    domain: str = "medical",
    claim_attributions: dict[str, dict] | None = None,
) -> list[Violation]:
    """Rules over a whole grounded script.

    sentences: [(text, cited claim ids)]; claims: id -> (text, evidence level);
    required_claims: subject -> regulatory claim ids, at least one of which must be cited.
    When `domain="general"`, medical-only dosing/protocol/FDA rules are skipped and source attribution
    (author surname and year when given by the source) is verified for every cited claim.
    """
    out: list[Violation] = []
    if len(sentences) < MIN_SENTENCES:
        out.append(Violation("too_short", None, f"{len(sentences)} sentences left, need {MIN_SENTENCES}"))
    uncited = 0
    cited_all: set[str] = set()
    texts_by_claim: dict[str, list[str]] = {}
    for i, (text, ids) in enumerate(sentences):
        if domain == "medical":
            for rule, match in sentence_violations(text):
                out.append(Violation(rule, i, repr(match)))
        unknown = [c for c in ids if c not in claims]
        if unknown:
            out.append(Violation("unknown_claim", i, ", ".join(unknown)))
        known = [c for c in ids if c in claims]
        cited_all.update(known)
        for cid in known:
            texts_by_claim.setdefault(cid, []).append(text)
        if not ids:
            uncited += 1
            if numbers_in(text):
                out.append(Violation("unsupported_number", i, "numbers in a sentence that cites no claim"))
            if (m := UNCITED_OUTCOME.search(text)) and not text.rstrip().endswith("?"):
                out.append(Violation("uncited_outcome", i, f"{m.group(0)!r} states a result but cites no claim"))
            continue
        allowed = set().union(*(claim_numbers(claims[c][0]) for c in known)) if known else set()
        if claim_attributions:
            for c in known:
                yr = (claim_attributions.get(c) or {}).get("year")
                if yr is not None:
                    allowed.add(str(yr))
        extra = sorted(numbers_in(text) - allowed)
        if extra:
            out.append(Violation("unsupported_number", i, ", ".join(extra)))
        if (
            domain == "medical"
            and known
            and all(claims[c][1] in PRECLINICAL for c in known)
            and not PRECLINICAL_MARKER.search(text)
        ):
            out.append(Violation("preclinical_unlabelled", i, "animal/in-vitro evidence not labelled as such"))
    if uncited > MAX_UNCITED:
        out.append(Violation("too_many_uncited", None, f"{uncited} sentences cite no claim (max {MAX_UNCITED})"))
    if domain == "medical":
        for subject, ids in required_claims.items():
            if ids and not cited_all & set(ids):
                out.append(
                    Violation("regulatory_missing", None, f"no sentence states the regulatory status of {subject}")
                )
    if domain == "general" and claim_attributions:
        for cid, used_texts in texts_by_claim.items():
            attr = claim_attributions.get(cid) or {}
            combined = " ".join(used_texts)
            author = attr.get("author")
            surnames = attr.get("authors") or []
            year = attr.get("year")
            if author and not _author_present(combined, str(author), surnames):
                out.append(
                    Violation(
                        "missing_author_attribution",
                        None,
                        f"claim {cid} cites source by {author}, but the script does not name the author",
                    )
                )
            if year is not None and str(year) not in combined:
                out.append(
                    Violation(
                        "missing_year_attribution",
                        None,
                        f"claim {cid} cites a {year} source, but the script does not state the year",
                    )
                )
    return out
