import time
import urllib.parse
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend.config import settings
from backend.memory.db import db_helper
from backend.middleware.admin_auth import require_admin_token
from backend.sandbox.policy import execution_permission
from backend.models.catalog import (
    PROVIDERS,
    VALID_TIER_PROVIDERS,
    get_models_for_provider,
    get_provider,
    list_providers,
    normalize_provider_id,
    validate_provider_credentials,
    validate_provider_tier,
)
from backend.models.router import model_router
from backend.security.ssrf import validate_tier3_endpoint_url_async
from backend.version import ZAUQ_VERSION

router = APIRouter(prefix="/api/model", tags=["Model Selection"])


def _extract_host(url: str) -> str:
    if not url:
        return ""
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except Exception:
        return ""


class ModelSetRequest(BaseModel):
    channel_id: Optional[str] = None
    guild_id: Optional[str] = None
    scope: Optional[str] = "channel"  # 'channel' or 'server'
    tier: int
    provider: str
    model_name: Optional[str] = Field(None, min_length=1, max_length=200, pattern=r'^[A-Za-z0-9][A-Za-z0-9._:/-]*$')
    endpoint_url: Optional[str] = None
    updated_by: Optional[str] = ""


class TunnelSetRequest(BaseModel):
    channel_id: Optional[str] = None
    guild_id: Optional[str] = None
    scope: Optional[str] = "channel"  # 'channel' or 'server'
    endpoint_url: str = Field(..., min_length=8, max_length=500)
    model_name: Optional[str] = Field(None, min_length=1, max_length=200, pattern=r'^[A-Za-z0-9][A-Za-z0-9._:/-]*$')
    activate: bool = True
    updated_by: Optional[str] = ""


def normalize_provider(raw_provider: str) -> str:
    return normalize_provider_id(raw_provider)


@router.get("/providers")
async def get_all_providers():
    """Returns all registered AI providers, tiers, and capabilities from the central catalog."""
    return {"providers": [p.__dict__ for p in list_providers()]}


@router.get("/catalog/{provider}")
async def get_provider_catalog(provider: str):
    """Returns available models for the specified provider."""
    models = get_models_for_provider(provider)
    if not models:
        clean_id = normalize_provider_id(provider)
        if clean_id not in PROVIDERS:
            raise HTTPException(status_code=404, detail=f"Unknown provider '{provider}'.")
    return {"provider": normalize_provider_id(provider), "models": models}


@router.get("/status")
async def get_model_status(channel_id: str = Query(..., max_length=30), guild_id: Optional[str] = Query(None, max_length=30)):
    ep_url, ep_scope = await db_helper.resolve_tier3_endpoint(channel_id, guild_id)
    ep_host = _extract_host(ep_url)

    # 1. Check Channel Override
    selection = await db_helper.get_model_selection(channel_id)
    if selection:
        prov = selection.get("provider", "gemini")
        out = {
            "channel_id": channel_id,
            "guild_id": guild_id,
            "tier": selection.get("tier", 1),
            "provider": prov,
            "model_name": selection.get("model_name", "gemini-2.5-flash"),
            "updated_by": selection.get("updated_by", "Admin"),
            "scope": "channel",
            "is_channel_override": True,
            "is_default": False,
        }
        if prov == "kaggle" or ep_scope in ("channel", "server"):
            out["endpoint_host"] = ep_host or None
            out["endpoint_scope"] = ep_scope
        return out

    # 2. Check Server Community Default
    if guild_id and guild_id != "dm":
        guild_cfg = await db_helper.get_guild_config(guild_id)
        if guild_cfg and guild_cfg.get("default_provider"):
            prov = guild_cfg.get("default_provider", "gemini")
            out = {
                "channel_id": channel_id,
                "guild_id": guild_id,
                "tier": guild_cfg.get("default_tier", 1),
                "provider": prov,
                "model_name": guild_cfg.get("default_model_name", "gemini-2.5-flash"),
                "updated_by": "Server Default",
                "scope": "server",
                "is_server_default": True,
                "is_default": False,
            }
            if prov == "kaggle" or ep_scope in ("channel", "server"):
                out["endpoint_host"] = ep_host or None
                out["endpoint_scope"] = ep_scope
            return out

    # 3. System Global Fallback (Tier 1 Google Gemini)
    return {
        "channel_id": channel_id,
        "guild_id": guild_id,
        "tier": 1,
        "provider": "gemini",
        "model_name": "gemini-2.5-flash",
        "updated_by": "System Default",
        "scope": "system",
        "is_system_fallback": True,
        "is_default": True,
        "endpoint_host": ep_host or None if ep_scope in ("channel", "server") else None,
        "endpoint_scope": ep_scope if ep_scope in ("channel", "server") else "none",
    }


@router.get("/gemini-models")
async def list_gemini_models():
    """Returns available models from Google AI Studio (Gemini & Gemma families)."""
    models = get_models_for_provider("gemini")
    return {"gemini": [m for m in models if not m.startswith("gemma")], "gemma": [m for m in models if m.startswith("gemma")]}


@router.get("/do-models")
async def list_do_models():
    """Returns available models from DigitalOcean Gradient Serverless Inference."""
    return {"models": get_models_for_provider("digitalocean")}


@router.post("/tunnel", dependencies=[Depends(require_admin_token)])
async def set_tier3_tunnel(req: TunnelSetRequest):
    """Validate, probe, and persist a dynamic Tier-3 tunnel URL per channel or server."""
    ok, normalized_url, err = await validate_tier3_endpoint_url_async(req.endpoint_url)
    if not ok:
        raise HTTPException(status_code=400, detail=err)

    t0 = time.monotonic()
    client = model_router._get_kaggle_client(tunnel_url=normalized_url)
    is_online, detected_model, probe_err = await client.probe(force=True)
    latency_ms = int((time.monotonic() - t0) * 1000)
    if not is_online:
        raise HTTPException(
            status_code=400,
            detail=f"Tier-3 worker probe failed: {probe_err or 'Tunnel is offline or unreachable.'}",
        )

    prov_spec = get_provider("kaggle")
    default_model = prov_spec.default_model if prov_spec else "qwen3.5-t4"
    effective_model = req.model_name or detected_model or default_model
    scope = (req.scope or "channel").lower()
    persisted = True

    if scope in ("server", "community", "guild"):
        if not req.guild_id or req.guild_id == "dm":
            raise HTTPException(status_code=400, detail="Server scope requires a valid guild_id.")
        kwargs = {
            "guild_id": req.guild_id,
            "default_endpoint_url": normalized_url,
        }
        if req.activate:
            kwargs.update({
                "default_tier": 3,
                "default_provider": "kaggle",
                "default_model_name": effective_model,
            })
        res = await db_helper.upsert_guild_config(**kwargs)
        persisted = bool(res.get("_endpoint_persisted", True))
        saved_scope = "server"
    else:
        if not req.channel_id:
            raise HTTPException(status_code=400, detail="channel_id is required for channel-scoped tunnel configuration.")
        existing_sel = await db_helper.get_model_selection(req.channel_id) or {}
        save_tier = 3 if req.activate else int(existing_sel.get("tier", 3))
        save_provider = "kaggle" if req.activate else str(existing_sel.get("provider", "kaggle"))
        save_model = effective_model if req.activate else str(existing_sel.get("model_name", effective_model))
        res = await db_helper.upsert_model_selection(
            channel_id=req.channel_id,
            tier=save_tier,
            provider=save_provider,
            model_name=save_model,
            updated_by=req.updated_by or "Admin",
            endpoint_url=normalized_url,
        )
        persisted = bool(res.get("_endpoint_persisted", True))
        saved_scope = "channel"

    return {
        "status": "success",
        "scope": saved_scope,
        "endpoint_host": _extract_host(normalized_url),
        "model_name": effective_model,
        "detected_model": detected_model,
        "activated": req.activate,
        "latency_ms": latency_ms,
        "persisted": persisted,
    }


@router.post("/set", dependencies=[Depends(require_admin_token)])
async def set_model_selection(req: ModelSetRequest):
    if req.tier not in VALID_TIER_PROVIDERS:
        raise HTTPException(status_code=400, detail="Invalid tier. Choose 1, 2, or 3.")

    provider_clean = normalize_provider_id(req.provider)
    if not validate_provider_tier(provider_clean, req.tier):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid provider for Tier {req.tier}. Allowed: {VALID_TIER_PROVIDERS[req.tier]}",
        )

    effective_endpoint: Optional[str] = None
    detected_model: Optional[str] = None
    if provider_clean == "kaggle":
        if req.endpoint_url:
            ok, normalized_url, err = await validate_tier3_endpoint_url_async(req.endpoint_url)
            if not ok:
                raise HTTPException(status_code=400, detail=err)
            effective_endpoint = normalized_url
        else:
            resolved_url, _ = await db_helper.resolve_tier3_endpoint(req.channel_id, req.guild_id)
            effective_endpoint = resolved_url or None

    # Validate provider credentials before saving
    is_valid, cred_err = validate_provider_credentials(provider_clean, endpoint_url=effective_endpoint)
    if not is_valid:
        raise HTTPException(status_code=400, detail=f"Credential validation failed: {cred_err}")

    # Health check probe for Tier 3 Kaggle tunnel
    if req.tier == 3 or provider_clean == "kaggle":
        kaggle_client = model_router._get_kaggle_client(tunnel_url=effective_endpoint)
        is_online, detected_model, probe_err = await kaggle_client.probe(force=True)
        if not is_online:
            raise HTTPException(
                status_code=400,
                detail=probe_err or "Tier 3 (Kaggle T4 Tunnel) is currently offline or unreachable. Please wake Kaggle tunnel first.",
            )

    # Default model resolution from central catalog
    prov_spec = get_provider(provider_clean)
    default_model = prov_spec.default_model if prov_spec else "gemini-2.5-flash"
    model_name = req.model_name or detected_model or default_model

    scope = (req.scope or "channel").lower()

    if scope in ["server", "community", "guild"]:
        if not req.guild_id or req.guild_id == "dm":
            raise HTTPException(status_code=400, detail="Server scope requires a valid guild_id.")
        kwargs = {
            "guild_id": req.guild_id,
            "default_tier": req.tier,
            "default_provider": provider_clean,
            "default_model_name": model_name,
        }
        if provider_clean == "kaggle" and req.endpoint_url:
            kwargs["default_endpoint_url"] = effective_endpoint
        saved = await db_helper.upsert_guild_config(**kwargs)
        data = {
            "guild_id": req.guild_id,
            "tier": req.tier,
            "provider": provider_clean,
            "model_name": model_name,
            "updated_by": req.updated_by or "Admin",
        }
        if provider_clean == "kaggle" and effective_endpoint:
            data["endpoint_host"] = _extract_host(effective_endpoint)
            data["persisted"] = bool(saved.get("_endpoint_persisted", True))
        return {"status": "success", "scope": "server", "data": data}
    else:
        if not req.channel_id:
            raise HTTPException(status_code=400, detail="channel_id is required for channel-scoped configuration.")
        result = await db_helper.upsert_model_selection(
            channel_id=req.channel_id,
            tier=req.tier,
            provider=provider_clean,
            model_name=model_name,
            updated_by=req.updated_by or "Admin",
            endpoint_url=effective_endpoint if (provider_clean == "kaggle" and req.endpoint_url) else None,
        )
        out_data = {k: v for k, v in result.items() if k not in ("endpoint_url", "_endpoint_persisted")}
        if provider_clean == "kaggle" and effective_endpoint:
            out_data["endpoint_host"] = _extract_host(effective_endpoint)
            out_data["persisted"] = bool(result.get("_endpoint_persisted", True))
        return {"status": "success", "scope": "channel", "data": out_data}


@router.post("/reset", dependencies=[Depends(require_admin_token)])
async def reset_model_selection(channel_id: str = Query(..., max_length=30)):
    """Deletes a channel model override so it inherits the community server default."""
    success = await db_helper.delete_model_selection(channel_id)
    return {
        "status": "success",
        "channel_id": channel_id,
        "cleared": success,
        "detail": "Channel model override cleared. Channel will now inherit the community server default.",
    }


@router.get("/info")
async def get_full_system_info(channel_id: str = Query(..., max_length=30), guild_id: Optional[str] = Query(None, max_length=30)):
    """Returns complete live specifications, active model tier, mode, and capabilities."""
    status_data = await get_model_status(channel_id, guild_id)
    tier = status_data.get("tier", 1)
    provider = status_data.get("provider", "gemini")
    model_name = status_data.get("model_name", "gemini-2.5-flash")
    scope = status_data.get("scope", "system")

    channel_profile = await db_helper.get_channel_profile(channel_id)
    thinking_enabled = bool(channel_profile.get("thinking_enabled", False)) if channel_profile else False
    guild_cfg = await db_helper.get_guild_config(guild_id) if (guild_id and guild_id != "dm") else None
    if channel_profile:
        mode = channel_profile.get("operating_mode", "hangout")
        temp = float(channel_profile.get("temperature", 0.2 if mode == "dev" else 0.85))
    elif guild_cfg and guild_cfg.get("default_mode"):
        mode = guild_cfg.get("default_mode", "hangout")
        temp = 0.2 if mode == "dev" else 0.85
    else:
        mode = "hangout"
        temp = 0.85
    allow_code_exec = execution_permission(channel_profile, (guild_cfg or {}).get("default_mode", "hangout"))

    return {
        "engine": {
            "name": "Zauq (ذوق)",
            "version": ZAUQ_VERSION,
            "creator": "Syed Muhammad Hassan / AgenticEra Systems",
            "license": "Apache License 2.0",
            "backend_port": settings.BACKEND_PORT,
            "status": "online",
        },
        "model": {
            "tier": tier,
            "provider": provider,
            "model_name": model_name,
            "scope": scope,
            "is_channel_override": status_data.get("is_channel_override", False),
            "is_server_default": status_data.get("is_server_default", False),
            "updated_by": status_data.get("updated_by", "System"),
            "endpoint_host": status_data.get("endpoint_host"),
            "endpoint_scope": status_data.get("endpoint_scope"),
        },
        "persona": {
            "mode": mode,
            "temperature": temp,
            "allow_code_exec": allow_code_exec,
            "thinking_enabled": thinking_enabled,
        },
        "limits": {
            "input_tokens_max": 30000,
            "input_chars_max": 120000,
            "output_tokens_max": 65536,
            "history_window": 8,
            "sandbox_timeout_s": settings.SANDBOX_DEFAULT_TIMEOUT_SECONDS,
            "sandbox_memory": "256m",
            "sandbox_cpus": "0.5",
        },
        "capabilities": {
            "web_search": "3-tier smart gate + Serper / hybrid arXiv Atom API",
            "voice_tts": "Microsoft Edge Neural TTS (19 Voices, 8 Languages)",
            "image_generation": "Gemini / DigitalOcean (provider billing applies)",
            "memory": "L1 (8 msgs) · L2 (768-dim vector facts + decay) · L3 (pgvector guild/global lore)",
            "ssrf_protection": "Active (DNS Filter & Private IP Blocking)",
            "multimodal": "Voice Notes (Urdu/English/etc), PDFs, DOCX, Code, Images",
        },
    }
