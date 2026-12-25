"""The Simplifier access service from the command line.

    # What would the chatbot let this person see? (the first check once Simplifier's details arrive)
    PM_ADVISOR_SIMPLIFIER_URL=... PM_ADVISOR_SIMPLIFIER_TOKEN=... PM_ADVISOR_SIMPLIFIER_API_KEY=... \
        pm-advisor-access check --pm-id endpoint --login priya.raman@company.com

    # The same against the stand-in Simplifier and the sample people
    pm-advisor-access check --fake-simplifier --login priya.raman@summitpeak.example

    # Run the stand-in Simplifier on its own (token and API key are printed)
    pm-advisor-access fake-simplifier --port 8099
"""

from __future__ import annotations

import argparse
import sys
import time

from pm_advisor.access.fake import API_KEY, TOKEN, FakeSimplifier


def _check(args) -> int:
    from pm_advisor.web.__main__ import build_access

    if not args.access_dsn:
        args.sign_in = "dev"          # keep saved lists in memory for a one-off check
    service = build_access(args)
    acc = service.allowed(args.login)
    print(f"login:    {acc.user_id}")
    print(f"source:   {acc.source}  fetched {acc.fetched_at:%Y-%m-%d %H:%M:%S %Z}")
    if acc.problem:
        print(f"problem:  {acc.problem}")
        return 1
    print(f"projects: {', '.join(acc.projects) or '(none)'}")
    for project in acc.projects:
        d = service.can_open(args.login, project)
        print(f"  open a {project} PDF: {'yes' if d.ok else 'no'} ({d.reason})")
    return 0


def _fake(args) -> int:
    fake = FakeSimplifier().start(args.port)
    print(f"stand-in Simplifier on {fake.url}\n  SimplifierToken: {TOKEN}\n  SimplifierApiKey: {API_KEY}\n"
          f"  login lookup path: pm-id-by-login/{{login}}", file=sys.stderr)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        fake.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    from pm_advisor.web.__main__ import add_access_args

    parser = argparse.ArgumentParser(description="Simplifier access service (step 7)")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("check", help="which projects a login gets, and whether each PDF would open")
    add_access_args(p)
    p.add_argument("--login", required=True)
    p.set_defaults(func=_check, sign_in=None)
    p = sub.add_parser("fake-simplifier", help="run the stand-in Simplifier")
    p.add_argument("--port", type=int, default=8099)
    p.set_defaults(func=_fake)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
