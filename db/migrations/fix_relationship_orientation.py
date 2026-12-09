"""
One-off data fix for relationships stored before claim_lo/claim_hi were
canonicalised together with paper_a/paper_b and stronger_evidence.

Old rows have claim_lo/claim_hi sorted, but paper_a/paper_b and
stronger_evidence in the order the judge saw the pair. Pairs are always
cross-paper, so a row is backwards exactly when claim_lo's paper is stored in
paper_b. Fixing it is a swap, no re-judging. Rows whose claim_lo was deleted
cannot be classified and are left alone. Running it twice is safe: after the
first run nothing matches.

Deploy the code fix first, then:

    python -m db.migrations.fix_relationship_orientation           # dry run: counts only
    python -m db.migrations.fix_relationship_orientation --apply   # back up, then swap

--apply copies the whole relationships table to relationships_bak_<timestamp>
in the same transaction before updating, so it can be restored by hand.
"""

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

_MISALIGNED = """
    FROM relationships r JOIN claims c ON c.id = r.claim_lo
    WHERE c.paper_id = r.paper_b AND c.paper_id <> r.paper_a
"""

_SWAP = """
    UPDATE relationships r
       SET paper_a = r.paper_b,
           paper_b = r.paper_a,
           stronger_evidence = CASE r.stronger_evidence
                                 WHEN 'paper_a' THEN 'paper_b'
                                 WHEN 'paper_b' THEN 'paper_a'
                                 ELSE r.stronger_evidence END
      FROM claims c
     WHERE c.id = r.claim_lo AND c.paper_id = r.paper_b AND c.paper_id <> r.paper_a
"""


def _count(cur, sql: str) -> int:
    cur.execute(sql)
    row = cur.fetchone()
    return int(next(iter(row.values())) if isinstance(row, dict) else row[0])


def migrate(cur, apply: bool = False) -> dict:
    """Count (and with apply=True back up and fix) backwards rows on an open cursor.
    The caller owns the transaction."""
    report = {
        "total": _count(cur, "SELECT count(*) FROM relationships"),
        "misaligned": _count(cur, "SELECT count(*) " + _MISALIGNED),
        "orphaned": _count(cur, "SELECT count(*) FROM relationships r "
                                "WHERE NOT EXISTS (SELECT 1 FROM claims c WHERE c.id = r.claim_lo)"),
        "backup": None,
        "updated": 0,
    }
    if apply and report["misaligned"]:
        backup = "relationships_bak_" + datetime.now(UTC).strftime("%Y%m%d%H%M%S")
        cur.execute(f"CREATE TABLE {backup} AS SELECT * FROM relationships")
        cur.execute(_SWAP)
        report["backup"] = backup
        report["updated"] = cur.rowcount
    return report


def main() -> None:
    p = argparse.ArgumentParser(description="Realign paper_a/paper_b and stronger_evidence with claim_lo/claim_hi.")
    p.add_argument("--apply", action="store_true", help="back up the table and fix the rows (default: dry run)")
    args = p.parse_args()

    from db import Database

    db = Database()
    with db._cursor() as cur:
        report = migrate(cur, apply=args.apply)
    print(f"relationships: {report['total']}  backwards: {report['misaligned']}  "
          f"orphaned (left alone): {report['orphaned']}")
    if args.apply:
        if report["backup"]:
            print(f"backed up to {report['backup']}; swapped {report['updated']} rows")
        else:
            print("nothing to fix")
    else:
        print("dry run, nothing changed; pass --apply to fix")


if __name__ == "__main__":
    main()
