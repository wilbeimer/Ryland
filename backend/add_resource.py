"""Add one checked resource from the command line.

Example::

    python -m backend.add_resource --url https://docs.python.org/3/ \\
        --title "Python documentation" --type docs --topics python,programming
"""

import argparse

from dotenv import load_dotenv

from backend.db import init_db
from backend.resources import (
    RESOURCE_SOURCES,
    RESOURCE_STATUSES,
    RESOURCE_TYPES,
    add_resource,
)


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(
        description="Check a link and add it to the resource catalog"
    )
    parser.add_argument("--url", required=True)
    parser.add_argument("--title", default="")
    parser.add_argument("--type", required=True, choices=RESOURCE_TYPES)
    parser.add_argument("--topics", default="", help="Comma-separated tags")
    parser.add_argument("--source", default="manual", choices=RESOURCE_SOURCES)
    parser.add_argument("--status", default=None, choices=RESOURCE_STATUSES)
    args = parser.parse_args(argv)
    topics = [part.strip() for part in args.topics.split(",") if part.strip()]
    init_db()
    resource_id = add_resource(
        args.url,
        args.title,
        args.type,
        topics,
        args.source,
        args.status,
    )
    if resource_id is None:
        print("Resource was not added (duplicate URL or link check failed)")
        return 1
    print(resource_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
