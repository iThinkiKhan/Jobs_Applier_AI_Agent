"""One municipal report across résumé searches, using AIHawk's existing sessions and stores."""

from __future__ import annotations

import asyncio
import json
import math
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import httpx
import yaml
from openai import APITimeoutError

from aihawk.config import CONFIG_FILE, ConfigError, load_config
from aihawk.database import DatabaseError, Job, posting_keys
from aihawk.library import LibraryError
from aihawk.liveness import workday_api
from aihawk.municipal import SOURCES_FILE, Discovery, Vacancy, discover, load_boards
from aihawk.pay import posting_pay
from aihawk.scoring import NotAnswering
from aihawk.search_rules import APPLIED_FILE, AppliedJobs, employer_name, explicitly_short_term, load_applied, normalized
from aihawk.session import Session

MINIMUM_FIT = 3.0
EMPTY_DISCOVERY = Discovery()


@dataclass(frozen=True)
class Result:
    resume: str
    title: str
    employer: str
    location: str
    url: str
    score: float
    annual_base: Decimal | None = None
    description: str = ""


@dataclass(frozen=True)
class Recommendation:
    result: Result
    annual_base: Decimal | None
    status: str
    evidence: str = ""


def _locality(location: str) -> str:
    return normalized(re.split(r"[,;|]", location, maxsplit=1)[0])


def consolidate(rows: list[Result], applied: AppliedJobs, minimum_pay: int, sources: Discovery = EMPTY_DISCOVERY) -> list[Recommendation]:
    keys = posting_keys([row.url for row in rows] + [item.job.url for item in sources.vacancies])
    resume_order = {resume: index for index, resume in enumerate(dict.fromkeys(row.resume for row in rows))}
    by_key: dict[str, list[Result]] = {}
    for row, key in zip(rows, keys[:len(rows)], strict=True):
        by_key.setdefault(key, []).append(row)
    observed = dict(zip(keys[len(rows):], sources.vacancies, strict=True))

    # A syndicated copy can have a different URL. Join exact employer, title, and city only when every host contributes
    # a single requisition. Different IDs on the same employer's board are distinct openings.
    identities: dict[tuple[str, str, str], list[str]] = {}
    for key, group in by_key.items():
        sample = group[0]
        identity = (employer_name(sample.employer), normalized(sample.title), _locality(sample.location))
        if all(identity):
            identities.setdefault(identity, []).append(key)
    aliases = {key: (key,) for key in by_key}
    for group_keys in identities.values():
        hosts = {(urlsplit(by_key[key][0].url).hostname or "").removeprefix("www.") for key in group_keys}
        if len(hosts) == len(group_keys) and len(group_keys) > 1:
            aliases[group_keys[0]] = tuple(group_keys)
            for key in group_keys[1:]:
                aliases.pop(key)

    recommendations = []
    for group_keys in aliases.values():
        group = [(key, row) for key in group_keys for row in by_key[key]]
        best = max((row for _, row in group), key=lambda row: (row.score, -resume_order[row.resume]))
        if best.score < MINIMUM_FIT:
            continue
        evidence = [observed[key] for key in group_keys if key in observed]
        if any(applied.excludes(row.employer, key) or explicitly_short_term(row.title, row.description) for key, row in group):
            continue
        if any(applied.excludes(item.job.company, "") or explicitly_short_term(item.job.title, item.job.description) for item in evidence):
            continue
        pay = [posting_pay(row.description) for _, row in group if row.description] + [posting_pay(item.job.description) for item in evidence]
        known = [row.annual_base for _, row in group if row.annual_base is not None] + [value.low for value in pay if value.low is not None]
        annual = min(known, default=None)
        if (annual is not None and annual < minimum_pay) or any(value.below(minimum_pay) for value in pay):
            continue
        verified = next((item for item in evidence if item.verified), None)
        if verified:
            recommendations.append(Recommendation(best, annual, "Employer-verified vacancy", verified.job.url))
        else:
            recommendations.append(Recommendation(best, annual, "Unverified lead", evidence[0].job.url if evidence else best.url))
    return sorted(recommendations, key=lambda item: (-item.result.score, item.status != "Employer-verified vacancy",
                                                     item.annual_base is None, item.result.employer.casefold(), item.result.title.casefold()))


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("\\", "\\\\").replace("|", "\\|").replace("<", "&lt;").replace(">", "&gt;")


def _write(destination: Path, rows: list[Recommendation], resumes: list[str], minimum_pay: int, notes: list[str],
           *, title: str = 'Municipal IT job search') -> None:
    verified = sum(row.status == "Employer-verified vacancy" for row in rows)
    unknown = sum(row.annual_base is None for row in rows)
    lines = [f"# {title}", "", f"Résumés compared · {', '.join(_cell(label) for label in resumes)}", "",
             (f"{len(rows)} distinct jobs scored at least 3/5. {verified} employer-verified vacancies, {len(rows) - verified} unverified leads, "
              f"and {unknown} with pay to review. Listed annual base pay starts at ${minimum_pay:,} or higher."), "",
             "| Fit | Job | Employer · Location | Recommended résumé | Annual base floor | Vacancy status | Posting |",
             "| ---: | --- | --- | --- | ---: | --- | --- |"]
    for row in rows:
        job = row.result
        pay = f"${row.annual_base:,.2f}" if row.annual_base is not None else "**Unknown · review**"
        link = (row.evidence or job.url).replace("<", "%3C").replace(">", "%3E")
        lines.append(f"| {job.score:g}/5 | {_cell(job.title)} | {_cell(job.employer)} · {_cell(job.location)} | {_cell(job.resume)} | "
                     f"{pay} | {row.status} | [View posting](<{link}>) |")
    if notes:
        lines += ["", "## Source checks", "", *[f"- {_cell(note)}" for note in notes]]
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as folder:
        temporary = Path(folder) / "report.md"
        temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
        temporary.replace(destination)


def _saved_descriptions(workspace: Path) -> dict[str, str]:
    file = workspace / "data/jobs.db"
    if not file.is_file():
        return {}
    connection = sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return dict(connection.execute("SELECT url, description FROM jobs"))
    finally:
        connection.close()


def verify_workday(rows: list[Recommendation], observed: Discovery) -> Discovery:
    """Use AIHawk's existing Workday endpoint rule to verify a bounded set of ranked postings."""
    candidates = [row for row in rows if row.status == "Unverified lead" and workday_api(row.result.url)][:12]
    if not candidates:
        return observed
    confirmed = []
    with httpx.Client(timeout=6, headers={"Accept": "application/json"}, follow_redirects=False) as client:
        for row in candidates:
            job = row.result
            try:
                response = client.get(workday_api(job.url))
                if response.status_code != 200:
                    continue
                info = response.json().get("jobPostingInfo", {})
                if not isinstance(info, dict) or normalized(str(info.get("title", ""))) != normalized(job.title):
                    continue
            except (httpx.HTTPError, ValueError, AttributeError):
                continue
            description = str(info.get("jobDescription") or job.description)
            entry = Job(job.url, job.employer, job.title, job.location, job.url, job.url, description)
            confirmed.append(Vacancy(entry, "Employer Workday listing", True))
    note = f"Workday detail checks: {len(confirmed)} of {len(candidates)} shortlisted employer postings verified."
    return Discovery((*observed.vacancies, *confirmed), (*observed.notes, note))


def read_results(path: Path) -> tuple[list[Result], list[str], int]:
    source = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(source, list) or not source:
        raise ConfigError("The existing results file must contain a list of résumé searches")
    rows, resumes, missing_descriptions = [], [], 0
    for section in source:
        label = section["resume"]
        resumes.append(label)
        descriptions = _saved_descriptions(path.parent / Path(label).stem)
        for row in section["results"]:
            url, score = row["url"], row["score"]
            if urlsplit(url).scheme not in {"http", "https"} or not urlsplit(url).hostname or type(score) not in (int, float) or not math.isfinite(score):
                raise ConfigError("An existing result has an invalid posting URL or fit score")
            try:
                pay = Decimal(str(row["annual_base"])) if row.get("annual_base") is not None else None
            except InvalidOperation as error:
                raise ConfigError("An existing result has invalid pay") from error
            if pay is not None and (not pay.is_finite() or pay <= 0):
                raise ConfigError("An existing result has invalid pay")
            description = descriptions.get(url, "")
            missing_descriptions += not bool(description)
            rows.append(Result(label, row["title"], row["employer"], row["location"], url, score, pay, description))
    return rows, resumes, missing_descriptions


def rebuild(workspace: Path, source: Path, destination: Path, *, check_sources: bool = True) -> int:
    config = load_config(workspace)
    results, resumes, missing = read_results(source)
    boards = load_boards(workspace / SOURCES_FILE) if check_sources else ()
    observed = discover(boards, config.filters, date.today() - timedelta(days=config.max_age_days))
    applied = load_applied(workspace / APPLIED_FILE)
    rows = consolidate(results, applied, config.minimum_annual_pay, observed)
    if check_sources:
        observed = verify_workday(rows, observed)
        rows = consolidate(results, applied, config.minimum_annual_pay, observed)
    notes = list(observed.notes)
    if missing:
        notes.append(f"{missing} saved scores had title and pay data only. Their full posting text was unavailable for rechecking job type.")
    notes.append("This report combines existing résumé scores. Newly discovered postings will receive scores in the next résumé comparison.")
    _write(destination, rows, resumes, config.minimum_annual_pay, notes)
    return len(rows)


async def _score_resume(primary: Session, resume: Path, folder: Path, settings: dict, progress) -> list[Result]:
    settings_file = folder / CONFIG_FILE
    settings_file.write_text(yaml.safe_dump(settings, sort_keys=False), encoding="utf-8")
    session = Session(folder, library_path=primary.library.folder, policy_path=primary.workspace)
    session.use_discovery(primary.discovery)
    try:
        progress(f"Importing {resume.name} on {session.config.quick_model}")
        for attempt in range(2):
            try:
                await session.load_resume(resume)
                break
            except (APITimeoutError, json.JSONDecodeError):
                if attempt:
                    raise
        await session.find()
        eligible = len(session.pending())
        progress(f"{resume.name} · {eligible} eligible postings")
        retries = 0
        while session.pending():
            try:
                await session.read(progress)
                retries = 0
            except NotAnswering:
                retries += 1
                if retries == 3:
                    raise ConfigError("The local model did not finish scoring the eligible postings") from None
                await asyncio.sleep(5 * retries)
            progress(f"{resume.name} · {len(session.ranked())}/{eligible} scored")
        return [Result(resume.name, item.job.title, item.job.company, item.job.location, item.job.url, item.score,
                       posting_pay(item.job.description).low, item.job.description) for item in session.ranked() if item.score is not None]
    finally:
        await session.close_inference()
        session.close()


async def compare(workspace: Path, resumes: tuple[Path, ...], destination: Path, progress) -> int:
    primary = Session(workspace)
    notes = []
    try:
        if not primary.config.local_base_url:
            raise ConfigError("The résumé comparison requires a local inference endpoint")
        settings = yaml.safe_load((workspace / CONFIG_FILE).read_text(encoding="utf-8-sig"))
        settings["exclude_short_term"] = True
        progress("Checking municipal sources and refreshing the shared public feed")
        try:
            await primary.sync(lambda *_: None, lambda: None)
        except (LibraryError, DatabaseError):
            if not primary.library.has_postings() and not primary.discovery.vacancies:
                raise
            notes.append("Public feed refresh failed. The search used available cached postings and live municipal results.")
        results = []
        primary.config.data_dir.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="comparison-", dir=primary.config.data_dir) as root:
            for index, resume in enumerate(resumes):
                folder = Path(root) / str(index)
                folder.mkdir()
                results.extend(await _score_resume(primary, resume, folder, settings, progress))
        rows = consolidate(results, primary.applied, primary.config.minimum_annual_pay, primary.discovery)
        observed = await asyncio.to_thread(verify_workday, rows, primary.discovery)
        rows = consolidate(results, primary.applied, primary.config.minimum_annual_pay, observed)
        notes.extend(observed.notes)
        _write(destination, rows, [resume.name for resume in resumes], primary.config.minimum_annual_pay, notes)
        return len(rows)
    finally:
        primary.close()
