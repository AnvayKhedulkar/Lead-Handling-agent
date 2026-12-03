"""Verify real price-sheet data and the agent's inventory tool results.
Exercise startup validation with copies of the inventory in a temporary directory.
"""

import json
from pathlib import Path

import aiosqlite
import httpx
import pytest

from app.agent.alerts import OwnerAlerts
from app.agent.tools import build_tools
from app.config import Settings
from app.whatsapp.outbound import WhatsAppClient
from app.inventory.source import JsonSource
from app.main import create_app

DATA = Path(__file__).resolve().parents[1] / "data"
pytestmark = pytest.mark.asyncio


async def test_real_inventory_search_and_flat_prices():
    inventory = await JsonSource(DATA).load()
    assert len(inventory.units) == 81
    assert {unit.wing for unit in inventory.units} == set("ABCD")
    assert len({(unit.wing, unit.flat_no) for unit in inventory.units}) == 81
    for unit in inventory.units:
        assert unit.total == (
            unit.base_price + unit.gst + unit.light_water + unit.legal + unit.maintenance + unit.reg_stamp
        )

    async with aiosqlite.connect(":memory:") as db, httpx.AsyncClient() as http:
        outbound = WhatsAppClient(Settings(_env_file=None, owner_name="Mira"), http)
        alerts = OwnerAlerts(db, outbound, inventory)
        tools = {tool.name: tool for tool in build_tools(db, inventory, alerts)}
        search = tools["search_listings"].ainvoke
        one_bhk = (await search({"bhk": 1, "max_budget_lakh": 30})).splitlines()
        assert one_bhk[0].startswith("Sunrise Apartment | Manik Construction")
        assert "Tool project_id: sunrise" in one_bhk[0]
        full_range = "Full range: 1BHK ₹22.55-22.88 lakh, 2BHK ₹34.11-39.27 lakh | Overall ₹22.55-39.27 lakh"
        assert one_bhk[1] == full_range
        assert one_bhk[2:] and all("1BHK" in line for line in one_bhk[2:])
        two_bhk = (await search({"bhk": 2, "max_budget_lakh": 36})).splitlines()[2:]
        assert [line.partition(" | ")[0] for line in two_bhk] == [
            "Wing A 2BHK 872 sqft", "Wing C 2BHK 876 sqft", "Wing A 2BHK 877 sqft",
            "Wing C 2BHK 895 sqft", "Wing A 2BHK 912 sqft",
        ]
        assert all("unknown" in line and " lakh" in line for line in two_bhk)
        fallback = (await search({"max_budget_lakh": 10})).splitlines()
        assert len(fallback) == 4 and fallback[0].startswith("No matching listings.")
        cheapest = min(unit.total for unit in inventory.units) / 100_000
        assert f"→₹{cheapest:.2f} lakh" in fallback[-1]
        warning = "Budget is above every price here; do not say it fits."
        at_ceiling = (await search({"bhk": 2, "max_budget_lakh": 39.27})).splitlines()
        above_ceiling = (await search({"bhk": 2, "max_budget_lakh": 60})).splitlines()
        assert warning not in at_ceiling
        assert above_ceiling[1:3] == [full_range, warning]
        assert above_ceiling[3:] == at_ceiling[2:]

        get_unit = tools["get_unit"].ainvoke
        price = await get_unit({"wing": "b", "flat_no": "302"})
        assert price.splitlines()[1:] == [
            "Area: 579 sq ft as per the price sheet",
            "Base price: ₹21,68,000", "GST: ₹20,000", "Light and water: ₹50,000",
            "Legal: ₹15,000", "Maintenance: ₹35,000",
            "Registration and stamp duty: price sheet shows ₹0; Mira will confirm",
            "Total: ₹22,88,000 (₹22.88 lakh) as per the price sheet", "Status: unknown",
            "Availability is confirmed by Mira.",
        ]
        assert "not in the price sheet" in await get_unit({"wing": "B", "flat_no": "999"})


@pytest.mark.parametrize("problem", ["bad total", "duplicate key"])
async def test_invalid_inventory_stops_startup(tmp_path, problem):
    (tmp_path / "projects.json").write_bytes((DATA / "projects.json").read_bytes())
    units = json.loads((DATA / "units.json").read_text(encoding="utf-8"))
    if problem == "bad total":
        units[0]["total"] += 1
        expected = "total must be"
    else:
        units.append(units[0])
        expected = "Duplicate flat key"
    (tmp_path / "units.json").write_text(json.dumps(units), encoding="utf-8")
    app = create_app(Settings(_env_file=None, data_dir=tmp_path))
    with pytest.raises(ValueError, match=expected):
        async with app.router.lifespan_context(app):
            pytest.fail("App started with invalid inventory")
