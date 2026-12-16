"""Explainable job score, version score-v1 (copied from jobradar, docs/SPEC.md §7)."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping

SCORE_VERSION = "score-v1"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Job:
    title: str
    company: str
    location: str = ""
    work_mode: str = ""
    description: str = ""
    canonical_url: str = ""
    stable_job_id: str | None = None
    salary_min: float | None = None
    first_seen_at: str = field(default_factory=utc_now_iso)


@dataclass(frozen=True)
class Preferences:
    preferred_roles: tuple[str, ...] = ()
    related_roles: tuple[str, ...] = ()
    required_skills: tuple[str, ...] = ()
    seniority: str = ""
    preferred_locations: tuple[str, ...] = ()
    preferred_work_modes: tuple[str, ...] = ()
    salary_floor: float | None = None
    hard_exclusions: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> "Preferences":
        data = data or {}

        def items(name: str) -> tuple[str, ...]:
            return tuple(str(value) for value in data.get(name) or () if str(value).strip())

        floor = data.get("salary_floor")
        return cls(
            preferred_roles=items("preferred_roles"),
            related_roles=items("related_roles"),
            required_skills=items("required_skills"),
            seniority=str(data.get("seniority") or ""),
            preferred_locations=items("preferred_locations"),
            preferred_work_modes=items("preferred_work_modes"),
            salary_floor=float(floor) if floor is not None else None,
            hard_exclusions=items("hard_exclusions"),
        )


@dataclass(frozen=True)
class ScoreResult:
    score: int
    version: str
    features: dict[str, float]
    reasons: list[str]


def normalize(value: str) -> str:
    value = unicodedata.normalize("NFKC", value or "").casefold()
    return " ".join(value.split())


def _contains(text: str, phrase: str) -> bool:
    phrase = normalize(phrase)
    return bool(phrase) and phrase in text


def _seniority_value(title: str, target: str) -> float:
    title = normalize(title)
    target = normalize(target)
    if not target:
        return 0.5
    if target in title:
        return 1.0
    levels = ("intern", "junior", "mid", "senior", "lead", "staff", "principal")
    try:
        target_index = levels.index(target)
    except ValueError:
        return 0.5
    for index, level in enumerate(levels):
        if level in title:
            return 0.5 if abs(index - target_index) == 1 else 0.0
    return 0.5


def _age_days(first_seen_at: str, now: datetime) -> float:
    seen = datetime.fromisoformat(first_seen_at.replace("Z", "+00:00"))
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=timezone.utc)
    return max(0.0, (now - seen.astimezone(timezone.utc)).total_seconds() / 86400)


def score_job(job: Job, preferences: Preferences, now: datetime | None = None, version: str = SCORE_VERSION) -> ScoreResult:
    now = now or datetime.now(timezone.utc)
    title = normalize(job.title)
    text = normalize(" ".join((job.title, job.description)))
    reasons: list[str] = []

    exclusions = [term for term in preferences.hard_exclusions if _contains(text, term)]
    if exclusions:
        return ScoreResult(0, version, {"excluded": 1.0}, [f"- Excluded: {', '.join(exclusions)}"])

    if any(_contains(title, role) for role in preferences.preferred_roles):
        role = 1.0
        reasons.append("+ Preferred role matches")
    elif any(_contains(title, role) for role in preferences.related_roles):
        role = 0.5
        reasons.append("+ Related role matches")
    elif not preferences.preferred_roles and not preferences.related_roles:
        role = 0.5
        reasons.append("? Roles not configured")
    else:
        role = 0.0
        reasons.append("- Role does not match")

    if preferences.required_skills:
        matched = sum(_contains(text, skill) for skill in preferences.required_skills)
        skills = matched / len(preferences.required_skills)
        reasons.append(f"+ Skills match {matched}/{len(preferences.required_skills)}")
    else:
        skills = 0.5
        reasons.append("? Required skills not configured")

    seniority = _seniority_value(job.title, preferences.seniority)
    reasons.append("+ Seniority matches" if seniority == 1.0 else "? Seniority unclear" if seniority == 0.5 else "- Seniority differs")

    location_text = normalize(job.location)
    mode_text = normalize(job.work_mode)
    if preferences.preferred_locations:
        location = 1.0 if any(_contains(location_text, item) for item in preferences.preferred_locations) else 0.0
    else:
        location = 0.5
    if preferences.preferred_work_modes:
        work_mode = 1.0 if any(_mode_matches(mode_text, item) for item in preferences.preferred_work_modes) else 0.0
    else:
        work_mode = 0.5
    location_mode = (location + work_mode) / 2
    reasons.append("+ Location/work mode matches" if location_mode == 1.0 else "? Location/work mode incomplete" if location_mode == 0.5 else "- Location/work mode differs")

    if preferences.salary_floor is None or job.salary_min is None:
        salary = 0.5
        reasons.append("? Salary unavailable")
    else:
        salary = 1.0 if job.salary_min >= preferences.salary_floor else 0.0
        reasons.append("+ Salary meets preference" if salary else "- Salary below preference")

    age = _age_days(job.first_seen_at, now)
    recency = max(0.0, 1.0 - age / 30.0)
    reasons.append("+ Recent posting" if recency >= 0.5 else "? Older posting")

    features = {
        "role": role,
        "skills": skills,
        "seniority": seniority,
        "location_work_mode": location_mode,
        "salary": salary,
        "recency": recency,
    }
    raw = 100 * (
        0.25 * role
        + 0.25 * skills
        + 0.15 * seniority
        + 0.15 * location_mode
        + 0.10 * salary
        + 0.10 * recency
    )
    return ScoreResult(round(raw), version, features, reasons)


# LinkedIn shows work modes in the account language; search preferences use the API enum.
_MODE_SYNONYMS = {
    "onsite": ("onsite", "on-site", "di kantor"),
    "remote": ("remote", "jarak jauh"),
    "hybrid": ("hybrid", "hibrida"),
}


def _mode_matches(mode_text: str, preferred: str) -> bool:
    key = normalize(preferred)
    return any(_contains(mode_text, synonym) for synonym in _MODE_SYNONYMS.get(key, (key,)))
