"""Filter flats and summarize the matching unit types for agent tools.
Keep prices sourced from whole-rupee rows and the tool output compact.
"""

from collections import Counter
from decimal import Decimal
from itertools import groupby

from app.inventory.models import Inventory, Unit


def find_units(
    inventory: Inventory,
    bhk: int | None = None,
    max_budget_lakh: float | None = None,
    wing: str | None = None,
    query: str | None = None,
) -> list[Unit]:
    terms = (query or "").casefold().split()
    projects = {
        project.id: " ".join(filter(None, (
            project.id, project.project_name, project.builder, project.locality, project.city,
        ))).casefold()
        for project in inventory.projects
    }
    budget = Decimal(str(max_budget_lakh)) * 100_000 if max_budget_lakh is not None else None
    return [
        unit for unit in inventory.units
        if (bhk is None or unit.bhk == bhk)
        and (budget is None or unit.total <= budget)
        and (wing is None or unit.wing.casefold() == wing.strip().casefold())
        and all(term in projects[unit.project_id] for term in terms)
    ]


def get_unit(inventory: Inventory, wing: str, flat_no: str) -> Unit | None:
    wing = wing.strip().casefold()
    return next(
        (unit for unit in inventory.units
         if unit.wing.casefold() == wing and unit.flat_no == flat_no.strip()),
        None,
    )


def _flat_numbers(units: list[Unit]) -> str:
    # Keep gaps explicit when flats share the same last two digits.
    numbers = sorted(int(unit.flat_no) for unit in units if unit.flat_no.isdecimal())
    ranges = []
    for _, stack in groupby(sorted(numbers, key=lambda number: number % 100), lambda n: n % 100):
        start = end = next(stack)
        for number in stack:
            if number != end + 100:
                ranges.append((start, end))
                start = number
            end = number
        ranges.append((start, end))
    labels = [str(start) if start == end else f"{start}–{end}/100"
              for start, end in sorted(ranges)]
    labels.extend(unit.flat_no for unit in units if not unit.flat_no.isdecimal())
    return ",".join(labels)


def format_lakh(rupees: int) -> str:
    whole, remainder = divmod(rupees, 100_000)
    fraction = f"{remainder:05d}".rstrip("0").ljust(2, "0")
    return f"₹{whole}.{fraction}"


def _price_range(prices: list[int]) -> str:
    lowest, highest = min(prices), max(prices)
    return format_lakh(lowest) if lowest == highest else f"{format_lakh(lowest)}–{format_lakh(highest)}"


def _full_range(prices: list[int]) -> str:
    lowest, highest = min(prices), max(prices)
    start = format_lakh(lowest)
    return start if lowest == highest else f"{start}-{format_lakh(highest).removeprefix('₹')}"


def summarize_types(
    inventory: Inventory, units: list[Unit], limit: int = 6, max_budget_lakh: float | None = None,
) -> str:
    grouped: dict[tuple[str, str], list[Unit]] = {}
    for unit in sorted(units, key=lambda row: row.total):
        grouped.setdefault((unit.project_id, unit.type_id), []).append(unit)
    # The range and budget warning use the full project, even if only one type matches.
    project_prices: dict[str, dict[int, list[int]]] = {}
    type_statuses: dict[tuple[str, str], Counter[str]] = {}
    for unit in inventory.units:
        project_prices.setdefault(unit.project_id, {}).setdefault(unit.bhk, []).append(unit.total)
        type_statuses.setdefault((unit.project_id, unit.type_id), Counter())[unit.status] += 1
    budget = Decimal(str(max_budget_lakh)) * 100_000 if max_budget_lakh is not None else None
    projects = {project.id: project for project in inventory.projects}
    lines = []
    for project_id, types in groupby(list(grouped.values())[:limit], lambda rows: rows[0].project_id):
        project = projects[project_id]
        lines.append(
            f"{project.project_name} | {project.builder or 'not available'} | "
            f"locality: {project.locality or 'not available'} | possession: "
            f"{project.possession or 'not available'} | Tool project_id: {project.id}"
        )
        by_bhk = project_prices[project_id]
        prices = [price for totals in by_bhk.values() for price in totals]
        ranges = ", ".join(f"{bhk}BHK {_full_range(totals)} lakh"
                           for bhk, totals in sorted(by_bhk.items()))
        lines.append(f"Full range: {ranges} | Overall {_full_range(prices)} lakh")
        if budget is not None and budget > max(prices):
            lines.append("Budget is above every price here; do not say it fits.")
        for rows in types:
            unit = rows[0]
            counts = type_statuses[(project_id, unit.type_id)]
            if inventory.availability_counts_complete and not counts["unknown"]:
                availability = f"{counts['available']} available across the entire flat type"
            else:
                availability = "availability unknown for the full flat type"
            base = _price_range([row.base_price for row in rows])
            total = _price_range([row.total for row in rows])
            lines.append(
                f"Wing {unit.wing} {unit.bhk}BHK {unit.area_sqft} sqft | "
                f"{len(rows)} flats {_flat_numbers(rows)} | "
                f"{base}→{total} lakh | {availability}"
            )
    return "\n".join(lines)
