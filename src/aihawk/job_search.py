"""Run the broad, three-résumé search on the existing local workspace."""

from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import duckdb

from aihawk.application_profile import load_candidate
from aihawk.config import ConfigError, Filters, Plan, load_config
from aihawk.database import DatabaseError, Job, posting_keys, search
from aihawk.discord_alerts import send_alerts
from aihawk.discord_bot import BOT_FILE, save_matches
from aihawk.library import LibraryError
from aihawk.liveness import posting_is_closed
from aihawk.pay import posting_pay
from aihawk.report import Recommendation, Result, _write, consolidate, verify_workday
from aihawk.scoring import local_fits, question, score
from aihawk.search_rules import REMOTE, SearchRequest, in_area, remote_limits
from aihawk.session import Log, Session

LIMIT = 30
REMOTE_WORDS = ('Remote', 'Work From Home', 'Telework', 'Virtual', 'Anywhere', 'Nationwide')
PRIORITIES = ('Network Engineer', 'Network Technician', 'Network Operations', 'NOC Technician', 'Desktop Support',
              'Endpoint Administrator', 'Network Support', 'Systems Engineer', 'Security Operations', 'Infrastructure Support')
GOVERNMENT = re.compile(r'\bcity of\b|\bcounty\b|\bdistrict\b|\bvillage of\b|\bsheriff\b|governmentjobs\.com', re.IGNORECASE)
SENIOR = re.compile(r'\b(?:senior(?!\s+(?:care|center|citizens?|living|services)\b)|sr)\b', re.IGNORECASE)
GOALS = ('Find full-time IT jobs across public and private employers: on-site or hybrid near Wood Dale, Illinois, or U.S. remote. '
         'Favor early- and mid-career openings. '
         'Favor networking, infrastructure, systems and endpoint administration, public-safety systems and IT support. '
         'Consider junior security operations and Microsoft 365 administration when the résumé supports the requirements. '
         'Keep unknown pay for review. Require stated starting base pay of at least $70,000.')


def _shortlist(candidates: list[Job]) -> list[Job]:
    candidates = [job for job in candidates if not SENIOR.search(job.title)]
    public, remote, other = [], [], []
    for job in candidates:
        if GOVERNMENT.search(f'{job.company} {job.url}'):
            public.append(job)
        elif REMOTE.search(job.location):
            remote.append(job)
        else:
            other.append(job)
    groups = (public, remote, other)
    first = [job for i in range(LIMIT // len(groups)) for group in groups for job in group[i:i + 1]]
    seen = {job.id for job in first}
    return (first + [job for job in candidates if job.id not in seen])[:LIMIT]


def _limits(row: Recommendation, area: Filters) -> str:
    job = row.result
    return remote_limits(Job(job.url, job.employer, job.title, job.location, '', '', job.description), area)


def _match(row: Recommendation, area: Filters) -> dict[str, object]:
    job = row.result
    return {'url': row.evidence or job.url, 'employer': job.employer, 'title': job.title, 'location': job.location, 'description': job.description,
            'score': job.score, 'annual_base': row.annual_base, 'resume': job.resume, 'status': row.status, 'limits': _limits(row, area),
            'pay': f'${row.annual_base:,.0f} starting base pay' if row.annual_base is not None else 'Pay unknown, review'}


async def run_search(workspace: Path, destination: Path | None, progress: Log, query: str = '') -> Path:
    request = SearchRequest.parse(query)
    if not load_config(workspace).local_base_url:
        raise ConfigError('Configure the local inference endpoint before starting the broad search.')
    candidate = await asyncio.to_thread(load_candidate, workspace)
    session = Session(workspace)
    try:
        config = session.config
        filters = replace(config.filters, include=request.terms or tuple(dict.fromkeys((*config.filters.include, *PRIORITIES))),
                          plan=Plan())
        anywhere = replace(filters, regions=REMOTE_WORDS, cities=(), locations=(), countries=('US', 'USA', 'UNITED STATES'))
        minimum_pay = max(70_000, config.minimum_annual_pay)
        session.home = config.filters
        session.config = replace(config, filters=filters, goals=GOALS, minimum_annual_pay=minimum_pay, exclude_short_term=True)

        notes = [f'Search filter · {query}'] if query else []
        progress('Refreshing public boards and the AIHawk job feed.')
        try:
            await session.sync(lambda done, total: progress(f'Feed · {done}/{total}') if done in (0, total) else None, lambda: None)
        except (LibraryError, DatabaseError):
            if not session.library.has_postings() and not session.discovery.vacancies:
                raise
            notes.append('The feed refresh failed. The search used available cached postings and newly checked public boards.')
        progress('Selecting titles near home and U.S. remote from the job feed.')
        try:
            near = [] if request.scope == 'remote' else await asyncio.to_thread(search, session.library, filters, config.max_age_days, 200)
            remote = [] if request.scope == 'local' else await asyncio.to_thread(search, session.library, anywhere, config.max_age_days, 350)
            feed = [job for job in (*near, *remote) if request.accepts(job) and in_area(job.location, session.area)]
            progress(f'Checking pay and job descriptions for {len(feed)} feed results.')
            descriptions = await asyncio.to_thread(session.library.descriptions, [job.url for job in feed])
        except (DatabaseError, duckdb.Error):
            if not session.discovery.vacancies:
                raise ConfigError('The job feed could not be read and the public boards returned no usable vacancies.') from None
            feed, descriptions = [], []
            notes.append('The job feed could not be read. This report covers the current public-board vacancies.')
        jobs = [v.job for v in session.discovery.vacancies] + [
            replace(job, description=description or '') for job, description in zip(feed, descriptions, strict=True)
        ]
        session._remember_keys([job.url for job in jobs])
        unique = {}
        for job in jobs:
            unique.setdefault(session._keys[job.url], job)
        skipped = {entry.key for entry in session.store.queued() if entry.state == 'rejected'}
        applied = set(posting_keys([row.job.url for row in session.store.all() if row.status in ('submitted', 'unconfirmed')]))
        chosen = _shortlist([job for key, job in unique.items() if key not in applied and key not in skipped and request.accepts(job) and session.eligible(job)])
        progress(f'{len(unique)} candidates checked · {len(chosen)} selected for three-résumé scoring.')

        asked = question(GOALS, 'the Wood Dale, Illinois area, or remote in the United States')
        results = []
        for index, job in enumerate(chosen, 1):
            ratings = []
            annual_base = posting_pay(job.description).low
            for _, path, cv in candidate.resumes:
                for _ in range(2):
                    value, = await local_fits(session.client, config.decision_model, cv, [job], asked,
                                             disable_thinking=config.local_disable_thinking)
                    if isinstance(value, float):
                        ratings.append(Result(path.name, job.title, job.company, job.location, job.url, score(value), annual_base, job.description))
                        break
            if len(ratings) == len(candidate.resumes):
                results.extend(ratings)
            else:
                notes.append(f'The local model could not finish scoring {job.title} at {job.company} across all three résumés.')
            progress(f'Scoring · {index}/{len(chosen)} postings')
        if chosen and not results:
            raise ConfigError('The local model did not finish any three-résumé comparisons. Check its model and run the search again.')

        rows = consolidate(results, session.applied, minimum_pay, session.discovery)
        observed = await asyncio.to_thread(verify_workday, rows, session.discovery)
        rows = consolidate(results, session.applied, minimum_pay, observed)
        checked = await asyncio.gather(*(posting_is_closed(row.evidence or row.result.url) for row in rows))
        rows = [row for row, closed in zip(rows, checked, strict=True) if not closed]
        notes += [*observed.notes, f'Scored {len(results)} complete job/résumé combinations across {len(chosen)} selected postings.',
                  f'Inspected {len(unique)} feed and public-board candidates. The shortlist samples public-sector, remote, and nearby private jobs.',
                  'On-site and hybrid jobs are limited to the Illinois towns in the settings. Remote jobs naming another state or country are left out.']
        notes += [f'{row.result.title} at {row.result.employer}: {limits}.' for row in rows if (limits := _limits(row, session.area))]
        report = destination or workspace.parent / 'reports' / f'us-it-search-{datetime.now():%Y%m%d-%H%M%S}.md'
        _write(report, rows, [path.name for _, path, _ in candidate.resumes], minimum_pay, notes, title='U.S. IT job search')
        progress(f'Wrote {len(rows)} postings to {report}.')
        if (workspace / BOT_FILE).is_file():
            # The bot shows each match, to be answered with apply or skip, in place of the one-way alert.
            save_matches(workspace, [_match(row, session.area) for row in rows])
        else:
            await send_alerts(workspace, session.store, rows, progress)
        return report
    finally:
        await session.close_inference()
        session.close()
