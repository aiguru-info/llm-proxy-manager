"""Build the read-only policy preflight from the local peer registry."""

from datetime import UTC, datetime

from app.config import settings


def _peer_status(peer) -> dict:
    status = peer.status if peer.status in ("healthy", "degraded", "unreachable") else "unknown"
    return {
        "name": peer.name,
        "healthy": status == "healthy",
        "status": status,
        "last_heartbeat_at": (
            datetime.fromtimestamp(peer.last_heartbeat, UTC).isoformat().replace("+00:00", "Z")
            if peer.last_heartbeat
            else None
        ),
        "last_sync_at": None,
        "current_state_hash": None,
    }


def cluster_readiness() -> dict:
    """A heartbeat says nothing about policy equality or in-flight work."""
    result = {
        "ready_for_policy_change": False,
        "policy_verification": "unverified",
        "current_compliance_state_consistent": None,
        "active_streams_cluster_wide": None,
        "active_requests_cluster_wide": None,
        "oldest_active_request_started_at": None,
        "peers": [],
        "cluster_size": None,
        "quorum_size": None,
        "cluster_enabled": settings.cluster_enabled,
    }
    try:
        from app.cluster.manager import peers

        observed = [_peer_status(peer) for peer in list(peers.values())]
    except Exception:
        return {**result, "error": "readiness_unavailable"}

    result.update(peers=observed, cluster_size=1 + len(observed), quorum_size=len(observed))
    if not settings.cluster_enabled and not observed:
        result.update(
            policy_verification="standalone",
            ready_for_policy_change=True,
            current_compliance_state_consistent=True,
        )
    return result
