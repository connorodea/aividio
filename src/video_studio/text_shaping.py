"""Script detection, OFL Noto font selection, CJK tokenization, and RTL text shaping.

Supports Pillow's libraqm backend when available, optional uharfbuzz glyph inspection, and a
zero-dependency Arabic contextual shaper + BiDi visual reorderer fallback so Arabic, Persian,
Urdu, and Hebrew captions render connected and right-to-left even on builds without libraqm.

Small subset fonts (DejaVu Sans, Noto Sans Arabic, Noto Sans Hebrew) are bundled in
``assets/fonts/``. The 17 MB Noto Sans CJK SC Bold font is pinned by SHA-256 in
``assets/fonts/manifest.json`` and installed out of git via ``scripts/fetch_fonts.py`` into
``$VS_FONTS_DIR``, ``$VS_DATA_DIR/fonts``, or ``/usr/share/fonts/aividio``.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import features

log = logging.getLogger(__name__)

FONTS_DIR = Path(__file__).resolve().parent / "assets" / "fonts"
FONT_MANIFEST_PATH = FONTS_DIR / "manifest.json"
SYSTEM_FONTS_DIR = Path("/usr/share/fonts/aividio")
CJK_FONT_FILENAME = "NotoSansCJKsc-Bold.otf"
DEFAULT_FONT_PATH = FONTS_DIR / "DejaVuSans-Bold.ttf"
MONTSERRAT_BOLD_FONT_PATH = FONTS_DIR / "Montserrat-Bold.ttf"
MONTSERRAT_SEMIBOLD_FONT_PATH = FONTS_DIR / "Montserrat-SemiBold.ttf"
_LATIN_ONLY_BUNDLED_FONTS = frozenset(
    p.resolve() for p in (DEFAULT_FONT_PATH, MONTSERRAT_BOLD_FONT_PATH, MONTSERRAT_SEMIBOLD_FONT_PATH)
)


@lru_cache(maxsize=64)
def _cached_font_sha256(resolved_path: Path, mtime_ns: int, size_bytes: int) -> str:
    _ = (mtime_ns, size_bytes)
    return hashlib.sha256(resolved_path.read_bytes()).hexdigest()


def _latin_only_bundled_sha256s() -> frozenset[str]:
    digests: set[str] = set()
    for path in (DEFAULT_FONT_PATH, MONTSERRAT_BOLD_FONT_PATH, MONTSERRAT_SEMIBOLD_FONT_PATH):
        if path.is_file():
            resolved = path.resolve()
            st = resolved.stat()
            digests.add(_cached_font_sha256(resolved, st.st_mtime_ns, st.st_size))
    return frozenset(digests)


_LATIN_ONLY_BUNDLED_SHA256S = _latin_only_bundled_sha256s()


def is_latin_only_bundled_font(path: Path) -> bool:
    """Return True if *path* is (or is a stored/staged byte-identical copy of) a Latin-only bundled font."""
    resolved = path.resolve()
    if resolved in _LATIN_ONLY_BUNDLED_FONTS:
        return True
    try:
        st = resolved.stat()
    except OSError:
        return False
    return _cached_font_sha256(resolved, st.st_mtime_ns, st.st_size) in _LATIN_ONLY_BUNDLED_SHA256S


CJK_FONT_PATH = FONTS_DIR / CJK_FONT_FILENAME
ARABIC_FONT_PATH = FONTS_DIR / "NotoSansArabic-Medium.ttf"
HEBREW_FONT_PATH = FONTS_DIR / "NotoSansHebrew-Medium.ttf"


class MissingFontError(FileNotFoundError):
    """Raised when an external caption font required for a script is not installed."""


CJK_LANGUAGES = frozenset({"zh", "ja", "ko"})
RTL_LANGUAGES = frozenset({"ar", "he", "fa", "ur"})
UNSPACED_LANGUAGES = frozenset({"zh", "ja"})

# (isolated, final, initial, medial) forms in Arabic Presentation Forms-B / Forms-A.
# None for initial/medial marks right-joining (non-left-joining) letters.
_ARABIC_FORMS: dict[str, tuple[str, str, str | None, str | None]] = {
    "\u0621": ("\ufe80", "\ufe80", None, None),  # HAMZA
    "\u0622": ("\ufe81", "\ufe82", None, None),  # ALEF WITH MADDA ABOVE
    "\u0623": ("\ufe83", "\ufe84", None, None),  # ALEF WITH HAMZA ABOVE
    "\u0624": ("\ufe85", "\ufe86", None, None),  # WAW WITH HAMZA ABOVE
    "\u0625": ("\ufe87", "\ufe88", None, None),  # ALEF WITH HAMZA BELOW
    "\u0626": ("\ufe89", "\ufe8a", "\ufe8b", "\ufe8c"),  # YEH WITH HAMZA ABOVE
    "\u0627": ("\ufe8d", "\ufe8e", None, None),  # ALEF
    "\u0628": ("\ufe8f", "\ufe90", "\ufe91", "\ufe92"),  # BEH
    "\u0629": ("\ufe93", "\ufe94", None, None),  # TEH MARBUTA
    "\u062a": ("\ufe95", "\ufe96", "\ufe97", "\ufe98"),  # TEH
    "\u062b": ("\ufe99", "\ufe9a", "\ufe9b", "\ufe9c"),  # THEH
    "\u062c": ("\ufe9d", "\ufe9e", "\ufe9f", "\ufea0"),  # JEEM
    "\u062d": ("\ufea1", "\ufea2", "\ufea3", "\ufea4"),  # HAH
    "\u062e": ("\ufea5", "\ufea6", "\ufea7", "\ufea8"),  # KHAH
    "\u062f": ("\ufea9", "\ufeaa", None, None),  # DAL
    "\u0630": ("\ufeab", "\ufeac", None, None),  # THAL
    "\u0631": ("\ufead", "\ufeae", None, None),  # REH
    "\u0632": ("\ufeaf", "\ufeb0", None, None),  # ZAIN
    "\u0633": ("\ufeb1", "\ufeb2", "\ufeb3", "\ufeb4"),  # SEEN
    "\u0634": ("\ufeb5", "\ufeb6", "\ufeb7", "\ufeb8"),  # SHEEN
    "\u0635": ("\ufeb9", "\ufeba", "\ufebb", "\ufebc"),  # SAD
    "\u0636": ("\ufebd", "\ufebe", "\ufebf", "\ufec0"),  # DAD
    "\u0637": ("\ufec1", "\ufec2", "\ufec3", "\ufec4"),  # TAH
    "\u0638": ("\ufec5", "\ufec6", "\ufec7", "\ufec8"),  # ZAH
    "\u0639": ("\ufec9", "\ufeca", "\ufecb", "\ufecc"),  # AIN
    "\u063a": ("\ufecd", "\ufece", "\ufecf", "\ufed0"),  # GHAIN
    "\u0640": ("\u0640", "\u0640", "\u0640", "\u0640"),  # TATWEEL
    "\u0641": ("\ufed1", "\ufed2", "\ufed3", "\ufed4"),  # FEH
    "\u0642": ("\ufed5", "\ufed6", "\ufed7", "\ufed8"),  # QAF
    "\u0643": ("\ufed9", "\ufeda", "\ufedb", "\ufedc"),  # KAF
    "\u0644": ("\ufedd", "\ufede", "\ufedf", "\ufee0"),  # LAM
    "\u0645": ("\ufee1", "\ufee2", "\ufee3", "\ufee4"),  # MEEM
    "\u0646": ("\ufee5", "\ufee6", "\ufee7", "\ufee8"),  # NOON
    "\u0647": ("\ufee9", "\ufeea", "\ufeeb", "\ufeec"),  # HEH
    "\u0648": ("\ufeed", "\ufeee", None, None),  # WAW
    "\u0649": ("\ufeef", "\ufef0", None, None),  # ALEF MAKSURA
    "\u064a": ("\ufef1", "\ufef2", "\ufef3", "\ufef4"),  # YEH
    # Persian / Urdu extensions (Presentation Forms-A)
    "\u067e": ("\ufb56", "\ufb57", "\ufb58", "\ufb59"),  # PEH
    "\u0686": ("\ufb7a", "\ufb7b", "\ufb7c", "\ufb7d"),  # TCHEH
    "\u0698": ("\ufb8a", "\ufb8b", None, None),  # JEH
    "\u06a9": ("\ufb8e", "\ufb8f", "\ufb90", "\ufb91"),  # KEHEH
    "\u06af": ("\ufb92", "\ufb93", "\ufb94", "\ufb95"),  # GAF
    "\u06cc": ("\ufbfc", "\ufbfd", "\ufbfe", "\ufbff"),  # FARSI YEH
    "\u06d2": ("\ufbae", "\ufbaf", None, None),  # YEH BARREE
}

_LAM_ALEF_LIGATURES: dict[str, tuple[str, str]] = {
    "\u0622": ("\ufef5", "\ufef6"),  # LAM + ALEF MADDA
    "\u0623": ("\ufef7", "\ufef8"),  # LAM + ALEF HAMZA ABOVE
    "\u0625": ("\ufef9", "\ufefa"),  # LAM + ALEF HAMZA BELOW
    "\u0627": ("\ufefb", "\ufefc"),  # LAM + ALEF
}

_MIRROR_PAIRS = str.maketrans("()[]{}<>«»", ")(][}{><»«")


@dataclass(frozen=True)
class ShapedText:
    text: str
    direction: str | None  # "rtl" when Pillow raqm handles bidi, else None
    backend: str  # "raqm" | "uharfbuzz" | "builtin-rtl" | "basic"
    is_rtl: bool = False


def has_raqm() -> bool:
    try:
        return bool(features.check("raqm"))
    except Exception:
        return False


def has_uharfbuzz() -> bool:
    try:
        import uharfbuzz  # noqa: F401

        return True
    except ImportError:
        return False


def is_cjk_char(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x3000 <= cp <= 0x30FF
        or 0x31F0 <= cp <= 0x31FF
        or 0x3400 <= cp <= 0x4DBF
        or 0x4E00 <= cp <= 0x9FFF
        or 0xAC00 <= cp <= 0xD7AF
        or 0xF900 <= cp <= 0xFAFF
        or 0xFF00 <= cp <= 0xFFEF
    )


def is_arabic_char(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x0600 <= cp <= 0x06FF
        or 0x0750 <= cp <= 0x077F
        or 0x08A0 <= cp <= 0x08FF
        or 0xFB50 <= cp <= 0xFDFF
        or 0xFE70 <= cp <= 0xFEFF
    )


def is_hebrew_char(ch: str) -> bool:
    cp = ord(ch)
    return 0x0590 <= cp <= 0x05FF or 0xFB1D <= cp <= 0xFB4F


def contains_cjk(text: str) -> bool:
    return any(is_cjk_char(ch) for ch in text)


def contains_arabic(text: str) -> bool:
    return any(is_arabic_char(ch) for ch in text)


def contains_hebrew(text: str) -> bool:
    return any(is_hebrew_char(ch) for ch in text)


def is_rtl_text(text: str, language: str | None = None) -> bool:
    if language and language.lower() in RTL_LANGUAGES:
        return True
    return contains_arabic(text) or contains_hebrew(text)


def script_of(text: str, language: str | None = None) -> str:
    """Primary script bucket: 'arabic', 'hebrew', 'cjk', or 'latin'."""
    lang = (language or "").lower()
    if contains_arabic(text) or lang in {"ar", "fa", "ur"}:
        return "arabic"
    if contains_hebrew(text) or lang == "he":
        return "hebrew"
    if contains_cjk(text) or lang in CJK_LANGUAGES:
        return "cjk"
    return "latin"


def font_search_dirs() -> tuple[Path, ...]:
    """Ordered directories searched for external caption fonts (e.g. NotoSansCJKsc-Bold.otf)."""
    candidates: list[Path] = []
    if fonts_dir := os.environ.get("VS_FONTS_DIR", "").strip():
        candidates.append(Path(fonts_dir))
    if data_dir := os.environ.get("VS_DATA_DIR", "").strip():
        candidates.append(Path(data_dir) / "fonts")
    candidates.append(Path("var/data/fonts"))
    repo_var_fonts = Path(__file__).resolve().parents[2] / "var" / "data" / "fonts"
    candidates.append(repo_var_fonts)
    candidates.append(SYSTEM_FONTS_DIR)
    candidates.append(FONTS_DIR)

    deduped: list[Path] = []
    seen: set[str] = set()
    for d in candidates:
        key = str(d)
        if key not in seen:
            seen.add(key)
            deduped.append(d)
    return tuple(deduped)


def find_external_font(filename: str) -> Path | None:
    """Return the first existing copy of `filename` across `font_search_dirs()`, or None."""
    for directory in font_search_dirs():
        candidate = directory / filename
        if candidate.is_file():
            return candidate
    return None


def find_cjk_font_path() -> Path | None:
    """Locate the installed Noto Sans CJK SC Bold font, or None if not fetched yet."""
    return find_external_font(CJK_FONT_FILENAME)


def cjk_font_missing_message() -> str:
    """Actionable remediation message when NotoSansCJKsc-Bold.otf is not installed."""
    searched = ", ".join(str(d) for d in font_search_dirs())
    return (
        f"CJK caption font {CJK_FONT_FILENAME!r} is not installed (searched: {searched}). "
        "Run 'uv run python scripts/fetch_fonts.py' to download and SHA-256-verify it."
    )


def select_font_path(
    text: str,
    language: str | None = None,
    preferred: Path | None = None,
    *,
    require_script_font: bool = False,
) -> Path:
    """Pick an installed OFL font that has glyphs for `text`/`language`.

    A caller-supplied `preferred` font (e.g. a tenant's uploaded font) is respected unless it is
    missing or is the default DejaVu font on a CJK/RTL script. When the external CJK font is not
    installed, falls back cleanly to `DEFAULT_FONT_PATH` with a clear warning (or raises
    `MissingFontError` when `require_script_font=True`).
    """
    script = script_of(text, language)
    if preferred is not None and preferred.is_file():
        if not is_latin_only_bundled_font(preferred) or script == "latin":
            return preferred
    if script == "arabic" and ARABIC_FONT_PATH.is_file():
        return ARABIC_FONT_PATH
    if script == "hebrew" and HEBREW_FONT_PATH.is_file():
        return HEBREW_FONT_PATH
    if script == "cjk":
        cjk = find_cjk_font_path()
        if cjk is not None:
            return cjk
        msg = cjk_font_missing_message()
        if require_script_font:
            raise MissingFontError(msg)
        log.warning("%s Falling back to %s (CJK glyphs may render as missing boxes).", msg, DEFAULT_FONT_PATH.name)
    return DEFAULT_FONT_PATH


def font_family_for_language(language: str | None) -> str:
    """ASS/display font family name for a language code."""
    lang = (language or "").lower()
    if lang in {"ar", "fa", "ur"}:
        return "VL Noto Sans Arabic"
    if lang == "he":
        return "VL Noto Sans Hebrew"
    if lang in CJK_LANGUAGES:
        return "Noto Sans CJK SC"
    return "DejaVu Sans"


def _is_transparent_mark(ch: str) -> bool:
    return unicodedata.category(ch) in {"Mn", "Cf"}


def reshape_arabic(text: str) -> str:
    """Convert logical Arabic/Persian/Urdu letters to contextual presentation forms (with Lam-Alef ligatures)."""
    chars = list(text)
    out: list[str] = []
    n = len(chars)
    i = 0

    def prev_connects_left(idx: int) -> bool:
        j = idx - 1
        while j >= 0 and _is_transparent_mark(chars[j]):
            j -= 1
        if j < 0:
            return False
        forms = _ARABIC_FORMS.get(chars[j])
        return forms is not None and forms[2] is not None

    def next_connects_right(idx: int) -> bool:
        j = idx + 1
        while j < n and _is_transparent_mark(chars[j]):
            j += 1
        if j >= n:
            return False
        return chars[j] in _ARABIC_FORMS

    while i < n:
        ch = chars[i]
        if ch == "\u0644":  # LAM + optional marks + ALEF variant ligature
            j = i + 1
            marks: list[str] = []
            while j < n and _is_transparent_mark(chars[j]):
                marks.append(chars[j])
                j += 1
            if j < n and chars[j] in _LAM_ALEF_LIGATURES:
                iso, fin = _LAM_ALEF_LIGATURES[chars[j]]
                out.append(fin if prev_connects_left(i) else iso)
                out.extend(marks)
                i = j + 1
                continue
        forms = _ARABIC_FORMS.get(ch)
        if forms is None:
            out.append(ch)
            i += 1
            continue
        iso, fin, ini, med = forms
        conn_prev = prev_connects_left(i)
        conn_next = (ini is not None) and next_connects_right(i)
        if conn_prev and conn_next and med is not None:
            out.append(med)
        elif conn_next and ini is not None:
            out.append(ini)
        elif conn_prev:
            out.append(fin)
        else:
            out.append(iso)
        i += 1
    return "".join(out)


def _bidi_class(ch: str) -> str:
    b = unicodedata.bidirectional(ch)
    if b in {"R", "AL"}:
        return "R"
    if b in {"L"}:
        return "L"
    if b in {"EN", "AN"}:
        return "N"
    return "W"


def visual_order_rtl(text: str) -> str:
    """Reorder a single RTL paragraph into visual left-to-right order for renderers without libraqm.

    Embedded Latin words and numbers stay left-to-right while the overall line flows right-to-left.
    """
    lines = text.splitlines()
    reordered: list[str] = []
    for line in lines:
        if not line:
            reordered.append("")
            continue
        # Tokenize into runs of LTR/digits vs RTL/neutral so embedded numbers/Latin don't reverse.
        tokens: list[tuple[str, str]] = []
        for ch in line:
            cls = _bidi_class(ch)
            if cls in {"L", "N"}:
                if tokens and tokens[-1][0] == "LTR":
                    tokens[-1] = ("LTR", tokens[-1][1] + ch)
                else:
                    tokens.append(("LTR", ch))
            else:
                if tokens and tokens[-1][0] == "RTL":
                    tokens[-1] = ("RTL", tokens[-1][1] + ch)
                else:
                    tokens.append(("RTL", ch))
        # Reverse token order; reverse characters inside RTL tokens and mirror brackets.
        parts: list[str] = []
        for kind, seg in reversed(tokens):
            if kind == "LTR":
                parts.append(seg)
            else:
                parts.append(seg.translate(_MIRROR_PAIRS)[::-1])
        reordered.append("".join(parts))
    return "\n".join(reordered)


@lru_cache(maxsize=256)
def shape_text(text: str, language: str | None = None) -> ShapedText:
    """Shape text for Pillow rendering, handling CJK and RTL scripts reliably."""
    rtl = is_rtl_text(text, language)
    if has_raqm():
        return ShapedText(text=text, direction="rtl" if rtl else None, backend="raqm", is_rtl=rtl)
    if rtl:
        shaped = reshape_arabic(text) if contains_arabic(text) else text
        visual = visual_order_rtl(shaped)
        return ShapedText(text=visual, direction=None, backend="builtin-rtl", is_rtl=True)
    return ShapedText(text=text, direction=None, backend="basic", is_rtl=False)


def shape_with_harfbuzz(text: str, font_path: Path, language: str | None = None) -> list[dict[str, int]]:
    """Optional uharfbuzz shaping inspection returning glyph ids and advances when uharfbuzz is installed."""
    import uharfbuzz as hb

    blob = hb.Blob.from_file_path(str(font_path))
    face = hb.Face(blob)
    font = hb.Font(face)
    buf = hb.Buffer()
    buf.add_str(text)
    buf.guess_segment_properties()
    if is_rtl_text(text, language):
        buf.direction = "rtl"
    hb.shape(font, buf)
    return [
        {"gid": info.codepoint, "cluster": info.cluster, "x_advance": pos.x_advance, "y_advance": pos.y_advance}
        for info, pos in zip(buf.glyph_infos, buf.glyph_positions, strict=True)
    ]


_CJK_PUNCT = frozenset("，。！？、；：（）「」『』《》〈〉—…·")


def tokenize_caption_words(text: str, language: str | None = None, *, cjk_chunk: int = 3) -> list[str]:
    """Split a caption line into display tokens, handling unspaced CJK text cleanly."""
    clean = " ".join(text.split())
    if not clean:
        return []
    lang = (language or "").lower()
    if " " in clean and lang not in UNSPACED_LANGUAGES:
        return clean.split()
    if contains_cjk(clean) and (" " not in clean or lang in UNSPACED_LANGUAGES):
        # Split on CJK punctuation / Latin words / short CJK character groups.
        pieces = re.findall(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*|[\u3000-\u9FFF\uF900-\uFAFF\uFF00-\uFFEF]+|\S", clean)
        tokens: list[str] = []
        for piece in pieces:
            if any(is_cjk_char(ch) for ch in piece):
                buf = ""
                for ch in piece:
                    buf += ch
                    if ch in _CJK_PUNCT or len(buf) >= cjk_chunk:
                        tokens.append(buf)
                        buf = ""
                if buf:
                    tokens.append(buf)
            else:
                tokens.append(piece)
        return [t for t in tokens if t]
    return clean.split()


def wrap_text_lines(
    text: str,
    measure: Callable[[str], float],
    max_width: float,
    *,
    language: str | None = None,
) -> list[str]:
    """Wrap `text` to fit within `max_width` pixels, supporting both spaced and unspaced CJK text."""
    clean = " ".join(text.split())
    if not clean:
        return [""]
    lang = (language or "").lower()
    if contains_cjk(clean) and (" " not in clean or lang in UNSPACED_LANGUAGES):
        lines: list[str] = [""]
        for ch in clean:
            trial = lines[-1] + ch
            if lines[-1] and measure(trial) > max_width:
                lines.append(ch)
            else:
                lines[-1] = trial
        return [line for line in lines if line] or [clean]

    lines = []
    for word in clean.split():
        trial = f"{lines[-1]} {word}" if lines else word
        if lines and measure(trial) <= max_width:
            lines[-1] = trial
        else:
            lines.append(word)
    return lines or [clean]
