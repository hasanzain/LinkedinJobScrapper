"""Pydantic request schemas (docs/SPEC.md §6). Unknown fields and enum values are rejected with 422."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

PostedWithin = Literal["day", "week", "month", "any"]
WorkMode = Literal["onsite", "remote", "hybrid"]
ExperienceLevel = Literal["internship", "entry", "associate", "mid_senior", "director", "executive"]

Keywords = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)]
Term = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
GeoId = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^\d{1,20}$")]
Terms = Annotated[list[Term], Field(max_length=50)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PreferencesIn(Strict):
    preferred_roles: Terms = []
    related_roles: Terms = []
    required_skills: Terms = []
    seniority: Annotated[str, StringConstraints(strip_whitespace=True, max_length=40)] = ""
    preferred_locations: Terms = []
    preferred_work_modes: list[WorkMode] = []
    salary_floor: Annotated[float, Field(ge=0)] | None = None
    hard_exclusions: Terms = []


class SearchCreate(Strict):
    name: ShortText | None = None
    keywords: Keywords
    location: ShortText = ""
    geo_id: GeoId | None = None
    posted_within: PostedWithin = "day"
    work_modes: list[WorkMode] = []
    experience_levels: list[ExperienceLevel] = []
    max_results: Annotated[int, Field(ge=1, le=10)] = 10
    preferences: PreferencesIn = PreferencesIn()
    active: bool = True

    def to_store(self) -> dict[str, Any]:
        data = self.model_dump()
        data["name"] = data["name"] or self.keywords
        data["work_modes"] = list(dict.fromkeys(self.work_modes))
        data["experience_levels"] = list(dict.fromkeys(self.experience_levels))
        return data


class SearchUpdate(Strict):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)] | None = None
    keywords: Keywords | None = None
    location: ShortText | None = None
    geo_id: GeoId | None = None
    posted_within: PostedWithin | None = None
    work_modes: list[WorkMode] | None = None
    experience_levels: list[ExperienceLevel] | None = None
    max_results: Annotated[int, Field(ge=1, le=10)] | None = None
    preferences: PreferencesIn | None = None
    active: bool | None = None

    @model_validator(mode="after")
    def _no_null_for_required(self) -> "SearchUpdate":
        nullable = {"geo_id"}
        for name in self.model_fields_set:
            if name not in nullable and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self

    def to_store(self) -> dict[str, Any]:
        changes = {name: getattr(self, name) for name in self.model_fields_set}
        if "preferences" in changes:
            changes["preferences"] = self.preferences.model_dump()
        for key in ("work_modes", "experience_levels"):
            if key in changes:
                changes[key] = list(dict.fromkeys(changes[key]))
        return changes


class AdhocSearch(Strict):
    keywords: Keywords
    location: ShortText = ""
    geo_id: GeoId | None = None
    posted_within: PostedWithin = "day"
    work_modes: list[WorkMode] = []
    experience_levels: list[ExperienceLevel] = []
    max_results: Annotated[int, Field(ge=1, le=10)] | None = None


class RunCreate(Strict):
    search_ids: Annotated[list[Annotated[str, StringConstraints(min_length=1, max_length=64)]], Field(max_length=50)] | None = None
    adhoc: AdhocSearch | None = None
    url: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)] | None = None
    callback_url: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)] | None = None

    @model_validator(mode="after")
    def _one_source(self) -> "RunCreate":
        sources = [name for name in ("search_ids", "adhoc", "url") if getattr(self, name) is not None]
        if len(sources) > 1:
            raise ValueError("choose one source: search_ids, adhoc or url")
        return self
