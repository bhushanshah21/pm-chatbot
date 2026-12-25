"""Print the live extraction scorecard as GitHub Actions notices, so it can be
read from the check run's annotations without downloading the artifact.

    python -m pm_advisor.evals.report_annotations extraction-report.json extraction-output.txt
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

CHUNK = 60000  # an annotation holds about 64 KB


def esc(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def notice(title: str, text: str) -> None:
    for i in range(0, max(len(text), 1), CHUNK):
        part = f" ({i // CHUNK + 1})" if len(text) > CHUNK else ""
        print(f"::notice title={title}{part}::{esc(text[i:i + CHUNK])}")


def main(report_path: str, output_path: str) -> int:
    report, output = Path(report_path), Path(output_path)
    if output.exists():
        notice("Live extraction output", output.read_text())
    if not report.exists():
        print("::warning title=Live extraction::no report was written")
        return 0
    data = json.loads(report.read_text())
    lines = [*data["summary"], "field scores (correct/total):"]
    for cls, fields in data.get("field_scores", {}).items():
        lines += [f"  {cls} {f}: {ok}/{n}" for f, (ok, n) in fields.items()]
    lines.append("gates: " + ", ".join(f"{k} {'PASS' if v else 'FAIL'}" for k, v in data["gates"].items()))
    notice("Live extraction scorecard", "\n".join(lines))
    misses = data["errors"] + [f"{d['file']}: {d['status']}: {'; '.join(d['reasons'])}"
                               for d in data["documents"] if d["status"] != "published"]
    if misses:
        notice("Live extraction misses", "\n".join(misses))
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:3]))
