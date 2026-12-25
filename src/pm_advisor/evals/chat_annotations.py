"""Print a live chat eval report (chat-report.json) as GitHub Actions notices,
so the scorecard and every miss show on the job page without the artifact."""

from __future__ import annotations

import json
import sys
from pathlib import Path


def _clean(s: str) -> str:
    return str(s).replace("%", "%25").replace("\r", " ").replace("\n", " ")[:900]


def main(argv: list[str] | None = None) -> int:
    path = Path((argv or sys.argv[1:] or ["chat-report.json"])[0])
    if not path.exists():
        print("::warning title=No chat report::the live chat eval wrote no report")
        return 0
    r = json.loads(path.read_text())
    u = r.get("usage", {})
    tokens = (f"tokens in {u.get('input_tokens', 0)}, out {u.get('output_tokens', 0)}, cache read "
              f"{u.get('cache_read_input_tokens', 0)}, cache write {u.get('cache_creation_input_tokens', 0)}; "
              f"about ${u.get('cost_usd', '?')}")
    print(f"::notice title=Chat scorecard::right {r['right']}/{r['total']} ({r['accuracy']:.1%}, gate 95%); "
          f"every figure cited {r['cited']}/{r['total']}; leaks {len(r['leaks'])}; {_clean(tokens)}")
    for a in r["answers"]:
        if not a["right"]:
            print(f"::notice title=Miss {a['id']}::{_clean(a['user'] + ': ' + a['question'] + ' -> ' + '; '.join(a['reasons']) + ' | ' + (a['raw_answer'] or a['answer']))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
