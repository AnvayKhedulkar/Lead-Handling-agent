"""Expose token-protected inventory, lead queries and handoff controls.
Use the pipeline lock so a handoff change takes effect between replies.
"""

import hmac
from dataclasses import asdict
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from pydantic import BaseModel

from app.inventory.source import ExcelSource, InventoryStatus, WorkbookError
from app.store import db as store


async def verify_admin_token(request: Request) -> None:
    expected = request.app.state.settings.admin_token.get_secret_value()
    provided = request.headers.get("X-Admin-Token", "")
    if not expected or not hmac.compare_digest(expected.encode(), provided.encode()):
        raise HTTPException(status_code=403, detail="Invalid admin token")


router = APIRouter(prefix="/admin", dependencies=[Depends(verify_admin_token)])


@router.get("/inventory/status")
async def inventory_status(request: Request) -> InventoryStatus:
    excel: ExcelSource | None = request.app.state.excel_inventory
    if excel:
        await excel.load()
        if excel.status is not None:
            return excel.status
    return request.app.state.initial_inventory_status


@router.post("/inventory/upload")
async def upload_inventory(request: Request, file: UploadFile) -> InventoryStatus:
    excel: ExcelSource | None = request.app.state.excel_inventory
    if excel is None:
        raise HTTPException(status_code=409, detail="Set INVENTORY_SOURCE=excel to upload inventory")
    if Path(file.filename or "").suffix.lower() != ".xlsx":
        raise HTTPException(status_code=422, detail="Upload an .xlsx workbook")
    try:
        return await excel.upload(file.file)
    except WorkbookError as error:
        raise HTTPException(status_code=422, detail={
            "message": str(error),
            "rows_skipped": [asdict(row) for row in error.skipped],
        }) from error
    except OSError as error:
        raise HTTPException(status_code=503, detail="Could not replace the inventory workbook") from error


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
