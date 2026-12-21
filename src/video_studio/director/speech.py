"""Text a TTS voice reads correctly: letter-number codes, chemical symbols, units and slashes spelled out.

The script writer may give a `say` text for a line; whatever it gives (and whatever a fact-checker rewrite leaves
behind) passes through `pronounce` before synthesis, so "BPC-157" is never read as "B-P-C minus 157" and "200 ng/ml"
never as "N G slash M L".
"""

import re

_ONES = (
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
    "seventeen eighteen nineteen".split()
)
_TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()
ELEMENTS = {
    "Cu": "copper",
    "Zn": "zinc",
    "Fe": "iron",
    "Mg": "magnesium",
    "Na": "sodium",
    "Ca": "calcium",
    "Se": "selenium",
    "Mn": "manganese",
    "Ag": "silver",
    "Au": "gold",
}
UNITS = {
    "ng": "nanograms",
    "mg": "milligrams",
    "mcg": "micrograms",
    "µg": "micrograms",
    "μg": "micrograms",
    "g": "grams",
    "kg": "kilograms",
    "ml": "milliliters",
    "mL": "milliliters",
    "dL": "deciliters",
    "L": "liters",
    "mm": "millimeters",
    "cm": "centimeters",
    "nm": "nanometers",
    "IU": "international units",
}
_UNIT = "|".join(sorted((re.escape(u) for u in UNITS), key=len, reverse=True))


def two_digits(n: int) -> str:
    if n < 20:
        return _ONES[n]
    tens, ones = divmod(n, 10)
    return _TENS[tens] + (f"-{_ONES[ones]}" if ones else "")


def code_number(digits: str) -> str:
    """Numbers inside names, read the way people say them: 157 -> one fifty-seven, 2024 -> twenty twenty-four."""
    n = int(digits)
    if len(digits) <= 2:
        return two_digits(n)
    if len(digits) == 3:
        head, rest = divmod(n, 100)
        if rest == 0:
            return f"{_ONES[head]} hundred"
        return f"{_ONES[head]} {'oh ' + _ONES[rest] if rest < 10 else two_digits(rest)}"
    if len(digits) == 4:
        hi, lo = divmod(n, 100)
        return f"{two_digits(hi)} {'hundred' if lo == 0 else ('oh ' + _ONES[lo] if lo < 10 else two_digits(lo))}"
    return " ".join(_ONES[int(d)] for d in digits)


def _spell(letters: str) -> str:
    """Spell short or vowel-less acronyms (B P C); keep pronounceable ones whole (COVID)."""
    if len(letters) <= 3 or not re.search(r"[AEIOU]", letters):
        return " ".join(letters)
    return letters


def _code(m: re.Match) -> str:
    letters, tail = m.group(1), m.group(2)
    if tail.isdigit():
        return f"{_spell(letters)} {code_number(tail)}"
    if tail in ELEMENTS:
        return f"{_spell(letters)} {ELEMENTS[tail]}"
    return f"{_spell(letters)} {_spell(tail.upper()) if len(tail) <= 3 else tail}"


def _amount(m: re.Match) -> str:
    unit = UNITS[m.group(2)]
    per = (
        f" per {UNITS[m.group(3)][:-1] if UNITS[m.group(3)].endswith('s') else UNITS[m.group(3)]}" if m.group(3) else ""
    )
    return f"{m.group(1)} {unit}{per}"


def pronounce(text: str) -> str:
    out = re.sub(
        r"\b([A-Z]{2,})[-‑]([A-Z][a-z]|[A-Za-z]?\d+[A-Za-z]?|\d+)\b",
        lambda m: _code(m) if m.group(2).isdigit() or m.group(2) in ELEMENTS else m.group(0),
        text,
    )
    out = re.sub(rf"(\d+(?:\.\d+)?)\s?({_UNIT})(?:/({_UNIT}))?\b", _amount, out)
    out = re.sub(rf"\b({_UNIT})/({_UNIT})\b", lambda m: f"{UNITS[m.group(1)]} per {UNITS[m.group(2)].rstrip('s')}", out)
    out = re.sub(r"\band/or\b", "and or", out).replace("24/7", "twenty-four seven")
    out = re.sub(r"(?<=[A-Za-z])/(?=[A-Za-z])", " or ", out)
    out = re.sub(r"(?<=\d)/(?=\d)", " out of ", out)
    out = out.replace("&", " and ").replace("#", "number ").replace("/", " ")
    return re.sub(r"\s{2,}", " ", out).strip()
