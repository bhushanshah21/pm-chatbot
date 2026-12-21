"""Read, classify and match a folder of PDFs (build plan step 2).

    # Dry run, no database: print where each file would land and score it
    pm-advisor-ingest testdata/sample-pdfs --projects testdata/sample-pdfs/manifest-csv/projects.csv \\
        --manifest testdata/sample-pdfs/manifest.json

    # Record in the database (pipeline login)
    pm-advisor-ingest DIR --dsn postgresql://pipeline@host/pm_advisor --projects projects.csv

The folder is laid out like the SharePoint library: one folder per project,
named with its project number. --projects is the known project list
(Simplifier's, once its project list endpoint is available). With --manifest,
the run is scored and the exit code is 1 if a gate fails.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path

from pm_advisor.evals.matching import expected_from_manifest, score_matching, score_tables
from pm_advisor.ingest.catalog import Catalog
from pm_advisor.ingest.pipeline import ingest_folder


def _print_results(results) -> None:
    for r in sorted(results, key=lambda r: r.rel_path):
        where = " ".join(x for x in (r.project_id, r.contract_id, r.co_id) if x) or "-"
        print(f"{r.status:12s} {r.doc_type or '-':16s} {where:36s} {r.rel_path}")
        for reason in r.reasons:
            print(f"{'':12s} why: {reason}")
        if r.status == "in_review" and r.match and r.match.candidates:
            print(f"{'':12s} candidates: " + ", ".join(
                f"{c.project_id} ({c.score:.2f})" for c in r.match.candidates))
    print("\n" + ", ".join(f"{n} {s}" for s, n in sorted(Counter(r.status for r in results).items())))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read, classify and match a folder of PDFs")
    parser.add_argument("folder", type=Path)
    parser.add_argument("--projects", type=Path, help="known projects CSV (project_number, name, location, owner)")
    parser.add_argument("--dsn", default=os.environ.get("PM_ADVISOR_PIPELINE_DSN"),
                        help="pipeline login; without it nothing is written")
    parser.add_argument("--manifest", type=Path, help="ground truth to score against")
    args = parser.parse_args(argv)

    if args.dsn:
        import psycopg

        from pm_advisor.ingest.store import ingest_into_db
        with psycopg.connect(args.dsn, autocommit=True) as conn:
            results, report = ingest_into_db(conn, args.folder, args.projects)
        print(f"recorded: {report.written}, left alone: {report.kept}, stage runs added: {report.runs}\n")
    else:
        if not args.projects:
            parser.error("a dry run needs --projects")
        results = ingest_folder(args.folder, Catalog.from_projects_csv(args.projects))
    _print_results(results)

    if not args.manifest:
        return 0
    expected = expected_from_manifest(json.loads(args.manifest.read_text()))
    m, t = score_matching(results, expected), score_tables(results, expected)
    print(f"\nproject match: {m.matched}/{m.total} = {m.project_match:.1%} "
          f"(in review {m.in_review}, wrong automatic matches {len(m.wrong_auto)})")
    print(f"classification: {m.classified}/{m.total}")
    print(f"line tables: row count {t.tables_ok}/{t.tables}, amounts {t.cells_ok}/{t.cells}")
    for path, err in m.errors + t.errors:
        print(f"  {path}: {err}")
    ok = m.passed and t.passed
    print("gates:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
