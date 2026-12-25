"""The review screen.

    # Against the database, behind Azure Container Apps authentication (Entra ID)
    pm-advisor-review serve --dsn postgresql://<review login>@host/pm_advisor \
        --roles reviewers.csv --pdf-root /mnt/library --auth-header X-MS-CLIENT-PRINCIPAL-NAME

    # Locally, against a test database
    pm-advisor-review serve --dsn ... --roles testdata/review/reviewers.csv \
        --pdf-root testdata/sample-pdfs --dev-user controls.manager@example.com

    # No database: the sample PDFs with planted errors, in memory
    pm-advisor-review demo --dev-user controls.manager@example.com

    # Reviewed documents as recorded answers for the eval set
    pm-advisor-review export-ground-truth --dsn ... --out ground-truth/

The roles CSV (user_id, role) stands in for Simplifier's PM Controls Manager
role until the access service exists (step 7).
"""

from __future__ import annotations

import argparse
import os
import sys
from decimal import Decimal
from pathlib import Path
from wsgiref.simple_server import WSGIRequestHandler, make_server

from pm_advisor.review.roles import PM_CONTROLS_MANAGER, StaticRoleSource
from pm_advisor.review.service import DEFAULT_SECOND_REVIEW_OVER, ReviewService
from pm_advisor.review.web import LocalPdfStore, ReviewApp, fixed_identity, header_identity

DEFAULT_ROLES = Path(__file__).resolve().parents[3] / "testdata" / "review" / "reviewers.csv"


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, fmt, *args):   # no request lines with user names in them on stderr
        pass


def _identity(args):
    if args.dev_user and args.auth_header:
        sys.exit("choose --dev-user or --auth-header, not both")
    if args.dev_user:
        if args.host not in ("127.0.0.1", "localhost", "::1"):
            sys.exit("--dev-user signs everyone in as one user; it only listens on localhost")
        return fixed_identity(args.dev_user)
    if args.auth_header:
        return header_identity(args.auth_header)
    sys.exit("say who the user is: --auth-header (behind the platform's sign-in) or --dev-user (local only)")


def _serve(app, args) -> None:
    with make_server(args.host, args.port, app, handler_class=_QuietHandler) as httpd:
        print(f"review screen on http://{args.host}:{args.port}/", file=sys.stderr)
        httpd.serve_forever()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="pm-advisor-review", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("serve", "demo"):
        p = sub.add_parser(name)
        p.add_argument("--roles", type=Path, default=DEFAULT_ROLES, help="CSV with user_id, role")
        p.add_argument("--auth-header", help="header the platform's sign-in sets, e.g. X-MS-CLIENT-PRINCIPAL-NAME")
        p.add_argument("--dev-user", help="local only: everyone is this user")
        p.add_argument("--host", default="127.0.0.1")
        p.add_argument("--port", type=int, default=8080)
        p.add_argument("--second-review-over", type=Decimal, default=DEFAULT_SECOND_REVIEW_OVER,
                       help="a corrected amount at or above this needs a second approver")
        if name == "serve":
            p.add_argument("--dsn", default=os.environ.get("PM_ADVISOR_REVIEW_DSN"),
                           help="the review screen's login (member of pm_review)")
            p.add_argument("--pdf-root", type=Path, help="folder with the PDFs, laid out like the library")
            p.add_argument("--blob-dir", type=Path, help="or: the SharePoint sync's landed copies (step 8)")
    exp = sub.add_parser("export-ground-truth")
    exp.add_argument("--dsn", default=os.environ.get("PM_ADVISOR_REVIEW_DSN"))
    exp.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)

    if args.cmd == "export-ground-truth":
        import psycopg
        from pm_advisor.review.store import export_ground_truth
        with psycopg.connect(args.dsn, autocommit=True) as conn:
            n = export_ground_truth(conn, args.out)
        print(f"wrote {n} reviewed answer(s) to {args.out}")
        return 0

    identify = _identity(args)
    roles = StaticRoleSource.from_csv(args.roles)
    secret = os.environ.get("PM_ADVISOR_REVIEW_SECRET", "").encode() or None
    if args.cmd == "demo":
        from pm_advisor.review.demo import demo_store
        store, root = demo_store()
        print(f"demo library in {root}; {len(store.queue())} documents in review", file=sys.stderr)
        pdfs = LocalPdfStore(root)
    else:
        if not args.dsn:
            sys.exit("--dsn (or PM_ADVISOR_REVIEW_DSN) is required")
        import psycopg
        from pm_advisor.review.store import PgReviewStore
        store = PgReviewStore(lambda: psycopg.connect(args.dsn, autocommit=True))
        pdfs = LocalPdfStore(args.pdf_root) if args.pdf_root else None
        if args.blob_dir:
            from pm_advisor.sync.blobs import BlobPdfStore
            pdfs = BlobPdfStore(args.blob_dir)
    if args.dev_user and PM_CONTROLS_MANAGER not in roles.roles(args.dev_user):
        print(f"note: {args.dev_user} doesn't have the {PM_CONTROLS_MANAGER} role in {args.roles}", file=sys.stderr)
    service = ReviewService(store, roles, args.second_review_over)
    _serve(ReviewApp(service, identify, pdfs, secret), args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
