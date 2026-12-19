"""Candidate-supplied facts for local applications."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml

from aihawk.config import ConfigError
from aihawk.greenhouse import Screening, words
from aihawk.profile import read_resume

PROFILE_FILE = 'candidate-profile.yaml'
# The answers given one at a time, in the same rows as the profile's `screening` list. AIHawk writes this file.
SAVED_FILE = 'saved-answers.yaml'
SECTIONS = ('employment', 'education', 'certifications')


@dataclass(frozen=True)
class Candidate:
    resumes: tuple[tuple[str, Path, str], ...]
    answers: dict[str, str]
    facts: dict[str, str]
    screening: tuple[Screening, ...] = ()


def _values(source: dict, section: str) -> dict[str, str]:
    values = source.get(section, {})
    if not isinstance(values, dict) or any(type(key) is not str or type(value) is not str for key, value in values.items()):
        raise ConfigError(f'{PROFILE_FILE} needs text keys and quoted text values in {section}.')
    return {key.strip(): value.strip() for key, value in values.items() if key.strip() and value.strip()}


def _screening(source: dict, name: str = PROFILE_FILE) -> tuple[Screening, ...]:
    """The `screening` list: each row an `answer`, one text or a list of them, for a `question` in its exact words or a known `topic`."""
    rows = source.get('screening') or []
    made = []
    for row in rows if isinstance(rows, list) else [None]:
        row = row if isinstance(row, dict) else {}
        answer = row.get('answer')
        answer = [answer] if isinstance(answer, str) else answer
        question, topic, board = row.get('question', ''), row.get('topic', ''), row.get('board', '')
        if (not isinstance(answer, list) or not answer or any(not isinstance(value, str) or not value.strip() for value in answer)
                or not isinstance(question, str) or not isinstance(board, str) or bool(question.strip()) == bool(topic) or topic not in ('', 'sponsorship')):
            raise ConfigError(f'{name} needs a question or a known topic, and a quoted text answer, in each screening row.')
        made.append(Screening(tuple(value.strip() for value in answer), question.strip(), topic, board.strip()))
    return tuple(made)


def saved_answers(workspace: Path) -> tuple[Screening, ...]:
    try:
        data = yaml.safe_load((workspace / SAVED_FILE).read_text(encoding='utf-8-sig')) or {}
    except FileNotFoundError:
        return ()
    except (OSError, ValueError, yaml.YAMLError) as error:
        raise ConfigError(f'{workspace / SAVED_FILE} could not be read. Correct it or move it away.') from error
    if not isinstance(data, dict):
        raise ConfigError(f'{workspace / SAVED_FILE} could not be read. Correct it or move it away.')
    return _screening(data, SAVED_FILE)


def save_answer(workspace: Path, row: Screening) -> None:
    _write(workspace, (row, *_without(saved_answers(workspace), row.question, row.board)))


def forget_answer(workspace: Path, question: str, board: str) -> bool:
    rows = saved_answers(workspace)
    left = _without(rows, question, board)
    _write(workspace, left)
    return len(left) < len(rows)


def _without(rows: tuple[Screening, ...], question: str, board: str) -> tuple[Screening, ...]:
    return tuple(row for row in rows if (words(row.question), row.board) != (words(question), board))


def _write(workspace: Path, rows: tuple[Screening, ...]) -> None:
    """In one rename, readable by this user only: a temporary file is made that way."""
    data = {'screening': [{**{name: value for name, value in (('question', row.question), ('topic', row.topic), ('board', row.board)) if value},
                           'answer': list(row.answer)} for row in rows]}
    with NamedTemporaryFile(dir=workspace, delete=False, mode='w', encoding='utf-8') as stream:
        yaml.safe_dump(data, stream, sort_keys=False, allow_unicode=True)
    Path(stream.name).replace(workspace / SAVED_FILE)


def load_candidate(workspace: Path) -> Candidate:
    try:
        data = yaml.safe_load((workspace / PROFILE_FILE).read_text(encoding='utf-8-sig'))
    except (OSError, yaml.YAMLError) as error:
        raise ConfigError(f'Create and review {workspace / PROFILE_FILE} before running the queue.') from error
    if not isinstance(data, dict) or data.get('verified') is not True:
        raise ConfigError(f'Review the candidate facts and set verified: true in {PROFILE_FILE}.')
    paths = _values(data, 'resumes')
    resumes = tuple((label, (workspace / path).expanduser().resolve()) for label, path in paths.items())
    if len(resumes) != 3 or len({path for _, path in resumes}) != 3 or any(path.suffix.lower() not in ('.pdf', '.docx') for _, path in resumes):
        raise ConfigError(f'{PROFILE_FILE} needs three distinct PDF or DOCX résumés.')
    facts = {f'{section}.{key}': value for section in SECTIONS for key, value in _values(data, section).items()}
    return Candidate(tuple((label, path, read_resume(path)) for label, path in resumes), _values(data, 'answers'), facts,
                     (*saved_answers(workspace), *_screening(data)))
