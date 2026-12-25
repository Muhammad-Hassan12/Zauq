"""API Router for Phase 7 Human-in-the-Loop Side-Effect Actions."""

import logging
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Request
from backend.actions.models import (
    PendingAction,
    PendingActionPublic,
    ActionCreateRequest,
    ActionApproveRequest,
    ActionDenyRequest,
)
from backend.actions.service import action_service
from backend.middleware.admin_auth import require_admin_token
from backend.tools.executor import tool_executor

logger = logging.getLogger("zauq.routers.actions")

router = APIRouter(prefix="/api/actions", tags=["actions"])


@router.post("/create", response_model=PendingAction, dependencies=[Depends(require_admin_token)])
async def create_action(req: ActionCreateRequest) -> PendingAction:
    """Stage a new pending action requiring human confirmation (admin/internal only)."""
    try:
        return await action_service.create_action(
            channel_id=req.channel_id,
            user_id=req.user_id,
            tool_name=req.tool_name,
            arguments=req.arguments,
            guild_id=req.guild_id,
            risk=req.risk,
            ttl_seconds=req.ttl_seconds,
        )
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except RuntimeError as re_err:
        logger.warning("Pending action storage unavailable: %s", re_err)
        raise HTTPException(status_code=503, detail="Pending action storage is currently unavailable.")


@router.get("/{action_id}", response_model=PendingActionPublic)
async def get_action(action_id: str) -> PendingActionPublic:
    """Fetch public status and details of a pending action (omits HMAC signature)."""
    action = await action_service.get_action(action_id)
    if not action:
        raise HTTPException(status_code=404, detail=f"Action '{action_id}' not found.")
    return PendingActionPublic.model_validate(action.model_dump(exclude={"signature"}))


@router.post("/{action_id}/approve")
async def approve_and_execute_action(
    action_id: str,
    req: ActionApproveRequest,
    request: Request,
) -> dict[str, Any]:
    """Approve and execute a staged action (single-use)."""
    if req.is_admin:
        await require_admin_token(request)

    try:
        approved_action = await action_service.approve_action(
            action_id=action_id,
            user_id=req.user_id,
            signature=req.signature,
            is_admin=req.is_admin,
            require_signature=True,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Action not found.")
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))

    tool_result = await action_service.execute_approved_action(action_id, tool_executor)
    refreshed = await action_service.get_action(action_id)
    final_action = refreshed or approved_action

    return {
        "action": final_action.model_dump(exclude={"signature"}),
        "execution": {
            "success": tool_result.success,
            "content": tool_result.content,
            "error": tool_result.error,
            "duration_ms": tool_result.duration_ms,
        },
    }


@router.post("/{action_id}/deny")
async def deny_action(
    action_id: str,
    req: ActionDenyRequest,
    request: Request,
) -> dict[str, Any]:
    """Deny a staged action."""
    if req.is_admin:
        await require_admin_token(request)

    try:
        denied_action = await action_service.deny_action(
            action_id=action_id,
            user_id=req.user_id,
            is_admin=req.is_admin,
        )
        return {"action": denied_action.model_dump(exclude={"signature"}), "status": "denied"}
    except KeyError:
        raise HTTPException(status_code=404, detail="Action not found.")
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
