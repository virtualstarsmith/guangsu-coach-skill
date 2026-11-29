"""Validate the bundled wordlists, the deterministic 2000/4000/6000 curriculum,
and PDF-content completeness."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from wordlist_common import (
    RECONCILE_LOG,
    expected_definition,
    load_entries,
    normalize_word,
)

ROOT = Path(__file__).resolve().parents[1]
WORDLIST_DIR = ROOT / "assets" / "wordlists"
STAGE_SIZE = 2000

PDF_SOURCES = (
    "gaokao-3500-source",
    "cet4-source",
    "kaoyan-5500-source",
    "outline-6000",
    "stage2-mindmap",
)


def read_rows(path: Path) -> list[tuple[str, str]]:
    """Read a word<TAB>definition file and raise a useful error if malformed."""
    rows: list[tuple[str, str]] = []
    text = path.read_text(encoding="utf-8-sig")
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) != 2:
            raise ValueError(f"{path.name}:{lineno}: expected exactly one TAB")
        word, definition = (part.strip() for part in parts)
        if not word:
            raise ValueError(f"{path.name}:{lineno}: empty headword")
        if not definition:
            raise ValueError(f"{path.name}:{lineno}: empty definition for {word!r}")
        rows.append((word, definition))
    if not rows:
        raise ValueError(f"{path.name}: no rows")
    return rows


def unique_rows(rows: list[tuple[str, str]], limit: int | None = None) -> list[tuple[str, str]]:
    seen: set[str] = set()
    result: list[tuple[str, str]] = []
    for word, definition in rows:
        key = word.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append((word, definition))
        if limit is not None and len(result) >= limit:
            break
    return result


def validate_wordlist_files() -> dict[str, list[tuple[str, str]]]:
    paths = sorted(WORDLIST_DIR.glob("*.txt"))
    expected = {
        "cet4-4000.txt",
        "dagang-6000.txt",
        "gaokao-3500.txt",
        "kaoyan-5500.txt",
    }
    names = {path.name for path in paths}
    missing = expected - names
    if missing:
        raise ValueError(f"missing wordlists: {', '.join(sorted(missing))}")

    rows_by_file = {path.name: read_rows(path) for path in paths}
    cet_rows = rows_by_file["cet4-4000.txt"]
    if len(cet_rows) < 4000:
        raise ValueError(f"cet4-4000.txt: expected at least 4000 rows, got {len(cet_rows)}")
    cet_keys = [word.casefold() for word, _ in cet_rows]
    if len(set(cet_keys)) != len(cet_keys):
        raise ValueError("cet4-4000.txt: duplicate case-insensitive headwords")
    return rows_by_file


def verify_reconcile_log(rows_by_file: dict[str, list[tuple[str, str]]]) -> int:
    """Definitions of rows reconcile appended must match the current PDF TSVs.

    Catches truncated or hand-edited copies of reconcile-written rows. Curated
    rows are never in the log and stay unchecked.
    """
    if not RECONCILE_LOG.is_file():
        return 0
    entries_by_source = {source_id: load_entries(source_id) for source_id in PDF_SOURCES}
    actual_defs = {
        name: {word.casefold(): definition for word, definition in rows}
        for name, rows in rows_by_file.items()
    }
    checked = 0
    problems: list[str] = []
    for line in RECONCILE_LOG.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        wordlist, word, source_id, _logged_def = (line.split("\t") + [""] * 4)[:4]
        ref = entries_by_source.get(source_id, {}).get(word.casefold())
        if ref is None or not ref.definition:
            problems.append(f"{wordlist}:{word}: source {source_id} no longer has this entry")
            continue
        actual = actual_defs.get(wordlist, {}).get(word.casefold())
        if actual is None:
            problems.append(f"{wordlist}:{word}: logged row missing from wordlist")
            continue
        if actual.strip() != expected_definition(ref):
            problems.append(f"{wordlist}:{word}: definition drifted from {source_id} TSV")
        checked += 1
    if problems:
        sample = "; ".join(problems[:8])
        raise ValueError(f"reconcile-log drift: {len(problems)} problem(s); sample: {sample}")
    return checked


def validate_pdf_complete(rows_by_file: dict[str, list[tuple[str, str]]]) -> tuple[int, int]:
    """Every word extracted from the structured PDFs must exist in a wordlist.

    The word check runs against ``entries/{source_id}.tsv`` produced by
    ``tools/import_local_pdfs.py``; furniture artifacts (letter section
    markers, POS fragments) never reach those files. Definitions of
    reconcile-appended rows are verified against the log.
    """
    list_keys = {
        word.casefold() for rows in rows_by_file.values() for word, _ in rows
    }
    missing: list[str] = []
    checked = 0
    for source_id in PDF_SOURCES:
        path = ROOT / "assets" / "pdf-derived" / "entries" / f"{source_id}.tsv"
        if not path.is_file():
            raise ValueError(
                f"{path} missing; run tools/import_local_pdfs.py against the local PDF collection first"
            )
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line:
                continue
            word = normalize_word(line.split("\t", 1)[0])
            if not word:
                continue
            checked += 1
            if word.casefold() not in list_keys:
                missing.append(word)
    if missing:
        sample = ", ".join(sorted(set(missing))[:15])
        raise ValueError(
            f"{len(missing)} PDF words missing from wordlists (checked {checked}); sample: {sample}"
        )
    log_checked = verify_reconcile_log(rows_by_file)
    return checked, log_checked


def validate_curriculum(rows_by_file: dict[str, list[tuple[str, str]]]) -> tuple[int, int, int, int]:
    stage1 = unique_rows(rows_by_file["gaokao-3500.txt"], STAGE_SIZE)
    known = {word.casefold() for word, _ in stage1}

    stage2: list[tuple[str, str]] = []
    for word, definition in rows_by_file["cet4-4000.txt"]:
        key = word.casefold()
        if key in known:
            continue
        known.add(key)
        stage2.append((word, definition))
        if len(stage2) >= STAGE_SIZE:
            break
    if len(stage2) != STAGE_SIZE:
        raise ValueError(f"stage 2 has {len(stage2)} new words; expected {STAGE_SIZE}")

    stage3: list[tuple[str, str]] = []
    for name in ("gaokao-3500.txt", "kaoyan-5500.txt", "dagang-6000.txt"):
        for word, definition in rows_by_file[name]:
            key = word.casefold()
            if key in known:
                continue
            known.add(key)
            stage3.append((word, definition))
            if len(stage3) >= STAGE_SIZE:
                break
        if len(stage3) >= STAGE_SIZE:
            break
    if len(stage3) != STAGE_SIZE:
        raise ValueError(f"stage 3 has {len(stage3)} new words; expected {STAGE_SIZE}")

    all_keys = {
        word.casefold() for rows in rows_by_file.values() for word, _ in rows
    }
    stage_keys = {word.casefold() for word, _ in stage1 + stage2 + stage3}
    overlap = len(stage1 + stage2 + stage3) - len(stage_keys)
    if overlap:
        raise ValueError(f"stage overlap detected: {overlap} words")
    if len(stage_keys) != 3 * STAGE_SIZE:
        raise ValueError(f"curriculum has {len(stage_keys)} words; expected {3 * STAGE_SIZE}")
    if not stage_keys.issubset(all_keys):
        raise ValueError("internal error: stage words not present in source files")
    return len(stage1), len(stage2), len(stage3), len(stage_keys)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--curriculum",
        action="store_true",
        help="also verify the deterministic stage-one/two/three selection",
    )
    parser.add_argument(
        "--pdf-complete",
        action="store_true",
        help="also verify every PDF-extracted word exists in a bundled wordlist "
        "and reconcile-appended definitions match the PDF TSVs",
    )
    args = parser.parse_args()

    try:
        rows_by_file = validate_wordlist_files()
        if args.curriculum:
            stage_counts = validate_curriculum(rows_by_file)
        pdf_checked = None
        log_checked = None
        if args.pdf_complete:
            pdf_checked, log_checked = validate_pdf_complete(rows_by_file)
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"validation failed: {exc}", file=sys.stderr)
        return 1

    for name, rows in rows_by_file.items():
        print(f"{name}: {len(rows)} rows")
    if args.curriculum:
        stage1, stage2, stage3, total = stage_counts
        print(
            "curriculum: "
            f"stage1={stage1}, stage2={stage2}, stage3={stage3}, total={total}"
        )
    if pdf_checked is not None:
        print(f"pdf-complete: {pdf_checked} PDF words all present in wordlists")
    if log_checked is not None:
        print(f"reconcile-log: {log_checked} appended definitions verified against PDF TSVs")
    print("validation passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
