import json
import logging
from fastapi import APIRouter, HTTPException, BackgroundTasks, Depends, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from typing import List, Dict, Optional, Any, Literal

from backend.memory.db import db_helper
from backend.middleware.admin_auth import require_admin_token

logger = logging.getLogger("zauq.chat")

router = APIRouter(prefix="/api/chat", tags=["Chat Engine"])

class ChatMessage(BaseModel):
    role: Literal["user", "assistant", "system"]
    content: str

class AttachmentItem(BaseModel):
    filename: str = Field(..., max_length=255)
    content_type: Optional[str] = Field(default="", max_length=128)
    bytes_b64: Optional[str] = None

    @field_validator("bytes_b64")
    @classmethod
    def _validate_bytes_b64(cls, v):
        if v is not None and len(v) > 14_000_000:
            raise ValueError("Attachment exceeds maximum allowed size (10 MB).")
        return v

class ParticipantItem(BaseModel):
    user_id: str
    username: str
    display_name: Optional[str] = None
    global_name: Optional[str] = None


class ChatRequest(BaseModel):
    channel_id: str
    guild_id: Optional[str] = None
    user_id: Optional[str] = None
    user_name: Optional[str] = None
    user_display_name: Optional[str] = None
    participants: Optional[List[ParticipantItem]] = None
    messages: List[Dict[str, Any]]
    mode_override: Optional[str] = None
    attachments: Optional[List[AttachmentItem]] = None
    enable_web_search: Optional[bool] = None
    deep_search: Optional[bool] = False
    search_category: Optional[str] = "all"
    search_query: Optional[str] = None
    bypass_cache: bool = False
    file_generation: bool = False

    @field_validator('participants')
    @classmethod
    def _validate_participants(cls, v):
        if v is None:
            return v
        return v[:20]

    @field_validator('messages')
    @classmethod
    def _validate_messages(cls, v):
        """Validate message dicts: required fields, valid roles, size limits."""
        valid_roles = {"user", "assistant", "system"}
        if len(v) > 50:
            raise ValueError("Too many messages in request. Maximum is 50.")
        for i, msg in enumerate(v):
            if "role" not in msg or "content" not in msg:
                raise ValueError(f"Message at index {i} must have 'role' and 'content' keys")
            if msg["role"] not in valid_roles:
                raise ValueError(f"Message at index {i} has invalid role '{msg['role']}'. Must be one of: {valid_roles}")
            content = msg["content"]
            if isinstance(content, str):
                if len(content) > 15000:
                    raise ValueError(f"Message at index {i} content exceeds maximum length of 15,000 characters.")
            elif content is not None:
                import json as _json
                if len(_json.dumps(content, ensure_ascii=False)) > 15000:
                    raise ValueError(f"Message at index {i} content exceeds maximum serialized size of 15,000 characters.")
        return v

    @field_validator('attachments')
    @classmethod
    def _validate_attachments(cls, v):
        """Limit attachment count and total combined payload size."""
        if v is None:
            return v
        if len(v) > 4:
            raise ValueError("Too many attachments. Maximum is 4 per request.")
        total_b64 = sum(len(att.bytes_b64 or "") for att in v)
        if total_b64 > 28_000_000:
            raise ValueError("Combined attachments exceed maximum allowed size (20 MB).")
        return v

class ChannelProfileRequest(BaseModel):
    channel_id: Optional[str] = Field(default=None, max_length=30)
    guild_id: Optional[str] = Field(default=None, max_length=30)
    scope: Optional[str] = "channel"  # 'channel' or 'server'
    operating_mode: Literal["dev", "hangout"]
    temperature: Optional[float] = Field(default=None, ge=0.0, le=2.0)
    allow_code_exec: Optional[bool] = None
    thinking_enabled: Optional[bool] = None

@router.post("/profile", dependencies=[Depends(require_admin_token)])
async def update_channel_profile(req: ChannelProfileRequest):
    try:
        temp = req.temperature if req.temperature is not None else (0.2 if req.operating_mode == "dev" else 0.85)
        allow_exec = req.allow_code_exec if req.allow_code_exec is not None else (req.operating_mode == "dev")
        scope = (req.scope or "channel").lower()

        if scope in ["server", "community", "guild"]:
            if not req.guild_id or req.guild_id == "dm":
                raise HTTPException(status_code=400, detail="Server scope requires a valid guild_id.")
            res = await db_helper.upsert_guild_config(
                guild_id=req.guild_id,
                default_mode=req.operating_mode
            )
            return {"status": "success", "scope": "server", "data": res}
        else:
            if not req.channel_id:
                raise HTTPException(status_code=400, detail="channel_id is required for channel-scoped configuration.")
            # Preserve existing thinking_enabled unless explicitly set
            existing_profile = await db_helper.get_channel_profile(req.channel_id) or {}
            allow_exec = req.allow_code_exec if req.allow_code_exec is not None else existing_profile.get('allow_code_exec', req.operating_mode == 'dev')
            thinking = req.thinking_enabled if req.thinking_enabled is not None else existing_profile.get("thinking_enabled", False)
            res = await db_helper.upsert_channel_profile(
                channel_id=req.channel_id,
                guild_id=req.guild_id or "dm",
                operating_mode=req.operating_mode,
                temperature=temp,
                allow_code_exec=allow_exec,
                thinking_enabled=thinking
            )
            return {"status": "success", "scope": "channel", "data": res}
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=500, detail="Operation failed. Please try again.")

@router.post("/profile/reset", dependencies=[Depends(require_admin_token)])
async def reset_channel_profile(channel_id: str = Query(..., max_length=30)):
    """Deletes a channel mode override so the channel inherits the community server default mode."""
    success = await db_helper.delete_channel_profile(channel_id)
    return {
        "status": "success",
        "channel_id": channel_id,
        "cleared": success,
        "detail": "Channel mode override cleared. Channel will now inherit the community server default mode."
    }

class ThinkingToggleRequest(BaseModel):
    channel_id: str = Field(..., max_length=30)
    guild_id: Optional[str] = Field(default=None, max_length=30)
    thinking_enabled: bool

@router.post("/thinking", dependencies=[Depends(require_admin_token)])
async def toggle_thinking_mode(req: ThinkingToggleRequest):
    """
    Toggle Gemini thinking/reasoning mode for a specific channel.
    Preserves all existing channel profile settings (mode, temperature, etc.).
    """
    try:
        from backend.routers.model import get_model_status
        from backend.models.capabilities import supports_thinking
        selection = await get_model_status(req.channel_id, req.guild_id)
        supported = supports_thinking(selection['provider'], selection['model_name'])
        res = await db_helper.set_channel_thinking(
            channel_id=req.channel_id,
            guild_id=req.guild_id or "dm",
            enabled=req.thinking_enabled
        )
        return {
            "status": "success",
            "channel_id": req.channel_id,
            "thinking_enabled": req.thinking_enabled,
            "thinking_effective": req.thinking_enabled and supported,
            "thinking_supported": supported,
            "detail": 'Native thinking requested for supported models.' if supported else 'Preference saved; selected model has no verified native thinking control.',
            "data": res
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail="Operation failed. Please try again.")

class PersonaUpdateRequest(BaseModel):
    channel_id: str
    guild_id: Optional[str] = None
    prompt: Optional[str] = None


@router.get("/persona")
async def get_channel_persona(channel_id: str = Query(..., max_length=30), guild_id: Optional[str] = Query(None, max_length=30)):
    profile = await db_helper.get_channel_profile(channel_id)
    guild_cfg = await db_helper.get_guild_config(guild_id) if (guild_id and guild_id != "dm") else None
    mode = (profile or {}).get("operating_mode") or (guild_cfg or {}).get("default_mode") or "hangout"
    custom = (profile or {}).get("system_persona_prompt")
    return {
        "channel_id": channel_id,
        "mode": mode,
        "custom_persona": custom,
        "is_custom": bool(custom),
    }


@router.post("/persona", dependencies=[Depends(require_admin_token)])
async def update_channel_persona(req: PersonaUpdateRequest):
    if req.prompt is not None and len(req.prompt) > 3000:
        raise HTTPException(status_code=400, detail="Custom persona prompt must be 3,000 characters or fewer.")
    try:
        res = await db_helper.set_channel_persona(
            channel_id=req.channel_id,
            guild_id=req.guild_id or "dm",
            prompt=req.prompt,
        )
        clean_prompt = res.get("system_persona_prompt")
        return {
            "status": "success",
            "channel_id": req.channel_id,
            "custom_persona": clean_prompt,
            "is_custom": bool(clean_prompt),
            "persisted": res.get("_persisted", True),
        }
    except Exception as e:
        logger.error(f"Failed to update channel persona: {e}")
        raise HTTPException(status_code=500, detail="Failed to update channel persona.")


from backend.chat.context_builder import context_builder, DEV_PERSONA_SEED, HANGOUT_PERSONA_SEED
from backend.chat.orchestrator import chat_orchestrator

async def _build_chat_context(req: ChatRequest) -> tuple[str, str, float, str, str, bool, bool]:
    """
    Returns: (persona, mode, temp, provider, model_name, enable_search, thinking_enabled)
    Delegates to context_builder for backward compatibility.
    """
    ctx = await context_builder.build(req)
    return (
        ctx.persona,
        ctx.mode,
        ctx.temperature,
        ctx.provider,
        ctx.model_name,
        ctx.enable_search,
        ctx.thinking_enabled,
    )

@router.post("")
async def chat_completion(req: ChatRequest, background_tasks: BackgroundTasks):
    try:
        return await chat_orchestrator.run(req, background_tasks)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Chat completion error: {e}")
        raise HTTPException(status_code=500, detail="An unexpected error occurred. Please try again.")


@router.post("/stream")
async def chat_completion_stream(req: ChatRequest, background_tasks: BackgroundTasks = None):
    """Chunk the complete, sanitized answer from the shared orchestration path.

    Generation is buffered so tools, fallback, attachments and secret redaction
    finish before any answer bytes are sent. Native provider streaming remains
    available through ModelRouter.generate_stream for direct integrations.
    """
    import json
    background_tasks = background_tasks or BackgroundTasks()
    payload = await chat_completion(req, background_tasks)

    async def event_generator():
        for offset in range(0, len(payload["response"]), 1024):
            yield payload["response"][offset:offset + 1024]

    metadata = {key: payload[key] for key in (
        "provider", "model", "request_id", "fallback_triggered", "incomplete", "tool_steps"
    ) if key in payload}
    return StreamingResponse(
        event_generator(), media_type="text/plain; charset=utf-8", background=background_tasks,
        headers={"X-Zauq-Metadata": json.dumps(metadata, ensure_ascii=True)},
    )
