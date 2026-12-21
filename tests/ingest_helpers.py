"""Shared bits for the ingestion tests. No database needed."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from pm_advisor.ingest.catalog import Catalog

SAMPLE_DIR = Path(os.environ.get(
    "PM_ADVISOR_SAMPLE_DIR", Path(__file__).resolve().parents[1] / "testdata" / "sample-pdfs"))
PROJECTS_CSV = SAMPLE_DIR / "manifest-csv" / "projects.csv"


def manifest() -> dict:
    return json.loads((SAMPLE_DIR / "manifest.json").read_text())


def known_projects() -> Catalog:
    return Catalog.from_projects_csv(PROJECTS_CSV)


def copy_sample(rel: str, dest_root: Path, dest_rel: str | None = None) -> Path:
    """Copy one sample PDF into a test library, optionally under another path."""
    dest = dest_root / (dest_rel or rel)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SAMPLE_DIR / rel, dest)
    return dest


def copy_library(dest_root: Path) -> Path:
    """The 39 sample PDFs, in their folders, without the ground truth files."""
    for pdf in SAMPLE_DIR.rglob("*.pdf"):
        copy_sample(pdf.relative_to(SAMPLE_DIR).as_posix(), dest_root)
    return dest_root


H = "PRJ-2401_Harborview-Medical-Office"
W = "PRJ-2402_Willow-Creek-Elementary"
N = "PRJ-2403_Northgate-Logistics-Warehouse"
