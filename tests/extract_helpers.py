"""Shared bits for the extraction tests. No database needed."""

from __future__ import annotations

import copy
import json
from pathlib import Path

from pm_advisor.extract.client import ExtractionError, ExtractionResponse, FixtureExtractor
from pm_advisor.extract.ledger import Ledger
from pm_advisor.extract.pipeline import inputs_from_step2, run_extraction

from .ingest_helpers import SAMPLE_DIR, known_projects

FIXTURES = Path(__file__).resolve().parents[1] / "testdata" / "extraction-fixtures"

SC_2401_01 = "PRJ-2401_Harborview-Medical-Office/02_contracts/SC-2401-01_TerraFirm-Excavation.pdf"
CO_2401_001 = "PRJ-2401_Harborview-Medical-Office/03_change-orders/CO-2401-001_Approved.pdf"
CO_2401_003 = "PRJ-2401_Harborview-Medical-Office/03_change-orders/CO-2401-003_Pending.pdf"
CO_2403_002 = "PRJ-2403_Northgate-Logistics-Warehouse/03_change-orders/CO-2403-002_Approved.pdf"
SC_2403_02 = "PRJ-2403_Northgate-Logistics-Warehouse/02_contracts/SC-2403-02_Ironclad-Steel.pdf"
SC_2404_03 = "PRJ-2404_Riverbend-Mixed-Use/02_contracts/SC-2404-03_Clearview-Glazing.pdf"
SUMMARY_2401 = "PRJ-2401_Harborview-Medical-Office/01_project/PRJ-2401_Project-Summary.pdf"


class EditedExtractor:
    """The recorded answers, with some of them edited to plant an error.

    edits: {file stem: function(output dict) -> None (edit in place), or an
    Exception to raise instead of answering}."""

    def __init__(self, edits: dict | None = None, fixture_dir: Path = FIXTURES):
        self.inner = FixtureExtractor(fixture_dir)
        self.edits = edits or {}
        self.calls = 0
        self.model = "fixture"
        self.stem_by_sha = {sha: Path(rec["file"]).stem for sha, rec in self.inner.by_sha.items()}

    def extract(self, doc_type, pages, sha256) -> ExtractionResponse:
        self.calls += 1
        resp = self.inner.extract(doc_type, pages, sha256)
        edit = self.edits.get(self.stem_by_sha.get(sha256))
        if isinstance(edit, Exception):
            raise edit
        if edit is not None:
            resp.output = copy.deepcopy(resp.output)
            edit(resp.output)
        return resp


def run_sample(step2, extractor=None, only: set[str] | None = None):
    """Stages 6 to 8 on the step 2 results of the sample, in memory."""
    inputs = inputs_from_step2(step2)
    if only is not None:
        inputs = [i for i in inputs if i.rel_path in only]
    ledger = Ledger(projects=set(known_projects().projects))
    results = run_extraction(inputs, extractor or EditedExtractor(), ledger)
    return {r.doc.rel_path: r for r in results}, ledger


def fixture(rel_path: str) -> dict:
    return json.loads((FIXTURES / (Path(rel_path).stem + ".json")).read_text())


__all__ = ["SAMPLE_DIR", "ExtractionError"]
