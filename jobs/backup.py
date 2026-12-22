"""Back up the database, and restore a backup somewhere to prove that it works.

    python -m jobs.backup dump [--to DIR]            # writes backups/scholarlens-<time>.dump
    python -m jobs.backup restore FILE --into URL    # into an EMPTY database only

Supabase's free plan keeps no backups, so this is the only copy. It reads DATABASE_URL, needs
Docker (pg_dump has to be at least as new as the server), and only reads from the source.

The file holds people's emails, password hashes and papers: keep it private, and out of synced
folders. Stored API keys inside it can't be read without FERNET_KEY, so keep that key too,
somewhere else.
"""

import argparse
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import psycopg2

from config import settings

# Only its command-line tools are used, and they work with any older server.
IMAGE = "postgres:18"
FOLDER = Path(__file__).resolve().parent.parent / "backups"


def _tables(url: str) -> dict[str, int]:
    """Row count of every table in the public schema."""
    with psycopg2.connect(url, connect_timeout=10) as conn, conn.cursor() as cur:
        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1")
        counts = {}
        for (name,) in cur.fetchall():
            cur.execute(f'SELECT count(*) FROM public."{name}"')
            counts[name] = cur.fetchone()[0]
        return counts


def _postgres_tool(url: str, *command: str, stdin=None, stdout=None) -> None:
    """Run a Postgres tool in Docker. The address goes in through the environment, so the
    password doesn't show up in the process list."""
    inside = url.replace("@localhost:", "@host.docker.internal:").replace("@127.0.0.1:", "@host.docker.internal:")
    subprocess.run(["docker", "run", "--rm", "-i", "--add-host", "host.docker.internal:host-gateway",
                    "-e", "DB_URL", IMAGE, "bash", "-c", " ".join(command)],
                   env={**os.environ, "DB_URL": inside}, stdin=stdin, stdout=stdout, check=True)


def dump(url: str, folder: Path = FOLDER) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"scholarlens-{datetime.now(UTC):%Y%m%d-%H%M%S}.dump"
    partial = path.with_suffix(".partial")
    try:
        with partial.open("wb") as out:
            _postgres_tool(url, 'pg_dump "$DB_URL" --format=custom --schema=public --no-owner --no-privileges',
                           stdout=out)
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)
    return path


def restore(path: Path, into: str) -> dict[str, int]:
    if _tables(into):
        raise SystemExit("That database already has tables. Restore into an empty one.")
    with psycopg2.connect(into, connect_timeout=10) as conn, conn.cursor() as cur:
        cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
    with path.open("rb") as src:
        # Left out: the public schema, which every new database already has, and a setting that
        # servers older than the tool don't know. One transaction, so it's all or nothing.
        _postgres_tool(into, "set -o pipefail; cat > /tmp/d;",
                       "pg_restore -l /tmp/d | grep -v ' SCHEMA - public ' > /tmp/l;",
                       "pg_restore --no-owner --no-privileges -L /tmp/l -f - /tmp/d",
                       "| sed '/^SET transaction_timeout = 0;$/d'",
                       '| psql "$DB_URL" -q -1 -v ON_ERROR_STOP=1 > /dev/null', stdin=src)
    return _tables(into)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    d = sub.add_parser("dump")
    d.add_argument("--to", type=Path, default=FOLDER, metavar="DIR", help="default: backups/")
    r = sub.add_parser("restore")
    r.add_argument("file", type=Path)
    r.add_argument("--into", required=True, metavar="URL", help="an empty database")
    args = parser.parse_args()
    if args.command == "dump":
        path = dump(settings.database_url, args.to)
        print(f"{path} ({path.stat().st_size / 1e6:.1f} MB)")
    else:
        counts = restore(args.file, args.into)
        print(f"restored {sum(counts.values())} rows in {len(counts)} tables")
        for name, n in counts.items():
            print(f"  {name:24}{n:>8}")


if __name__ == "__main__":
    main()
