#!/usr/bin/env python3
"""
NPA Report Generator

Generates analytical report for normative legal acts (НПА) according
to the rules defined in prompt.md.

Usage:
    python generate_report.py --sheet1 Лист1.csv --sheet2 Лист2.csv [--output report.md]

The script:
  - Reads Sheet1 (Лист1): NPA analysis data
  - Reads Sheet2 (Лист2): NPA document metadata
  - Groups Sheet1 rows by unique NPA name
  - Matches each NPA to Sheet2 annotation via exact or fuzzy matching on document numbers/dates
  - Generates one paragraph per NPA in the required format
"""

import csv
import sys
import re
import os
import argparse
from io import StringIO
from collections import defaultdict


# ---------------------------------------------------------------------------
# Encoding recovery helpers
# ---------------------------------------------------------------------------

def recover_bytes_as_cp1251(raw_bytes: bytes) -> str:
    """
    Attempt to recover Russian text from a UTF-8 file whose cp1251 source bytes
    were incorrectly processed.

    Background: When a cp1251 file is naively read as UTF-8, byte sequences that
    happen to form valid 3-byte UTF-8 sequences survive intact while standalone
    cp1251 bytes (invalid UTF-8 lead bytes) are replaced by U+FFFD (0xEF 0xBF 0xBD).
    This function reverses that transformation:
      - Multi-byte UTF-8 sequences  → original cp1251 bytes (decoded as cp1251)
      - Replacement char bytes      → '?' placeholder
      - ASCII bytes                 → kept as-is
    """
    result = []
    i = 0
    while i < len(raw_bytes):
        b = raw_bytes[i]
        if b < 0x80:
            result.append(b)
            i += 1
        elif b == 0xEF and i + 2 < len(raw_bytes) and raw_bytes[i + 1] == 0xBF and raw_bytes[i + 2] == 0xBD:
            result.append(0x3F)  # '?' placeholder for irrecoverable char
            i += 3
        elif b >= 0xF0 and i + 3 < len(raw_bytes):
            result.extend([raw_bytes[i], raw_bytes[i + 1], raw_bytes[i + 2], raw_bytes[i + 3]])
            i += 4
        elif b >= 0xE0 and i + 2 < len(raw_bytes):
            result.extend([raw_bytes[i], raw_bytes[i + 1], raw_bytes[i + 2]])
            i += 3
        elif b >= 0xC0 and i + 1 < len(raw_bytes):
            result.extend([raw_bytes[i], raw_bytes[i + 1]])
            i += 2
        else:
            result.append(b)
            i += 1
    return bytes(result).decode('cp1251', errors='replace')


def load_csv(filepath: str) -> list[list[str]]:
    """
    Load a CSV file, attempting multiple encodings.
    Returns list of rows (each row is a list of strings).

    Priority:
    1. Clean UTF-8 (with BOM or without) that contains real Cyrillic → use directly.
    2. UTF-8 with high replacement-char ratio → the file was originally cp1251; apply
       binary recovery to recover as much text as possible (lost chars become '?').
    3. UTF-8 with low replacement-char ratio → use as-is (it's mostly ASCII).
    """
    with open(filepath, 'rb') as f:
        raw = f.read()

    # --- Attempt 1: clean UTF-8 ---
    try:
        text = raw.decode('utf-8-sig')  # handles BOM
        cyrillic = sum(1 for c in text[:2000] if '\u0400' <= c <= '\u04FF')
        if cyrillic > 50:
            reader = csv.reader(StringIO(text), delimiter=';', quotechar='"', doublequote=True)
            return list(reader)
    except (UnicodeDecodeError, UnicodeError):
        pass

    try:
        text = raw.decode('utf-8')
        cyrillic = sum(1 for c in text[:2000] if '\u0400' <= c <= '\u04FF')
        if cyrillic > 50:
            reader = csv.reader(StringIO(text), delimiter=';', quotechar='"', doublequote=True)
            return list(reader)
    except (UnicodeDecodeError, UnicodeError):
        pass

    # --- Attempt 2: check replacement-char ratio ---
    text_with_repl = raw.decode('utf-8', errors='replace')
    non_ws = sum(1 for c in text_with_repl if not c.isspace())
    repl_count = text_with_repl.count('\ufffd')
    repl_ratio = repl_count / non_ws if non_ws > 0 else 0

    if repl_ratio > 0.15:
        # High replacement ratio → cp1251 source bytes were corrupted during UTF-8 conversion.
        # Use binary recovery: multi-byte UTF-8 seqs → their original cp1251 byte sequences;
        # standalone replacement chars → '?' placeholder.
        recovered = recover_bytes_as_cp1251(raw)
        reader = csv.reader(StringIO(recovered), delimiter=';', quotechar='"', doublequote=True)
        return list(reader)

    # --- Attempt 3: use UTF-8 with replacements as-is ---
    reader = csv.reader(StringIO(text_with_repl), delimiter=';', quotechar='"', doublequote=True)
    return list(reader)


# ---------------------------------------------------------------------------
# Data parsing
# ---------------------------------------------------------------------------

def parse_sheet1(rows: list[list[str]]) -> list[dict]:
    """
    Parse Sheet1 rows.
    Expected columns (0-indexed):
      0 – Наименование НПА
      1 – Дата редакции НПА
      2 – Статья
      3 – Норма права «Как есть»
      4 – Анализ недостатков и пробелов
      5 – Концепция нормы «Как будет»
      6 – Обоснование изменений
    """
    records = []
    for row in rows[1:]:  # skip header
        if len(row) < 5:
            continue
        name = row[0].strip() if len(row) > 0 else ''
        if not name:
            continue
        records.append({
            'npa_name': name,
            'date': row[1].strip() if len(row) > 1 else '',
            'article': row[2].strip() if len(row) > 2 else '',
            'norm': row[3].strip() if len(row) > 3 else '',
            'analysis': row[4].strip() if len(row) > 4 else '',
            'concept': row[5].strip() if len(row) > 5 else '',
            'justification': row[6].strip() if len(row) > 6 else '',
        })
    return records


def parse_sheet2(rows: list[list[str]]) -> list[dict]:
    """
    Parse Sheet2 rows.
    Expected columns (0-indexed):
      0 – №
      1 – Тематика документа
      2 – Вид документа
      3 – Наименование документа
      4 – Субъект автоматизации
      5 – Краткое содержание (аннотация) документа
      6 – Требуется ли внесение изменений
    """
    records = []
    for row in rows[1:]:
        if len(row) < 4:
            continue
        doc_name = row[3].strip() if len(row) > 3 else ''
        if not doc_name:
            continue
        records.append({
            'doc_name': doc_name,
            'summary': row[5].strip() if len(row) > 5 else '',
        })
    return records


# ---------------------------------------------------------------------------
# Document matching (Sheet1 NPA → Sheet2 document)
# ---------------------------------------------------------------------------

def extract_doc_signature(text: str) -> set[str]:
    """
    Extract document identifiers (numbers, dates) from a document title.
    Used for fuzzy matching when exact string match fails.
    """
    tokens: set[str] = set()
    # Document numbers: N 123, №123, N123
    tokens.update(re.findall(r'\bN\s*(\d+)', text))
    tokens.update(re.findall(r'[№]\s*(\d+)', text))
    # Full dates: DD.MM.YYYY
    tokens.update(re.findall(r'\b\d{2}\.\d{2}\.\d{4}\b', text))
    # Short years in context
    tokens.update(re.findall(r'\b((?:19|20)\d{2})\b', text))
    return tokens


def build_s2_index(s2_records: list[dict]) -> tuple[dict, list]:
    """Build exact and signature-based indexes for Sheet2 documents."""
    exact: dict[str, list[dict]] = defaultdict(list)
    signatures: list[tuple[set, dict]] = []

    for rec in s2_records:
        exact[rec['doc_name']].append(rec)
        sig = extract_doc_signature(rec['doc_name'])
        signatures.append((sig, rec))

    return exact, signatures


def find_s2_matches(npa_name: str, exact: dict, signatures: list) -> list[dict]:
    """
    Find Sheet2 records whose document name matches the given NPA name.
    Strategy: exact match first; fall back to signature-based fuzzy match.
    """
    # 1. Exact match
    if npa_name in exact:
        return exact[npa_name]

    # 2. Fuzzy match by document numbers/dates
    s1_sig = extract_doc_signature(npa_name)
    if not s1_sig:
        return []

    # Score each S2 doc
    scored: list[tuple[int, dict]] = []
    for sig, rec in signatures:
        overlap = len(s1_sig & sig)
        if overlap > 0:
            scored.append((overlap, rec))

    if not scored:
        return []

    scored.sort(key=lambda x: -x[0])
    best_score = scored[0][0]

    # Require at least 2 overlapping tokens to avoid false positives
    if best_score < 2:
        return []

    # Return all records with best score (there may be multiple doc parts / sub-items)
    return [rec for score, rec in scored if score == best_score]


# ---------------------------------------------------------------------------
# Text aggregation helpers
# ---------------------------------------------------------------------------

def is_empty(text: str) -> bool:
    """Check if a text field is empty or contains only whitespace/dashes."""
    return not text.strip().strip('-').strip()


def aggregate_texts(texts: list[str]) -> str:
    """
    Aggregate multiple text fragments from different rows of the same NPA.
    Removes exact duplicates; preserves distinct content.
    Returns a single joined text.
    """
    seen: set[str] = set()
    unique: list[str] = []
    for t in texts:
        normalized = re.sub(r'\s+', ' ', t.strip())
        if normalized and normalized not in seen:
            seen.add(normalized)
            unique.append(t.strip())
    return '\n'.join(unique)


def aggregate_summaries(records: list[dict]) -> str:
    """Aggregate Sheet2 'summary' fields for the matched documents."""
    texts = [r['summary'] for r in records if r.get('summary', '').strip()]
    return aggregate_texts(texts)


# ---------------------------------------------------------------------------
# Report paragraph builder
# ---------------------------------------------------------------------------

MISSING_ANALYSIS = "***В исходном отчёте пробелов и недостатков не указано***"
MISSING_CONCEPT = "***В исходном отчёте по данному НПА концепция нормы («как будет») не указана***"
MISSING_JUSTIFICATION = "***В исходном отчёте по данному НПА обоснование изменений не указано***"
MISSING_ANNOTATION = "Данные отсутствуют"


def build_paragraph(npa_name: str, annotation: str, analysis: str, concept: str,
                    justification: str) -> str:
    """
    Build the final report paragraph for one NPA, following the template:

    [NPA name] регулирует вопросы [annotation].
    В указанном НПА при анализе выявлены следующие недостатки и пробелы [analysis].
    В рамках проведённого анализа предполагается внести в НПА следующие изменения: [concept].
    Указанные изменения необходимы, так как [justification].
    """
    lines = []
    # Opening sentence
    lines.append(f"{npa_name} регулирует вопросы {annotation}.")
    # Analysis block
    if is_empty(analysis):
        lines.append(f"В указанном НПА при анализе выявлены следующие недостатки и пробелы: {MISSING_ANALYSIS}.")
    else:
        lines.append(f"В указанном НПА при анализе выявлены следующие недостатки и пробелы: {analysis}.")
    # Concept block
    if is_empty(concept):
        lines.append(
            f"В рамках проведённого анализа предполагается внести в НПА следующие изменения: {MISSING_CONCEPT}.")
    else:
        lines.append(
            f"В рамках проведённого анализа предполагается внести в НПА следующие изменения: {concept}.")
    # Justification block
    if is_empty(justification):
        lines.append(f"Указанные изменения необходимы, так как: {MISSING_JUSTIFICATION}.")
    else:
        lines.append(f"Указанные изменения необходимы, так как: {justification}.")

    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# Main report generation
# ---------------------------------------------------------------------------

def generate_report(sheet1_path: str, sheet2_path: str) -> str:
    """
    Main entry point: load data, process, return report as string.
    """
    s1_rows = load_csv(sheet1_path)
    s2_rows = load_csv(sheet2_path)

    s1_records = parse_sheet1(s1_rows)
    s2_records = parse_sheet2(s2_rows)

    s2_exact, s2_signatures = build_s2_index(s2_records)

    # Collect unique NPA names preserving original order (first occurrence)
    unique_npas: list[str] = []
    seen_npas: set[str] = set()
    for rec in s1_records:
        name = rec['npa_name']
        if name not in seen_npas:
            seen_npas.add(name)
            unique_npas.append(name)

    paragraphs: list[str] = []

    for npa_name in unique_npas:
        # Gather all Sheet1 rows for this NPA
        npa_rows = [r for r in s1_records if r['npa_name'] == npa_name]

        # Aggregate analysis columns
        analysis = aggregate_texts([r['analysis'] for r in npa_rows])
        concept = aggregate_texts([r['concept'] for r in npa_rows])
        justification = aggregate_texts([r['justification'] for r in npa_rows])

        # Find Sheet2 annotation
        s2_matches = find_s2_matches(npa_name, s2_exact, s2_signatures)
        if s2_matches:
            annotation = aggregate_summaries(s2_matches)
        else:
            annotation = MISSING_ANNOTATION

        paragraph = build_paragraph(npa_name, annotation, analysis, concept, justification)
        paragraphs.append(paragraph)

    return '\n\n---\n\n'.join(paragraphs)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description='Generate NPA analytical report')
    parser.add_argument('--sheet1', required=True, help='Path to Sheet1 (Лист1) CSV file')
    parser.add_argument('--sheet2', required=True, help='Path to Sheet2 (Лист2) CSV file')
    parser.add_argument('--output', default=None, help='Output file path (default: stdout)')
    args = parser.parse_args()

    if not os.path.exists(args.sheet1):
        print(f"Error: Sheet1 file not found: {args.sheet1}", file=sys.stderr)
        sys.exit(1)
    if not os.path.exists(args.sheet2):
        print(f"Error: Sheet2 file not found: {args.sheet2}", file=sys.stderr)
        sys.exit(1)

    report = generate_report(args.sheet1, args.sheet2)

    if args.output:
        with open(args.output, 'w', encoding='utf-8') as f:
            f.write(report)
        print(f"Report written to: {args.output}")
    else:
        print(report)


if __name__ == '__main__':
    main()
