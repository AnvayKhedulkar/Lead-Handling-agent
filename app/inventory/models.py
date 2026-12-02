"""Define the project and flat records from the price sheet.
Validate the inventory before it becomes available to the agent.
"""

from typing import Literal, Self

from pydantic import BaseModel, Field, model_validator


class Project(BaseModel):
    id: str
    project_name: str
    builder: str | None
    wings: list[str]
    locality: str | None = None
    city: str | None = None
    status: str | None = None
    possession: str | None = None
    rera_id: str | None = None
    amenities: list[str] = Field(default_factory=list)
    highlights: str | None = None
    brochure_file: str | None = None
    contact_numbers: list[str] = Field(default_factory=list)
    price_sheet: dict = Field(default_factory=dict)
    unconfirmed: list[str] = Field(default_factory=list)


class Unit(BaseModel):
    project_id: str
    wing: str
    flat_no: str
    floor: int
    bhk: int
    type_id: str
    tag: str | None = None
    area_sqft: int
    base_price: int
    gst: int
    light_water: int
    legal: int
    maintenance: int
    reg_stamp: int
    total: int
    status: Literal["available", "booked", "hold", "unknown"]

    @model_validator(mode="after")
    def check_total(self) -> Self:
        expected = (
            self.base_price + self.gst + self.light_water + self.legal
            + self.maintenance + self.reg_stamp
        )
        if self.total != expected:
            raise ValueError(f"Wing {self.wing}, flat {self.flat_no}: total must be {expected}")
        return self


class Inventory(BaseModel):
    projects: list[Project]
    units: list[Unit]
    availability_counts_complete: bool = Field(default=True, exclude=True)

    @model_validator(mode="after")
    def check_keys(self) -> Self:
        projects = {project.id: project for project in self.projects}
        if len(projects) != len(self.projects):
            raise ValueError("Inventory has duplicate project IDs")
        keys: set[tuple[str, str]] = set()
        for unit in self.units:
            key = (unit.wing, unit.flat_no)
            if key in keys:
                raise ValueError(f"Duplicate flat key: wing {unit.wing}, flat {unit.flat_no}")
            keys.add(key)
            project = projects.get(unit.project_id)
            if project is None or unit.wing not in project.wings:
                raise ValueError(f"Unknown project or wing for flat {unit.wing}-{unit.flat_no}")
        return self
