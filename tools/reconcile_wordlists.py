"""Append PDF-derived missing entries to the four canonical wordlists — and
self-heal the rows this tool appended earlier.

Reads ``assets/pdf-derived/entries/{source_id}.tsv`` (verbatim word/IPA/POS/
definition rows extracted from the local Guangsu PDFs by
``tools/import_local_pdfs.py``) and:

1. **Heals** rows recorded in ``assets/pdf-derived/reconcile-log.tsv`` whose
   definition no longer matches the current TSV (e.g. after the PDF parser
   improved). Only rows reconcile itself wrote are touched — curated rows are
   never modified.
2. **Appends** any word still missing from its matching canonical wordlist.

The log (``wordlist / word / source_id / definition``) is rebuilt on every run
so ``tools/validate_wordlists.py --pdf-complete`` can detect future drift.

Existing non-logged rows are never modified or reordered, so the deterministic
stage-one/two/three curriculum selection ("first N unique headwords") stays
stable; appended words land at the end of each file and are picked up by the
stage-three "skip already-learned headwords" flow.
"""

from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from pathlib import Path

from wordlist_common import (
    RECONCILE_LOG,
    WordRef,
    expected_definition,
    load_entries,
)

ROOT = Path(__file__).resolve().parents[1]
WORDLIST_DIR = ROOT / "assets" / "wordlists"

SOURCE_TO_WORDLIST = {
    "gaokao-3500-source": "gaokao-3500.txt",
    "cet4-source": "cet4-4000.txt",
    "kaoyan-5500-source": "kaoyan-5500.txt",
    "outline-6000": "dagang-6000.txt",
    # The stage-two mind map is the 4000-word stage pool; its words belong to
    # the CET list that drives stage two. Mapped last so exam-PDF definitions
    # win when a word exists in both.
    "stage2-mindmap": "cet4-4000.txt",
}


def load_wordlist(path: Path) -> tuple[list[str], set[str], bool]:
    raw = path.read_bytes()
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    lines = text.splitlines()
    keys: set[str] = set()
    for line in lines:
        if line.strip():
            keys.add(line.split("\t", 1)[0].strip().casefold())
    return lines, keys, has_bom


def load_log() -> list[tuple[str, str, str]]:
    """Read the reconcile log as (wordlist, word, source_id) rows."""
    rows: list[tuple[str, str, str]] = []
    if RECONCILE_LOG.is_file():
        for line in RECONCILE_LOG.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            fields = (line.split("\t") + [""] * 4)[:4]
            wordlist, word, source_id, _definition = fields
            if wordlist and word and source_id:
                rows.append((wordlist, word, source_id))
    return rows


def write_wordlist(path: Path, lines: list[str], has_bom: bool) -> None:
    text = "\n".join(lines) + "\n"
    path.write_bytes(text.encode("utf-8-sig" if has_bom else "utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="report planned changes without writing")
    args = parser.parse_args()

    entries_by_source = {sid: load_entries(sid) for sid in SOURCE_TO_WORDLIST}
    old_log = load_log()

    # Log rows grouped per wordlist, in a deterministic order.
    log_by_list: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for wordlist, word, source_id in old_log:
        log_by_list[wordlist].append((word, source_id))

    # Wordlists in a stable order: first appearance in SOURCE_TO_WORDLIST.
    list_order = list(dict.fromkeys(SOURCE_TO_WORDLIST.values()))

    healed_total = 0
    appended_total = 0
    new_log: list[tuple[str, str, str, str]] = []

    for list_name in list_order:
        source_ids = [sid for sid, ln in SOURCE_TO_WORDLIST.items() if ln == list_name]
        path = WORDLIST_DIR / list_name
        lines, keys, has_bom = load_wordlist(path)

        # --- heal previously-appended rows ---
        heal_map: dict[str, str] = {}
        for word, source_id in log_by_list.get(list_name, []):
            ref = entries_by_source.get(source_id, {}).get(word.casefold())
            if ref and ref.definition:
                heal_map[word.casefold()] = expected_definition(ref)
        healed = 0
        seen: set[str] = set()
        out_lines: list[str] = []
        for line in lines:
            if not line.strip():
                continue
            word_part, _sep, current_def = line.partition("\t")
            key = word_part.strip().casefold()
            seen.add(key)
            if key in heal_map and current_def.strip() != heal_map[key]:
                line = f"{word_part}\t{heal_map[key]}"
                healed += 1
            out_lines.append(line)

        # --- append still-missing words ---
        appended: list[tuple[str, str, str]] = []
        no_definition: list[str] = []
        for source_id in source_ids:
            for key, ref in sorted(entries_by_source[source_id].items()):
                if key in seen or not ref.definition:
                    if key not in seen and not ref.definition:
                        no_definition.append(ref.word)
                    continue
                seen.add(key)
                definition = expected_definition(ref)
                out_lines.append(f"{ref.word}\t{definition}")
                appended.append((ref.word, source_id, definition))

        if args.dry_run:
            print(f"{list_name}: would heal {healed} rows, would append {len(appended)} words "
                  f"({len(no_definition)} skipped without definition)")
        elif healed or appended:
            write_wordlist(path, out_lines, has_bom)
            print(f"{list_name}: healed {healed} rows, appended {len(appended)} words "
                  f"({len(no_definition)} skipped without definition)")
        else:
            print(f"{list_name}: up to date")
        healed_total += healed
        appended_total += len(appended)
        for word, source_id, definition in appended:
            new_log.append((list_name, word, source_id, definition))

        if no_definition:
            print(f"  no-definition words: {', '.join(no_definition[:10])}"
                  + (" ..." if len(no_definition) > 10 else ""))

    # --- rebuild the log: keep rows whose word survived in its wordlist ---
    kept_log: list[tuple[str, str, str, str]] = []
    for list_name, word, source_id in old_log:
        ref = entries_by_source.get(source_id, {}).get(word.casefold())
        path = WORDLIST_DIR / list_name
        still_present = ref is not None and ref.definition and word.casefold() in load_wordlist(path)[1]
        if still_present:
            kept_log.append((list_name, word, source_id, expected_definition(ref)))
    final_log = {(w, wd.casefold()): (w, wd, sid, d) for w, wd, sid, d in kept_log}
    for list_name, word, source_id, definition in new_log:
        final_log[(list_name, word.casefold())] = (list_name, word, source_id, definition)
    ordered_log = sorted(final_log.values(), key=lambda row: (row[0], row[1].casefold()))

    if args.dry_run:
        print(f"total: heal {healed_total}, append {appended_total}; log would hold {len(ordered_log)} rows")
        return 0

    RECONCILE_LOG.write_text(
        "".join("\t".join(row) + "\n" for row in ordered_log),
        encoding="utf-8",
        newline="\n",
    )
    print(f"total: healed {healed_total}, appended {appended_total}; log holds {len(ordered_log)} rows")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except OSError as exc:
        print(f"reconcile failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
