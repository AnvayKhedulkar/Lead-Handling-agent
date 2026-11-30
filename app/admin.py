"""Expose token-protected lead queries and handoff controls.
Use the pipeline lock so a handoff change takes effect between replies.
"""

import hmac

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.store import db as store


async def verify_admin_token(request: Request) -> None:
    expected = request.app.state.settings.admin_token.get_secret_value()
    provided = request.headers.get("X-Admin-Token", "")
    if not expected or not hmac.compare_digest(expected.encode(), provided.encode()):
        raise HTTPException(status_code=403, detail="Invalid admin token")


router = APIRouter(prefix="/admin", dependencies=[Depends(verify_admin_token)])


class HandoffRequest(BaseModel):
    reason: str | None = None


@router.get("/leads")
async def list_leads(request: Request) -> list[dict]:
    return await store.list_leads(request.app.state.db)


@router.get("/leads/{phone}")
async def get_lead(request: Request, phone: str) -> dict:
    lead = await store.get_lead(request.app.state.db, phone)
    if lead is None:
        raise HTTPException(status_code=404, detail="Lead not found")
    return lead


@router.post("/handoff/{phone}/start")
async def start_handoff(
    request: Request, phone: str, body: HandoffRequest | None = None
) -> dict:
    state = request.app.state
    async with state.debouncer.lock_for(phone):
        until = await store.start_handoff(
            state.db, phone, state.settings.handoff_hours, body.reason if body else None
        )
    return {"active": True, "until": until}


@router.post("/handoff/{phone}/release")
async def release_handoff(request: Request, phone: str) -> dict:
    state = request.app.state
    async with state.debouncer.lock_for(phone):
        await store.release_handoff(state.db, phone)
    return {"active": False}
