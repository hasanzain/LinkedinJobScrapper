"""LinkedIn job search URLs (docs/SPEC.md §6.3). Pure functions."""

from __future__ import annotations

from typing import Iterable
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

SEARCH_BASE = "https://www.linkedin.com/jobs/search/"

POSTED_WITHIN = {"day": "r86400", "week": "r604800", "month": "r2592000", "any": None}
WORK_MODES = {"onsite": "1", "remote": "2", "hybrid": "3"}
EXPERIENCE_LEVELS = {
    "internship": "1",
    "entry": "2",
    "associate": "3",
    "mid_senior": "4",
    "director": "5",
    "executive": "6",
}


class InvalidSearchUrl(ValueError):
    pass


def _codes(values: Iterable[str], mapping: dict[str, str], name: str) -> str:
    codes = set()
    for value in values:
        if value not in mapping:
            raise ValueError(f"unknown {name}: {value}")
        codes.add(mapping[value])
    return ",".join(sorted(codes, key=int))


def build_search_url(
    keywords: str,
    location: str = "",
    *,
    geo_id: str | None = None,
    posted_within: str = "day",
    work_modes: Iterable[str] = (),
    experience_levels: Iterable[str] = (),
) -> str:
    keywords = " ".join((keywords or "").split())
    if not keywords:
        raise ValueError("keywords is required")
    if posted_within not in POSTED_WITHIN:
        raise ValueError(f"unknown posted_within: {posted_within}")
    params: list[tuple[str, str]] = [("keywords", keywords)]
    location = " ".join((location or "").split())
    if location:
        params.append(("location", location))
    if geo_id:
        params.append(("geoId", str(geo_id)))
    tpr = POSTED_WITHIN[posted_within]
    if tpr:
        params.append(("f_TPR", tpr))
    work = _codes(work_modes, WORK_MODES, "work mode")
    if work:
        params.append(("f_WT", work))
    experience = _codes(experience_levels, EXPERIENCE_LEVELS, "experience level")
    if experience:
        params.append(("f_E", experience))
    return f"{SEARCH_BASE}?{urlencode(params, quote_via=quote)}"


def url_for_search(search: dict) -> str:
    return build_search_url(
        search["keywords"],
        search.get("location", ""),
        geo_id=search.get("geo_id"),
        posted_within=search.get("posted_within", "day"),
        work_modes=search.get("work_modes") or (),
        experience_levels=search.get("experience_levels") or (),
    )


def validate_search_url(url: str) -> str:
    """Accept only https://www.linkedin.com/jobs/search... URLs. Returns the URL without fragment or paging."""
    try:
        parts = urlsplit((url or "").strip())
    except ValueError as exc:
        raise InvalidSearchUrl("url is not a valid URL") from exc
    if parts.scheme != "https" or (parts.hostname or "").lower() != "www.linkedin.com" or parts.port is not None:
        raise InvalidSearchUrl("url must be an https://www.linkedin.com/jobs/search URL")
    if parts.username or parts.password:
        raise InvalidSearchUrl("url must not contain credentials")
    if not parts.path.startswith("/jobs/search"):
        raise InvalidSearchUrl("url path must start with /jobs/search")
    # One results page per search: drop paging offsets.
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != "start"]
    return urlunsplit(("https", "www.linkedin.com", parts.path, urlencode(query, quote_via=quote), ""))
