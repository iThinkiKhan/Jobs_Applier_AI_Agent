"""What AIHawk knows about each job, and the person's answers, in one SQLite file of the workspace."""

from __future__ import annotations

import csv
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from aihawk.database import Job, posting_keys
from aihawk.secret import is_sealed, seal, unseal

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    company TEXT NOT NULL,
    title TEXT NOT NULL,
    location TEXT NOT NULL,
    url TEXT NOT NULL,
    apply_url TEXT NOT NULL,
    description TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new',
    score REAL,
    lexical REAL NOT NULL DEFAULT 0,
    note TEXT,
    sent_at TEXT,
    final_url TEXT,
    verdict TEXT,
    verdict_evidence TEXT,
    page_text TEXT,
    screenshot TEXT,
    first_seen TEXT NOT NULL,
    updated TEXT NOT NULL,
    cost REAL,
    reason TEXT
)
"""

# The one password AIHawk makes for the job sites that need an account. Kept sealed: encrypted in the store with a key in
# its own file beside it, and opened only when an answer is read.
ACCOUNT_PASSWORD = "account_password"
SECRET_ANSWERS = frozenset({ACCOUNT_PASSWORD})
# Answers AIHawk keeps for itself: the person is never shown or counted them with their own.
OWN_ANSWERS = frozenset({ACCOUNT_PASSWORD})
# AIHawk's own state, which is not an answer and never reaches the model: where the mailbox stands (gmail, outlook, later).
MAIL_PROVIDER = "mail_provider"

ACCOUNTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    host TEXT PRIMARY KEY,
    email TEXT NOT NULL,
    made_at TEXT NOT NULL
)
"""

STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS state (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""

QUEUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS application_queue (
    key TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    state TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    resume TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    updated TEXT NOT NULL
)
"""

ANSWERS_SCHEMA = """
CREATE TABLE IF NOT EXISTS answers (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    source TEXT NOT NULL,
    updated TEXT NOT NULL
)
"""

# new -> scored -> refused | blocked | failed | submitted | unconfirmed, or new -> passed_over when Jev gave no answer.
# shortlisted is a status an older store may still hold, for a job waiting to be scored: see JEV_ONLY.
SUBMITTED = ("submitted", "unconfirmed")
# How far along a job is, for keeping one of two rows that turn out to be the same posting: a sent one is never lost.
PROGRESS = ("new", "passed_over", "shortlisted", "scored", "failed", "blocked", "refused", "unconfirmed", "submitted")
# The store's ids follow key.sql; 2 is the key that knows a Workday or SmartRecruiters posting under any of its links.
KEY_VERSION = 2
# 3: Jev alone scores; the jobs an older store left waiting or passed over, with no score, are new again.
JEV_ONLY = 3
# 4: a job's id is its address, as the database's since 2026-11-09, and its key is kept beside it: the same posting under
# another of its links is known by the key, and never comes back as new, to be sent twice.
URL_IDS = 4
# 5: a round whose request got no answer used to set its jobs aside for good; those with no score are read again.
RETRY_SET_ASIDE = 5
# 6: the mailbox's state moves out of the answers, where the model read it on every form, into the store's own state.
MAIL_STATE = 6
# 7: GovernmentJobs and Frontline posting IDs are stable across their public link formats.
MUNICIPAL_KEYS = 7
# The jobs the person sees as tried, and what each status says in plain words.
# The sign each tried job has in the list: sent, sent but not confirmed, not sent.
SENT_MARKS = {"submitted": "✓", "unconfirmed": "?", "refused": "✗", "blocked": "✗", "failed": "✗"}
SENT_WORDS = {
    "submitted": "sent and confirmed",
    "unconfirmed": "sent, not confirmed",
    "refused": "refused by the form",
    "blocked": "blocked",
    "failed": "failed",
}
LEXICAL_SHARE = 0.5
# A spreadsheet runs a cell that starts like a formula; such a cell is written as text.
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
COLUMNS = ("When", "Company", "Role", "Status", "What the page said", "Posting", "Final address", "Screenshot", "What was filled", "Page text")


@dataclass(frozen=True)
class Proof:
    """What the page said after the click. Blank for a job that was not clicked."""

    at: str = ""
    url: str = ""
    verdict: str = ""
    evidence: str = ""
    text: str = ""
    screenshot: str = ""


@dataclass(frozen=True)
class Sent:
    """A job that was tried: when, its status and reason, and what the page said."""

    job: Job
    status: str
    note: str
    when: str
    proof: Proof
    cost: float | None = None
    # Why it was not sent, in one word: see apply.py.
    reason: str = ""


@dataclass(frozen=True)
class Stored:
    job: Job
    status: str
    score: float | None
    note: str | None


@dataclass(frozen=True)
class Queued:
    item: Stored
    key: str
    state: str
    attempts: int
    resume: str
    note: str


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def safe_name(text: str) -> str:
    """A job's id as a file name."""
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")[:120]


def sent_word(item: Sent) -> str:
    return SENT_WORDS.get(item.status, item.status)


def said(item: Sent) -> str:
    """What the page said, or the reason the job was not sent."""
    return item.proof.evidence or item.note


def inert(cell: str) -> str:
    return "'" + cell if cell.startswith(FORMULA_START) else cell


def write_applied(path: Path, sent: list[Sent]) -> None:
    """applied.csv, written whole beside itself and renamed over the old one, so it is never half written."""
    temp = path.with_name(path.name + ".tmp")
    with temp.open("w", newline="", encoding="utf-8-sig") as out:
        writer = csv.writer(out)
        writer.writerow(COLUMNS)
        for item in sent:
            cells = (item.when, item.job.company, item.job.title, sent_word(item), said(item), item.job.url, item.proof.url, item.proof.screenshot, item.note, item.proof.text)
            writer.writerow(inert(cell) for cell in cells)
    os.replace(temp, path)


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._key_file = path.with_name("secret.key")
        self._db = sqlite3.connect(path)
        self._db.row_factory = sqlite3.Row
        self._db.execute(SCHEMA)
        self._db.execute(ANSWERS_SCHEMA)
        self._db.execute(ACCOUNTS_SCHEMA)
        self._db.execute(STATE_SCHEMA)
        self._db.execute(QUEUE_SCHEMA)
        # A store from before the cost was kept gets the column; the rows keep their nulls.
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(jobs)")}
        if "cost" not in columns:
            self._db.execute("ALTER TABLE jobs ADD COLUMN cost REAL")
            self._db.commit()
        if "key" not in columns:
            self._db.execute("ALTER TABLE jobs ADD COLUMN key TEXT")
            self._db.commit()
        if "reason" not in columns:
            self._db.execute("ALTER TABLE jobs ADD COLUMN reason TEXT")
            self._db.commit()
        self._db.execute("CREATE INDEX IF NOT EXISTS jobs_key ON jobs (key)")
        if self._db.execute("PRAGMA user_version").fetchone()[0] < KEY_VERSION:
            self._rekey()
        if self._db.execute("PRAGMA user_version").fetchone()[0] < JEV_ONLY:
            # Jobs waiting or passed over that were never scored: Jev reads them again.
            self._db.execute("UPDATE jobs SET status = 'new' WHERE status IN ('shortlisted', 'passed_over') AND score IS NULL")
            self._db.execute(f"PRAGMA user_version = {JEV_ONLY}")
            self._db.commit()
        if self._db.execute("PRAGMA user_version").fetchone()[0] < URL_IDS:
            self._by_address()
        if self._db.execute("PRAGMA user_version").fetchone()[0] < RETRY_SET_ASIDE:
            self._db.execute("UPDATE jobs SET status = 'new' WHERE status = 'passed_over' AND score IS NULL")
            self._db.execute(f"PRAGMA user_version = {RETRY_SET_ASIDE}")
            self._db.commit()
        if self._db.execute("PRAGMA user_version").fetchone()[0] < MAIL_STATE:
            # A mailbox an older store kept as an answer stays connected, and the model stops reading it.
            self._db.execute("INSERT OR IGNORE INTO state (name, value) SELECT name, value FROM answers WHERE name = ?", (MAIL_PROVIDER,))
            self._db.execute("DELETE FROM answers WHERE name = ?", (MAIL_PROVIDER,))
            self._db.execute(f"PRAGMA user_version = {MAIL_STATE}")
            self._db.commit()
        if self._db.execute("PRAGMA user_version").fetchone()[0] < MUNICIPAL_KEYS:
            rows = self._db.execute("SELECT id, url FROM jobs WHERE url LIKE '%governmentjobs.com/%' OR url LIKE '%applitrack.com/%'").fetchall()
            keys = posting_keys([row["url"] for row in rows])
            self._db.executemany("UPDATE jobs SET key = ? WHERE id = ?", [(key, row["id"]) for row, key in zip(rows, keys, strict=True)])
            self._db.execute(f"PRAGMA user_version = {MUNICIPAL_KEYS}")
            self._db.commit()

    def _by_address(self) -> None:
        """Each job under its address, its key kept beside it. Two jobs with one address are one row, the one furthest along."""
        rows = self._db.execute("SELECT id, url, status, score FROM jobs").fetchall()
        rows.sort(key=lambda row: (PROGRESS.index(row[2]) if row[2] in PROGRESS else 0, row[3] or 0.0), reverse=True)
        self._db.execute("UPDATE jobs SET key = id WHERE key IS NULL")
        taken: set[str] = set()
        for job_id, url, _, _ in rows:
            if url in taken:
                self._db.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
                continue
            taken.add(url)
            if job_id != url:
                self._db.execute("DELETE FROM jobs WHERE id = ?", (url,))
                self._db.execute("UPDATE jobs SET id = ? WHERE id = ?", (url, job_id))
        self._db.execute(f"PRAGMA user_version = {URL_IDS}")
        self._db.commit()

    def _rekey(self) -> None:
        """The jobs stored before a key changed, under the key their link has now. Two that turn out to be one posting are
        one row, the one furthest along: a job sent under one link must not come back as new under the other, and be
        sent twice. Only Workday and SmartRecruiters links changed; the others keep their ids."""
        rows = self._db.execute("SELECT id, url, status, score FROM jobs").fetchall()
        moved: dict[str, list[tuple[str, str, float | None]]] = {}
        for (job_id, _, status, score), key in zip(rows, posting_keys([url for _, url, _, _ in rows]), strict=True):
            if key != job_id and key.startswith(("workday:", "smartrecruiters:")):
                moved.setdefault(key, []).append((job_id, status, score))
        for key, olds in moved.items():
            if self._db.execute("SELECT 1 FROM jobs WHERE id = ?", (key,)).fetchone():
                olds.append((key, *self._db.execute("SELECT status, score FROM jobs WHERE id = ?", (key,)).fetchone()))
            olds.sort(key=lambda old: (PROGRESS.index(old[1]) if old[1] in PROGRESS else 0, old[2] or 0.0), reverse=True)
            kept, *gone = olds
            self._db.executemany("DELETE FROM jobs WHERE id = ?", [(old[0],) for old in gone])
            self._db.execute("UPDATE jobs SET id = ? WHERE id = ?", (key, kept[0]))
        self._db.execute(f"PRAGMA user_version = {KEY_VERSION}")
        self._db.commit()

    def close(self) -> None:
        self._db.close()

    def add(self, job: Job) -> bool:
        """Record a job seen in a search; True when it is new. A known job keeps its status and score."""
        return self.add_all([job]) == 1

    def add_all(self, jobs: list[Job]) -> int:
        """Record the jobs a search found; how many are new. A known job keeps its status and score, and so does one
        known under another of its links: the same key is the same posting, and is not added again."""
        now = _now()
        new = 0
        for job, key in zip(jobs, posting_keys([job.url for job in jobs]), strict=True):
            # Only a link has a key worth comparing: another address entirely is another job.
            known = "SELECT 1 FROM jobs WHERE id = ? OR (key = ? AND url LIKE 'http%')" if job.url.startswith("http") else "SELECT 1 FROM jobs WHERE id = ?"
            if self._db.execute(known, (job.id, key) if job.url.startswith("http") else (job.id,)).fetchone():
                continue
            self._db.execute(
                "INSERT INTO jobs (id, key, company, title, location, url, apply_url, description, lexical, first_seen, updated)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (job.id, key, job.company, job.title, job.location, job.url, job.apply_url, job.description, job.lexical, now, now),
            )
            new += 1
        self._db.commit()
        return new

    @staticmethod
    def _job(row: sqlite3.Row) -> Job:
        return Job(row["id"], row["company"], row["title"], row["location"], row["url"], row["apply_url"], row["description"], row["lexical"])

    @classmethod
    def _stored(cls, row: sqlite3.Row) -> Stored:
        return Stored(cls._job(row), row["status"], row["score"], row["note"])

    def sent(self) -> list[Sent]:
        """Every job tried, the newest first."""
        marks = ",".join("?" * len(SENT_WORDS))
        rows = self._db.execute(f"SELECT * FROM jobs WHERE status IN ({marks}) ORDER BY COALESCE(sent_at, updated) DESC", tuple(SENT_WORDS)).fetchall()
        return [Sent(self._job(row), row["status"], row["note"] or "", row["sent_at"] or row["updated"], self._proof(row), row["cost"], row["reason"] or "") for row in rows]

    @staticmethod
    def _proof(row: sqlite3.Row) -> Proof:
        return Proof(row["sent_at"] or "", row["final_url"] or "", row["verdict"] or "", row["verdict_evidence"] or "", row["page_text"] or "", row["screenshot"] or "")

    def get(self, job_id: str) -> Stored | None:
        row = self._db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._stored(row) if row else None

    def by_posting_key(self, key: str) -> Stored | None:
        row = self._db.execute("SELECT * FROM jobs WHERE key = ? LIMIT 1", (key,)).fetchone()
        return self._stored(row) if row else None

    def with_status(self, status: str) -> list[Stored]:
        """The postings in this status, the best fit by title first."""
        rows = self._db.execute("SELECT * FROM jobs WHERE status = ? ORDER BY lexical DESC, rowid", (status,)).fetchall()
        return [self._stored(row) for row in rows]

    def forget_untried(self) -> None:
        """Every job the person has not applied to is dropped, so a new search lists its own jobs and no others. A job that
        was tried stays, with how it went."""
        marks = ",".join("?" * len(SENT_WORDS))
        self._db.execute(f"DELETE FROM jobs WHERE status NOT IN ({marks}) AND id NOT IN (SELECT job_id FROM application_queue)", tuple(SENT_WORDS))
        self._db.commit()

    def queue_add(self, item: Stored, *, resume: str = '') -> bool:
        with self._db:
            cursor = self._db.execute("""
                INSERT OR IGNORE INTO application_queue (key, job_id, state, resume, updated)
                SELECT key, id, 'pending', ?, ? FROM jobs AS candidate WHERE id = ? AND NOT EXISTS (
                    SELECT 1 FROM jobs WHERE key = candidate.key AND status IN ('submitted', 'unconfirmed'))
                """, (resume, _now(), item.job.id))
            return cursor.rowcount == 1

    def queued(self) -> list[Queued]:
        with self._db:
            self._db.execute("""
                UPDATE application_queue SET state = 'paused', note = 'The prior run stopped before data entry. Review before retrying.', updated = ?
                WHERE state = 'running' AND datetime(updated) < datetime('now', '-15 minutes')
                """, (_now(),))
        rows = self._db.execute("""
            SELECT jobs.*, q.key AS queue_key, q.state AS queue_state, q.note AS queue_note, q.attempts, q.resume
            FROM application_queue q JOIN jobs ON jobs.id = q.job_id ORDER BY q.rowid
            """)
        return [Queued(self._stored(row), row['queue_key'], row['queue_state'], row['attempts'], row['resume'], row['queue_note']) for row in rows]

    def queue_decide(self, key: str, approve: bool, *, pending_only: bool = False, trial_only: bool = False) -> bool:
        """A preview can take only untouched jobs. A Discord trial cannot become a live approval on restart."""
        state = 'approved' if approve else 'rejected'
        with self._db:
            cursor = self._db.execute("""
                UPDATE application_queue SET state = ?, updated = ? WHERE key = ? AND (NOT ? OR state = 'pending')
                AND (state IN ('pending', 'approved', 'rejected', 'dry_run') OR (state = 'paused' AND (attempts < 2 OR NOT ?)))
                AND NOT EXISTS (SELECT 1 FROM jobs WHERE jobs.key = application_queue.key AND status IN ('submitted', 'unconfirmed'))
                """, (state, _now(), key, pending_only, approve))
            if cursor.rowcount != 1:
                return False
            if approve and trial_only:
                self._db.execute("INSERT OR REPLACE INTO state (name, value) VALUES (?, '1')", ('trial-only:' + key,))
            else:
                self._db.execute("DELETE FROM state WHERE name = ?", ('trial-only:' + key,))
            return True

    def queue_claim(self, key: str, *, live: bool) -> str:
        claim = datetime.now(UTC).isoformat(timespec='microseconds')
        with self._db:
            cursor = self._db.execute("""
                UPDATE application_queue SET state = 'running', attempts = attempts + ?, updated = ? WHERE key = ?
                AND (state = 'approved' OR (? AND state = 'dry_run')) AND attempts < 2
                AND (NOT ? OR NOT EXISTS (SELECT 1 FROM state WHERE name = 'trial-only:' || application_queue.key))
                AND NOT EXISTS (SELECT 1 FROM jobs WHERE jobs.key = application_queue.key AND status IN ('submitted', 'unconfirmed'))
                """, (int(live), claim, key, live, live))
            return claim if cursor.rowcount == 1 else ''

    def queue_arm(self, key: str, claim: str, resume: str = '') -> bool:
        """Reserve this requisition before the first private field is written to the browser."""
        with self._db:
            cursor = self._db.execute("""
                UPDATE application_queue SET state = 'armed', resume = ?, note = 'Data entry started. Check the employer before retrying.'
                WHERE key = ? AND updated = ? AND state = 'running'
                AND NOT EXISTS (SELECT 1 FROM jobs WHERE jobs.key = application_queue.key AND status IN ('submitted', 'unconfirmed'))
                """, (resume, key, claim))
            if cursor.rowcount != 1:
                return False
            self._db.execute("""
                UPDATE jobs SET status = 'unconfirmed', updated = ?, note = 'Application started. Check the employer before retrying.'
                WHERE id = (SELECT job_id FROM application_queue WHERE key = ?)
                """, (_now(), key))
            return True

    def queue_finish(self, entry: Queued, claim: str, state: str, note: str, resume: str = '', proof: Proof = Proof()) -> str:
        now = _now()
        with self._db:
            self._db.execute('BEGIN IMMEDIATE')
            row = self._db.execute("SELECT state FROM application_queue WHERE key = ? AND updated = ?", (entry.key, claim)).fetchone()
            if row is None or row['state'] not in ('running', 'armed'):
                return state
            if state == 'not_sent':
                # Known to have stopped before the send control: no hold is needed, and the attempt is given back.
                state = 'paused'
                self._db.execute("UPDATE application_queue SET attempts = MAX(attempts - 1, 0) WHERE key = ?", (entry.key,))
                if row['state'] == 'armed':
                    self._db.execute("UPDATE jobs SET status = 'new', note = ?, updated = ? WHERE id = ? AND status = 'unconfirmed'", (note, now, entry.item.job.id))
            elif row['state'] == 'armed':
                state = 'submitted' if state == 'submitted' else 'unconfirmed'
                self._db.execute("""
                    UPDATE jobs SET status = ?, note = ?, updated = ?, sent_at = ?, final_url = ?, verdict = ?,
                    verdict_evidence = ?, page_text = ?, screenshot = ? WHERE id = ?
                    """, (state, note, now, proof.at or None, proof.url, proof.verdict, proof.evidence, proof.text, proof.screenshot, entry.item.job.id))
            self._db.execute("UPDATE application_queue SET state = ?, note = ?, resume = ?, updated = ? WHERE key = ?",
                             (state, note, resume, now, entry.key))
        return state

    def all(self) -> list[Stored]:
        """What the person sees, the best first: the scored by the score and the title's fit together, then the rest by the title's fit."""
        items = [self._stored(row) for row in self._db.execute("SELECT * FROM jobs").fetchall()]
        scored = sorted(
            (item for item in items if item.score is not None),
            key=lambda item: (-(item.score + LEXICAL_SHARE * item.job.lexical), -item.job.lexical, item.job.id),
        )
        rest = sorted((item for item in items if item.score is None), key=lambda item: (-item.job.lexical, item.job.id))
        return scored + rest

    # The accounts the applications made, one per site: next time the model signs in instead of registering again.
    def account(self, host: str) -> tuple[str, str] | None:
        """The email an account was made with on this host, and when; None where there is none."""
        row = self._db.execute("SELECT email, made_at FROM accounts WHERE host = ?", (host.lower(),)).fetchone()
        return (row["email"], row["made_at"]) if row else None

    def set_account(self, host: str, email: str) -> None:
        self._db.execute(
            "INSERT INTO accounts (host, email, made_at) VALUES (?, ?, ?) ON CONFLICT(host) DO UPDATE SET email = excluded.email",
            (host.lower(), email, _now()),
        )
        self._db.commit()

    # The answers: what the person said about themselves, given to the model with the CV when a form is filled.
    def answers(self) -> dict[str, str]:
        """The answers in plain words. A secret one kept plain by an older AIHawk is sealed now, on this first read."""
        rows = self._db.execute("SELECT name, value FROM answers ORDER BY rowid").fetchall()
        for row in rows:
            if row["name"] in SECRET_ANSWERS and not is_sealed(row["value"]):
                self._db.execute("UPDATE answers SET value = ? WHERE name = ?", (seal(row["value"], self._key_file), row["name"]))
                self._db.commit()
        return {row["name"]: unseal(row["value"], self._key_file) for row in rows}

    def _at_rest(self, name: str, value: str) -> str:
        """How an answer is written to the store: sealed when it is a secret, as it is otherwise."""
        return seal(value, self._key_file) if name in SECRET_ANSWERS else value

    def answers_text(self) -> str:
        """The answers as the model reads them: one line each, name and value."""
        return "\n".join(f"{name}: {value}" for name, value in self.answers().items())

    def add_answers(self, answers: dict[str, str], source: str) -> None:
        """Answers that are new. One already there is kept: what the person said wins over what is read again from a CV."""
        rows = [(name, self._at_rest(name, value.strip()), source, _now()) for name, value in answers.items() if value and value.strip()]
        self._db.executemany("INSERT OR IGNORE INTO answers (name, value, source, updated) VALUES (?, ?, ?, ?)", rows)
        self._db.commit()

    def set_answer(self, name: str, value: str, source: str = "person") -> None:
        """One answer as the person changes it; an empty value removes it."""
        if value.strip():
            self._db.execute(
                "INSERT INTO answers (name, value, source, updated) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET value = excluded.value, source = excluded.source, updated = excluded.updated",
                (name, self._at_rest(name, value.strip()), source, _now()),
            )
        else:
            self._db.execute("DELETE FROM answers WHERE name = ?", (name,))
        self._db.commit()

    def state(self, name: str) -> str:
        """One value of AIHawk's own state; empty when it was never set."""
        row = self._db.execute("SELECT value FROM state WHERE name = ?", (name,)).fetchone()
        return row["value"] if row else ""

    def set_state(self, name: str, value: str) -> None:
        """One value of AIHawk's own state; an empty value removes it."""
        if value:
            self._db.execute("INSERT INTO state (name, value) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET value = excluded.value", (name, value))
        else:
            self._db.execute("DELETE FROM state WHERE name = ?", (name,))
        self._db.commit()

    def claim_state(self, name: str) -> bool:
        """Take a persistent claim that another search might already hold."""
        with self._db:
            cursor = self._db.execute("INSERT OR IGNORE INTO state (name, value) VALUES (?, 'claimed')", (name,))
            return cursor.rowcount == 1

    def set_score(self, job_id: str, score: float) -> None:
        self._db.execute("UPDATE jobs SET status = 'scored', score = ?, updated = ? WHERE id = ?", (score, _now(), job_id))
        self._db.commit()

    def set_statuses(self, job_ids: list[str], status: str) -> None:
        self._db.executemany("UPDATE jobs SET status = ?, updated = ? WHERE id = ?", [(status, _now(), job_id) for job_id in job_ids])
        self._db.commit()

    def set_description(self, job_id: str, description: str) -> None:
        self.set_descriptions([(job_id, description)])

    def set_descriptions(self, descriptions: list[tuple[str, str]]) -> None:
        now = _now()
        self._db.executemany(
            "UPDATE jobs SET description = ?, updated = ? WHERE id = ? AND description <> ?",
            [(description, now, job_id, description) for job_id, description in descriptions],
        )
        self._db.commit()

    def set_status(self, job_id: str, status: str, note: str = "", reason: str = "") -> None:
        self._db.execute("UPDATE jobs SET status = ?, note = ?, reason = ?, updated = ? WHERE id = ?", (status, note, reason, _now(), job_id))
        self._db.commit()

    def set_cost(self, job_id: str, cost: float) -> None:
        self._db.execute("UPDATE jobs SET cost = ? WHERE id = ?", (cost, job_id))
        self._db.commit()

    def set_proof(self, job_id: str, proof: Proof) -> None:
        self._db.execute(
            "UPDATE jobs SET sent_at = ?, final_url = ?, verdict = ?, verdict_evidence = ?, page_text = ?, screenshot = ? WHERE id = ?",
            (proof.at or None, proof.url, proof.verdict, proof.evidence, proof.text, proof.screenshot, job_id),
        )
        self._db.commit()
