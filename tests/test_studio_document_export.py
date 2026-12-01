import io
import zipfile
from html.parser import HTMLParser
from xml.etree import ElementTree

import pytest

from video_studio.edit_ops import Word
from video_studio.studio import transcript
from video_studio.studio.document_export import MEDIA_TYPES, render_document


def test_native_plain_text_and_subtitles():
    words = [Word("Hello", 20, 200), Word("there.", 210, 550), Word("Bye.", 3050, 3300)]
    assert render_document(words, "txt") == (transcript.to_txt(words).encode(), "text/plain")
    assert render_document(words, "srt") == (transcript.to_srt(words).encode(), "application/x-subrip")


def test_document_timecodes_preserve_word_and_paragraph_boundaries():
    words = [Word("First words", 0, 20), Word("next", 1050, 1090), Word("last", 5000, 5150)]
    data, _ = render_document(words, "txt", frequency_seconds=1, on_paragraphs=True, offset_seconds=-0.1)
    assert data.decode() == "[-00:00:00.100] First words [00:00:00.950] next\n\n[00:00:04.900] last\n"
    data, _ = render_document(words, "txt", on_paragraphs=True)
    assert data.decode().count("[") == 2


def test_subtitle_offset_clips_past_cues_and_preserves_valid_time_ranges():
    words = [Word("Gone.", 0, 90), Word("Here.", 3000, 3300)]
    data, _ = render_document(words, "srt", offset_seconds=-3.2)
    assert data.decode() == "1\n00:00:00,000 --> 00:00:00,100\nHere.\n"
    assert render_document(words, "srt", offset_seconds=-4)[0] == b""


class _TextReader(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)

    def handle_data(self, data):
        self.parts.append(data)


def test_html_markdown_and_subtitles_keep_transcript_as_text():
    words = [Word("# Title <script> & [link](target) **hi**\n\n中文", 50, 500)]
    body, media_type = render_document(words, "html")
    reader = _TextReader()
    reader.feed(body.decode())
    assert media_type == "text/html"
    assert "script" not in reader.tags
    assert reader.parts[-1] == "# Title <script> & [link](target) **hi** 中文"
    md, media_type = render_document(words, "markdown")
    assert media_type == "text/markdown"
    assert md.decode() == r"\# Title &lt;script&gt; &amp; \[link\]\(target\) \*\*hi\*\* 中文" + "\n"
    subs, _ = render_document(words, "srt")
    assert b"&lt;script&gt;" in subs
    assert b"\n\n" not in subs


def test_rtf_preserves_astral_characters_and_literal_commands():
    words = [Word("{\\field} 😀 café", 0, 100)]
    data, media_type = render_document(words, "rtf")
    assert media_type == "application/rtf"
    assert data.decode("ascii") == r"{\rtf1\ansi\uc1 \{\\field\} \u-10179?\u-8704? caf\u233?}"


def test_docx_has_resolvable_parts_and_clean_unicode_text():
    words = [Word("λ😀<&", 0, 20), Word("unsafe\x00\ud800\ufffe", 1600, 1900)]
    data, media_type = render_document(words, "docx")
    assert media_type == MEDIA_TYPES["docx"]
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.testzip() is None
        types = ElementTree.fromstring(archive.read("[Content_Types].xml"))  # noqa: S314
        target = ElementTree.fromstring(archive.read("_rels/.rels"))[0].attrib["Target"]  # noqa: S314
        assert any(part.get("PartName") == "/" + target for part in types)
        doc = ElementTree.fromstring(archive.read(target))  # noqa: S314
    assert [node.text for node in doc.findall(".//{*}t")] == ["λ😀<&", "unsafe���"]


@pytest.mark.parametrize("fmt", MEDIA_TYPES)
def test_empty_document(fmt):
    data, mime = render_document([], fmt, frequency_seconds=2, on_paragraphs=True)
    assert isinstance(data, bytes)
    assert mime == MEDIA_TYPES[fmt]
    if fmt in {"txt", "markdown", "srt"}:
        assert data == b""


@pytest.mark.parametrize(
    "settings",
    [
        {"frequency_seconds": 0},
        {"frequency_seconds": -1},
        {"frequency_seconds": float("nan")},
        {"offset_seconds": float("inf")},
    ],
)
def test_invalid_timecodes_rejected(settings):
    with pytest.raises(ValueError):
        render_document([], "txt", **settings)


@pytest.mark.parametrize("fmt", ["txt", "markdown", "html", "rtf", "docx", "srt"])
def test_actual_speaker_turns_and_paragraph_modes(fmt):
    words = [Word("Hello", 0, 100), Word("again", 2000, 2100), Word("Welcome", 2200, 2400)]

    def read(mode):
        raw, _ = render_document(words, fmt, speaker_labels=[0, 0, 1], speaker_mode=mode)
        if fmt == "docx":
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                raw = archive.read("word/document.xml")
        return raw.decode()

    assert read("changes").count("Speaker 1") == 1 and read("changes").count("Speaker 2") == 1
    assert read("every_paragraph").count("Speaker 1") == 2
    assert "Speaker " not in read("off")


def test_marker_labels_and_clocks_are_independent_of_speech_and_speaker_changes():
    words = [Word("One", 100, 300), Word("two.", 500, 800), Word("Three.", 900, 1100)]
    markers = [(0, "Lead-in"), (200, "Inside a word"), (200, "Second note"), (1300, "After speech")]
    options = {"speaker_labels": [0, 0, 1], "offset_seconds": -0.05, "markers": markers}
    with_notes = render_document(words, "txt", **options, include_markers=True, on_markers=True)[0].decode()
    assert with_notes.splitlines()[::2] == [
        "[-00:00:00.050] [Marker] Lead-in",
        "Speaker 1: One",
        "[00:00:00.150] [Marker] Inside a word",
        "[00:00:00.150] [Marker] Second note",
        "two.",
        "Speaker 2: Three.",
        "[00:00:01.250] [Marker] After speech",
    ]
    clocks_only = render_document(words, "txt", **options, on_markers=True)[0]
    assert b"[00:00:00.150]" in clocks_only and b"Second note" not in clocks_only
    labels_only = render_document([], "txt", markers=markers, include_markers=True)[0]
    assert b"[Marker] Second note" in labels_only and b"00:00:" not in labels_only


@pytest.mark.parametrize("fmt", MEDIA_TYPES)
def test_disabled_markers_preserve_normal_export_bytes(fmt):
    words = [Word("A", 0, 100), Word("sentence.", 120, 300)]
    original = render_document(words, fmt, speaker_labels=[0, 0])[0]
    after = render_document(words, fmt, speaker_labels=[0, 0], markers=[(100, "An edit")])[0]
    assert after == original
    if fmt == "docx":
        with zipfile.ZipFile(io.BytesIO(after)) as archive:
            assert {member.date_time for member in archive.infolist()} == {(1980, 1, 1, 0, 0, 0)}


def test_marker_subtitle_windows_preserve_overlapping_speech_and_clip_to_the_edit():
    words = [Word("Spoken", 500, 3500)]
    markers = [(300, "A & B"), (1600, "<Look>"), (1600, "Same point"), (4000, "End")]
    raw, _ = render_document(words, "srt", markers=markers, include_markers=True, duration_ms=4200, offset_seconds=-0.5)
    assert raw.decode().strip().split("\n\n") == [
        "1\n00:00:00,000 --> 00:00:01,100\n[Marker] A &amp; B\nSpoken",
        "2\n00:00:01,100 --> 00:00:03,000\n[Marker] &lt;Look&gt;\n[Marker] Same point\nSpoken",
        "3\n00:00:03,000 --> 00:00:03,100\n[Marker] &lt;Look&gt;\n[Marker] Same point",
        "4\n00:00:03,500 --> 00:00:03,700\n[Marker] End",
    ]


def test_document_markers_escape_the_label_in_each_output_format():
    markers = [(25, "Read {\\field} <x> & [demo] 😀")]
    doc = render_document([], "docx", markers=markers, include_markers=True)[0]
    with zipfile.ZipFile(io.BytesIO(doc)) as archive:
        root = ElementTree.fromstring(archive.read("word/document.xml"))  # noqa: S314
        assert [n.text for n in root.findall(".//{*}t")] == ["[Marker] " + markers[0][1]]
    reader = _TextReader()
    reader.feed(render_document([], "html", markers=markers, include_markers=True)[0].decode())
    assert "x" not in reader.tags and reader.parts[-1] == "[Marker] " + markers[0][1]
    md = render_document([], "markdown", markers=markers, include_markers=True)[0].decode()
    assert r"&lt;x&gt; &amp; \[demo\]" in md
    rtf = render_document([], "rtf", markers=markers, include_markers=True)[0].decode("ascii")
    assert r"\{\\field\}" in rtf
