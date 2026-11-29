"""Shared helpers for the wordlist reconciliation and validation tools.

Single home for the extraction-artifact cleanup and the entries-TSV reader so
that ``tools/reconcile_wordlists.py`` (writer) and ``tools/validate_wordlists.py``
(checker) can never drift apart again.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
ENTRIES_DIR = ROOT / "assets" / "pdf-derived" / "entries"
RECONCILE_LOG = ROOT / "assets" / "pdf-derived" / "reconcile-log.tsv"

# Kaoyan/mindmap rows occasionally glue a POS token to the word ("poster n").
TRAILING_POS_RE = re.compile(r"\s+(n|v|a|adj|adv|vi|vt|prep|conj|pron|art|num|aux|pl|ad)$")
ARTIFACT_WORDS = {"int.", "modal"}


class WordRef(NamedTuple):
    """A reconcilable wordlist row: display word, POS tag, verbatim definition."""

    word: str
    pos: str
    definition: str


def normalize_word(word: str) -> str:
    """Clean extraction artifacts from an entries-TSV word cell."""
    word = word.strip()
    word = TRAILING_POS_RE.sub("", word).strip()
    if word in ARTIFACT_WORDS:
        return ""
    return word


def expected_definition(ref: WordRef) -> str:
    """Wordlist definition in reconcile's canonical ``pos + definition`` form."""
    return f"{ref.pos}{ref.definition}" if ref.pos else ref.definition


def load_entries(source_id: str) -> dict[str, WordRef]:
    """Read ``entries/{source_id}.tsv`` into casefold-key -> WordRef.

    When a word appears in several rows, the first record with a non-empty
    definition wins.
    """
    best: dict[str, WordRef] = {}
    path = ENTRIES_DIR / f"{source_id}.tsv"
    for row in path.read_text(encoding="utf-8").splitlines():
        if not row:
            continue
        fields = (row.split("\t") + [""] * 5)[:5]
        word_raw, _ipa, pos, definition, _page = fields
        word = normalize_word(word_raw)
        if not word:
            continue
        key = word.casefold()
        current = best.get(key)
        if current is None or (definition.strip() and not current.definition.strip()):
            best[key] = WordRef(word, pos.strip(), definition.strip())
    return best
