"""Export the JSON inventory as an editable Excel template.
Use the same column names and value formats as the Excel inventory loader.
"""

import argparse
import asyncio
import json
from pathlib import Path

from openpyxl import Workbook

from app.inventory.models import Inventory, Project, Unit
from app.inventory.source import JsonSource


def write_workbook(inventory: Inventory, output: Path) -> None:
    workbook = Workbook()
    workbook.remove(workbook.active)
    for name, fields, records in (
        ("Projects", Project.model_fields, inventory.projects),
        ("Units", Unit.model_fields, inventory.units),
    ):
        sheet = workbook.create_sheet(name)
        sheet.append(list(fields))
        sheet.freeze_panes = "A2"
        for record in records:
            values = record.model_dump(mode="json")
            sheet.append([
                json.dumps(values[field], ensure_ascii=False)
                if isinstance(values[field], (list, dict)) else values[field]
                for field in fields
            ])
            for cell in sheet[sheet.max_row]:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
    # Exclusive creation protects a client's existing workbook.
    with output.open("xb") as stream:
        workbook.save(stream)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = args.output or args.data_dir / "inventory.xlsx"
    if output.suffix.lower() != ".xlsx":
        parser.error("--output must end in .xlsx")
    try:
        inventory = asyncio.run(JsonSource(args.data_dir).load())
        write_workbook(inventory, output)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(f"Wrote {output}")


if __name__ == "__main__":
    main()
