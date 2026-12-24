"""
GET  /api/settings         — return current effective values (DB overrides + env defaults)
PUT  /api/settings         — persist a partial update and apply live
GET  /api/settings/cluster-diff — compare settings across all cluster nodes
"""

import logging

import httpx
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app import config_runtime
from app.api._private_response import PrivateResponseRoute
from app.auth.admin import AdminUser, require_admin
from app.cluster.transport import peer_http_options
from app.config import settings
from app.models.database import get_db

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/settings", tags=["settings"], route_class=PrivateResponseRoute)


_MASK = "*" * 8  # rendered for secret-typed settings when they have a value


@router.get("")
async def get_settings(
    _user: AdminUser = Depends(require_admin),
):
    """Return current effective values. Secret-typed fields are masked
    (still show whether they're set, but not the value)."""
    defaults = config_runtime.get_defaults()
    from app.config import settings as s

    result = {}
    for key, meta in config_runtime.SCHEMA.items():
        if hasattr(s, key):
            val = getattr(s, key)
        else:
            val = defaults[key]
        if meta.get("secret") and val:
            result[key] = _MASK  # keep clients honest: we never echo a secret back
        else:
            result[key] = val
    return result


@router.get("/schema")
async def get_schema(_user: AdminUser = Depends(require_admin)):
    """Render-ready metadata for the settings UI: types, labels, groupings,
    help text, and a 'secret' flag that tells the UI to use a password input."""
    out = []
    for key, meta in config_runtime.SCHEMA.items():
        out.append(
            {
                "key": key,
                "type": meta["type"],
                "label": meta.get("label", key),
                "group": meta.get("group", "General"),
                "help": meta.get("help"),
                "secret": bool(meta.get("secret", False)),
                "default": None if meta.get("secret") else meta["default"],
            }
        )
    return out


@router.put("")
async def put_settings(
    body: dict,
    db: AsyncSession = Depends(get_db),
    _user: AdminUser = Depends(require_admin),
):
    # Pop the optional `reason` envelope before schema validation; it is not
    # a stored SystemSetting but a header for compliance policy edits.
    reason = body.pop("reason", None) if isinstance(body, dict) else None
    unknown = [k for k in body if k not in config_runtime.SCHEMA]
    if unknown:
        raise HTTPException(400, f"Unknown setting keys: {unknown}")
    # Drop masked secrets: the UI round-trips the "********" placeholder when
    # the user doesn't change a password/secret field; writing that back would
    # corrupt the stored value. Dropping preserves the existing value.
    cleaned = {
        k: v for k, v in body.items() if not (config_runtime.SCHEMA[k].get("secret") and v == _MASK)
    }
    if not cleaned:
        return {"saved": []}

    # v5.0.0 — compliance system policy edits require a ``reason`` (decision 6).
    # Snapshot the prior value of any compliance-policy setting so we can
    # include the audit record in the settings transaction.
    _POLICY_KEYS = ("compliance_system_blocked_companies", "compliance_custom_companies")
    policy_changes: dict[str, tuple] = {}
    for pkey in _POLICY_KEYS:
        if pkey not in cleaned:
            continue
        prior = config_runtime.get_setting(pkey, None)
        if str(prior or "") != str(cleaned[pkey] or ""):
            policy_changes[pkey] = (prior, cleaned[pkey])
    if policy_changes and not (reason and str(reason).strip()):
        raise HTTPException(422, "reason required for compliance system policy edits")

    if policy_changes:
        from app.compliance import emit_policy_change, invalidate_blocklist_cache

        for pkey, (prior, new) in policy_changes.items():
            await emit_policy_change(
                db,
                scope="system",
                target_id=None,
                before={pkey: prior},
                after={pkey: new},
                reason=reason,
                changed_by_user_id=getattr(_user, "user_id", None),
            )

    # save commits the entire transaction before updating the runtime settings.
    await config_runtime.save(db, cleaned)
    logger.info("settings_updated keys=%s", list(cleaned.keys()))
    if policy_changes:
        invalidate_blocklist_cache(None)

    # Kick off an immediate sync to peers so they pick up the change within seconds
    if settings.cluster_enabled:
        import asyncio

        from app.cluster.manager import peers as cluster_peers
        from app.cluster.manager import push_sync
        from app.models.database import AsyncSessionLocal

        for peer in list(cluster_peers.values()):
            if peer.status != "unreachable":
                asyncio.create_task(push_sync(peer, AsyncSessionLocal))

    return {"saved": list(cleaned)}


@router.get("/cluster-diff")
async def cluster_diff(_user: AdminUser = Depends(require_admin)):
    """
    Query all peer nodes for their current settings and compare with local.
    Only available when cluster_enabled=True.
    """
    if not settings.cluster_enabled:
        return {"cluster_enabled": False, "peers": []}

    from app.cluster.auth import cluster_auth_configured
    from app.cluster.manager import peers as cluster_peers
    from app.cluster.manager import sign_payload

    # v5.22.16 — signing fails closed on an unset CLUSTER_SYNC_SECRET.
    # Degrade to local-only rather than raising a 500 out of an admin view.
    if not cluster_auth_configured():
        logger.error(
            "cluster_settings.peers_skipped reason=no_secret — showing local "
            "settings only; peers cannot be authenticated"
        )
        return {
            "cluster_enabled": True,
            "peers": [],
            "comparison_complete": False,
            "all_synced": False,
        }

    local_settings = config_runtime.comparable_settings()
    node_id = settings.cluster_node_id or "local"
    sig = sign_payload(node_id.encode())
    headers = {"X-Cluster-Node": node_id, "X-Cluster-Sig": sig}

    def comparison_targets():
        # Reload can change destinations in place while a request is pending.
        return {p.id: (p.url, p.legacy_transport_url) for p in cluster_peers.values()}

    targets = comparison_targets()
    peers_result = []
    for peer in list(cluster_peers.values()):
        if peer.status == "unreachable":
            peers_result.append(
                {
                    "id": peer.id,
                    "name": peer.name,
                    "status": "unreachable",
                    "settings": None,
                    "diffs": [],
                }
            )
            continue
        try:
            async with httpx.AsyncClient(timeout=8, **peer_http_options(peer)) as client:
                resp = await client.get(f"{peer.url.rstrip('/')}/cluster/settings", headers=headers)
            if resp.status_code != 200:
                raise ValueError("Peer comparison unavailable")
            # Older peers send the full schema, including secrets. Never forward
            # their original response, unexpected fields or nested values.
            remote = resp.json()["settings"]
            if not isinstance(remote, dict):
                raise ValueError("Invalid peer settings")
            peer_settings = {
                k: v
                for k, v in remote.items()
                if k in local_settings and (v is None or isinstance(v, (str, int, float, bool)))
            }
            diffs = [
                k
                for k in local_settings
                if k in peer_settings and str(local_settings[k]) != str(peer_settings[k])
            ]
            peers_result.append(
                {
                    "id": peer.id,
                    "name": peer.name,
                    "status": peer.status,
                    "settings": peer_settings,
                    "diffs": diffs,
                }
            )
        except Exception:
            peers_result.append(
                {
                    "id": peer.id,
                    "name": peer.name,
                    "status": "error",
                    "settings": None,
                    "diffs": [],
                    "error": "Peer settings unavailable",
                }
            )

        if comparison_targets() != targets:
            # Discard results from the old membership and skip any removed peers.
            peers_result.clear()
            break

    complete = bool(peers_result) and all(
        p["settings"] is not None and p["settings"].keys() == local_settings.keys()
        for p in peers_result
    )
    return {
        "cluster_enabled": True,
        "local": {"node_id": node_id, "settings": local_settings},
        "peers": peers_result,
        "comparison_complete": complete,
        "all_synced": complete and all(not p["diffs"] for p in peers_result),
    }
