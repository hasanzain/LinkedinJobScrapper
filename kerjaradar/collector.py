"""Job card and detail extraction from one LinkedIn results page.

Adapted from jobradar/collector.py. The collector only reads pages and returns jobs; the
runner stores them. Limits: one results page, max rows, max detail loads, and a monotonic
per-search deadline.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, replace
from typing import Any, Callable
from urllib.parse import urljoin

from .browser import assert_authenticated
from .scoring import Job

JOB_ID_RE = re.compile(r"/jobs/view/(?:[^/?#]*-)?(\d+)")
CURRENT_JOB_RE = re.compile(r"[?&]currentJobId=(\d+)")


class CollectorError(RuntimeError):
    pass


class NoJobCardsFound(CollectorError):
    """The page loaded but showed no job cards."""


class JobCardSchemaMismatch(CollectorError):
    """Job card elements exist but no complete job could be extracted (LinkedIn markup changed)."""


class CollectionTimeout(TimeoutError):
    """The per-search deadline passed. `jobs` holds what was collected before it."""

    def __init__(self, jobs: list[Job]):
        super().__init__("search time limit exceeded")
        self.jobs = jobs


class CollectionCancelled(CollectorError):
    pass


@dataclass(frozen=True)
class CollectionLimits:
    max_rows: int = 10
    max_detail_pages: int = 5
    timeout_seconds: float = 180.0
    scroll_rounds: int = 2
    page_timeout_ms: int = 30_000


def canonical_job_url(job_id: str) -> str:
    return f"https://www.linkedin.com/jobs/view/{job_id}/"


def job_id_from(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return value
    match = JOB_ID_RE.search(value) or CURRENT_JOB_RE.search(value)
    return match.group(1) if match else None


class Collector:
    card_selectors = (
        "li.jobs-search-results__list-item, [data-job-card], "
        ".job-card-container, [data-occludable-job-id], li[data-occludable-job-id]"
    )
    semantic_card_selector = "div[role='button'][componentkey^='job-card-component-ref-']"
    title_selectors = (
        "[data-job-title]", ".job-card-list__title", ".job-card-container__link",
        ".job-card-list__title a", "a[href*='/jobs/view/']"
    )
    company_selectors = (
        "[data-job-company]", ".job-card-container__company-name",
        ".job-card-container__primary-description", ".artdeco-entity-lockup__subtitle"
    )
    location_selectors = (
        "[data-job-location]", ".job-card-container__metadata-item",
        ".job-card-container__metadata-wrapper", ".artdeco-entity-lockup__caption"
    )
    description_selectors = ("[data-job-description]", ".jobs-description__content", ".jobs-box__html-content")
    work_mode_selectors = ("[data-job-work-mode]", ".jobs-unified-top-card__workplace-type")
    id_attributes = ("data-occludable-job-id", "data-job-id")

    def __init__(self, limits: CollectionLimits | None = None, should_stop: Callable[[], bool] | None = None):
        self.limits = limits or CollectionLimits()
        self.max_rows = max(0, min(self.limits.max_rows, 10))
        self.should_stop = should_stop or (lambda: False)
        self._results: list[Job] = []
        self._started = 0.0

    def collect(self, page: Any, url: str | None = None) -> list[Job]:
        """Open `url` (if given) and return up to max_rows jobs from that single page."""
        self._started = time.monotonic()
        self._results = []
        try:
            if url:
                self._check()
                page.goto(url, wait_until="domcontentloaded", timeout=self._page_timeout())
            assert_authenticated(page)
            self._wait_for_results(page)
            assert_authenticated(page)
            if not self._collect_semantic(page):
                self._collect_cards(page)
        except _DeadlineExceeded:
            raise CollectionTimeout(list(self._results)) from None
        if not self._results:
            combined = f"{self.semantic_card_selector}, {self.card_selectors}"
            if page.locator(combined).count() == 0:
                raise NoJobCardsFound("the results page showed no job cards")
            raise JobCardSchemaMismatch("job cards were present but no complete job could be extracted")
        return list(self._results)

    # ------------------------------------------------------------------ limits

    def _check(self) -> None:
        if self.should_stop():
            raise CollectionCancelled("run was cancelled")
        if time.monotonic() - self._started >= self.limits.timeout_seconds:
            raise _DeadlineExceeded()

    def _remaining_ms(self) -> int:
        return max(1_000, int((self.limits.timeout_seconds - (time.monotonic() - self._started)) * 1000))

    def _page_timeout(self) -> int:
        return min(self.limits.page_timeout_ms, self._remaining_ms())

    def _add(self, job: Job) -> bool:
        job_id = job_id_from(job.stable_job_id) or job_id_from(job.canonical_url)
        if not job_id or not job.title or not job.company:
            return False
        if any(existing.stable_job_id == job_id for existing in self._results):
            return False
        self._results.append(replace(job, stable_job_id=job_id, canonical_url=canonical_job_url(job_id)))
        return True

    # ------------------------------------------------------------------ waiting

    def _wait_for_results(self, page: Any) -> None:
        self._check()
        combined = f"{self.semantic_card_selector}, {self.card_selectors}"
        locator = page.locator(combined)
        if locator.count() > 0:
            return
        wait_ms = min(self._page_timeout(), 15_000)
        try:
            locator.first.wait_for(state="visible", timeout=wait_ms)
        except Exception:
            return

    # ------------------------------------------------------------------ semantic (current LinkedIn markup)

    def _collect_semantic(self, page: Any) -> bool:
        cards = page.locator(self.semantic_card_selector)
        if cards.count() == 0:
            return False
        for _ in range(self.limits.scroll_rounds):
            if cards.count() >= self.max_rows:
                break
            self._scroll_semantic_list(page)
        detail_pages = 0
        count = min(cards.count(), self.max_rows * 2)
        for index in range(count):
            if len(self._results) >= self.max_rows:
                break
            self._check()
            card = page.locator(self.semantic_card_selector).nth(index)
            job = self._extract_semantic(card)
            if not job.title or not job.company or not job.stable_job_id:
                continue
            if any(existing.stable_job_id == job.stable_job_id for existing in self._results):
                continue
            if detail_pages < self.limits.max_detail_pages:
                card.click(timeout=self._page_timeout())
                self._wait_for_detail(page, job.stable_job_id)
                assert_authenticated(page)
                active_url = self._active_job_url(page, job.stable_job_id)
                job = self._merge(job, self._extract_current_detail(page, active_url))
                detail_pages += 1
            self._add(job)
        return bool(self._results)

    def _scroll_semantic_list(self, page: Any) -> None:
        self._check()
        page.evaluate("""() => {
            const candidates = [...document.querySelectorAll('div')]
              .filter(e => e.scrollHeight > e.clientHeight + 100)
              .sort((a, b) => b.scrollHeight - a.scrollHeight);
            if (candidates[0]) candidates[0].scrollTop += Math.max(candidates[0].clientHeight * 0.8, 800);
            else window.scrollBy(0, 1200);
        }""")
        page.wait_for_timeout(400)

    def _wait_for_detail(self, page: Any, stable_job_id: str | None) -> None:
        if stable_job_id:
            target = page.locator(f"a[href*='/jobs/view/{stable_job_id}']").first
            try:
                target.wait_for(state="visible", timeout=min(self._page_timeout(), 5_000))
                return
            except Exception:
                pass
        page.wait_for_timeout(500)

    @staticmethod
    def _active_job_url(page: Any, stable_job_id: str | None = None) -> str:
        if stable_job_id:
            matched = page.locator(f"a[href*='/jobs/view/{stable_job_id}']").first
            if matched.count():
                href = matched.get_attribute("href")
                if href:
                    return href
        return canonical_job_url(stable_job_id) if stable_job_id else ""

    def _extract_semantic(self, card: Any) -> Job:
        key = card.get_attribute("componentkey") or ""
        stable_job_id = job_id_from(key.removeprefix("job-card-component-ref-")) if key.startswith(
            "job-card-component-ref-"
        ) else None
        raw = card.inner_text() or ""
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        title = next((line for line in lines if not self._is_semantic_noise(line) and self._parse_salary_min(line) is None), "")
        if not title:
            return Job(title="", company="", stable_job_id=stable_job_id)
        title_index = lines.index(title)
        values = [
            line for line in lines[title_index + 1:]
            if line != title and not self._is_semantic_noise(line) and self._parse_salary_min(line) is None
        ]
        raw_location = values[1] if len(values) > 1 else ""
        return Job(
            title=title,
            company=values[0] if values else "",
            location=self._strip_work_mode(raw_location),
            work_mode=self._parse_work_mode(raw),
            canonical_url=canonical_job_url(stable_job_id) if stable_job_id else "",
            stable_job_id=stable_job_id,
            salary_min=self._parse_salary_min(raw),
        )

    # ------------------------------------------------------------------ classic markup

    def _collect_cards(self, page: Any) -> None:
        self._scroll_page(page)
        cards = page.locator(self.card_selectors)
        detail_pages = 0
        for index in range(min(cards.count(), self.max_rows * 2)):
            if len(self._results) >= self.max_rows:
                break
            self._check()
            job = self._extract(cards.nth(index))
            if not job.title or not job.company:
                continue
            job_id = job_id_from(job.stable_job_id) or job_id_from(job.canonical_url)
            if not job_id or any(existing.stable_job_id == job_id for existing in self._results):
                continue
            if job.canonical_url and detail_pages < self.limits.max_detail_pages:
                job = self._merge(job, self._extract_detail(page, job.canonical_url))
                detail_pages += 1
            self._add(replace(job, stable_job_id=job_id))

    def _scroll_page(self, page: Any) -> None:
        for _ in range(self.limits.scroll_rounds):
            self._check()
            page.mouse.wheel(0, 1200)
            page.wait_for_timeout(250)

    def _extract(self, card: Any) -> Job:
        raw_location = self._text(card, self.location_selectors)
        raw_text = card.inner_text() or ""
        link = card.locator('a[href*="/jobs/view/"]').first
        canonical_url = (link.get_attribute("href") or "") if link.count() else ""
        stable_job_id = None
        for attribute in self.id_attributes:
            stable_job_id = job_id_from(card.get_attribute(attribute))
            if stable_job_id:
                break
        return Job(
            title=self._first_line(self._text(card, self.title_selectors)),
            company=self._first_line(self._text(card, self.company_selectors)),
            location=self._strip_work_mode(self._first_line(raw_location)),
            work_mode=self._parse_work_mode(raw_location or raw_text),
            canonical_url=canonical_url,
            stable_job_id=stable_job_id,
            salary_min=self._parse_salary_min(raw_text),
        )

    def _extract_detail(self, listing_page: Any, url: str) -> dict[str, Any]:
        self._check()
        detail_page = listing_page.context.new_page()
        try:
            detail_page.goto(urljoin(listing_page.url, url), wait_until="domcontentloaded", timeout=self._page_timeout())
            assert_authenticated(detail_page)
            return self._extract_current_detail(detail_page, detail_page.url)
        finally:
            detail_page.close()

    # ------------------------------------------------------------------ detail

    def _extract_current_detail(self, page: Any, url: str) -> dict[str, Any]:
        description = self._text(page, self.description_selectors) or self._semantic_description(page)
        work_mode = self._text(page, self.work_mode_selectors) or self._semantic_work_mode(page)
        salary_min = self._parse_salary_min(self._semantic_salary_text(page)) or self._parse_salary_min(description)
        detail: dict[str, Any] = {"canonical_url": url}
        if description:
            detail["description"] = description
        if work_mode:
            detail["work_mode"] = work_mode
        if salary_min is not None:
            detail["salary_min"] = salary_min
        return detail

    @staticmethod
    def _semantic_salary_text(page: Any) -> str:
        try:
            text = page.evaluate("""() => {
                const hits = [];
                for (const el of document.querySelectorAll('button, span, p')) {
                    if (el.closest('[componentkey^="job-card-component-ref-"]')) continue;
                    const t = (el.innerText || '').trim();
                    if (t.length > 0 && t.length <= 80 && /(rp|idr|usd|sgd|\\$)/i.test(t)) hits.push(t);
                }
                return hits.join('\\n');
            }""")
            return text or ""
        except Exception:
            return ""

    @staticmethod
    def _semantic_description(page: Any) -> str:
        try:
            text = page.evaluate("""() => {
                const headings = [...document.querySelectorAll('h2, h3, p, span')];
                const anchor = headings.find(e => {
                    const t = (e.textContent || '').trim();
                    return t === 'Tentang pekerjaan ini' || t === 'About the job';
                });
                if (!anchor) return '';
                let cur = anchor;
                for (let i = 0; i < 6 && cur.parentElement; i += 1) {
                    cur = cur.parentElement;
                    const value = (cur.innerText || '').trim();
                    if (value.length > 60 && value.length > (anchor.textContent || '').trim().length + 30) return value;
                }
                return '';
            }""")
            return (text or "").strip()
        except Exception:
            return ""

    @staticmethod
    def _semantic_work_mode(page: Any) -> str:
        try:
            mode = page.evaluate("""() => {
                const exact = new Set(['di kantor', 'jarak jauh', 'hibrida', 'remote', 'hybrid', 'on-site', 'onsite']);
                const pattern = /\\b(di kantor|jarak jauh|hibrida|on-site|onsite|remote|hybrid)\\b/i;
                for (const el of document.querySelectorAll('button, span, p')) {
                    if (el.closest('[componentkey^="job-card-component-ref-"]')) continue;
                    const t = (el.innerText || '').trim();
                    if (exact.has(t.toLowerCase())) return t;
                }
                for (const el of document.querySelectorAll('button, span, p')) {
                    if (el.closest('[componentkey^="job-card-component-ref-"]')) continue;
                    const t = (el.innerText || '').trim();
                    if (t.length <= 40) {
                        const m = t.match(pattern);
                        if (m) return m[1];
                    }
                }
                return '';
            }""")
            return (mode or "").strip()
        except Exception:
            return ""

    # ------------------------------------------------------------------ parsing helpers

    @staticmethod
    def _merge(job: Job, detail: dict[str, Any]) -> Job:
        return replace(
            job,
            work_mode=detail.get("work_mode") or job.work_mode,
            description=detail.get("description") or job.description,
            canonical_url=detail.get("canonical_url") or job.canonical_url,
            salary_min=detail["salary_min"] if detail.get("salary_min") is not None else job.salary_min,
        )

    @staticmethod
    def _first_line(value: str) -> str:
        for line in (value or "").splitlines():
            if line.strip():
                return line.strip()
        return ""

    @staticmethod
    def _parse_work_mode(text: str) -> str:
        match = re.search(
            r"\b(di kantor|jarak jauh|hibrida|on-site|onsite|remote|hybrid)\b",
            text or "",
            re.IGNORECASE,
        )
        if not match:
            return ""
        mapping = {
            "di kantor": "Di Kantor",
            "jarak jauh": "Jarak Jauh",
            "hibrida": "Hibrida",
            "on-site": "On-site",
            "onsite": "On-site",
            "remote": "Remote",
            "hybrid": "Hybrid",
        }
        return mapping.get(match.group(1).casefold(), match.group(1))

    @staticmethod
    def _strip_work_mode(location: str) -> str:
        cleaned = re.sub(
            r"\s*\((?:di kantor|jarak jauh|hibrida|on-site|onsite|remote|hybrid)\)\s*$",
            "",
            location or "",
            flags=re.IGNORECASE,
        )
        return cleaned.strip()

    @staticmethod
    def _parse_salary_min(text: str) -> float | None:
        if not text:
            return None
        idr = re.search(
            r"\b(?:rp|idr)\.?\s*(\d+(?:[.,]\d+)*)\s*(jt|juta|rb|ribu|k|m)?\b",
            text,
            re.IGNORECASE,
        )
        if idr:
            value = Collector._normalize_amount(idr.group(1), idr.group(2))
            if value is not None and value >= 100_000:
                return value
        fx = re.search(
            r"(?:\$|\b(?:usd|sgd)\s*)(\d+(?:[.,]\d+)*)\s*([km])?\b",
            text,
            re.IGNORECASE,
        )
        if fx:
            value = Collector._normalize_amount(fx.group(1), fx.group(2))
            if value is not None and value >= 100:
                return value
        return None

    @staticmethod
    def _normalize_amount(raw_num: str, unit: str | None) -> float | None:
        cleaned = re.sub(r"(?<=\d)[.,](?=\d{3}(?:\D|$))", "", raw_num).replace(",", ".")
        try:
            amount = float(cleaned)
        except ValueError:
            return None
        mult = {
            "jt": 1_000_000,
            "juta": 1_000_000,
            "m": 1_000_000,
            "rb": 1_000,
            "ribu": 1_000,
            "k": 1_000,
        }.get((unit or "").casefold(), 1)
        return amount * mult

    @staticmethod
    def _is_semantic_noise(value: str) -> bool:
        normalized = value.casefold().strip()
        prefixes = (
            "dipilih", "selected", "diposting", "posted", "meninjau", "actively reviewing",
            "coba premium", "try premium", "alumni", "melamar", "easy apply", "pelamar",
            "dilihat", "viewed", "promoted", "dipromosikan", "respons dikelola",
            "jadilah pelamar", "be an early applicant",
        )
        suffixes = (
            "jam yang lalu", "menit yang lalu", "hari yang lalu", "minggu yang lalu", "bulan yang lalu",
            "hours ago", "minutes ago", "days ago", "weeks ago", "months ago",
        )
        exact = {
            "", "web", "full time", "full-time", "penuh waktu", "di kantor",
            "on-site", "onsite", "remote", "hybrid", "jarak jauh", "hibrida",
            "·", "�",
        }
        return (
            normalized.startswith(prefixes)
            or normalized.endswith(suffixes)
            or normalized in exact
            or "sekolah bekerja" in normalized
        )

    @staticmethod
    def _text(page: Any, selectors: tuple[str, ...]) -> str:
        for selector in selectors:
            locator = page.locator(selector).first
            if locator.count():
                value = locator.text_content()
                if value and value.strip():
                    return value.strip()
        return ""


class _DeadlineExceeded(Exception):
    pass
