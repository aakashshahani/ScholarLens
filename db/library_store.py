"""Reviews of the judge's verdicts, shared reports, and a user's whole library in one place
(to export it, or to delete the account)."""

import json
import secrets
import uuid

SCHEMA = [
    # What the owner says the pair is. `blind_label` is their answer from a blind review, given
    # before they saw the judge's; it is never changed, so it can be used to score the judge.
    "ALTER TABLE relationships ADD COLUMN IF NOT EXISTS user_label TEXT",
    "ALTER TABLE relationships ADD COLUMN IF NOT EXISTS user_note TEXT",
    "ALTER TABLE relationships ADD COLUMN IF NOT EXISTS blind_label TEXT",
    # A shared report is a copy, not a view: what a link shows never changes after it is sent.
    # The token is kept as it is, unlike a session's, so the owner can copy the link again. It
    # opens nothing but the payload in the same row.
    """CREATE TABLE IF NOT EXISTS shared_reports (
           id          TEXT PRIMARY KEY,
           user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
           token       TEXT NOT NULL UNIQUE,
           title       TEXT NOT NULL,
           payload     TEXT NOT NULL,
           created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
       )""",
    "CREATE INDEX IF NOT EXISTS idx_shared_reports_user ON shared_reports(user_id)",
    "ALTER TABLE shared_reports ENABLE ROW LEVEL SECURITY",
]

_MINE = "SELECT id FROM papers WHERE user_id = %(user)s"
_MY_PAIRS = f"r.paper_a IN ({_MINE}) AND r.paper_b IN ({_MINE})"
_PAIR = """
    SELECT r.id, r.relationship, r.explanation, r.resolution,
           a.text AS a_text, a.conditions AS a_conditions, a.source_quote AS a_quote,
           a.quote_verified AS a_verified, pa.title AS a_title, pa.id AS a_paper,
           b.text AS b_text, b.conditions AS b_conditions, b.source_quote AS b_quote,
           b.quote_verified AS b_verified, pb.title AS b_title, pb.id AS b_paper
    FROM relationships r
    JOIN claims a ON a.id = r.claim_lo JOIN papers pa ON pa.id = a.paper_id
    JOIN claims b ON b.id = r.claim_hi JOIN papers pb ON pb.id = b.paper_id
"""
# Not reviewed, and not already given an opinion on the conflict map, where the verdict shows.
_WAITING = "r.relationship <> 'error' AND r.blind_label IS NULL AND r.user_feedback IS NULL"


class LibraryStore:
    def __init__(self, db):
        self._db = db

    # ── Reviews ──────────────────────────────────────────────

    def next_blind_pair(self, user_id: str) -> tuple[dict | None, int]:
        """A pair to judge without its verdict, and how many are waiting. The order is a hash
        of the id, so it says nothing about the verdict and is the same after a reload."""
        with self._db._cursor() as cur:
            cur.execute(f"{_PAIR} WHERE {_WAITING} AND {_MY_PAIRS} ORDER BY md5(r.id) LIMIT 1", {"user": user_id})
            row = cur.fetchone()
            cur.execute(
                "SELECT count(*) AS n FROM relationships r JOIN claims a ON a.id = r.claim_lo "
                f"JOIN claims b ON b.id = r.claim_hi WHERE {_WAITING} AND {_MY_PAIRS}", {"user": user_id})
            return (dict(row) if row else None), int(cur.fetchone()["n"])

    def save_blind(self, user_id: str, rel_id: str, label: str) -> dict | None:
        """Record a blind answer once and return the verdict. None if the pair isn't the
        user's or has already been answered."""
        with self._db._cursor() as cur:
            cur.execute(
                f"""UPDATE relationships r SET blind_label = %(label)s, user_label = %(label)s,
                        user_feedback = CASE WHEN r.relationship = %(label)s THEN 'agree' ELSE 'disagree' END
                    WHERE r.id = %(id)s AND {_WAITING} AND {_MY_PAIRS}
                    RETURNING r.relationship, r.category, r.explanation""",
                {"label": label, "id": rel_id, "user": user_id})
            row = cur.fetchone()
            return dict(row) if row else None

    def save_review(self, user_id: str, rel_id: str, label: str | None, note: str | None) -> dict | None:
        """The owner's own label and note, given with the verdict in view. No label clears both."""
        with self._db._cursor() as cur:
            cur.execute(
                f"""UPDATE relationships r SET user_label = %(label)s, user_note = %(note)s,
                        user_feedback = CASE WHEN %(label)s::text IS NULL THEN NULL
                                             WHEN r.relationship = %(label)s THEN 'agree' ELSE 'disagree' END
                    WHERE r.id = %(id)s AND r.relationship <> 'error' AND {_MY_PAIRS}
                    RETURNING r.user_label, r.user_note, r.user_feedback""",
                {"label": label, "note": note if label else None, "id": rel_id, "user": user_id})
            row = cur.fetchone()
            return dict(row) if row else None

    def verdict_counts(self, user_id: str) -> tuple[list[dict], dict]:
        """Blind answers as (judge, mine, n) rows, and the counts of the others."""
        with self._db._cursor() as cur:
            cur.execute(
                f"""SELECT r.relationship AS judge, r.blind_label AS mine, count(*) AS n FROM relationships r
                    WHERE r.blind_label IS NOT NULL AND {_MY_PAIRS} GROUP BY 1, 2""", {"user": user_id})
            blind = [dict(r) for r in cur.fetchall()]
            cur.execute(
                f"""SELECT count(*) FILTER (WHERE r.user_feedback = 'agree') AS agreed, count(*) AS n
                    FROM relationships r
                    WHERE r.blind_label IS NULL AND r.user_feedback IN ('agree', 'disagree') AND {_MY_PAIRS}""",
                {"user": user_id})
            return blind, dict(cur.fetchone())

    # ── Shared reports ───────────────────────────────────────

    def reviewed_pairs(self, user_id: str) -> list[dict]:
        """Every judged pair with the owner's label and note, for a report."""
        with self._db._cursor() as cur:
            cur.execute(
                _PAIR.replace("SELECT r.id,", "SELECT r.id, r.user_label, r.user_note, r.user_feedback, r.category,", 1)
                + f" WHERE r.relationship <> 'error' AND {_MY_PAIRS} ORDER BY r.created_at DESC, r.id",
                {"user": user_id})
            return [dict(r) for r in cur.fetchall()]

    def create_report(self, user_id: str, title: str, payload: dict, limit: int) -> dict | None:
        """None when the user already has `limit` links."""
        with self._db._cursor() as cur:
            cur.execute("SELECT id FROM users WHERE id = %s FOR UPDATE", (user_id,))  # one at a time per user
            cur.execute("SELECT count(*) AS n FROM shared_reports WHERE user_id = %s", (user_id,))
            if cur.fetchone()["n"] >= limit:
                return None
            cur.execute(
                """INSERT INTO shared_reports (id, user_id, token, title, payload) VALUES (%s, %s, %s, %s, %s)
                   RETURNING id, token, title, created_at""",
                (str(uuid.uuid4()), user_id, secrets.token_urlsafe(32), title, json.dumps(payload)))
            return dict(cur.fetchone())

    def list_reports(self, user_id: str) -> list[dict]:
        with self._db._cursor() as cur:
            cur.execute("SELECT id, token, title, created_at FROM shared_reports WHERE user_id = %s "
                        "ORDER BY created_at DESC", (user_id,))
            return [dict(r) for r in cur.fetchall()]

    def delete_report(self, user_id: str, report_id: str) -> bool:
        with self._db._cursor() as cur:
            cur.execute("DELETE FROM shared_reports WHERE id = %s AND user_id = %s", (report_id, user_id))
            return cur.rowcount > 0

    def open_report(self, token: str) -> dict | None:
        with self._db._cursor() as cur:
            cur.execute("SELECT title, payload, created_at FROM shared_reports WHERE token = %s", (token,))
            row = cur.fetchone()
            return {**row, "payload": json.loads(row["payload"])} if row else None

    # ── The whole library ────────────────────────────────────

    def everything(self, user_id: str) -> dict:
        """All the user's own data, without secrets, chunks, or the papers' full text."""
        queries = {
            "account": "SELECT email, library_name, digest_email, model, created_at FROM users WHERE id = %(user)s",
            "papers": "SELECT id, title, authors, abstract, year, source, doi, arxiv_id, filename, page_count, "
                      "created_at FROM papers WHERE user_id = %(user)s ORDER BY created_at",
            "analyses": "SELECT paper_id, analysis_type, content, created_at FROM analysis_results "
                        f"WHERE paper_id IN ({_MINE})",
            "claims": "SELECT id, paper_id, text, section, confidence, evidence, conditions, source_quote, "
                      f"quote_verified FROM claims WHERE paper_id IN ({_MINE})",
            "relationships": "SELECT r.id, claim_lo, claim_hi, relationship, category, explanation, resolution, "
                             "stronger_evidence, similarity, user_feedback, user_label, user_note, "
                             f"blind_label, created_at FROM relationships r WHERE {_MY_PAIRS}",
            "hypothesis_runs": "SELECT research_question, hypotheses, created_at FROM hypothesis_runs "
                               "WHERE user_id = %(user)s",
            "tags": "SELECT paper_id, tag FROM paper_tags WHERE user_id = %(user)s",
            "monitor_topics": "SELECT name, keywords, sources, cadence, is_active FROM monitor_topics "
                              "WHERE user_id = %(user)s",
            "followed_authors": "SELECT name FROM followed_authors WHERE user_id = %(user)s",
            "shared_reports": "SELECT title, created_at FROM shared_reports WHERE user_id = %(user)s",
        }
        out = {}
        with self._db._cursor() as cur:
            for name, sql in queries.items():
                cur.execute(sql, {"user": user_id})
                out[name] = [dict(r) for r in cur.fetchall()]
        return {**out, "account": out["account"][0] if out["account"] else None}

    def delete_account(self, user_id: str) -> None:
        """Everything the user has, in one transaction. The four tables named here have no
        foreign key to the user; the rest go with the user's row."""
        with self._db._cursor() as cur:
            who = {"user": user_id}
            cur.execute(f"DELETE FROM embeddings WHERE paper_id IN ({_MINE})", who)
            cur.execute(f"DELETE FROM relationships WHERE paper_a IN ({_MINE}) OR paper_b IN ({_MINE})", who)
            cur.execute("DELETE FROM hypothesis_cache WHERE user_id = %(user)s", who)
            cur.execute("DELETE FROM background_jobs WHERE user_id = %(user)s", who)
            cur.execute("DELETE FROM users WHERE id = %(user)s", who)
