"""Persistent application exclusions and employment-type checks."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from aihawk.config import ConfigError, Filters
from aihawk.database import Job, _place_pattern, _whole_words, posting_keys
from aihawk.pay import plain_posting

APPLIED_FILE = "applied-jobs.yaml"
ORG_SUFFIXES = {"co", "company", "corporation", "corp", "inc", "incorporated", "limited", "llc", "ltd", "plc"}
CONTRACT = r"\b\d{1,2}[- ](?:day|week|month|year)s?\s+(?:contract|assignment|appointment)\b"
SHORT_TERM = (r"(?:interns?\b|internships?\b|co[- ]op\b|temporar(?:y|ily)\b|temp\b|seasonal\b|interim\b|"
              r"fixed[- ]term\b|limited[- ]term\b|short[- ]term\b|term[- ]limited\b|" + CONTRACT + ")")
TITLE_TYPE = re.compile(r"\b" + SHORT_TERM, re.IGNORECASE)
DESCRIPTION_TYPE = re.compile(
    r"(?:^|[.!?]\s+)(?:\s*(?:job|employment|position|appointment|assignment)\s+(?:type|status)\s*[:–-]\s*"
    r"|\s*(?:(?:this|the)\s+)?(?:job|role|position|appointment|assignment)\s+(?:is|will be)\s+(?:an?\s+)?"
    r"|\s*this\s+(?:is|will be)\s+(?:an?\s+)?)"
    r"(?:(?:full|part)[- ]time\s*[,/–-]?\s*)?" + SHORT_TERM,
    re.IGNORECASE | re.MULTILINE,
)
BARE_TYPE = re.compile(r"^\s*" + SHORT_TERM + r"\s+(?:position|job|appointment|employment)\b", re.IGNORECASE | re.MULTILINE)

REMOTE = re.compile(r"\b(?:remote|telework|telecommute|virtual|anywhere|nationwide|work[- ]from[- ]home)\b", re.IGNORECASE)
# What a location may say around "remote" and still name no place narrower than the country.
NOT_A_PLACE = re.compile(r"\b(?:remote|telework|telecommute|virtual|anywhere|nationwide|work[- ]from[- ]home|fully|only|work|job|position|eligible|options?|"
                         r"any|location|in|the|within|based|unavailable|united states(?: of america)?|usa?|u\.s\.a?\.?)(?![^\W_])|[\W\d_]+", re.IGNORECASE)


@dataclass(frozen=True)
class SearchRequest:
    """A one-run title filter within the existing pay, geography and exclusion rules."""
    scope: str = ''
    terms: tuple[str, ...] = ()

    @classmethod
    def parse(cls, text: str) -> SearchRequest:
        parts = text.casefold().split()
        scope = parts.pop(0) if parts and parts[0] in ('remote', 'local') else ''
        if len(parts) > 6 or any(not re.fullmatch(r'[\w][\w.+#/-]{0,29}', term) for term in parts):
            raise ConfigError('Use up to six title words, for example **search remote network engineer** or **search local support**.')
        return cls(scope, tuple(parts))

    def accepts(self, job: Job) -> bool:
        if self.scope and (self.scope == 'remote') != bool(REMOTE.search(job.location)):
            return False
        return all(term in job.title.casefold() for term in self.terms)


def in_area(location: str, filters: Filters) -> bool:
    """Whether a job can be done from the searched area: in one of its towns, or remote with no other state or country named.
    Every place is allowed when the settings do not name both towns and their region."""
    if not (filters.locations and filters.regions):
        return True
    region = _whole_words(filters.regions)
    towns = _place_pattern(filters.locations).replace(r"\pL\pN", r"\w")
    if region.search(location) and re.search(towns, location):
        return True
    for place in re.split(r"[|;\n]| or ", location):
        if REMOTE.search(place) and (region.search(place) or not NOT_A_PLACE.sub("", place)):
            return True
    return False


def shuts_out(job: Job, filters: Filters) -> bool:
    """Whether a remote posting says in so many words that people in the searched region cannot have it."""
    if not (filters.locations and filters.regions) or not REMOTE.search(job.location):
        return False
    text = " ".join(plain_posting(job.description).split())
    return bool(re.search(r"\b(?:not (?:currently )?(?:available|open|eligible|hiring|able to (?:hire|employ))|unable to (?:hire|employ)|"
                          r"(?:cannot|can't|do not|don't) (?:currently )?(?:hire|employ)|except(?: for)?|excluding)\b[^.]{0,150}\b"
                          + re.escape(filters.regions[0]) + r"\b", text, re.IGNORECASE))


def remote_limits(job: Job, filters: Filters) -> str:
    """For a remote job, what its posting leaves open about living in the searched region; nothing to say is an empty text."""
    if not (filters.locations and filters.regions) or not REMOTE.search(job.location):
        return ""
    region = _whole_words(filters.regions[:1])
    text = " ".join(plain_posting(job.description).split())
    if region.search(job.location) or re.search(r"\b(?:anywhere|any state|all (?:50|fifty) states|nationwide)\b", f"{job.location} {text}", re.IGNORECASE):
        return ""
    if region.search(text):
        return f"Remote · the posting mentions {filters.regions[0]}; check that residents can apply"
    return f"Remote · confirm it is open to {filters.regions[0]} residents"


def normalized(value: str) -> str:
    folded = unicodedata.normalize("NFKC", value).casefold().replace("&", " and ")
    return " ".join(re.findall(r"[^\W_]+", folded))


def employer_name(value: str) -> str:
    words = normalized(value).split()
    while words and words[-1] in ORG_SUFFIXES:
        words.pop()
    return " ".join(words)


def explicitly_short_term(title: str, description: str) -> bool:
    if TITLE_TYPE.search(title):
        return True
    text = plain_posting(description).replace("**", "")
    return bool(DESCRIPTION_TYPE.search(text) or BARE_TYPE.search(text))


@dataclass(frozen=True)
class AppliedJobs:
    employers: frozenset[str] = frozenset()
    keys: frozenset[str] = frozenset()

    def excludes(self, employer: str, key: str) -> bool:
        return employer_name(employer) in self.employers or key in self.keys


def load_applied(path: Path) -> AppliedJobs:
    if not path.is_file():
        return AppliedJobs()
    try:
        entries = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
    except yaml.YAMLError as error:
        raise ConfigError(f"{path} is not valid YAML: {error}") from error
    if not isinstance(entries, dict) or set(entries) - {"employers", "jobs"}:
        raise ConfigError(f"{path} accepts employers and jobs lists")
    employers, jobs = (entries.get(field, []) for field in ("employers", "jobs"))
    for values in (employers, jobs):
        if not isinstance(values, list) or any(not isinstance(value, str) or not value.strip() for value in values):
            raise ConfigError(f"{path} requires nonempty text values in its lists")
    if any(urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).hostname for url in jobs):
        raise ConfigError(f"{path} job entries must be HTTP or HTTPS posting URLs")
    return AppliedJobs(frozenset(employer_name(name) for name in employers), frozenset(posting_keys(jobs)))
