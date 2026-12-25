import datetime
import logging
import uuid
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from backend.memory.db import db_helper

logger = logging.getLogger("zauq.reminders")

router = APIRouter(prefix="/api/reminders", tags=["Reminders"])


def _validate_uuid(value: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=400, detail="Invalid reminder_id.")


class CreateReminderRequest(BaseModel):
    guild_id: str = Field(..., min_length=1, max_length=30)
    channel_id: str = Field(..., min_length=1, max_length=30)
    user_id: str = Field(..., min_length=1, max_length=30)
    message: str = Field(..., min_length=1, max_length=1000)
    in_minutes: int = Field(..., ge=1, le=10080)


@router.post("/create")
async def create_reminder(req: CreateReminderRequest):
    if not db_helper.supabase:
        raise HTTPException(status_code=503, detail="Database not attached.")

    try:
        remind_dt = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=req.in_minutes)).isoformat()
        payload = {
            "guild_id": req.guild_id,
            "channel_id": req.channel_id,
            "user_id": req.user_id,
            "message": req.message,
            "remind_at": remind_dt,
            "delivered": False,
        }
        res = await db_helper._run_db(
            lambda: db_helper.supabase.table("scheduled_reminders").insert(payload).execute(),
            op_name="create_reminder",
        )
        return {"status": "success", "in_minutes": req.in_minutes, "data": res.data[0] if (res and res.data) else payload}
    except Exception as e:
        logger.error("Failed to create reminder: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Failed to create reminder.")


@router.get("/pending")
async def get_pending_reminders():
    if not db_helper.supabase:
        return {"reminders": []}

    try:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        now_str = now_utc.isoformat()
        stale_cutoff = (now_utc - datetime.timedelta(minutes=5)).isoformat()
        # Recover any reminders stuck in-flight >5 minutes if delivering_at exists
        try:
            await db_helper._run_db(
                lambda: db_helper.supabase.table("scheduled_reminders")
                    .update({"delivering": False, "delivering_at": None})
                    .eq("delivered", False)
                    .eq("delivering", True)
                    .lte("delivering_at", stale_cutoff)
                    .execute(),
                default=None,
                degrade_on_error=True,
                op_name="recover_stale_reminders",
            )
        except Exception:
            pass

        res = await db_helper._run_db(
            lambda: db_helper.supabase.table("scheduled_reminders")
                .select("*")
                .lte("remind_at", now_str)
                .eq("delivered", False)
                .eq("delivering", False)
                .order("remind_at", desc=False)
                .limit(20)
                .execute(),
            default=None,
            degrade_on_error=True,
            op_name="get_pending_reminders",
        )
        return {"reminders": (res.data or []) if res else []}
    except Exception as e:
        logger.error("Failed to fetch pending reminders: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Failed to fetch pending reminders.")


@router.post("/mark_delivering")
async def mark_reminder_delivering(reminder_id: str = Query(..., max_length=64), reset: bool = Query(False)):
    """Atomically claim a reminder as in-flight (or reset=true to release after send failure)."""
    valid_id = _validate_uuid(reminder_id)
    if not db_helper.supabase:
        return {"status": "success", "claimed": True}

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    try:
        def _do_update(include_lease: bool):
            update_payload = {"delivering": not reset}
            if include_lease:
                update_payload["delivering_at"] = None if reset else now_iso
            q = (
                db_helper.supabase.table("scheduled_reminders")
                .update(update_payload)
                .eq("reminder_id", valid_id)
                .eq("delivered", False)
            )
            if not reset:
                q = q.eq("delivering", False)
            return q.execute()

        try:
            res = await db_helper._run_db(lambda: _do_update(True), op_name="mark_reminder_delivering")
        except Exception as lease_err:
            if "delivering_at" in str(lease_err) or "42703" in str(lease_err) or "PGRST204" in str(lease_err):
                res = await db_helper._run_db(lambda: _do_update(False), op_name="mark_reminder_delivering_compat")
            else:
                raise
        rows = (res.data or []) if res else []
        return {"status": "success", "claimed": bool(rows), "data": rows}
    except Exception as e:
        logger.error("Failed to mark reminder as delivering: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Failed to update reminder status.")


@router.post("/mark_delivered")
async def mark_reminder_delivered(reminder_id: str = Query(..., max_length=64)):
    valid_id = _validate_uuid(reminder_id)
    if not db_helper.supabase:
        return {"status": "success"}

    try:
        try:
            res = await db_helper._run_db(
                lambda: db_helper.supabase.table("scheduled_reminders")
                    .update({"delivered": True, "delivering": False, "delivering_at": None})
                    .eq("reminder_id", valid_id)
                    .execute(),
                op_name="mark_reminder_delivered",
            )
        except Exception as lease_err:
            if "delivering_at" in str(lease_err) or "42703" in str(lease_err) or "PGRST204" in str(lease_err):
                res = await db_helper._run_db(
                    lambda: db_helper.supabase.table("scheduled_reminders")
                        .update({"delivered": True, "delivering": False})
                        .eq("reminder_id", valid_id)
                        .execute(),
                    op_name="mark_reminder_delivered_compat",
                )
            else:
                raise
        return {"status": "success", "data": (res.data or []) if res else []}
    except Exception as e:
        logger.error("Failed to mark reminder as delivered: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Failed to update reminder status.")
