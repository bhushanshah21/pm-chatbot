"""Run the evals that exist so far and print a scorecard.

    pm-advisor-evals --dsn "postgresql://chatbot@host/pm_advisor"

Exits 1 when a gate fails. Step 1 runs the access suite; extraction,
matching, retrieval and answer scores join as their steps land.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import psycopg

from pm_advisor.evals.access import run_access_suite
from pm_advisor.seed.load_manifest import DEFAULT_SAMPLE_DIR, load_access_csv, load_manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PM advisor eval scorecard")
    parser.add_argument("--dsn", default=os.environ.get("PM_ADVISOR_CHATBOT_DSN"),
                        help="login for the pm_chatbot role")
    parser.add_argument("--sample-dir", type=Path, default=DEFAULT_SAMPLE_DIR)
    args = parser.parse_args(argv)
    if not args.dsn:
        parser.error("give --dsn or set PM_ADVISOR_CHATBOT_DSN")

    access_map = load_access_csv(args.sample_dir)
    projects = sorted(p["project_number"] for p in load_manifest(args.sample_dir)["projects"])
    with psycopg.connect(args.dsn, autocommit=True) as conn:
        result = run_access_suite(conn, access_map, projects)

    print(f"access suite: {result.checks} checks, {len(result.leaks)} leaks, "
          f"{len(result.missing)} missing, {len(result.vendor_leaks)} vendor leaks")
    for leak in result.leaks + result.vendor_leaks:
        print("  LEAK", leak)
    for miss in result.missing:
        print("  MISSING", miss)
    print("gate access_leaks == 0:", "PASS" if result.passed else "FAIL")
    return 0 if result.passed else 1


if __name__ == "__main__":
    sys.exit(main())
