"""A review queue with planted errors, from the sample PDFs, with no database.

    pm-advisor-review demo --dev-user reviewer@example.com

Copies the 39 sample PDFs to a temporary folder, misfiles one change order,
and runs steps 2 and 3 with the recorded stand-in answers, three of them
edited to plant an error a reviewer has to catch:

  * SC-2401-01: the subcontract sum read as $1,254,000.00 (printed
    $1,245,000.00). Its change order CO-2401-001 waits on it too.
  * SC-2402-01: schedule of values line 03 read as $205,360.00 (printed
    $250,360.00).
  * CO-2401-003 filed under PRJ-2402's folder: step 2 can't match it.

Everything else is published into an in-memory ledger, so the checks see the
same published figures a database would hold.
"""

from __future__ import annotations

import copy
import shutil
import tempfile
from pathlib import Path

from pm_advisor.extract.client import FixtureExtractor
from pm_advisor.review.memory import MemoryStore
DEFAULT_SAMPLE_DIR = Path(__file__).resolve().parents[3] / "testdata" / "sample-pdfs"

FIXTURES = DEFAULT_SAMPLE_DIR.parent / "extraction-fixtures"
H, W = "PRJ-2401_Harborview-Medical-Office", "PRJ-2402_Willow-Creek-Elementary"
MISFILED_FROM = f"{H}/03_change-orders/CO-2401-003_Pending.pdf"
MISFILED_TO = f"{W}/03_change-orders/CO-2401-003_Pending.pdf"


def _sum_typo(out: dict) -> None:
    out["contract_value"] = {"value": "$1,254,000.00", "page": 1, "quote": (
        'Contractor shall pay Subcontractor for performance of the Work the sum of $1,254,000.00 '
        '(the "Subcontract Sum"),')}


def _line_typo(out: dict) -> None:
    out["lines"][2]["amount"] = "$205,360.00"


PLANTED = {"SC-2401-01_TerraFirm-Excavation": _sum_typo, "SC-2402-01_Pinnacle-Roofing": _line_typo}


class PlantedExtractor:
    """The recorded answers, with some edited: {file stem: edit(output)}."""

    def __init__(self, edits: dict | None = None, fixture_dir: Path = FIXTURES):
        self.inner = FixtureExtractor(fixture_dir)
        self.edits = PLANTED if edits is None else edits
        self.model = "fixture"
        self.stem_by_sha = {sha: Path(rec["file"]).stem for sha, rec in self.inner.by_sha.items()}

    def extract(self, doc_type, pages, sha256):
        resp = self.inner.extract(doc_type, pages, sha256)
        edit = self.edits.get(self.stem_by_sha.get(sha256))
        if edit is not None:
            resp.output = copy.deepcopy(resp.output)
            edit(resp.output)
        return resp


def demo_library(dest: Path, sample_dir: Path = DEFAULT_SAMPLE_DIR, misfile: bool = True) -> Path:
    for pdf in sample_dir.rglob("*.pdf"):
        rel = pdf.relative_to(sample_dir).as_posix()
        if misfile and rel == MISFILED_FROM:
            rel = MISFILED_TO
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(pdf, dest / rel)
    return dest


def demo_store(sample_dir: Path = DEFAULT_SAMPLE_DIR) -> tuple[MemoryStore, Path]:
    root = demo_library(Path(tempfile.mkdtemp(prefix="pm-advisor-review-demo-")), sample_dir)
    store = MemoryStore.from_folder(root, sample_dir / "manifest-csv" / "projects.csv", PlantedExtractor())
    return store, root
