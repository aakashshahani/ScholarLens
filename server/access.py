"""What a caller may touch: their own papers, the admin gate, and the free-tier limits."""

import secrets

from fastapi import Header, HTTPException

import auth as authlib
from config import settings
from db import Paper
from db.database import User
from server import services
from utils.llm import require_paid_apis

MAX_SCOPE_IDS = 1000


# ── Admin gate ───────────────────────────────────────────────
# Guards expensive maintenance endpoints. When ADMIN_TOKEN is unset the gate
# fails closed (403) — so these are dead in prod unless deliberately enabled.
def require_admin(x_admin_token: str | None = Header(default=None)):
    expected = settings.admin_token
    if not expected or not x_admin_token or not secrets.compare_digest(x_admin_token, expected):
        raise HTTPException(status_code=403, detail="Admin access required")
    return True


def resolve_model_and_meter(user: User) -> str:
    """Resolve the model for this request and enforce the free-tier limits on
    the SERVER key (BYOK is uncapped):
      • a total of free_action_limit actions (Haiku + Sonnet combined), then 402
      • of those, at most free_sonnet_limit may be Sonnet, then 402 (Haiku stays
        available until the total is reached)
    The 402 is raised BEFORE any LLM call, so hitting a limit costs no tokens.
    Opus on the server key was already floored to Haiku by resolve_user_model."""
    # Checked for users with their own Claude key too: these actions also embed text with
    # the server's Voyage key, and would fail halfway after spending the user's money.
    require_paid_apis()
    model = authlib.resolve_user_model(user)
    if authlib.user_has_own_key(user):
        return model
    is_sonnet = authlib.model_tier(model) == "sonnet"
    if services.db.try_consume_free_action(user.id, is_sonnet,
                                  settings.free_action_limit, settings.free_sonnet_limit):
        return model
    # Refused: re-read the counters to say which limit was hit.
    fresh = services.db.get_user_by_id(user.id) or user
    if fresh.free_actions_used >= settings.free_action_limit:
        raise HTTPException(
            status_code=402,
            detail=(f"Free limit reached ({settings.free_action_limit} actions). "
                    "Add your own Anthropic API key in Settings to keep going."),
        )
    raise HTTPException(
        status_code=402,
        detail=(f"Free Sonnet limit reached ({settings.free_sonnet_limit}). "
                "Add your own Anthropic API key for more -- Haiku stays available."),
    )


def require_owned_paper(paper_id: str, user: User) -> Paper:
    """Fetch a paper and enforce ownership. Returns 404 (not 403) on a missing
    paper OR one owned by someone else, so the API never reveals that a given
    paper id exists in another user's library."""
    paper = services.db.get_paper(paper_id)
    if not paper or paper.user_id != user.id:
        raise HTTPException(status_code=404, detail="Paper not found")
    return paper


def owned_ids(user: User) -> list[str]:
    return services.db.list_paper_ids_for_user(user.id)


def scope_ids(user: User, requested: list[str] | None) -> list[str]:
    """Effective paper scope for an aggregate request: the user's papers,
    narrowed to any requested subset. Empty means 'nothing accessible' — and
    callers MUST short-circuit on empty rather than pass it down, since the
    agents treat a falsy paper_ids as 'the whole library'."""
    owned = owned_ids(user)
    if not requested:
        return owned
    owned_set = set(owned)
    return [pid for pid in requested if pid in owned_set]


def key_and_model(user: User) -> tuple[str | None, str]:
    """What a paid job needs from its creator: a key and a metered model."""
    return authlib.resolve_user_api_key(user), resolve_model_and_meter(user)
