"""Exercise Excel inventory with generated workbooks and the real admin routes.
Verify that agent searches see uploads without restarting the app.
"""

import asyncio
import logging
import os
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from langchain_core.messages import AIMessage, ToolMessage
from openpyxl import load_workbook

from app.config import Settings
from app.inventory import source as sources
from app.inventory.search import find_units, summarize_types
from app.inventory.source import ExcelSource, JsonSource
from app.main import create_app
from scripts.export_inventory_xlsx import write_workbook
from test_agent import ScriptedModel, call_tool
from test_owner_handoff import outbox
from test_pipeline import ADMIN, post


pytestmark = pytest.mark.asyncio
MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@pytest_asyncio.fixture
async def workbook(tmp_path, fictional_inventory_dir):
    path = tmp_path / "inventory.xlsx"
    inventory = await JsonSource(fictional_inventory_dir).load()
    write_workbook(inventory, path)
    return path, inventory


def edit_workbook(path: Path, *changes: tuple[str, int, str, object]) -> None:
    original_mtime = path.stat().st_mtime_ns
    book = load_workbook(path)
    for sheet_name, row, column, value in changes:
        sheet = book[sheet_name]
        headers = [cell.value for cell in sheet[1]]
        sheet.cell(row, headers.index(column) + 1).value = value
    book.save(path)
    book.close()
    # Assign a distinct mtime even when writes occur within one filesystem clock tick.
    updated_time = original_mtime + 1_000_000_000
    os.utime(path, ns=(updated_time, updated_time))


async def test_export_round_trips(workbook):
    path, expected = workbook
    excel = ExcelSource(path)
    assert await excel.load() == expected
    assert excel.status.rows_loaded == {"Projects": len(expected.projects), "Units": len(expected.units)}
    assert excel.status.rows_skipped == []
    assert excel.status.loaded_at.utcoffset().total_seconds() == 0


async def test_invalid_rows_are_skipped_and_reported(workbook):
    path, expected = workbook
    edit_workbook(
        path,
        ("Units", 2, "wing", None),
        ("Units", 3, "flat_no", " "),
        ("Units", 4, "total", 1),
        ("Units", 5, "base_price", "ask owner"),
        ("Units", 7, "flat_no", expected.units[4].flat_no),
    )
    excel = ExcelSource(path)
    inventory = await excel.load()
    assert len(inventory.units) == len(expected.units) - 5
    assert [(issue.sheet, issue.row) for issue in excel.status.rows_skipped] == [
        ("Units", row) for row in (2, 3, 4, 5, 7)
    ]
    for issue, reason in zip(
        excel.status.rows_skipped,
        ("Missing wing", "Missing flat_no", "total must be", "base_price", "Duplicate flat key"),
        strict=True,
    ):
        assert reason in issue.reason


async def test_watch_reloads_and_preserves_last_good_inventory(workbook, monkeypatch, caplog):
    path, expected = workbook
    excel = ExcelSource(path)
    await excel.load()
    edit_workbook(path, ("Units", 2, "status", "aVaILaBle"))
    assert (await excel.load()).units[0].status == expected.units[0].status
    monkeypatch.setattr(sources, "RELOAD_INTERVAL", 0.01)
    excel._next_check = 0
    watcher = asyncio.create_task(excel.watch())
    try:
        async with asyncio.timeout(2):
            while excel.current().units[0].status != "available":
                await asyncio.sleep(0.01)
        last_status = excel.status
        path.write_bytes(b"corrupt workbook")
        with caplog.at_level(logging.ERROR, logger=sources.__name__):
            async with asyncio.timeout(2):
                while "Excel inventory load failed" not in caplog.text:
                    await asyncio.sleep(0.01)
        assert excel.current().units[0].status == "available"
        assert excel.status == last_status
    finally:
        watcher.cancel()
        with pytest.raises(asyncio.CancelledError):
            await watcher


async def test_counts_require_known_status_outside_search_filters(workbook):
    _, inventory = workbook
    first = inventory.units[0]
    first.status = "available"
    second = first.model_copy(update={"flat_no": "999", "base_price": 80_000_000,
                                      "total": 80_000_000, "status": "unknown"})
    inventory.units.append(second)
    matches = find_units(inventory, bhk=1, max_budget_lakh=50)
    assert first in matches and second not in matches
    assert "availability unknown" in summarize_types(inventory, matches)
    assert "1 available" not in summarize_types(inventory, matches)
    second.status = "available"
    assert "2 available across the entire flat type" in summarize_types(inventory, matches)
    inventory.availability_counts_complete = False
    assert "2 available" not in summarize_types(inventory, matches)


async def test_admin_upload_updates_the_running_agent(workbook, tmp_path):
    path, inventory = workbook
    candidate = tmp_path / "upload.xlsx"
    write_workbook(inventory, candidate)
    edit_workbook(candidate, ("Projects", 2, "project_name", "Updated Fern Court"),
                  ("Units", 2, "status", "Booked"))
    settings = Settings(
        _env_file=None, data_dir=tmp_path, inventory_source="excel", inventory_excel_path=path,
        dry_run=True, admin_token="test-admin", webhook_token="test-webhook", debounce_seconds=0.01,
    )
    model = ScriptedModel(messages=iter([
        call_tool("get_unit", {"wing": "A", "flat_no": "101"}),
        AIMessage(content="I checked the price sheet."),
    ]))
    app = create_app(settings, model=model)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        status_url = "/admin/inventory/status"
        upload_url = "/admin/inventory/upload"
        assert (await http.get(status_url)).status_code == 403
        assert (await http.post(upload_url, files={"file": ("upload.xlsx", b"", MIME)})).status_code == 403
        before = (await http.get(status_url, headers=ADMIN)).json()

        accepted = await http.post(
            upload_url, headers=ADMIN, files={"file": ("upload.xlsx", candidate.read_bytes(), MIME)},
        )
        assert accepted.status_code == 200, accepted.text
        active = accepted.json()
        assert active["rows_loaded"] == before["rows_loaded"]
        assert active["loaded_at"] >= before["loaded_at"]
        assert path.read_bytes() == candidate.read_bytes()

        edit_workbook(candidate, ("Units", 2, "status", "unsupported"))
        rejected = await http.post(
            upload_url, headers=ADMIN, files={"file": ("upload.xlsx", candidate.read_bytes(), MIME)},
        )
        assert rejected.status_code == 422
        assert rejected.json()["detail"]["rows_skipped"][0]["row"] == 2
        corrupt = await http.post(upload_url, headers=ADMIN, files={"file": ("corrupt.xlsx", b"bad", MIME)})
        assert corrupt.status_code == 422
        assert (await http.get(status_url, headers=ADMIN)).json() == active
        assert path.read_bytes() != candidate.read_bytes()

        await post(http, "after-upload", "Is flat 101 in wing A available?")
        await outbox(app, settings)
        result = next(message.text for message in model.history[-1] if isinstance(message, ToolMessage))
        assert result.startswith("Updated Fern Court, flat 101")
        assert "Status: booked" in result
