"""Load and validate inventory from a replaceable source.
Read JSON or Excel price sheets off the event loop and retain the last good workbook.
"""

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from shutil import copyfileobj
from tempfile import NamedTemporaryFile
from typing import BinaryIO, Protocol

from openpyxl import load_workbook
from pydantic import ValidationError

from app.inventory.models import Inventory, Project, Unit


logger = logging.getLogger(__name__)
RELOAD_INTERVAL = 30
PROJECT_JSON_FIELDS = {"wings", "amenities", "contact_numbers", "price_sheet", "unconfirmed"}
InventoryView = Inventory | Callable[[], Inventory]


class InventorySource(Protocol):
    async def load(self) -> Inventory: ...


class JsonSource:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    async def load(self) -> Inventory:
        data = {}
        for name in ("projects", "units"):
            path = self.directory / f"{name}.json"
            try:
                data[name] = json.loads(await asyncio.to_thread(path.read_text, encoding="utf-8-sig"))
            except (OSError, ValueError) as error:
                raise ValueError(f"Cannot read inventory file {path}: {error}") from None
        try:
            return Inventory.model_validate(data)
        except ValidationError as error:
            details = error.errors(include_input=False, include_url=False)
            problems = (f"{item['loc']}: {item['msg']}" for item in details)
            raise ValueError(f"Invalid inventory in {self.directory}: " + "; ".join(problems)) from None


@dataclass(frozen=True)
class SkippedRow:
    sheet: str
    row: int
    reason: str


@dataclass(frozen=True)
class InventoryStatus:
    rows_loaded: dict[str, int]
    rows_skipped: list[SkippedRow]
    loaded_at: datetime

    @classmethod
    def for_inventory(cls, inventory: Inventory, skipped: list[SkippedRow]) -> "InventoryStatus":
        return cls({"Projects": len(inventory.projects), "Units": len(inventory.units)},
                   skipped, datetime.now(UTC))


class WorkbookError(ValueError):
    def __init__(self, message: str, skipped: list[SkippedRow] | None = None) -> None:
        super().__init__(message)
        self.skipped = skipped or []


def _sheet_rows(workbook, name: str, required: set[str]):
    if name not in workbook.sheetnames:
        raise WorkbookError(f"Missing {name} sheet")
    rows = workbook[name].values
    headers = [value.strip() if isinstance(value, str) else value
               for value in next(rows, ())]
    named = [header for header in headers if header]
    if len(named) != len(set(named)):
        raise WorkbookError(f"Duplicate column names in {name}")
    missing = required.difference(named)
    if missing:
        raise WorkbookError(f"Missing columns in {name}: {', '.join(sorted(missing))}")
    for number, values in enumerate(rows, start=2):
        if all(value is None or value == "" for value in values):
            continue
        yield number, {key: value for key, value in zip(headers, values) if key}


def _validation_reason(error: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(map(str, item['loc']))}: {item['msg']}" if item["loc"] else item["msg"]
        for item in error.errors(include_input=False, include_url=False, include_context=False)
    )


def _read_rows(workbook) -> tuple[Inventory, list[SkippedRow]]:
    skipped: list[SkippedRow] = []
    projects: dict[str, Project] = {}
    units: dict[tuple[str, str], Unit] = {}
    required_project = {name for name, field in Project.model_fields.items() if field.is_required()}

    for number, row in _sheet_rows(workbook, "Projects", required_project):
        try:
            for field in PROJECT_JSON_FIELDS.intersection(row):
                if row[field] is None and field != "wings":
                    del row[field]
                elif row[field] is not None:
                    try:
                        row[field] = json.loads(row[field])
                    except (TypeError, ValueError):
                        raise WorkbookError(f"{field} must contain JSON") from None
            project = Project.model_validate(row)
            if not project.id.strip():
                raise WorkbookError("Missing id")
            if project.id in projects:
                raise WorkbookError("Duplicate project id")
            projects[project.id] = project
        except (WorkbookError, ValidationError) as error:
            reason = _validation_reason(error) if isinstance(error, ValidationError) else str(error)
            skipped.append(SkippedRow("Projects", number, reason))

    required_unit = {name for name, field in Unit.model_fields.items() if field.is_required()}
    for number, row in _sheet_rows(workbook, "Units", required_unit):
        try:
            for key in ("wing", "flat_no"):
                value = row[key]
                if value is None or not str(value).strip():
                    raise WorkbookError(f"Missing {key}")
                if isinstance(value, (str, int)) and not isinstance(value, bool):
                    row[key] = str(value).strip()
            status = row["status"]
            if isinstance(status, str):
                row["status"] = status.strip().lower()
            for field in ("base_price", "gst", "light_water", "legal", "maintenance", "reg_stamp", "total"):
                if isinstance(row[field], bool):
                    raise WorkbookError(f"{field} must be a number")
            unit = Unit.model_validate(row)
            key = (unit.wing, unit.flat_no)
            if key in units:
                raise WorkbookError("Duplicate flat key")
            project = projects.get(unit.project_id)
            if project is None or unit.wing not in project.wings:
                raise WorkbookError("Unknown project or wing")
            units[key] = unit
        except (WorkbookError, ValidationError) as error:
            reason = _validation_reason(error) if isinstance(error, ValidationError) else str(error)
            skipped.append(SkippedRow("Units", number, reason))

    if not projects:
        raise WorkbookError("Workbook has no valid project rows", skipped)
    # Skipped rows can hide flats, including ones with an unreadable type or status.
    inventory = Inventory(
        projects=list(projects.values()),
        units=list(units.values()),
        availability_counts_complete=not skipped,
    )
    return inventory, skipped


def _read_workbook(path: Path) -> tuple[Inventory, list[SkippedRow]]:
    try:
        # Use a file handle so validation also works on the staged upload.
        with path.open("rb") as stream:
            workbook = load_workbook(stream, read_only=True, data_only=True, keep_links=False)
            try:
                return _read_rows(workbook)
            finally:
                workbook.close()
    except (OSError, WorkbookError):
        raise
    except Exception as error:
        # Malformed workbooks can fail in the ZIP, XML, or Excel parser.
        raise WorkbookError(f"Cannot read Excel workbook ({type(error).__name__})") from error


class ExcelSource:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = asyncio.Lock()
        self._mtime: int | None = None
        self._next_check = 0.0
        self._inventory: Inventory | None = None
        self.status: InventoryStatus | None = None

    def current(self) -> Inventory:
        if self._inventory is None:
            raise RuntimeError("Excel inventory has not loaded")
        return self._inventory

    def _activate(self, inventory: Inventory, skipped: list[SkippedRow]) -> InventoryStatus:
        self._inventory = inventory
        self.status = InventoryStatus.for_inventory(inventory, skipped)
        if skipped:
            logger.warning("Excel inventory skipped %d rows", len(skipped))
        return self.status

    async def load(self) -> Inventory:
        async with self._lock:
            clock = asyncio.get_running_loop()
            if self._inventory is not None and clock.time() < self._next_check:
                return self._inventory
            self._next_check = clock.time() + RELOAD_INTERVAL
            try:
                stat = await asyncio.to_thread(self.path.stat)
                if stat.st_mtime_ns != self._mtime:
                    try:
                        inventory, skipped = await asyncio.to_thread(_read_workbook, self.path)
                    except WorkbookError:
                        self._mtime = stat.st_mtime_ns
                        raise
                    self._activate(inventory, skipped)
                    self._mtime = stat.st_mtime_ns
            except (OSError, WorkbookError) as error:
                logger.error("Excel inventory load failed: %s", error)
                if self._inventory is None:
                    self._mtime = None
                    raise
            return self.current()

    async def watch(self) -> None:
        while True:
            await asyncio.sleep(RELOAD_INTERVAL)
            await self.load()

    def _replace_workbook(self, upload: BinaryIO) -> tuple[Inventory, list[SkippedRow], int]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        staged = NamedTemporaryFile(dir=self.path.parent, suffix=".xlsx", delete=False)
        temporary = Path(staged.name)
        try:
            with staged:
                copyfileobj(upload, staged)
            inventory, skipped = _read_workbook(temporary)
            if skipped:
                raise WorkbookError("Workbook contains invalid rows", skipped)
            mtime = temporary.stat().st_mtime_ns
            temporary.replace(self.path)
            return inventory, skipped, mtime
        finally:
            temporary.unlink(missing_ok=True)

    async def upload(self, upload: BinaryIO) -> InventoryStatus:
        async with self._lock:
            # Finish activation even if the request is cancelled during the disk write.
            async def replace_and_activate() -> InventoryStatus:
                inventory, skipped, self._mtime = await asyncio.to_thread(self._replace_workbook, upload)
                return self._activate(inventory, skipped)

            task = asyncio.create_task(replace_and_activate())
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise
