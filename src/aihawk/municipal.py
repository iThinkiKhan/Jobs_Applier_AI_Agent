"""Small, public HTTP connectors for the municipal search."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from zoneinfo import ZoneInfo

import httpx
import yaml
from selectolax.lexbor import LexborHTMLParser

from aihawk.config import ConfigError, Filters
from aihawk.database import Job, _place_pattern, _plan_of, _whole_words, posting_keys
from aihawk.pay import plain_posting
from aihawk.search_rules import explicitly_short_term

SOURCES_FILE = "municipal-sources.yaml"
GOV = "governmentjobs"
FRONTLINE = "frontline"
IML = "iml"
HOSTS = {GOV: {"www.governmentjobs.com", "governmentjobs.com"}, FRONTLINE: {"www.applitrack.com", "phl.applitrack.com", "applitrack.com"},
         IML: {"www.iml.org", "iml.org"}}
GOV_PATH = re.compile(r"^/(?:careers/[^/]+/)?jobs/\d+(?:-\d+)?(?:/|$)", re.IGNORECASE)
FRONTLINE_PATH = re.compile(r"^/([a-z0-9_-]+)/onlineapp/", re.IGNORECASE)
WRITE = re.compile(r"""document\.write\(\s*(['"])((?:\\[\s\S]|(?!\1)[^\\])*)\1\s*\)""")
JS_ESCAPE = re.compile(r"\\(?:x([\da-fA-F]{2})|u([\da-fA-F]{4})|(['\"/\\nrt]))")
IML_LINK = re.compile(r"['\"](/cms/classifieds\.cfm\?[^'\"]+)['\"]", re.IGNORECASE)
FRONT_CLOSE = re.compile(r"Closing Date:\s*(\d{1,2}/\d{1,2}/\d{2,4})", re.IGNORECASE)
FRONT_POSTED = re.compile(r"Date Posted:\s*(\d{1,2}/\d{1,2}/\d{2,4})", re.IGNORECASE)
CLOSED_TITLE = re.compile(r"\b(?:position filled|posting closed)\b|\*\s*closed\s*\*", re.IGNORECASE)
PAY_UNITS = {"YEAR": "year", "HOUR": "hour", "WEEK": "week", "MONTH": "month"}
MAX_DETAILS = 12


@dataclass(frozen=True)
class Board:
    connector: str
    url: str
    employer: str = ""
    location: str = ""


@dataclass(frozen=True)
class Vacancy:
    job: Job
    source: str
    verified: bool = False


@dataclass(frozen=True)
class Discovery:
    vacancies: tuple[Vacancy, ...] = ()
    notes: tuple[str, ...] = ()


def _allowed(url: str, connector: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.hostname in HOSTS[connector] and parts.username is None and parts.port in (None, 443)


def load_boards(path: Path) -> tuple[Board, ...]:
    if not path.is_file():
        return ()
    try:
        rows = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or []
    except yaml.YAMLError as error:
        raise ConfigError(f"{path} is not valid YAML: {error}") from error
    if not isinstance(rows, list):
        raise ConfigError(f"{path} must be a list of public boards")
    boards = []
    for row in rows:
        if not isinstance(row, dict) or set(row) - {"connector", "url", "employer", "location"} or any(not isinstance(v, str) for v in row.values()):
            raise ConfigError(f"{path} contains an invalid board")
        connector, url = row.get("connector", ""), row.get("url", "")
        try:
            valid = connector in HOSTS and _allowed(url, connector)
        except ValueError:
            valid = False
        if not valid:
            raise ConfigError(f"{path} requires a supported connector and its public HTTPS URL")
        if connector == FRONTLINE and (not FRONTLINE_PATH.match(urlsplit(url).path) or not row.get("employer") or not row.get("location")):
            raise ConfigError(f"{path} Frontline boards need a tenant URL, employer, and city")
        boards.append(Board(connector, url, row.get("employer", ""), row.get("location", "")))
    return tuple(boards)


def _get(client: httpx.Client, url: str, connector: str) -> httpx.Response:
    for _ in range(4):
        if not _allowed(url, connector):
            raise ValueError("posting redirected outside its public job board")
        reply = client.get(url)
        if not reply.is_redirect:
            reply.raise_for_status()
            if len(reply.content) > 4_000_000:
                raise ValueError("job-board response exceeds 4 MB")
            return reply
        url = urljoin(url, reply.headers["location"])
    raise ValueError("too many job-board redirects")


def _text(response: httpx.Response) -> str:
    try:
        return response.content.decode(response.charset_encoding or "utf-8-sig")
    except (UnicodeDecodeError, LookupError):
        return response.content.decode("windows-1252", errors="replace")


def _job(title: str, employer: str, city: str, url: str, description: str) -> Job:
    return Job(url, employer, title, city, url, url, description, 0.75)


def _scope(filters: Filters):
    terms = tuple(form.text for node in _plan_of(filters).nodes if node.weight > 0 for form in node.forms)
    titles = _whole_words(terms) if terms else None
    excluded = _whole_words(filters.exclude) if filters.exclude else None
    places = _place_pattern(filters.locations).replace(r"\pL\pN", r"\w") if filters.locations else ""
    region = _whole_words(filters.regions) if filters.regions else None

    def accepts(title: str, location: str) -> bool:
        return (not titles or bool(titles.search(title))) and not (excluded and excluded.search(title)) and (
            not places or bool(re.search(places, location))
        ) and (not region or bool(region.search(location))) and not explicitly_short_term(title, "")

    return accepts


def _day(value: str) -> date | None:
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(value[:10], fmt).date()
        except ValueError:
            continue
    return None


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _json_job(document: LexborHTMLParser) -> dict:
    for script in document.css('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.text())
        except (ValueError, TypeError):
            continue
        nodes = data if isinstance(data, list) else _object(data).get("@graph", [data])
        for item in nodes:
            if _object(item).get("@type") == "JobPosting":
                return item
    return {}


def _structured_pay(data: dict) -> str:
    salary = _object(data.get("baseSalary"))
    amount = _object(salary.get("value"))
    unit = PAY_UNITS.get(str(amount.get("unitText", "")).upper())
    if salary.get("currency") != "USD" or not unit:
        return ""
    low = amount.get("minValue", amount.get("value"))
    high = amount.get("maxValue")
    if type(low) not in (int, float) or low <= 0:
        return ""
    upper = f" - ${high:,.2f}" if type(high) in (int, float) and high >= low else ""
    return f"Base salary: ${low:,.2f}{upper} per {unit}"


def government_card(node, base: str) -> Job | None:
    fields = node.attributes
    anchor = node.css_first('a[href*="/jobs/"]')
    if not anchor:
        return None
    url = urljoin(base, anchor.attributes["href"])
    if not _allowed(url, GOV) or not GOV_PATH.match(urlsplit(url).path):
        return None
    title = fields.get("data-job-title") or anchor.text(strip=True)
    company = fields.get("data-job-employer") or "GovernmentJobs listing"
    city = fields.get("data-job-location") or ""
    metadata = [item.text(separator=" ", strip=True) for item in node.css(".primaryInfo")]
    employment = fields.get("data-job-type", "")
    return _job(title, company, city, url, "\n".join([f"Employment type: {employment}", *metadata]))


def government_detail(job: Job, html_text: str, final_url: str, today: date, cutoff: date) -> Vacancy | None:
    document = LexborHTMLParser(html_text)
    data = _json_job(document)
    if not data:
        return Vacancy(job, "GovernmentJobs")
    closing, posted = (_day(str(data.get(field, ""))) for field in ("validThrough", "datePosted"))
    if (closing and closing < today) or (posted and posted < cutoff):
        return None
    title = str(data.get("title") or job.title)
    company = str(_object(data.get("hiringOrganization")).get("name") or job.company)
    salary = _structured_pay(data)
    parts = [salary, f"Employment type: {data.get('employmentType', '')}", plain_posting(str(data.get("description", "")))]
    description = "\n".join(part for part in parts if part) or job.description
    if not salary:
        description += "\n" + job.description
    # A public list hit alone is insufficient. The specific detail record must identify the same posting and be current.
    exact = posting_keys([job.url, final_url])
    verified = exact[0] == exact[1] and bool(closing and data.get("directApply") is True and data.get("hiringOrganization"))
    return Vacancy(_job(title, company, job.location, job.url, description), "GovernmentJobs", verified)


def _government(client: httpx.Client, board: Board, accepts, today: date, cutoff: date):
    page = _get(client, board.url, GOV)
    document = LexborHTMLParser(_text(page))
    cards = document.css("li[data-job-id]")
    if not cards and not re.search(r"\b(?:no jobs found|0 jobs found|no results found)\b", document.text(separator=" "), re.IGNORECASE):
        raise ValueError("unrecognized GovernmentJobs public results page")
    jobs = [job for card in cards if (job := government_card(card, str(page.url))) and accepts(job.title, job.location)
            and not explicitly_short_term(job.title, job.description)]
    notes = []
    for job in jobs[:MAX_DETAILS]:
        try:
            detail = _get(client, job.url, GOV)
            yield government_detail(job, _text(detail), str(detail.url), today, cutoff), None
        except (httpx.HTTPError, ValueError) as error:
            notes.append(str(error))
            yield Vacancy(job, "GovernmentJobs"), None
    if notes:
        yield None, f"{len(notes)} GovernmentJobs detail requests could not be verified"


def _decode_js(match: re.Match) -> str:
    if code := match[1] or match[2]:
        return chr(int(code, 16))
    return {"n": "\n", "r": "\r", "t": "\t"}.get(match[3], match[3])


def frontline_postings(payload: str, board: Board, today: date, cutoff: date) -> list[Vacancy]:
    literals = WRITE.findall(payload)
    if not literals:
        raise ValueError("unrecognized Frontline public listing response")
    document = LexborHTMLParser("".join(JS_ESCAPE.sub(_decode_js, fragment) for _, fragment in literals))
    tenant = FRONTLINE_PATH.match(urlsplit(board.url).path)[1]
    out = []
    for node in document.css("ul.postingsList[id]"):
        heading = node.css_first("td#wrapword")
        job_id = re.fullmatch(r"p(\d+)_", node.attributes["id"])
        button = node.css_first("input.ApplyButton")
        if not heading or not job_id or not button or not re.match(rf"\s*applyFor\(['\"]{job_id[1]}['\"]", button.attributes.get("onclick", "")):
            continue
        title = heading.text(deep=False, strip=True)
        text = node.text(separator=" ", strip=True).replace(" ", " ")
        close = FRONT_CLOSE.search(text)
        posted = FRONT_POSTED.search(text)
        if CLOSED_TITLE.search(title) or (close and _day(close[1]) and _day(close[1]) < today) or (posted and _day(posted[1]) and _day(posted[1]) < cutoff):
            continue
        url = urljoin(board.url, f"/{tenant}/onlineapp/default.aspx?" + urlencode({"AppliTrackJobId": job_id[1], "AppliTrackLayoutMode": "detail", "AppliTrackViewPosting": 1}))
        out.append(Vacancy(_job(title, board.employer, board.location, url, plain_posting(node.html)), "Frontline/AppliTrack", True))
    return out


def iml_tiles(html_text: str, base: str) -> list[Job]:
    document = LexborHTMLParser(html_text)
    tiles = document.css("button.classifieds-listing-tile")
    if not tiles and "currently no listings" not in document.text(separator=" ").lower():
        raise ValueError("unrecognized IML classifieds page")
    jobs = []
    for tile in tiles:
        title = tile.css_first(".classifieds-listing-tile-title b")
        city = tile.css_first(".classifieds-listing-tile-title i")
        body = tile.css_first(".classifieds-listing-tile-body")
        button = tile.css_first("input[onclick]")
        link = IML_LINK.search(button.attributes["onclick"]) if button else None
        if not title or not city or not link:
            continue
        url = urljoin(base, link[1])
        query = parse_qs(urlsplit(url).query)
        if query.get("job") != ["listing"] or not query.get("key", [""])[0].isdigit():
            continue
        location = city.text(strip=True)
        snippet = body.text(separator=" ", strip=True) if body else ""
        org = re.match(r"(?:The )?((?:City|Village|Town|County) of [\w .'-]+?)\s+(?:is|seeks|has|invites)\b", snippet, re.IGNORECASE)
        jobs.append(_job(title.text(strip=True), org[1] if org else location.split(",")[0] + " (IML listing)", location, url, snippet))
    return jobs


def _iml(client: httpx.Client, board: Board, accepts):
    page = _get(client, board.url, IML)
    jobs = [job for job in iml_tiles(_text(page), str(page.url)) if accepts(job.title, job.location)]
    for job in jobs[:MAX_DETAILS]:
        try:
            reply = _get(client, job.url, IML)
            doc = LexborHTMLParser(_text(reply))
            title = doc.css_first(".page-title-system, .page-title-system-border")
            content = title.parent.parent.html if title and title.parent and title.parent.parent else ""
            # IML is a discovery source, even when an ad includes an employer's application instructions.
            yield Vacancy(_job(job.title, job.company, job.location, job.url, plain_posting(content) or job.description), "Illinois Municipal League"), None
        except (httpx.HTTPError, ValueError):
            yield Vacancy(job, "Illinois Municipal League"), "An IML lead could only be read from its listing summary"


def discover(boards: tuple[Board, ...], filters: Filters, cutoff: date, *, client: httpx.Client | None = None) -> Discovery:
    if not boards:
        return Discovery()
    if client is None:
        with httpx.Client(timeout=8, headers={"User-Agent": "AIHawk municipal job search"}) as owned:
            return discover(boards, filters, cutoff, client=owned)
    today = datetime.now(ZoneInfo("America/Chicago")).date()
    accepts = _scope(filters)
    vacancies, notes = [], []
    for board in boards:
        try:
            if board.connector == GOV:
                rows = list(_government(client, board, accepts, today, cutoff))
            elif board.connector == IML:
                rows = list(_iml(client, board, accepts))
            else:
                rows = [(item, None) for item in frontline_postings(_text(_get(client, board.url, FRONTLINE)), board, today, cutoff)]
            accepted = [item for item, _ in rows if item and accepts(item.job.title, item.job.location)
                        and not explicitly_short_term(item.job.title, item.job.description)]
            vacancies.extend(accepted)
            notes.append(f"{board.employer or board.connector}: {len(accepted)} matching postings")
            notes.extend(note for _, note in rows if note)
        except (httpx.HTTPError, ValueError, KeyError) as error:
            notes.append(f"{board.employer or board.connector}: {type(error).__name__} reading {board.url}")
    by_key = {}
    for key, vacancy in zip(posting_keys([v.job.url for v in vacancies]), vacancies, strict=True):
        if key not in by_key or (vacancy.verified and not by_key[key].verified):
            by_key[key] = vacancy
    return Discovery(tuple(by_key.values()), tuple(notes))
