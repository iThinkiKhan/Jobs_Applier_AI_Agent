"""Employers' own questions, put to the person as they are written, and what the person's reply means."""

from __future__ import annotations

import re
from typing import Any

from aihawk.apply import EXCEPTION_FIELD
from aihawk.greenhouse import COUNTRY, words

# Filled from the profile alone, whatever is saved for the question.
PROFILE_FIELDS = frozenset({'first_name', 'last_name', 'email', 'phone', 'country', 'candidate-location'})
PRIVATE = re.compile(r'\b(?:social security|ssn|passport|driver\W?s licen[cs]e (?:number|no)|date of birth|birth ?date|bank account|routing number|credit card|password)\b', re.IGNORECASE)
# What an answer is about decides where it may be used again. The person can widen it.
THIS_JOB = re.compile(
    r'^\W*if\b|\b(?:this|the) (?:role|position|job|opening|opportunity|vacancy)\b|\bsalary\b|\bcompensation\b|\bpay\b|\bhourly\b|\bstart date\b|\bavailab|'
    r'\b(?:can|could) you start\b|\brelocat|\bcommut|\bon-?\s?site\b|\bhybrid\b|\bin[- ](?:the[- ])?office\b|\btravel\b|\bshifts?\b|\bcover letter\b', re.IGNORECASE)
THIS_EMPLOYER = re.compile(
    r'\b(?:we|our|here|ours)\b|\b(?:this|the|your current) (?:company|organi[sz]ation|employer|firm)\b|\brelatives?\b|\brelated to\b|\breferr|\bhear about\b|'
    r'\b(?:previously|ever|before)\b.*\b(?:work|employ|appl|interview)|\bagree|\backnowledg|\bconsent|\bcertify|\bprivacy\b|\bterms\b|\bopt[- ]?in\b|\btext messages?\b', re.IGNORECASE)
MOST_TEXT = 1500


def unanswerable(question: dict[str, Any]) -> str:
    """Why a reply could not answer this question; empty when one can."""
    options = [words(text) for text in question['options']]
    if question['id'] in PROFILE_FIELDS:
        return f'it is filled from your profile, which has nothing that fits ({COUNTRY} addresses only)' if question['id'] in ('country', 'candidate-location') else 'it is missing from your profile'
    if not words(question['label']) or question.get('repeated'):
        return 'the form does not say clearly enough which question it is'
    if (PRIVATE.search(question['label']) or EXCEPTION_FIELD.search(question['label'])) and not (
            re.search(r"driver.?s licen[cs]e", question['label'], re.IGNORECASE) and set(options) == {'yes', 'no'}
            and not PRIVATE.search(question['label'])):
        return 'it asks for private details that should not be typed in Discord'
    if question['kind'] == 'file':
        return 'it asks for another file'
    if question['kind'] not in ('text', 'list', 'checkbox', 'radio') or (question['kind'] != 'text' and not options):
        return 'its choices could not be read'
    if '' in options or len(set(options)) != len(options):
        return 'its choices cannot be told apart'
    if len(question['label']) > MOST_TEXT:
        return 'it is too long to show here'
    return ''


def several(question: dict[str, Any]) -> bool:
    return len(question['options']) > 1 and (question['kind'] == 'checkbox' or bool(question.get('many')))


def numbered(question: dict[str, Any]) -> bool:
    """Whether a number can stand for a choice: not when a choice is itself a number."""
    return not any(re.fullmatch(r'#?\d+', text.strip()) for text in question['options'])


def reading(question: dict[str, Any], text: str) -> tuple[str, ...]:
    """The answer a reply gives: the person's own words, or the form's own choices. ValueError, with what to do, when it gives none."""
    text = ' '.join(text.split())
    if not text:
        raise ValueError('That reply had no text. Reply with your answer.')
    if not question['options']:
        if question.get('most') and len(text) > question['most']:
            raise ValueError(f'That answer has {len(text)} characters and the form takes {question["most"]}. Reply with a shorter one.')
        return (text,)

    def choice(part: str) -> str:
        found = next((option for option in question['options'] if words(option) == words(part)), '') if words(part) else ''
        if not found and numbered(question) and (number := re.fullmatch(r'#?(\d+)\.?', part.strip())) and 0 < int(number[1]) <= len(question['options']):
            found = question['options'][int(number[1]) - 1]
        return found

    whole = choice(text)
    chosen = [whole] if whole else [choice(part) for part in re.split(r'\s*[,;]\s*', text) if part]
    if not chosen or not all(chosen):
        raise ValueError('That is not one of the choices. Reply with ' + ('its number' if numbered(question) else 'its exact words') + '.')
    chosen = list(dict.fromkeys(chosen))
    if len(chosen) > 1 and not several(question):
        raise ValueError('This question takes one choice.')
    return tuple(chosen)


def reach(question: dict[str, Any], company: str) -> str:
    """Where the answer may be used again: one job, one employer's board, or "" for any employer."""
    label, board = question['label'], question['board']
    if THIS_JOB.search(label):
        return f'{board}/{question["number"]}'
    named = {words(company), words(board)} - {''}
    # "us" is the employer; "US" is the country.
    if question.get('misfit') or THIS_EMPLOYER.search(label) or re.search(r'\bus\b', label) or any(f' {name} ' in f' {words(label)} ' for name in named):
        return str(board)
    return ''
