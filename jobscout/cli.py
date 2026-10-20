"""jobscout CLI — analyze job postings against your CV and track applications."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import analyzer
from .config import CV_PATH, DB_PATH, load_cv
from .db import STATUSES, Database
from .evals.run_eval import main as run_eval_main
from .scraper import ScrapeError, fetch_job_text


def _db() -> Database:
    return Database(DB_PATH)


def _print_job(job: dict, full: bool = False) -> None:
    score = job.get("match_score")
    score_s = f"{score}/100" if score is not None else "—"
    print(f"[#{job['id']}] {job.get('title') or '?'} @ {job.get('company') or '?'}")
    print(f"  score: {score_s}   status: {job['status']}   "
          f"location: {job.get('location') or '?'} ({job.get('remote') or '?'})")
    if job.get("visa_sponsorship") and job["visa_sponsorship"] != "unspecified":
        print(f"  visa sponsorship: {job['visa_sponsorship']}")
    if job.get("match_verdict"):
        print(f"  verdict: {job['match_verdict']}")
    if full:
        if job.get("url"):
            print(f"  url: {job['url']}")
        if job.get("salary") and job["salary"] != "unspecified":
            print(f"  salary: {job['salary']}")
        for label, key in [("matched", "matched_skills"), ("gaps", "gaps"),
                           ("talking points", "talking_points")]:
            items = job.get(key) or []
            if items:
                print(f"  {label}:")
                for item in items:
                    print(f"    - {item}")
        print(f"  cost: ${job['cost_usd']:.4f} "
              f"({job['tokens_in']} in / {job['tokens_out']} out tokens)")
        if job.get("cover_letter"):
            print("\n--- cover letter ---\n")
            print(job["cover_letter"])
    print()


def cmd_add(args: argparse.Namespace) -> int:
    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
        url = None
    elif args.text:
        text, url = args.text, None
    elif args.url:
        url = args.url
        try:
            text = fetch_job_text(url)
        except ScrapeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    else:
        print("error: provide a URL, --file or --text", file=sys.stderr)
        return 1

    cv = load_cv()
    db = _db()
    job_id = db.insert_job(url, text)
    print(f"Saved as job #{job_id}, analyzing with Claude...")

    posting, match, usage = analyzer.analyze(text, cv)
    db.update_job(
        job_id,
        title=posting.title, company=posting.company, location=posting.location,
        remote=posting.remote, seniority=posting.seniority, salary=posting.salary,
        visa_sponsorship=posting.visa_sponsorship,
        requirements=posting.requirements, nice_to_have=posting.nice_to_have,
        match_score=match.score, match_verdict=match.verdict,
        matched_skills=match.matched_skills, gaps=match.gaps,
        talking_points=match.talking_points,
    )
    db.add_usage(job_id, usage.tokens_in, usage.tokens_out, usage.cost)
    _print_job(db.get_job(job_id), full=True)
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    jobs = _db().list_jobs(status=args.status)
    if not jobs:
        print("No jobs yet. Add one with: jobscout add <url>")
        return 0
    for job in jobs:
        _print_job(job)
    total = sum(j["cost_usd"] for j in jobs)
    print(f"{len(jobs)} job(s), total API cost ${total:.4f}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    job = _db().get_job(args.id)
    if not job:
        print(f"error: no job #{args.id}", file=sys.stderr)
        return 1
    _print_job(job, full=True)
    return 0


def cmd_letter(args: argparse.Namespace) -> int:
    db = _db()
    job = db.get_job(args.id)
    if not job:
        print(f"error: no job #{args.id}", file=sys.stderr)
        return 1
    if not job.get("title"):
        print("error: job was never analyzed — re-add it first", file=sys.stderr)
        return 1

    posting = analyzer.JobPosting(
        title=job["title"], company=job["company"], location=job["location"] or "unspecified",
        remote=job["remote"] or "unspecified", seniority=job["seniority"] or "unspecified",
        salary=job["salary"] or "unspecified",
        visa_sponsorship=job["visa_sponsorship"] or "unspecified",
        requirements=job.get("requirements") or [],
        nice_to_have=job.get("nice_to_have") or [], language="en",
    )
    match = analyzer.MatchResult(
        score=job["match_score"] or 0, verdict=job["match_verdict"] or "",
        matched_skills=job.get("matched_skills") or [], gaps=job.get("gaps") or [],
        talking_points=job.get("talking_points") or [],
    )
    usage = analyzer.Usage()
    letter = analyzer.write_cover_letter(posting, match, load_cv(), usage, language=args.lang)
    db.update_job(args.id, cover_letter=letter)
    db.add_usage(args.id, usage.tokens_in, usage.tokens_out, usage.cost)
    print(letter)
    print(f"\n(saved to job #{args.id}, cost ${usage.cost:.4f})", file=sys.stderr)
    return 0


def cmd_discover(args: argparse.Namespace) -> int:
    # Discovery has an optional external poslovi-mcp dependency. Keep it lazy so
    # existing add/list/show/status commands and --help work without that plugin.
    from .discover import run_discovery

    print(f"Searching for: {', '.join(args.queries)} ...")
    report = run_discovery(args.queries, board=args.board, pages=args.pages)
    if report.new_job_ids:
        db = _db()
        for job_id in report.new_job_ids:
            _print_job(db.get_job(job_id))
    print(
        f"found {report.found}, already seen {report.skipped_seen}, "
        f"analyzed {report.analyzed}, failed {report.failed}, "
        f"cost ${report.cost:.4f}"
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    db = _db()
    if not db.get_job(args.id):
        print(f"error: no job #{args.id}", file=sys.stderr)
        return 1
    db.set_status(args.id, args.status)
    print(f"job #{args.id} -> {args.status}")
    return 0


def cmd_eval(args: argparse.Namespace) -> int:
    return run_eval_main()


def cmd_import_cv(args: argparse.Namespace) -> int:
    from pypdf import PdfReader

    reader = PdfReader(args.pdf)
    text = "\n\n".join(page.extract_text() or "" for page in reader.pages)
    CV_PATH.parent.mkdir(parents=True, exist_ok=True)
    CV_PATH.write_text(text, encoding="utf-8")
    print(f"Imported {len(text)} characters into {CV_PATH}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="jobscout",
                                     description="Analyze job postings against your CV.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("add", help="add and analyze a job posting")
    p.add_argument("url", nargs="?", help="URL of the posting")
    p.add_argument("--file", help="read posting text from a file instead")
    p.add_argument("--text", help="posting text passed inline")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("discover", help="search job boards and analyze new postings")
    p.add_argument("queries", nargs="+", help="search terms, e.g. \"ai engineer\" \"python developer\"")
    p.add_argument("--board", choices=["all", "infostud", "helloworld"], default="all")
    p.add_argument("--pages", type=int, default=1)
    p.set_defaults(func=cmd_discover)

    p = sub.add_parser("list", help="list analyzed jobs")
    p.add_argument("--status", choices=STATUSES)
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("show", help="show one job in full")
    p.add_argument("id", type=int)
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("letter", help="generate a cover letter for a job")
    p.add_argument("id", type=int)
    p.add_argument("--lang", help="force letter language, e.g. en or sr")
    p.set_defaults(func=cmd_letter)

    p = sub.add_parser("status", help="update application status")
    p.add_argument("id", type=int)
    p.add_argument("status", choices=STATUSES)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("eval", help="run the extraction/match pipeline against the golden set")
    p.set_defaults(func=cmd_eval)

    p = sub.add_parser("import-cv", help="import CV text from a PDF")
    p.add_argument("pdf")
    p.set_defaults(func=cmd_import_cv)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
