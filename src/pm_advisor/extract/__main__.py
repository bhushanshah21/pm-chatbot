"""Extract, check and publish the figures in a folder of PDFs (build plan step 3).

    # Offline, no database: recorded responses, scored against the manifest
    pm-advisor-extract testdata/sample-pdfs --projects testdata/sample-pdfs/manifest-csv/projects.csv \\
        --fixtures testdata/extraction-fixtures --manifest testdata/sample-pdfs/manifest.json

    # Live: call the Claude API (needs ANTHROPIC_API_KEY), keep responses in a cache folder
    pm-advisor-extract DIR --projects projects.csv --live --cache .extraction-cache --manifest manifest.json

    # Live on a few documents only; the rest answered from recorded responses,
    # and only the listed documents scored
    pm-advisor-extract DIR --projects projects.csv --live --sample testdata/live-sample.txt \\
        --fixtures testdata/extraction-fixtures --cache .extraction-cache --manifest manifest.json

    # Publish to the database (pipeline login); runs step 2 first for new files
    pm-advisor-extract DIR --projects projects.csv --live --dsn postgresql://pipeline@host/pm_advisor

The exit code is 1 when --manifest is given and a gate fails.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from pm_advisor.evals.extraction import score_extraction
from pm_advisor.extract.client import (DEFAULT_EFFORT, DEFAULT_MODEL, ClaudeExtractor, FixtureExtractor,
                                       SampleExtractor, read_sample_list)
from pm_advisor.extract.ledger import Ledger
from pm_advisor.extract.pipeline import inputs_from_step2, run_extraction
from pm_advisor.ingest.catalog import Catalog
from pm_advisor.ingest.pipeline import ingest_folder


def _print_results(results) -> None:
    for r in sorted(results, key=lambda r: r.doc.rel_path):
        score = f"{r.report.score:.2f}" if r.report else "-"
        src = r.response.source if r.response else "-"
        print(f"{r.status:10s} {score:5s} {src:8s} {r.doc.rel_path}")
        for reason in r.reasons:
            print(f"{'':10s} why: {reason}")
        if r.extraction and r.extraction.notes:
            print(f"{'':10s} model notes: {r.extraction.notes}")


def _write_fixtures(results, out_dir: Path) -> int:
    """Save live answers in the fixture format, to commit as recorded responses."""
    out_dir.mkdir(parents=True, exist_ok=True)
    n = 0
    for r in results:
        if r.response is None or r.response.source not in ("live", "cache"):
            continue
        rec = {"sha256": r.doc.sha256, "doc_type": r.doc.doc_type, "source": "recorded",
               "model": r.response.model, "prompt_version": r.response.prompt_version,
               "file": r.doc.rel_path, "usage": r.response.usage, "output": r.response.output}
        (out_dir / (Path(r.doc.rel_path).stem + ".json")).write_text(json.dumps(rec, indent=1, sort_keys=True) + "\n")
        n += 1
    return n


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Extract, check and publish the figures in a folder of PDFs")
    parser.add_argument("folder", type=Path)
    parser.add_argument("--projects", type=Path, help="known projects CSV")
    parser.add_argument("--fixtures", type=Path, help="answer from recorded responses in this folder")
    parser.add_argument("--live", action="store_true", help="call the Claude API")
    parser.add_argument("--sample", type=Path,
                        help="with --live and --fixtures: call the API only for the files listed here "
                             "(paths relative to the folder), answer the rest from the fixtures, and "
                             "score only the listed files")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--effort", default=DEFAULT_EFFORT)
    parser.add_argument("--cache", type=Path, help="with --live: reuse and save responses in this folder")
    parser.add_argument("--record-fixtures", type=Path, help="with --live: also save answers as fixtures here")
    parser.add_argument("--dsn", default=os.environ.get("PM_ADVISOR_PIPELINE_DSN"),
                        help="pipeline login; without it nothing is written")
    parser.add_argument("--manifest", type=Path, help="ground truth to score against")
    parser.add_argument("--report", type=Path, help="write the scorecard and every document's outcome as JSON")
    args = parser.parse_args(argv)
    if args.sample:
        if not (args.live and args.fixtures):
            parser.error("--sample needs both --live and --fixtures")
        if args.dsn:
            parser.error("--sample is for dry runs; it can't publish to a database")
    elif args.live == bool(args.fixtures):
        parser.error("give one of --live or --fixtures")

    sample = read_sample_list(args.sample) if args.sample else None
    if args.live and not args.sample:
        extractor = ClaudeExtractor(args.model, args.effort, args.cache)
    elif not args.live:
        extractor = FixtureExtractor(args.fixtures)

    if args.dsn:
        import psycopg

        from pm_advisor.extract.publish import extract_into_db
        with psycopg.connect(args.dsn, autocommit=True) as conn:
            results, ledger = extract_into_db(conn, args.folder, extractor, args.projects)
    else:
        if not args.projects:
            parser.error("a dry run needs --projects")
        catalog = Catalog.from_projects_csv(args.projects)
        step2 = ingest_folder(args.folder, catalog)
        ledger = Ledger(projects=set(catalog.projects))
        inputs = inputs_from_step2(step2)
        if sample is not None:
            by_path = {d.rel_path: d.sha256 for d in inputs}
            missing = [f for f in sample if f not in by_path]
            if missing:
                parser.error("not matched in the folder: " + ", ".join(missing))
            extractor = SampleExtractor(ClaudeExtractor(args.model, args.effort, args.cache),
                                        FixtureExtractor(args.fixtures), {by_path[f] for f in sample})
        results = run_extraction(inputs, extractor, ledger)
    _print_results(results)

    live = [r.response for r in results if r.response and r.response.source == "live"]
    if live:
        cost = sum(r.cost_usd or 0 for r in live)
        tokens_in = sum(r.usage.get("input_tokens", 0) for r in live)
        tokens_out = sum(r.usage.get("output_tokens", 0) for r in live)
        models = sorted({r.model for r in live})
        print(f"\nlive calls: {len(live)} ({', '.join(models)}), {tokens_in:,} input and "
              f"{tokens_out:,} output tokens, about ${cost:.2f}")
    if args.record_fixtures:
        print(f"saved {_write_fixtures(results, args.record_fixtures)} recorded responses")

    if not args.manifest:
        return 0
    score = score_extraction(results, json.loads(args.manifest.read_text()), ledger,
                             only_files=set(sample) if sample is not None else None)
    print()
    if sample is not None:
        print(f"scored: the {len(sample)} files in {args.sample} only")
    for line in score.summary():
        print(line)
    for err in score.errors()[:60]:
        print("  " + err)
    print("gates:", ", ".join(f"{k} {'PASS' if v else 'FAIL'}" for k, v in score.gates.items()))
    print("overall:", "PASS" if score.passed else "FAIL")
    if args.report:
        args.report.write_text(json.dumps({
            "summary": score.summary(), "gates": score.gates, "passed": score.passed,
            "errors": score.errors(), "scored_files": sorted(sample) if sample is not None else "all",
            "field_scores": score.field_table(),
            "documents": [{"file": r.doc.rel_path, "status": r.status, "reasons": r.reasons,
                           "validate": r.validate_json(),
                           "model": r.response.model if r.response else None,
                           "source": r.response.source if r.response else None,
                           "usage": r.response.usage if r.response else None} for r in results],
        }, indent=1, default=str))
    return 0 if score.passed else 1


if __name__ == "__main__":
    sys.exit(main())
