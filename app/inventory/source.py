"""Load and validate inventory from a replaceable source.
Read JSON price sheets off the event loop during application startup.
"""

import asyncio
import json
from pathlib import Path
from typing import Protocol

from pydantic import ValidationError

from app.inventory.models import Inventory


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
