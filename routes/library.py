"""Reviewing the judge, sharing a report, exporting the library, deleting the account.
None of these calls a model."""

import csv
import io
import json
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

import auth as authlib
from config import settings
from db.database import User
from db.library_store import LibraryStore
from utils import agreement

Label = Literal["contradiction", "nuance", "support", "unrelated"]
MAX_REPORTS = 20
MAX_REPORT_PAIRS = 500


class BlindAnswer(BaseModel):
    label: Label


class Review(BaseModel):
    label: Label | None = None  # none clears the review
    note: str | None = Field(None, max_length=2000)


class ReportRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    only_reviewed: bool = False
    include_notes: bool = False


class DeleteAccount(BaseModel):
    email: str = Field(..., max_length=320)
    password: str | None = Field(None, max_length=1024)


def csv_cell(value) -> str:
    """Text for one cell. A spreadsheet runs a cell that starts with = + - or @ as a formula,
    and claims come out of PDFs anyone could have written, so those get a leading quote."""
    text = "" if value is None else str(value)
    return "'" + text if text.lstrip()[:1] in ("=", "+", "-", "@") else text


def _side(row: dict, side: str) -> dict:
    return {"paper_title": row[f"{side}_title"], "text": row[f"{side}_text"], "conditions": row[f"{side}_conditions"],
            "quote": row[f"{side}_quote"], "quote_verified": row[f"{side}_verified"]}


def _download(content: str, media_type: str, filename: str) -> PlainTextResponse:
    return PlainTextResponse(content, media_type=media_type,
                             headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def build(db, limiter, jobs, format_bibtex, format_ris, invalidate_caches) -> APIRouter:
    router = APIRouter()
    store = LibraryStore(db)
    signed_in = Depends(authlib.get_current_user)

    # ── Reviewing the judge ──────────────────────────────────

    @router.get("/api/review/next")
    def next_pair(user: User = signed_in):
        """Two claims to label. The verdict is left out on purpose, and `waiting` counts pairs
        of every verdict, so nothing here hints at the answer."""
        row, waiting = store.next_blind_pair(user.id)
        return {"waiting": waiting,
                "pair": row and {"id": row["id"], "claim_a": _side(row, "a"), "claim_b": _side(row, "b")}}

    @router.post("/api/review/{rel_id}")
    @limiter.limit(settings.rl_feedback)
    def answer(request: Request, rel_id: str, req: BlindAnswer, user: User = signed_in):
        """Store the answer, then show the judge's. The first answer is the one that counts."""
        verdict = store.save_blind(user.id, rel_id, req.label)
        if not verdict:
            raise HTTPException(status_code=404, detail="That pair is not waiting for a review.")
        return {"yours": req.label, "judge": verdict["relationship"], "category": verdict["category"],
                "explanation": verdict["explanation"], "agreed": verdict["relationship"] == req.label}

    @router.get("/api/review/score")
    def score(user: User = signed_in):
        """How often the judge agrees with this user. Blind answers are kept apart: seeing a
        verdict first pulls people towards it."""
        rows, seen = store.verdict_counts(user.id)
        return {"blind": agreement.summary(rows),
                "seen_first": {**seen, "range": agreement.wilson(seen["agreed"], seen["n"])}}

    @router.put("/api/contradictions/{rel_id}/review")
    @limiter.limit(settings.rl_feedback)
    def review(request: Request, rel_id: str, req: Review, user: User = signed_in):
        """Correct a verdict, with the verdict in view."""
        saved = store.save_review(user.id, rel_id, req.label, (req.note or "").strip() or None)
        if not saved:
            raise HTTPException(status_code=404, detail="Relationship not found.")
        invalidate_caches()
        return {"id": rel_id, **saved}

    # ── Shared reports ───────────────────────────────────────

    def link(r: dict) -> dict:
        return {"id": r["id"], "token": r["token"], "title": r["title"], "created_at": r["created_at"].isoformat()}

    @router.get("/api/reports")
    def list_reports(user: User = signed_in):
        return [link(r) for r in store.list_reports(user.id)]

    @router.post("/api/reports")
    @limiter.limit(settings.rl_feedback)
    def create_report(request: Request, req: ReportRequest, user: User = signed_in):
        """Copy the conflict map as it is now into a page anyone with the link can read. The
        owner's label replaces the judge's where they differ; a verdict they called wrong
        without saying what it should be is left out."""
        pairs, papers = [], set()
        for row in store.reviewed_pairs(user.id):
            reviewed = row["user_label"] is not None or row["user_feedback"] == "agree"
            label = row["user_label"] or row["relationship"]
            wrong = row["user_feedback"] in ("disagree", "flag") and not row["user_label"]
            if label == "unrelated" or wrong or (req.only_reviewed and not reviewed):
                continue
            corrected = label != row["relationship"]
            pairs.append({
                "relationship": label, "reviewed": reviewed, "corrected": corrected,
                # the judge's reasoning argues for its own label, not for the owner's
                "explanation": None if corrected else row["explanation"],
                "resolution": None if corrected else row["resolution"],
                "note": row["user_note"] if req.include_notes else None,
                "claim_a": _side(row, "a"), "claim_b": _side(row, "b")})
            papers.update((row["a_paper"], row["b_paper"]))
        if not pairs:
            raise HTTPException(status_code=409, detail="There is nothing to share yet." if not req.only_reviewed
                                else "You haven't reviewed any conflict yet.")
        order = {"contradiction": 0, "nuance": 1, "support": 2}
        pairs.sort(key=lambda p: order[p["relationship"]])  # stable: newest first within each
        cited = [{"title": p.title, "authors": p.authors, "year": p.year, "doi": p.doi, "arxiv_id": p.arxiv_id}
                 for p in (db.get_paper(pid) for pid in sorted(papers)) if p]
        cited.sort(key=lambda p: p["title"].lower())
        saved = store.create_report(user.id, req.title.strip() or "Conflict report", {
            "pairs": pairs[:MAX_REPORT_PAIRS], "left_out": max(0, len(pairs) - MAX_REPORT_PAIRS), "papers": cited},
            MAX_REPORTS)
        if not saved:
            raise HTTPException(status_code=409, detail=f"You have {MAX_REPORTS} shared reports. Delete one first.")
        return link(saved)

    @router.delete("/api/reports/{report_id}")
    def delete_report(report_id: str, user: User = signed_in):
        if not store.delete_report(user.id, report_id):
            raise HTTPException(status_code=404, detail="Report not found.")
        return {"id": report_id, "deleted": True}

    @router.get("/api/shared/{token}")
    @limiter.limit("60/minute")
    def shared(request: Request, response: Response, token: str):
        """Open to anyone with the link, so it says nothing about whose library it came from."""
        report = store.open_report(token)
        if not report:
            raise HTTPException(status_code=404, detail="This link doesn't work. The report may have been deleted.")
        response.headers["Cache-Control"] = "no-store"  # a deleted report must stop working at once
        response.headers["X-Robots-Tag"] = "noindex"
        return {"title": report["title"], "created_at": report["created_at"].isoformat(), **report["payload"]}

    # ── Export ───────────────────────────────────────────────

    @router.get("/api/library/citations")
    def citations(fmt: str = Query("bibtex", alias="format", pattern="^(bibtex|ris)$"), user: User = signed_in):
        papers = [db.get_paper(pid) for pid in db.list_paper_ids_for_user(user.id)]
        papers = sorted((p for p in papers if p), key=lambda p: (p.title or "").lower())
        if fmt == "ris":
            return _download("\n\n".join(format_ris(p) for p in papers) + "\n",
                             "application/x-research-info-systems", "library.ris")
        entries, used = [], set()
        for p in papers:  # two papers with one key would hide each other in LaTeX
            entry = format_bibtex(p)
            head, rest = entry.split(",", 1)
            key, n = head, 2
            while key.lower() in used:
                key, n = f"{head}-{n}", n + 1
            used.add(key.lower())
            entries.append(f"{key},{rest}")
        return _download("\n\n".join(entries) + "\n", "application/x-bibtex", "library.bib")

    @router.get("/api/library/claims")
    def claims_table(user: User = signed_in):
        """Every claim with its evidence, as a CSV."""
        titles = db.paper_title_map(user.id)
        by_paper = db.get_claims_for_papers(list(titles)) if titles else {}
        out = io.StringIO()
        out.write("\ufeff")  # so Excel reads it as UTF-8
        w = csv.writer(out)
        w.writerow(["paper", "claim", "conditions", "evidence", "confidence", "section", "quote",
                    "quote found in paper"])
        for pid, title in sorted(titles.items(), key=lambda t: t[1].lower()):
            for c in by_paper.get(pid, []):
                found = {True: "yes", False: "no"}.get(c.quote_verified, "not checked")
                w.writerow([csv_cell(v) for v in (title, c.text, c.conditions, c.evidence, c.confidence, c.section,
                                                  c.source_quote, found)])
        return _download(out.getvalue(), "text/csv; charset=utf-8", "claims.csv")

    # ── Account ──────────────────────────────────────────────

    @router.get("/api/account/export")
    @limiter.limit("10/hour")
    def export_account(request: Request, user: User = signed_in):
        return _download(json.dumps(store.everything(user.id), indent=2, default=str, ensure_ascii=False),
                         "application/json", "scholarlens-export.json")

    @router.post("/api/account/delete")
    @limiter.limit(settings.rl_login)
    def delete_account(request: Request, response: Response, req: DeleteAccount, user: User = signed_in):
        """Needs the account's email, and its password when it has one: a signed-in browser
        left open is not enough."""
        if req.email.strip().lower() != user.email.lower():
            raise HTTPException(status_code=400, detail="That is not this account's email.")
        if settings.auth_provider != "clerk" and not authlib.verify_password(req.password or "", user.password_hash):
            raise HTTPException(status_code=400, detail="Wrong password.")
        if jobs.any_running(user.id):
            raise HTTPException(status_code=409, detail="A scan is still running. Try again when it has finished.")
        store.delete_account(user.id)
        invalidate_caches()
        response.delete_cookie(settings.session_cookie_name, path="/")
        return {"deleted": True}

    return router
