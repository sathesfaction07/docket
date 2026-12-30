"""The command line: try a deadline, list the offices, or open the whole thing with examples."""

import argparse
import os
import sys
from datetime import UTC, datetime
from pathlib import Path


def due(args: argparse.Namespace) -> int:
    from .deadlines import explain
    from .desks import NoCalendarError, find_desk

    try:
        start = datetime.fromisoformat(args.start) if args.start else datetime.now(UTC)
    except ValueError:
        print(f"--from must look like 2026-04-02 16:00, got {args.start!r}", file=sys.stderr)
        return 2
    try:
        desk = find_desk(args.desk)
        start = start if start.tzinfo else start.replace(tzinfo=desk.tz)
        found = explain(desk, args.hours, start)
    except NoCalendarError as e:
        print(e, file=sys.stderr)
        return 2
    print(f"{desk.name} is open {desk.hours}")
    print(f"It came in  {desk.in_words(start)}")
    print(f"It is due   {found['local']}")
    print(f"{args.hours:g} working hours, {found['wait_hours']:g} hours by the clock")
    for day in found["closed"]:
        print(f"  closed {day}")
    return 0


def offices(_: argparse.Namespace) -> int:
    from .desks import desks

    now = datetime.now(UTC)
    for d in desks().values():
        print(f"{d.name:<10} {d.hours}{'  (open now)' if d.is_open(now) else ''}")
    return 0


def demo(args: argparse.Namespace) -> int:
    """Everything on this computer: no cloud, no key, three invented people, invented cases."""
    page = Path(__file__).parents[2] / "frontend"
    if not page.is_dir():
        print("The demo needs the frontend folder: run it from a copy of the repository.")
        return 2
    os.environ.update(
        CF_DATABASE_BACKEND="memory", CF_API_TOKENS="alice:alice,bob:bob,carol:carol",
        CF_ADMIN_USERS="carol", CF_LOCAL_USER="", CF_DESKS="", CF_LOG_LEVEL="WARNING",
    )
    import uvicorn
    from fastapi import Request
    from fastapi.responses import HTMLResponse
    from fastapi.staticfiles import StaticFiles

    from . import api, examples

    examples.load(api.db, datetime.now(UTC))
    html = (page / "index.html").read_text(encoding="utf-8")
    here = '<meta name="docket-api" content="'
    assert here in html

    @api.app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> str:
        return html.replace(here, here + str(request.base_url).rstrip("/"))

    api.app.mount("/", StaticFiles(directory=page))
    print(f"Open http://localhost:{args.port} and sign in as alice, bob or carol (the admin).")
    print("Use two browser windows to see changes arrive. Everything is gone when you stop it.")
    uvicorn.run(api.app, host="127.0.0.1", port=args.port, log_level="warning")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="docket", description=__doc__)
    commands = parser.add_subparsers(required=True)

    p = commands.add_parser("due", help="when is a case due, and why")
    p.add_argument("desk", help="an office from `docket desks`, such as London")
    p.add_argument("hours", type=float, help="the working hours promised")
    p.add_argument("--from", dest="start", metavar="TIME",
                   help="when it came in, in the office's own time (normally now)")
    p.set_defaults(run=due)

    commands.add_parser("desks", help="the offices and when they are open").set_defaults(
        run=offices)

    p = commands.add_parser("demo", help="open Docket with invented cases on this computer")
    p.add_argument("--port", type=int, default=8000)
    p.set_defaults(run=demo)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = parser.parse_args(argv)
    if getattr(args, "hours", 1) <= 0:
        parser.error("hours must be more than 0")
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
