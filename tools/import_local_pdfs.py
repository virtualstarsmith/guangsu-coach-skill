"""Parse local Guangsu PDFs into headword and verbatim-entry indexes.

Structured exam wordlist PDFs (outline / CET-4 / kaoyan / gaokao) are parsed at
two levels:

- ``headwords/*.txt``: English headword candidates only (legacy output).
- ``entries/{source_id}.tsv``: one row per PDF table row with the word, IPA,
  leading POS tag, and the *verbatim* Chinese definition copied from the PDF.

Method/grammar PDFs are still only indexed as English token lists; their prose
is never copied. This keeps derived files small while preserving the word
content of the source wordlists exactly as printed.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import NamedTuple

try:
    import fitz  # PyMuPDF
except ImportError as exc:  # pragma: no cover
    raise SystemExit(
        "PyMuPDF is required. Install with: python -m pip install pymupdf"
    ) from exc

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "assets" / "pdf-derived"
CANONICAL_DIR = ROOT / "assets" / "wordlists"

POS_WORDS = (
    "n", "v", "a", "adj", "adv", "vi", "vt", "prep", "conj", "pron", "art",
    "num", "interj", "aux", "abbr", "ad", "pl", "int",
)
POS_LEXICON = set(POS_WORDS) | {"modal"}
PURE_HEADWORD_RE = re.compile(r"^[A-Za-z][A-Za-z\u2019'\-\. \(\)/&;0-9]*$")
POS_DELIM_RE = re.compile(
    r"(?:(?<=\s)|^)(?=[nva]t?\.|adj\.|adv\.|"
    + "|".join(re.escape(word) + r"\." for word in POS_WORDS if word not in {"n", "v", "a", "adj", "adv"})
    + r")",
    re.I,
)
OTHER_DELIM_RE = re.compile(r"[\u4e00-\u9fff]|\[|\(|\"|/")
POS_ONLY_RE = re.compile(r"^(?:" + "|".join(re.escape(word) + r"\." for word in POS_WORDS) + r")$", re.I)
POS_ARTIFACT_RE = re.compile(
    r"^(?:" + "|".join(re.escape(word) + r"\." for word in POS_WORDS) + r")"
    r"(?:\s*(?:&|/|\.|[A-Za-z]{1,4}\.?))*$",
    re.I,
)
NUMBERED_RE = re.compile(r"^(\d{1,4})\.\s*(.*)$")
TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z\u2019'-]*")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
WORDISH_RE = re.compile(r"^[A-Za-z][A-Za-z\u2019'\-]*$")
MINDMAP_ANNOTATION_RE = re.compile(r"^[A-Za-z][\w'\-]*(?:\([^)]*\))?\s+-\s")
# Mind-map group labels that follow definition nodes; they are never part of
# a definition ("disagreement n.不同意；不一致" followed by a bare "相关词").
MINDMAP_LABEL_RE = re.compile(r"^(?:相关词|词分组|连锁法|派生|合成|类似)")
# A 双语论 annotation can be glued to the END of a definition node
# ("presentation n.演示…发布会；presentation - sen tion ~ zhan shi 展示").
INLINE_ANNOTATION_RE = re.compile(r"[；;，,]\s*[A-Za-z][\w'\-]*(?:\([^)]*\))?\s+-\s")
IPA_BRACKET_RE = re.compile(r"\[([^\[\]]*)\]")
POS_LEAD_RE = re.compile(r"^((?:[A-Za-z]{1,7}\.)[\s/&]*)+")
GAOKAO_PAGENO_RE = re.compile(r"^第?\s*\d*\s*页\s*共\s*\d+\s*页$")

SOURCE_RULES = (
    ("stage2-mindmap", ("阶段二", "思维导图")),
    ("outline-6000", ("1天搞定6000单词大纲",)),
    ("cet4-source", ("大学四级英语考试考纲词汇",)),
    ("kaoyan-5500-source", ("考研5500词大纲",)),
    ("gaokao-3500-source", ("高中英语考纲3500词汇",)),
    ("method-declaration", ("彻底根治单词难题",)),
    ("guided-course", ("畅读导学课",)),
    ("grammar-summary", ("英语语法资料",)),
)


class Entry(NamedTuple):
    """One verbatim wordlist row as printed in the source PDF."""

    word: str
    ipa: str
    pos: str
    definition: str
    raw_definition: str
    line_index: int = -1


def normalize_line(value: str) -> str:
    value = value.replace("\u200e", "").replace("\u200f", "").replace("\ufeff", "")
    value = unicodedata.normalize("NFKC", value)
    return " ".join(value.split())


def read_pdf(path: Path) -> tuple[int, list[str], str, list[int]]:
    """Return page count, normalized non-empty lines, joined text, page per line."""
    with fitz.open(path) as doc:
        pages = doc.page_count
        raw_lines: list[str] = []
        line_pages: list[int] = []
        chunks: list[str] = []
        for page_no, page in enumerate(doc, start=1):
            text = page.get_text("text")
            chunks.append(text)
            for line in text.splitlines():
                normalized = normalize_line(line)
                if normalized:
                    raw_lines.append(normalized)
                    line_pages.append(page_no)
    return pages, raw_lines, "\n".join(chunks), line_pages


def is_pos_only(value: str) -> bool:
    if value.lower() in {"n", "v", "vt", "vi", "adj", "adv", "prep", "conj", "pron", "art", "num", "interj", "aux", "abbr", "pl", "ad"}:
        return True
    return bool(POS_ONLY_RE.fullmatch(value) or POS_ARTIFACT_RE.fullmatch(value))


def clean_headword(value: str) -> str:
    value = value.strip().strip("\"'\u2019").strip()
    value = " ".join(value.split())
    value = re.sub(r"\s*-\s*", "-", value)
    if value.lower().endswith(" modal"):
        value = value[:-6].strip()
    if value.lower().endswith("v") and len(value) > 2 and value[-2].isalpha():
        # Handles a small PDF extraction error such as "troopv vi.".
        value = value[:-1]
    return value.strip()


def valid_headword(value: str) -> bool:
    value = clean_headword(value)
    if not value or len(value) > 70:
        return False
    if not PURE_HEADWORD_RE.fullmatch(value):
        return False
    if re.search(r"[\u4e00-\u9fff]", value):
        return False
    if not re.search(r"[A-Za-z]", value):
        return False
    if len(value) == 1 and value.upper() not in {"A", "I"}:
        return False
    if is_pos_only(value):
        return False
    if value.lower() in {"the"}:
        return False
    return True


def split_headword(line: str) -> str | None:
    """Take the leading English headword before POS, CJK, IPA, or quote markers."""
    if PURE_HEADWORD_RE.fullmatch(line) and not POS_DELIM_RE.search(line) and not OTHER_DELIM_RE.search(line):
        return line
    positions: list[int] = []
    match = POS_DELIM_RE.search(line)
    if match:
        positions.append(match.start())
    match = OTHER_DELIM_RE.search(line)
    if match:
        positions.append(match.start())
    if not positions:
        return None
    candidate = line[: min(positions)].strip()
    if not PURE_HEADWORD_RE.fullmatch(candidate):
        return None
    return candidate


def split_pos(definition: str) -> tuple[str, str]:
    """Split a leading run of POS tags off the verbatim definition."""
    match = POS_LEAD_RE.match(definition)
    if not match:
        return "", definition
    tags = re.findall(r"[A-Za-z]{1,7}\.", match.group(0))
    if tags and all(tag[:-1].lower() in POS_LEXICON for tag in tags):
        return match.group(0).strip(), definition[match.end():].strip()
    return "", definition


def strip_first_ipa(line: str) -> str:
    """Remove the first ``[...]`` group when it appears before any CJK text.

    Kaoyan/gaokao rows carry IPA in brackets, but definitions may also contain
    legitimate brackets such as ``n.[pl.]事务``. Only the leading IPA group is
    removed; anything after CJK text is definition content and stays verbatim.
    """
    cjk = CJK_RE.search(line)
    bracket = IPA_BRACKET_RE.search(line)
    if bracket and (cjk is None or bracket.start() < cjk.start()) and is_ipa_like(bracket.group(1)):
        # Replace with a space: kaoyan rows glue IPA directly to the word
        # ("ago[ə'ɡəu]ad.以前"), and an empty replacement would fuse the
        # headword with the following POS tag ("agoad.").
        return line[: bracket.start()] + " " + line[bracket.end():]
    return line


# ---------------------------------------------------------------------------
# Entry-level parsers (word, ipa, pos, definition) per structured source.
# ---------------------------------------------------------------------------


def is_noise_line(line: str, source_id: str) -> bool:
    if not line:
        return True
    if source_id == "outline-6000":
        return (
            line.startswith("《光速单词")
            or "分三步走" in line
            or "自助报名" in line
            or line.isdigit()
        )
    if source_id == "cet4-source":
        return line in {"单词", "注音"} or line.startswith("释义")
    if source_id == "gaokao-3500-source":
        compact = line.replace(" ", "")
        return bool(
            GAOKAO_PAGENO_RE.fullmatch(compact)
            or "高中英语词汇" in line
            or "私聊" in line
        )
    return False


def looks_like_entry_start(line: str) -> str | None:
    """Return a valid headword if the line begins a wordlist entry."""
    if CJK_RE.search(line):
        return None
    candidate = clean_headword(split_headword(line) or "")
    return candidate if candidate and valid_headword(candidate) else None


def parse_entries_outline(lines: list[str]) -> tuple[list[Entry], int]:
    """``word`` / ``definition`` line pairs; definitions may wrap over lines."""
    filtered = [
        (index, line)
        for index, line in enumerate(lines)
        if not is_noise_line(line, "outline-6000")
    ]
    entries: list[Entry] = []
    records = 0
    cursor = 0
    while cursor < len(filtered):
        orig_index, line = filtered[cursor]
        word = looks_like_entry_start(line)
        if not word:
            cursor += 1
            continue
        records += 1
        parts: list[str] = []
        cursor += 1
        while cursor < len(filtered):
            if looks_like_entry_start(filtered[cursor][1]):
                break
            parts.append(filtered[cursor][1])
            cursor += 1
        definition = "".join(parts).strip()
        pos, rest = split_pos(definition)
        entries.append(Entry(word, "", pos, rest, definition, orig_index))
    return entries, records


def parse_entries_cet(lines: list[str]) -> tuple[list[Entry], int]:
    """``word`` / ``IPA`` / ``definition`` triplets; definitions may wrap."""
    filtered = [
        (index, line)
        for index, line in enumerate(lines)
        if not is_noise_line(line, "cet4-source")
    ]
    entries: list[Entry] = []
    records = 0
    cursor = 0
    while cursor < len(filtered) - 1:
        orig_index, line = filtered[cursor]
        word = clean_headword(line)
        if not (PURE_HEADWORD_RE.fullmatch(word) and valid_headword(word)):
            cursor += 1
            continue
        if not is_ipa_like(filtered[cursor + 1][1]):
            cursor += 1
            continue
        ipa = filtered[cursor + 1][1]
        records += 1
        parts: list[str] = []
        cursor += 2
        while cursor < len(filtered):
            following = filtered[cursor][1]
            next_word = clean_headword(following)
            if (
                PURE_HEADWORD_RE.fullmatch(next_word)
                and valid_headword(next_word)
                and cursor + 1 < len(filtered)
                and is_ipa_like(filtered[cursor + 1][1])
            ):
                break
            parts.append(following)
            cursor += 1
        definition = "".join(parts).strip()
        pos, rest = split_pos(definition)
        entries.append(Entry(word, ipa, pos, rest, definition, orig_index))
    return entries, records


def parse_entries_kaoyan(lines: list[str]) -> tuple[list[Entry], int]:
    """``N. word [IPA] definition`` rows in free layout with quote artifacts."""
    entries: list[Entry] = []
    records = 0
    # Accumulation state for the row started by the last numbered line.
    pending: dict | None = None

    def flush() -> None:
        nonlocal pending, records
        if pending is None:
            return
        definition = "".join(pending["parts"]).strip()
        pos, rest = split_pos(definition)
        entries.append(
            Entry(pending["word"], pending["ipa"], pos, rest, definition, pending["line_index"])
        )
        records += 1
        pending = None

    for index, line in enumerate(lines):
        match = NUMBERED_RE.fullmatch(line)
        if match:
            flush()
            rest = strip_first_ipa(match.group(2).replace('"', " "))
            word = clean_headword(split_headword(rest) or "")
            if not valid_headword(word):
                # Some rows split the number and the word across lines; the
                # word is picked up from the accumulation branch below.
                word = ""
            pending = {"word": word, "ipa": "", "parts": [], "line_index": index}
            leftover = rest
            if word and word in rest:
                leftover = rest[rest.find(word) + len(word):]
            if CJK_RE.search(leftover):
                pending["parts"].append(leftover.strip())
            continue
        if pending is None:
            continue
        cleaned = line.replace('"', " ")
        cleaned = strip_first_ipa(cleaned)
        bracket = IPA_BRACKET_RE.search(cleaned)
        cjk = CJK_RE.search(cleaned)
        if bracket and cjk is None and is_ipa_like(bracket.group(1)) and not pending["ipa"]:
            pending["ipa"] = bracket.group(1)
            cleaned = cleaned[: bracket.start()] + cleaned[bracket.end():]
        if not pending["word"]:
            # The number and the word can split across lines, and the word may
            # share its line with IPA and the start of the definition
            # ("angle ['æŋɡl]n.角…"). Resolve the word first, then keep only
            # the remainder as definition text.
            candidate = clean_headword(split_headword(cleaned) or "")
            if candidate and valid_headword(candidate):
                pending["word"] = candidate
                if candidate in cleaned:
                    cleaned = cleaned[cleaned.find(candidate) + len(candidate):]
                cjk = CJK_RE.search(cleaned)
        if CJK_RE.search(cleaned):
            pending["parts"].append(cleaned.strip())
    flush()
    # Drop records that never received a word (number-only marketing lines).
    resolved = [entry for entry in entries if entry.word]
    return resolved, records


def parse_entries_gaokao(lines: list[str]) -> tuple[list[Entry], int]:
    """``word [IPA] definition`` rows; the definition may sit on the same line
    or wrap onto following lines. Letter section markers (``A``/``B``/…) have
    no definition and are dropped."""
    filtered = [
        (index, line)
        for index, line in enumerate(lines)
        if not is_noise_line(line, "gaokao-3500-source")
    ]
    entries: list[Entry] = []
    records = 0
    cursor = 0
    while cursor < len(filtered):
        orig_index, line = filtered[cursor]
        word = clean_headword(split_headword(line) or "")
        if not (word and valid_headword(word)):
            cursor += 1
            continue
        records += 1
        stripped = strip_first_ipa(line)
        ipa_match = IPA_BRACKET_RE.search(line)
        ipa = ipa_match.group(1) if ipa_match and is_ipa_like(ipa_match.group(1)) else ""
        remainder = stripped
        if word in remainder:
            remainder = remainder[remainder.find(word) + len(word):].strip()
        parts: list[str] = [remainder] if CJK_RE.search(remainder) else []
        cursor += 1
        while cursor < len(filtered):
            following = filtered[cursor][1]
            if not CJK_RE.search(following):
                # A word-only line (next entry headword, optional IPA, or a
                # letter section marker) always starts a new entry.
                break
            next_word = clean_headword(split_headword(following) or "")
            if next_word and valid_headword(next_word):
                break
            parts.append(strip_first_ipa(following).strip())
            cursor += 1
        definition = "".join(parts).strip()
        pos, rest = split_pos(definition)
        entries.append(Entry(word, ipa, pos, rest, definition, orig_index))
    # Letter section markers (single uppercase letters without a definition)
    # are page furniture, not vocabulary.
    resolved = [
        entry
        for entry in entries
        if entry.definition or not (len(entry.word) == 1 and entry.word.isupper())
    ]
    dropped = len(entries) - len(resolved)
    return resolved, records - dropped


def is_ipa_like(value: str) -> bool:
    if not value or re.search(r"[\u4e00-\u9fff]", value):
        return False
    has_marker = bool(
        re.search(r"[\u0250-\u02ff\u0370-\u04ff'.,:/;\[\]()\-]", value)
        or re.fullmatch(r"[A-Za-z,\.\'\-:/\[\]\(\)0-9 ]+", value)
    )
    return has_marker and len(value) <= 100


def append_unique(output: list[str], seen: set[str], candidate: str) -> None:
    """Casefold-deduplicated append shared by the headword parsers."""
    key = candidate.casefold()
    if key not in seen:
        seen.add(key)
        output.append(candidate)


def parse_plain_lines(lines: list[str]) -> tuple[list[str], int]:
    """Parse lists where extracted headwords usually begin a line."""
    output: list[str] = []
    seen: set[str] = set()
    records = 0
    for line in lines:
        candidate = clean_headword(split_headword(line) or "")
        if not valid_headword(candidate):
            continue
        records += 1
        append_unique(output, seen, candidate)
    return output, records


def parse_cet_pairs(lines: list[str]) -> tuple[list[str], int]:
    """The CET PDF emits headword / phonetic lines in separate PDF rows."""
    output: list[str] = []
    seen: set[str] = set()
    records = 0
    for current, following in zip(lines, lines[1:]):
        candidate = clean_headword(current)
        if not PURE_HEADWORD_RE.fullmatch(candidate) or not valid_headword(candidate):
            continue
        if not is_ipa_like(following):
            continue
        records += 1
        append_unique(output, seen, candidate)
    return output, records


def parse_numbered_nodes(lines: list[str], count_raw_matches: bool) -> tuple[list[str], int]:
    """Parse `1. word` lists; some PDF rows split the number and word.

    ``count_raw_matches`` selects the record accounting: kaoyan counts every
    numbered line (the syllabus is strictly numbered), the mind map counts
    only lines that resolved to a valid headword.
    """
    output: list[str] = []
    seen: set[str] = set()
    records = 0
    for index, line in enumerate(lines):
        match = NUMBERED_RE.fullmatch(line)
        if not match:
            continue
        if count_raw_matches:
            records += 1
        rest = match.group(2).strip()
        candidate = split_headword(rest) if rest else None
        if not candidate and index + 1 < len(lines):
            candidate = split_headword(lines[index + 1])
        candidate = clean_headword(candidate or "")
        if not valid_headword(candidate):
            continue
        if not count_raw_matches:
            records += 1
        append_unique(output, seen, candidate)
    return output, records


def parse_numbered(lines: list[str]) -> tuple[list[str], int]:
    return parse_numbered_nodes(lines, count_raw_matches=True)


def parse_stage2_mindmap(lines: list[str]) -> tuple[list[str], int]:
    """Parse the numbered node markers in the one-page stage-two map."""
    return parse_numbered_nodes(lines, count_raw_matches=False)


def parse_entries_mindmap(lines: list[str]) -> tuple[list[Entry], int]:
    """Stage-two mind map: ``word POS+中文`` node lines.

    The map mixes chain nodes (``get-together n.聚会``) with 双语论 annotation
    lines (``get-together - to ther ~ ta ju : tuan ju 团聚``). Annotation lines
    are not entries, and because a long annotation can wrap
    (``… ~ xin bu`` / ``zai yn de 心不在焉的``), any CJK line directly after
    an annotation is treated as its continuation rather than a new node.
    """
    entries: list[Entry] = []
    records = 0
    seen: set[str] = set()
    index = 0
    previous_was_annotation = False
    while index < len(lines):
        line = lines[index]
        if MINDMAP_ANNOTATION_RE.match(line):
            previous_was_annotation = True
            index += 1
            continue
        # Numbered node lines are authoritative anchors and bypass the
        # annotation-wrap guard; a wrapped annotation continuation
        # ("zai yn de 心不在焉的") is never numbered.
        numbered = NUMBERED_RE.fullmatch(line)
        if numbered or not previous_was_annotation:
            rest = numbered.group(2).strip() if numbered else line
            word = clean_headword(split_headword(rest) or "")
            if word and valid_headword(word):
                remainder = rest[rest.find(word) + len(word):].strip() if word in rest else ""
                parts: list[str] = [remainder] if CJK_RE.search(remainder) else []
                cursor = index + 1
                while cursor < len(lines):
                    following = lines[cursor]
                    if (
                        NUMBERED_RE.fullmatch(following)
                        or MINDMAP_ANNOTATION_RE.match(following)
                        or MINDMAP_LABEL_RE.match(following)
                        or following.startswith("·")
                        or not CJK_RE.search(following)
                    ):
                        break
                    next_word = clean_headword(split_headword(following) or "")
                    if next_word and valid_headword(next_word):
                        break
                    parts.append(following)
                    cursor += 1
                if parts:
                    definition = "".join(parts).strip()
                    inline = INLINE_ANNOTATION_RE.search(definition)
                    if inline:
                        definition = definition[: inline.start()].strip()
                    records += 1
                    key = word.casefold()
                    if key not in seen:
                        seen.add(key)
                        pos, rest_def = split_pos(definition)
                        entries.append(Entry(word, "", pos, rest_def, definition, index))
                    previous_was_annotation = False
                    index = cursor
                    continue
        previous_was_annotation = False
        index += 1
    return entries, records


def extract_tokens(text: str) -> list[str]:
    seen: set[str] = set()
    output: list[str] = []
    for token in TOKEN_RE.findall(text):
        key = token.casefold().replace("\u2019", "'")
        if key not in seen:
            seen.add(key)
            output.append(token)
    return sorted(output, key=lambda token: token.casefold())


def layout_headword_rows(path: Path, source_id: str) -> int:
    """Independently count wordlist rows via word coordinates.

    Groups extracted words into visual rows by y position and counts the
    headword-shaped cell starts. This is an independent estimate used to
    verify that the line-based parsers did not silently skip table rows.
    """
    tolerance = 3.0
    total = 0
    with fitz.open(path) as doc:
        for page in doc:
            rows: dict[int, list[tuple[float, str]]] = {}
            for x0, y0, _x1, _y1, word, *_rest in page.get_text("words"):
                key = round(y0 / tolerance)
                rows.setdefault(key, []).append((x0, word))
            for items in rows.values():
                items.sort()
                state = "start"
                for _x, word in items:
                    if source_id == "kaoyan-5500-source":
                        if re.fullmatch(r"\d{1,4}\.", word) and state in {"start", "cjk"}:
                            total += 1
                            state = "word"
                        elif CJK_RE.search(word):
                            state = "cjk"
                        continue
                    compact = word.strip(". ")
                    if (
                        WORDISH_RE.fullmatch(compact)
                        and not is_pos_only(compact)
                        and compact.lower() not in {"the"}
                        and state in {"start", "cjk"}
                    ):
                        total += 1
                        state = "word"
                    elif CJK_RE.search(word):
                        state = "cjk"
    return total


STRUCTURED_IDS = {"outline-6000", "cet4-source", "kaoyan-5500-source", "gaokao-3500-source", "stage2-mindmap"}

HEADWORD_PARSERS = {
    "outline-6000": parse_plain_lines,
    "cet4-source": parse_cet_pairs,
    "kaoyan-5500-source": parse_numbered,
    "gaokao-3500-source": parse_plain_lines,
    "stage2-mindmap": parse_stage2_mindmap,
}

ENTRY_PARSERS = {
    "outline-6000": parse_entries_outline,
    "cet4-source": parse_entries_cet,
    "kaoyan-5500-source": parse_entries_kaoyan,
    "gaokao-3500-source": parse_entries_gaokao,
    "stage2-mindmap": parse_entries_mindmap,
}


def classify(filename: str) -> tuple[str, str]:
    for source_id, needles in SOURCE_RULES:
        if all(needle in filename for needle in needles):
            role = "structured_wordlist" if source_id in STRUCTURED_IDS else "indexed_method_or_list"
            return source_id, role
    for source_id, needles in SOURCE_RULES:
        if any(needle in filename for needle in needles):
            return source_id, "indexed_method_or_list"
    return "unknown-" + hashlib.sha256(filename.encode("utf-8")).hexdigest()[:8], "indexed_document"


def canonical_keys() -> set[str]:
    keys: set[str] = set()
    for path in CANONICAL_DIR.glob("*.txt"):
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            word = line.split("\t", 1)[0].strip()
            if word:
                keys.add(word.casefold())
    return keys


def relative_paths(paths: list[Path], root: Path) -> list[str]:
    result = []
    for path in paths:
        try:
            result.append(str(path.relative_to(root)))
        except ValueError:
            result.append(str(path))
    return sorted(result)


def write_tsv(path: Path, rows: list[tuple[str, ...]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        for row in rows:
            handle.write("\t".join(row) + "\n")


def render_readme(manifest: dict) -> str:
    """Render the human-readable summary of the parse run from the manifest."""
    scan = manifest["scan"]
    totals = manifest["totals"]
    lines = [
        "# 本地 PDF 解析索引",
        "",
        f"- 来源根目录：`{manifest['source_root']}`",
        f"- 扫描 PDF：**{scan['pdf_files']}** 个，SHA-256 去重后：**{scan['unique_by_sha256']}** 个",
        f"- 解析出的规范化词头：**{totals['unique_normalized_headwords']}** 个",
        f"- 相对现有考纲词表新增：**{totals['new_vs_canonical_wordlists']}** 个",
        "- 结构化词条（词+词性+释义逐字保留）："
        f"**{totals['entry_records']}** 条（去重后 {totals['entry_unique_words']} 个唯一词）",
        "",
        "## 边界",
        "",
        "- 四份考纲 PDF 与大纲 PDF、阶段二导图在 `entries/*.tsv` 中**逐字保留**词、音标、词性、中文释义与页码。",
        "- `headwords/*.txt` 仅存英文词头（历史输出，保持兼容）。",
        "- 方法/语法 PDF（彻底根治、畅读导学课、语法汇总）只生成 `tokens/*.txt` 英文词例索引，**不复制讲解正文**。",
        "- 想重建时运行：",
        "",
        "```powershell",
        f'python tools/import_local_pdfs.py "{manifest["source_root"]}"',
        "```",
        "",
        "## 来源摘要",
        "",
        "| source_id | PDF | 页数 | 副本数 | 词头 | 新词头 | 词条(记录/唯一) | 坐标行估计 | 英文token |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in manifest["sources"]:
        lines.append(
            "| {source_id} | {filename} | {pages} | {copies} | {unique_headwords} | "
            "{headwords_new_vs_canonical} | {entry_records}/{entry_unique_words} | {layout_row_estimate} | {indexed_english_tokens} |".format(
                source_id=item["source_id"],
                filename=item["filename"],
                pages=item["pages"],
                copies=item["copies"],
                unique_headwords=item["unique_headwords"],
                headwords_new_vs_canonical=item["headwords_new_vs_canonical"],
                entry_records=item.get("entry_records", 0),
                entry_unique_words=item.get("entry_unique_words", 0),
                layout_row_estimate=item.get("layout_row_estimate", "-"),
                indexed_english_tokens=item["indexed_english_tokens"],
            )
        )
    lines.extend(
        [
            "",
            "## 主要文件",
            "",
            "- `entries/{source_id}.tsv`：结构化词表 PDF 的完整词条（word / ipa / pos / definition / page）",
            "- `reconcile-log.tsv`：reconcile 补入/修复词表行的台账（validate 据此检测释义漂移）",
            "- `all-headwords.txt`：全部结构化 PDF 词头（去重后）",
            "- `word-index.tsv`：词头变体、规范化键、来源 ID",
            "- `missing-from-canonical.tsv`：PDF 有但现有四份考纲词表没有的词头",
            "- `manifest.json`：扫描统计、SHA-256、解析边界与坐标行核验",
            "- `headwords/`：按 PDF 来源拆分的词头",
            "- `tokens/`：方法/语法 PDF 的英文词例索引",
        ]
    )
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="directory containing the Guangsu PDF collection")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="output directory under the skill")
    parser.add_argument("--store-source-paths", action="store_true", help="store copy paths in manifest.json")
    args = parser.parse_args()

    source_root = Path(args.source).expanduser().resolve()
    out_dir = Path(args.out).expanduser().resolve()
    if not source_root.is_dir():
        raise SystemExit(f"source directory does not exist: {source_root}")
    if ROOT not in out_dir.parents:
        raise SystemExit(f"--out must stay inside the skill workspace: {ROOT}")

    pdf_files = sorted(path for path in source_root.rglob("*.pdf") if path.is_file())
    if not pdf_files:
        raise SystemExit("no PDF files found")

    by_hash: dict[str, list[Path]] = defaultdict(list)
    for path in pdf_files:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        by_hash[digest].append(path)

    sources: list[dict[str, object]] = []
    word_sources: dict[str, set[str]] = defaultdict(set)
    word_forms: dict[str, set[str]] = defaultdict(set)
    canonical = canonical_keys()
    token_totals: dict[str, int] = {}

    headword_dir = out_dir / "headwords"
    token_dir = out_dir / "tokens"
    entry_dir = out_dir / "entries"
    headword_dir.mkdir(parents=True, exist_ok=True)
    token_dir.mkdir(parents=True, exist_ok=True)
    entry_dir.mkdir(parents=True, exist_ok=True)

    for digest, copies in by_hash.items():
        first = copies[0]
        source_id, role = classify(first.name)
        pages, lines, text, line_pages = read_pdf(first)
        records = 0
        headwords: list[str] = []
        entry_stats: dict[str, object] | None = None
        if source_id in HEADWORD_PARSERS:
            headwords, records = HEADWORD_PARSERS[source_id](lines)

        tokens = extract_tokens(text)
        token_totals[source_id] = len(tokens)
        token_path = token_dir / f"{source_id}.txt"
        token_path.write_text("\n".join(tokens) + "\n", encoding="utf-8", newline="\n")

        if source_id in ENTRY_PARSERS:
            entries, entry_records = ENTRY_PARSERS[source_id](lines)
            unique_words = {entry.word.casefold() for entry in entries}
            empty_defs = sum(1 for entry in entries if not entry.definition)
            layout_rows = layout_headword_rows(first, source_id)
            entry_stats = {
                "entry_records": entry_records,
                "entry_unique_words": len(unique_words),
                "entry_empty_definitions": empty_defs,
                "layout_row_estimate": layout_rows,
                "entries_file": f"entries/{source_id}.tsv",
            }
            tsv_rows = []
            for entry in entries:
                page = str(line_pages[entry.line_index]) if 0 <= entry.line_index < len(line_pages) else ""
                tsv_rows.append(
                    (entry.word, entry.ipa, entry.pos, entry.definition or entry.raw_definition, page)
                )
            write_tsv(entry_dir / f"{source_id}.tsv", tsv_rows)

        if headwords:
            (headword_dir / f"{source_id}.txt").write_text(
                "\n".join(headwords) + "\n", encoding="utf-8", newline="\n"
            )
            for word in headwords:
                key = word.casefold()
                word_sources[key].add(source_id)
                word_forms[key].add(word)

        canonical_hits = sum(1 for word in headwords if word.casefold() in canonical)
        source_record: dict[str, object] = {
            "source_id": source_id,
            "role": role,
            "filename": first.name,
            "sha256": digest,
            "pages": pages,
            "copies": len(copies),
            "headword_records": records,
            "unique_headwords": len(set(word.casefold() for word in headwords)),
            "headwords_in_canonical_wordlists": canonical_hits,
            "headwords_new_vs_canonical": len(set(word.casefold() for word in headwords) - canonical),
            "indexed_english_tokens": len(tokens),
            "definition_or_prose_stored": source_id in ENTRY_PARSERS,
        }
        if entry_stats:
            source_record.update(entry_stats)
        if args.store_source_paths:
            source_record["copy_paths"] = relative_paths(copies, source_root)
        sources.append(source_record)

    # Stable manifest order: known course list first, then indexed docs.
    known_order = {source_id: index for index, (source_id, _) in enumerate(SOURCE_RULES)}
    sources.sort(key=lambda item: (known_order.get(str(item["source_id"]), 99), str(item["filename"])))

    keys = sorted(word_sources)
    write_tsv(
        out_dir / "word-index.tsv",
        [
            (
                "|".join(sorted(word_forms[key], key=lambda form: form.casefold())),
                key,
                ",".join(sorted(word_sources[key])),
            )
            for key in keys
        ],
    )
    (out_dir / "all-headwords.txt").write_text(
        "\n".join(next(iter(sorted(word_forms[key], key=lambda form: form.casefold()))) for key in keys)
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    missing = [key for key in keys if key not in canonical]
    write_tsv(
        out_dir / "missing-from-canonical.tsv",
        [
            (
                "|".join(sorted(word_forms[key], key=lambda form: form.casefold())),
                key,
                ",".join(sorted(word_sources[key])),
            )
            for key in missing
        ],
    )

    total_records = sum(int(item.get("headword_records", 0)) for item in sources)
    total_unique = sum(int(item.get("unique_headwords", 0)) for item in sources)
    entry_records_total = sum(int(item.get("entry_records", 0)) for item in sources)
    entry_unique_total = sum(int(item.get("entry_unique_words", 0)) for item in sources)
    manifest = {
        "schema_version": 2,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "extractor": {
            "pdf_library": "PyMuPDF/fitz",
            "scope": (
                "deduplicated local PDFs; structured wordlist PDFs yield English headwords plus "
                "verbatim word entries (word/IPA/POS/definition); method/grammar PDFs are only "
                "indexed as English token lists, never as copied prose"
            ),
            "stores_entry_definitions_for_structured_wordlists": True,
            "stores_method_prose": False,
        },
        "source_root": str(source_root),
        "scan": {
            "pdf_files": len(pdf_files),
            "unique_by_sha256": len(by_hash),
            "duplicate_copies": len(pdf_files) - len(by_hash),
        },
        "totals": {
            "headword_records": total_records,
            "unique_headword_instances_across_sources": total_unique,
            "unique_normalized_headwords": len(keys),
            "new_vs_canonical_wordlists": len(missing),
            "indexed_english_token_files": len(token_totals),
            "entry_records": entry_records_total,
            "entry_unique_words": entry_unique_total,
        },
        "sources": sources,
        "files": {
            "source_headwords": "headwords/{source_id}.txt",
            "word_entries": "entries/{source_id}.tsv",
            "english_token_indexes": "tokens/{source_id}.txt",
            "all_headwords": "all-headwords.txt",
            "word_index": "word-index.tsv",
            "missing_vs_canonical": "missing-from-canonical.tsv",
        },
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )

    (out_dir / "README.md").write_text(render_readme(manifest), encoding="utf-8", newline="\n")

    print(f"scanned={len(pdf_files)} unique_pdfs={len(by_hash)} unique_headwords={len(keys)} new_vs_canonical={len(missing)}")
    print(f"entry_records={entry_records_total} entry_unique_words={entry_unique_total}")
    for item in sources:
        if "entry_records" in item:
            print(
                f"  {item['source_id']}: entries={item['entry_records']} unique={item['entry_unique_words']} "
                f"empty_defs={item['entry_empty_definitions']} layout_rows={item['layout_row_estimate']}"
            )
    print(f"output={out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
