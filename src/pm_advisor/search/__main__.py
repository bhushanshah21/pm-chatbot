"""Stage 9 from the command line: size the index, build it, ask it, score it.

    # No database, no service: chunk a folder and estimate the embedding cost
    pm-advisor-search estimate testdata/sample-pdfs --projects testdata/sample-pdfs/manifest-csv/projects.csv

    # Build the index for every published document (pipeline login)
    pm-advisor-search index --dsn postgresql://<pipeline login>@host/pm_advisor --embedder azure

    # Ask as a user, with their projects (chatbot login)
    pm-advisor-search ask --dsn postgresql://<chatbot login>@host/pm_advisor --projects PRJ-2401,PRJ-2403 \
        "How many days notice does Granite Line need for a claim?"

    # Recall@5 on the written questions; exits 1 below the 90% gate
    pm-advisor-search eval --dsn postgresql://<chatbot login>@host/pm_advisor --embedder azure

--embedder: azure (AZURE_OPENAI_ENDPOINT, AZURE_OPENAI_EMBEDDING_DEPLOYMENT,
AZURE_OPENAI_API_KEY), openai (OPENAI_API_KEY), or fake (free, for tests).
Search must use the same embedder the index was built with.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from pm_advisor.search.embed import PRICE_PER_MILLION_TOKENS, embedder_from_env


def _estimate(args) -> int:
    from pm_advisor.ingest.catalog import Catalog
    from pm_advisor.ingest.pipeline import ingest_folder
    from pm_advisor.search.chunking import Label, chunk_document

    catalog = Catalog.from_projects_csv(args.projects) if args.projects else Catalog()
    results = [r for r in ingest_folder(args.folder, catalog) if r.status == "matched" and r.parsed]
    chunks = tables = tokens = 0
    for r in results:
        number = r.co_id or r.contract_id or r.project_id
        cs = chunk_document(r.parsed, r.doc_type, Label(number, r.doc_type, r.project_id))
        chunks += len(cs)
        tables += sum(c.kind == "table" for c in cs)
        tokens += sum(c.token_estimate for c in cs)
    cost = tokens * PRICE_PER_MILLION_TOKENS / 1e6
    print(f"{len(results)} matched documents -> {chunks} chunks ({tables} tables), "
          f"about {tokens:,} tokens to embed")
    print(f"estimated embedding cost with text-embedding-3-small at ${PRICE_PER_MILLION_TOKENS}/1M tokens: "
          f"${cost:.4f} (check current pricing)")
    return 0


def _connect(dsn):
    import psycopg
    return psycopg.connect(dsn, autocommit=True)


def _index(args) -> int:
    from pm_advisor.search.index import index_published

    embedder = embedder_from_env(args.embedder)
    with _connect(args.dsn) as conn:
        report = index_published(conn, embedder)
    print(f"indexed {report.documents} documents, {report.chunks} chunks with {embedder.model}; "
          f"{report.usage.tokens:,} tokens, ${report.usage.cost_usd:.4f}, {report.usage.retries} retries")
    for uri, err in report.failed:
        print("  FAILED", uri, err)
    return 1 if report.failed else 0


def _scope(args) -> list[str]:
    if args.projects:
        return [p.strip() for p in args.projects.split(",") if p.strip()]
    from pm_advisor.seed.load_manifest import DEFAULT_SAMPLE_DIR, load_access_csv
    access = load_access_csv(args.sample_dir or DEFAULT_SAMPLE_DIR)
    if args.user not in access:
        raise SystemExit(f"{args.user} is not in pm_access.csv")
    return sorted(access[args.user])


def _ask(args) -> int:
    from pm_advisor.db.session import project_scope
    from pm_advisor.search.query import search

    embedder = embedder_from_env(args.embedder)
    with _connect(args.dsn) as conn, project_scope(conn, _scope(args)) as scoped:
        hits = search(scoped, args.question, embedder, k=args.k)
    for i, h in enumerate(hits, start=1):
        print(f"{i}. {h.citation} | {h.section_title} | score {h.score:.4f} "
              f"(vector #{h.vector_rank}, keyword #{h.keyword_rank}, {h.method})")
        print("   " + " ".join(h.text.split())[:300])
    if not hits:
        print("no results")
    return 0


def _eval(args) -> int:
    from pm_advisor.evals.retrieval import DEFAULT_QUESTIONS, load_questions, score_retrieval
    from pm_advisor.seed.load_manifest import DEFAULT_SAMPLE_DIR, load_access_csv

    embedder = embedder_from_env(args.embedder)
    access = load_access_csv(args.sample_dir or DEFAULT_SAMPLE_DIR)
    with _connect(args.dsn) as conn:
        score = score_retrieval(conn, embedder, load_questions(args.questions or DEFAULT_QUESTIONS), access)
    print("\n".join(score.lines()))
    return 0 if score.passed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PM advisor search index (stage 9)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("estimate", help="chunk a folder and estimate the embedding cost (no database)")
    p.add_argument("folder", type=Path)
    p.add_argument("--projects", type=Path, help="known projects CSV")
    p.set_defaults(func=_estimate)

    def with_db(p, env):
        p.add_argument("--dsn", default=os.environ.get(env))
        p.add_argument("--embedder", choices=["auto", "azure", "openai", "fake"], default="auto")

    p = sub.add_parser("index", help="chunk and embed every published document (pipeline login)")
    with_db(p, "PM_ADVISOR_PIPELINE_DSN")
    p.set_defaults(func=_index)

    p = sub.add_parser("ask", help="search as a user (chatbot login)")
    with_db(p, "PM_ADVISOR_CHATBOT_DSN")
    who = p.add_mutually_exclusive_group(required=True)
    who.add_argument("--projects", help="comma-separated project IDs the user may see")
    who.add_argument("--user", help="a user in the sample's pm_access.csv, e.g. PM-104")
    p.add_argument("--sample-dir", type=Path)
    p.add_argument("-k", type=int, default=5)
    p.add_argument("question")
    p.set_defaults(func=_ask)

    p = sub.add_parser("eval", help="recall@5 on the written question set (chatbot login)")
    with_db(p, "PM_ADVISOR_CHATBOT_DSN")
    p.add_argument("--questions", type=Path)
    p.add_argument("--sample-dir", type=Path)
    p.set_defaults(func=_eval)

    args = parser.parse_args(argv)
    if args.command != "estimate" and not args.dsn:
        parser.error("give --dsn or set the DSN environment variable")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
