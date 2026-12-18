"""AIHawk's folder: the settings and everything it remembers about one person's search."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from ipaddress import ip_address, ip_network
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

CONFIG_FILE = "aihawk.yaml"
KEY_FILE = "key"
DEFAULT_BASE_URL = "https://api.orcarouter.ai/v1"
# The variable that holds the model key, unless the settings name another. The browser is given no variable that holds a key.
KEY_ENV = "ORCAROUTER_API_KEY"
LOCAL_KEY_ENV = "AIHAWK_LOCAL_API_KEY"
LOCAL_PLACEHOLDER_KEY = "local-no-auth"
LOCAL_NETWORKS = tuple(ip_network(network) for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"))
# Where a person gets a key. A referral link, as the README says: AIHawk gets a share of what is spent through it.
KEY_URL = "https://www.orcarouter.ai/ref/ref_accd17afb78fc95ac4d7"
# Fills the forms and reads their screenshots. Chosen over z-ai/glm-5.3-flash, which was slower and dearer on the same forms.
DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash"
# For the plan and the other short calls of a search. deepseek-v4.1-flash did not keep the plan's nested schema, and
# z-ai/glm-5.3-flash was too slow for a search.
DEFAULT_QUICK_MODEL = "google/gemini-3.5-flash"
# Answers, for each posting, whether it is in line with the candidate, and how sure it is: that is the posting's score.
DEFAULT_DECISION_MODEL = "typesafe/jev-1.14"
# The Hugging Face dataset the pipeline publishes to. It was GitHub's releases until 2026-11-08: see pipeline/publish.py.
# Set in the environment, an application is a trial: the form is filled and the send control named, and nothing is sent, nor
# counted. Read in one place, so what is sent and what is counted can never disagree about it.
DRY_RUN_ENV = "AIHAWK_DRY_RUN"
DEFAULT_DATABASE = "https://huggingface.co/datasets/feder-cr/jobs/resolve/main/library/manifest.json"
# The manifest of the layout before 2026-11-09, which a settings file may still name: it means the default now.
OLD_DATABASE = "https://huggingface.co/datasets/feder-cr/jobs/resolve/main/manifest.json"
# A search looks back this many days by default: the owner's decision of 2026-11-09. The database holds 60.
DEFAULT_MAX_AGE_DAYS = 15


class ConfigError(Exception):
    """aihawk.yaml or a file it needs says something that cannot be used."""


@dataclass(frozen=True)
class Form:
    """One wording a title may use for a node. The weight says how surely that exact wording means the job."""

    text: str
    weight: float = 1.0


@dataclass(frozen=True)
class Node:
    """One facet of the job, and the wordings that stand for it. The weight says how telling the facet is; 0 only conditions arcs."""

    id: str
    weight: float
    forms: tuple[Form, ...]


@dataclass(frozen=True)
class Arc:
    """When or unless a node (or a phrase) is in the title, scale the nodes named in `then`; "*" scales the whole title."""

    then: tuple[tuple[str, float], ...]
    when: str = ""
    unless: str = ""


@dataclass(frozen=True)
class Plan:
    nodes: tuple[Node, ...] = ()
    arcs: tuple[Arc, ...] = ()


@dataclass(frozen=True)
class Filters:
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    locations: tuple[str, ...] = ()
    cities: tuple[str, ...] = ()
    countries: tuple[str, ...] = ()
    plan: Plan = field(default_factory=Plan)
    regions: tuple[str, ...] = ()

    def titles(self) -> str:
        """What a person reads as the job titles searched: the first wording of each of the plan's first nodes, not their ids."""
        nodes = [node for node in self.plan.nodes if node.forms][:3]
        return ", ".join(node.forms[0].text for node in nodes) or ", ".join(self.include[:3])


@dataclass(frozen=True)
class Config:
    workspace: Path
    goals: str = ""
    database: str = DEFAULT_DATABASE
    max_age_days: int = DEFAULT_MAX_AGE_DAYS
    model: str = DEFAULT_MODEL
    quick_model: str = DEFAULT_QUICK_MODEL
    decision_model: str = DEFAULT_DECISION_MODEL
    filters: Filters = field(default_factory=Filters)
    local_base_url: str = ""
    review_model: str = ""
    local_disable_thinking: bool = False
    minimum_annual_pay: int = 0
    exclude_short_term: bool = False
    local_application_mode: str = "dry-run"

    @property
    def cv(self) -> Path:
        return self.workspace / "cv.md"

    @property
    def answers_file(self) -> Path:
        """Where the answers were kept before they moved into the store: read once, to import them."""
        return self.workspace / "answers.yaml"

    @property
    def store_file(self) -> Path:
        return self.data_dir / "jobs.db"

    @property
    def data_dir(self) -> Path:
        return self.workspace / "data"

    @property
    def key_file(self) -> Path:
        return self.workspace / KEY_FILE

    @property
    def browser_profile(self) -> Path:
        """The one Firefox profile for everything the browser does: the person's sign-ins and the applications."""
        return self.workspace / "browser-profile"

    def api_key(self) -> str:
        """The model's key: from the environment, or the one the person typed in."""
        if self.local_base_url:
            return os.environ.get(LOCAL_KEY_ENV, "").strip() or LOCAL_PLACEHOLDER_KEY
        from_environment = os.environ.get(KEY_ENV, "").strip()
        if from_environment:
            return from_environment
        return self.key_file.read_text(encoding="utf-8-sig").strip() if self.key_file.is_file() else ""

    def key_from_environment(self) -> bool:
        return bool(os.environ.get(KEY_ENV, "").strip())

    def save_key(self, key: str) -> None:
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.key_file.touch(mode=0o600, exist_ok=True)
        self.key_file.write_text(key.strip(), encoding="utf-8")


def dry_run() -> bool:
    """Whether this run is a trial that sends nothing."""
    return bool(os.environ.get(DRY_RUN_ENV, "").strip())


def default_home() -> Path:
    return Path.home() / ".aihawk"


def _words(value: object, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"{name} must be a list of words")
    return tuple(value)


def _items(value: object, name: str) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ConfigError(f"{name} must be a list")
    return value


def _days(value: object, name: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{name} must be a whole number of days, not {value!r}") from None


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{name} must be a word or phrase, not {value!r}")
    return value


def _weight(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ConfigError(f"{name} must be a number, 0 or more, not {value!r}")
    return float(value)


def _node(entry: object) -> Node:
    if not isinstance(entry, dict):
        raise ConfigError(f"a node needs id, weight and forms: {entry!r}")
    forms = tuple(_form(item) for item in _items(entry.get("forms"), "a node's forms"))
    return Node(_text(entry.get("id"), "a node's id"), _weight(entry.get("weight", 1.0), "a node's weight"), forms)


def _form(entry: object) -> Form:
    if not isinstance(entry, dict):
        raise ConfigError(f"a form needs text and weight: {entry!r}")
    return Form(_text(entry.get("text"), "a form's text"), _weight(entry.get("weight", 1.0), "a form's weight"))


def _arc(entry: object) -> Arc:
    if not isinstance(entry, dict):
        raise ConfigError(f"an arc needs when or unless, and then: {entry!r}")
    when = str(entry.get("when") or "")
    unless = str(entry.get("unless") or "")
    # Exactly one condition: an arc with both, or with neither, would not say what it means.
    if bool(when) == bool(unless):
        raise ConfigError(f"an arc needs exactly one of when or unless: {entry!r}")
    then = tuple(_target(item) for item in _items(entry.get("then"), "an arc's then"))
    return Arc(then, when, unless)


def _target(entry: object) -> tuple[str, float]:
    if not isinstance(entry, dict):
        raise ConfigError(f"a target needs target and multiplier: {entry!r}")
    multiplier = entry.get("multiplier")
    if isinstance(multiplier, bool) or not isinstance(multiplier, (int, float)):
        raise ConfigError(f"a multiplier must be a number, not {multiplier!r}")
    return _text(entry.get("target"), "a target"), float(multiplier)


def _plan(value: object) -> Plan:
    if value is None:
        return Plan()
    if not isinstance(value, dict):
        raise ConfigError("filters.plan must be a mapping with nodes and arcs")
    nodes = tuple(_node(entry) for entry in _items(value.get("nodes"), "filters.plan.nodes"))
    arcs = tuple(_arc(entry) for entry in _items(value.get("arcs"), "filters.plan.arcs"))
    ids = {node.id for node in nodes}
    for arc in arcs:
        for target, _ in arc.then:
            if target != "*" and target not in ids:
                raise ConfigError(f"an arc targets {target!r}, which is no node in filters.plan")
    return Plan(nodes, arcs)


def _local_url(value: object) -> str:
    if value is None:
        return ""
    message = "local_base_url must be an HTTP(S) /v1 URL with a loopback or private LAN IP address"
    try:
        url = _text(value, "local_base_url").strip().rstrip("/")
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
        address = ip_address(host)
    except ValueError:
        raise ConfigError(message) from None
    if (
        parts.scheme not in {"http", "https"} or parts.path != "/v1" or parts.query or parts.fragment
        or parts.username is not None or "%" in host or port == 0
        or not (address.is_loopback or any(address in network for network in LOCAL_NETWORKS))
    ):
        raise ConfigError(message)
    return url


def load_config(workspace: Path) -> Config:
    """The settings in the folder. Nothing there yet is a new search, not an error."""
    path = workspace / CONFIG_FILE
    if not path.is_file():
        return Config(workspace=workspace)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
    except yaml.YAMLError as error:
        raise ConfigError(f"{path} is not valid YAML: {error}") from error
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must be a mapping of settings")

    filters = raw.get("filters") or {}
    if not isinstance(filters, dict):
        raise ConfigError("filters must be a mapping")
    local_url = _local_url(raw.get("local_base_url"))
    model = _text(raw.get("model"), "model for local inference").strip() if local_url else str(raw.get("model") or DEFAULT_MODEL)
    review_model = str(raw.get("review_model") or "").strip()
    if review_model and not local_url:
        raise ConfigError("review_model requires local_base_url")
    disable_thinking = raw.get("local_disable_thinking", False)
    if not isinstance(disable_thinking, bool):
        raise ConfigError("local_disable_thinking must be true or false")
    minimum_pay = raw.get("minimum_annual_pay", 0)
    if type(minimum_pay) is not int or minimum_pay < 0:
        raise ConfigError("minimum_annual_pay must be a nonnegative whole dollar amount")
    exclude_short_term = raw.get("exclude_short_term", False)
    if not isinstance(exclude_short_term, bool):
        raise ConfigError("exclude_short_term must be true or false")
    local_application_mode = raw.get("local_application_mode", "dry-run")
    if local_application_mode not in ("dry-run", "live"):
        raise ConfigError("local_application_mode must be dry-run or live")
    return Config(
        workspace=workspace,
        goals=str(raw.get("goals") or ""),
        database=DEFAULT_DATABASE if str(raw.get("database") or OLD_DATABASE) == OLD_DATABASE else str(raw["database"]),
        max_age_days=_days(raw.get("max_age_days", DEFAULT_MAX_AGE_DAYS), "max_age_days"),
        model=model,
        quick_model=str(raw.get("quick_model") or (model if local_url else DEFAULT_QUICK_MODEL)),
        decision_model=str(raw.get("decision_model") or (model if local_url else DEFAULT_DECISION_MODEL)),
        filters=Filters(
            _words(filters.get("include"), "filters.include"),
            _words(filters.get("exclude"), "filters.exclude"),
            _words(filters.get("locations"), "filters.locations"),
            _words(filters.get("cities"), "filters.cities"),
            _words(filters.get("countries"), "filters.countries"),
            _plan(filters.get("plan")),
            _words(filters.get("regions"), "filters.regions"),
        ),
        local_base_url=local_url,
        review_model=review_model,
        local_disable_thinking=disable_thinking,
        minimum_annual_pay=minimum_pay,
        exclude_short_term=exclude_short_term,
        local_application_mode=local_application_mode,
    )
