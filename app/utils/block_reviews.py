"""Order block decisions without letting a delayed review replace an operator edit."""

from datetime import datetime


def current_context(row) -> dict | None:
    """Older gateways may change the actor but leave the new column untouched."""
    data = row.review_context
    return data if isinstance(data, dict) and data.get("actor") == row.added_by else None


def review_context(actor: str, previous=None) -> dict:
    """Record what the approving gateway knew before writing a review block."""
    if previous is None:
        return {"actor": actor, "manual": None, "removed": None}
    removed = previous.deleted_at.isoformat()
    prior = current_context(previous)
    manual = prior["manual"] if prior else removed
    return {"actor": actor, "manual": manual, "removed": removed}


def block_order(added: datetime, removed: datetime | None, actor: str | None, context) -> tuple:
    """Compare direct decisions first, then reviews based on the same removal.

    An initial review has no authority over a direct decision. Only an
    administrator who saw a removal can move past that removal. Undo stays
    in its review's history and cannot overrule a later manual block.
    """
    if context is None:
        # Older senders cannot prove a review was approved after a removal.
        if not removed and (actor or "").startswith("ai-rate-limiter ("):
            return (datetime.min, 2, datetime.min, added, actor, datetime.min)
        return (removed or added, int(removed is not None))
    if not isinstance(context, dict) or not actor or context.get("actor") != actor:
        raise ValueError("Invalid review ownership")
    if set(context) != {"actor", "manual", "removed"}:
        raise ValueError("Invalid review fields")
    if not actor.startswith("ai-rate-limiter (action "):
        raise ValueError("Invalid review actor")
    manual = datetime.fromisoformat(context["manual"]) if context["manual"] else datetime.min
    seen = datetime.fromisoformat(context["removed"]) if context["removed"] else datetime.min
    if not manual <= seen < added:
        raise ValueError("Invalid removal history")
    # Only a matching claim can be undone. An independent newer review survives.
    return (manual, 2, seen, added, actor, removed or datetime.min)
