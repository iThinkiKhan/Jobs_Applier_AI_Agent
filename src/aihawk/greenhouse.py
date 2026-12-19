"""A Greenhouse form filled by rule, with no model choosing what goes in it: each question takes the answer the person approved
for it, or the application stops and names every question that has none."""

from __future__ import annotations

import asyncio
import html
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from aihawk.apply import (
    CHALLENGE,
    DRY_RUN,
    FINAL_CONTROL,
    NOT_SENT,
    Browser,
    LocalApplication,
    LocalPause,
    Outcome,
    SendControl,
    _page,
    submit_and_verify,
    tool_text,
)

HOSTS = frozenset({'job-boards.greenhouse.io', 'boards.greenhouse.io', 'job-boards.eu.greenhouse.io', 'boards.eu.greenhouse.io'})
SUBMIT = '#application-form button[type="submit"]'
RESUME = '[aria-labelledby="upload-label-resume"]'
COUNTRY = 'United States'
PAUSE_S = 0.5
# What the page asks for by itself once it is open: where a file may go. Until it is answered no file can be attached, and the page asks once.
UPLOADS = 'presigned_fields'
UPLOADS_WAIT_S = 20
LOOKS = 12
TRIES = 3
# The questions as the page shows them, and what each holds now. The hidden inputs the page keeps for its own validation are left out.
FIELDS = r"""(() => {
  const form = document.getElementById('application-form');
  if (!form) return null;
  const words = node => (node ? node.innerText : '').replace(/\s+/g, ' ').trim();
  const found = [], groups = new Map();
  for (const el of form.querySelectorAll('input, textarea, select')) {
    if (el.getAttribute('aria-hidden') === 'true' || el.type === 'hidden' || el.disabled || /^g-recaptcha/.test(el.id)) continue;
    const label = words(el.labels && el.labels[0]) || el.getAttribute('aria-label') || '';
    const needed = el.required || el.getAttribute('aria-required') === 'true';
    if (el.type === 'checkbox' || el.type === 'radio') {
      const set = el.closest('fieldset'), key = set || el;
      if (!groups.has(key)) {
        groups.set(key, {id: set ? set.id : el.id, kind: el.type, label: set ? words(set.querySelector('legend')) : label, required: false, options: [], value: []});
        found.push(groups.get(key));
      }
      const group = groups.get(key);
      group.required = group.required || needed || (set && set.getAttribute('aria-required') === 'true');
      group.options.push([el.id, label]);
      if (el.checked) group.value.push(label);
    } else if (el.type === 'file') {
      const box = el.closest('[role=group]');
      found.push({id: el.id, kind: 'file', label: words(box && document.getElementById(box.getAttribute('aria-labelledby'))) || label,
        required: needed || !!(box && box.getAttribute('aria-required') === 'true'), options: [], value: words(box)});
    } else if (el.getAttribute('role') === 'combobox') {
      const box = el.closest('.select__control');
      found.push({id: el.id, kind: 'list', label, required: needed, options: [], many: !!(box && box.querySelector('.select__value-container--is-multi')),
        value: box ? Array.from(box.querySelectorAll('.select__single-value, .select__multi-value__label')).map(words) : []});
    } else {
      found.push({id: el.id, kind: el.tagName === 'SELECT' ? 'other' : 'text', label, required: needed, options: [], value: el.value,
        most: el.maxLength > 0 ? el.maxLength : 0});
    }
  }
  return {fields: found, title: words(document.querySelector('h1')), buttons: Array.from(document.querySelectorAll('#application-form button[type="submit"]')).map(words)};
})()"""


class Unanswered(LocalPause):
    """Required questions only the person can answer."""

    def __init__(self, questions: list[dict[str, Any]]) -> None:
        super().__init__(f'Needs your answer to {len(questions)}: {_named(questions)}')
        self.questions = questions


@dataclass(frozen=True)
class Screening:
    """An approved answer, to one question by its exact words or to a topic this module knows how to recognise."""

    answer: tuple[str, ...]
    question: str = ''
    topic: str = ''
    # The employer's board the answer is for, as its address names it, or board/number for one job of it; any employer when empty.
    board: str = ''


@dataclass
class Plan:
    """What goes in each field, and the required questions with no approved answer."""

    entries: list[tuple[dict[str, Any], tuple[str, ...]]] = field(default_factory=list)
    open: list[dict[str, Any]] = field(default_factory=list)


def serves(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == 'https' and parts.netloc in HOSTS


async def posting_text(url: str, transport: httpx.AsyncBaseTransport | None = None) -> str:
    """A posting's text from Greenhouse's public listing; "" when it cannot be read."""
    found = re.fullmatch(r'/([\w-]+)/jobs/(\d+)/?', urlsplit(url).path)
    if not found:
        return ''
    try:
        async with httpx.AsyncClient(timeout=15, trust_env=False, transport=transport) as client:
            answer = await client.get(f'https://boards-api.greenhouse.io/v1/boards/{found[1]}/jobs/{found[2]}')
        text = html.unescape(str(answer.json()['content'])) if answer.is_success else ''
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return ''
    return ' '.join(html.unescape(re.sub(r'<[^>]+>', ' ', text)).split())


def words(text: str) -> str:
    return ' '.join(re.findall(r'\w+', text.casefold()))


def _sponsorship(label: str) -> bool:
    """A question whose Yes means "I need sponsorship". One asking about authorization as well can mean the opposite, and is left to the person."""
    asked = words(label)
    return bool(re.search(r'\bsponsorship\b', asked) and re.search(r'\b(?:do|will|would) you\b', asked) and re.search(r'\b(?:require|need)\b', asked)
                and not re.search(r'\b(?:without|authori[sz]\w*|eligible|legally|not)\b', asked))


def approved(question: dict[str, Any], answers: dict[str, str], screening: tuple[Screening, ...]) -> tuple[str, ...]:
    """The person's answer to a question of the form; empty when there is none."""
    name, label = question['id'], question['label']
    if name in ('first_name', 'last_name', 'email', 'phone'):
        return (answers[name],) if answers.get(name) else ()
    if name == 'country':
        return (answers.get('country', COUNTRY),)
    if name == 'candidate-location':
        return (f'{answers["city"]}, {answers["state"]}, {COUNTRY}',) if answers.get('city') and answers.get('state') else ()
    asked = words(label)
    exact = next((row.answer for row in screening if row.question and words(row.question) == asked), ())
    if exact:
        return exact
    if _sponsorship(label):
        return next((row.answer for row in screening if row.topic == 'sponsorship'), ())
    for key, names in (('street_address', ('address line 1', 'street address')), ('city', ('city',)), ('state', ('state',)), ('postal_code', ('zip code', 'postal code')),
                       ('linkedin', ('linkedin', 'linkedin profile', 'linkedin url', 'linkedin profile url')), ('github', ('github', 'github url', 'github profile')),
                       ('website', ('website', 'personal website', 'portfolio', 'website or portfolio'))):
        if asked in names and answers.get(key):
            return (answers[key],)
    return ()


def plan(fields: list[dict[str, Any]], answers: dict[str, str], screening: tuple[Screening, ...]) -> Plan:
    made = Plan()
    for question in fields:
        if question['kind'] == 'file':
            if question['required'] and question['id'] != 'resume':
                made.open.append(question)
            continue
        answer = approved(question, answers, screening)
        if not answer:
            if question['required']:
                made.open.append(question)
            continue
        offered = {words(label) for _, label in question['options']}
        # A line break typed into a one-line field is the Enter key, which can send a form.
        if (question['kind'] == 'other' or any('\n' in value or '\r' in value for value in answer) or (question['kind'] in ('text', 'radio') and len(answer) != 1)
                or (question['options'] and any(words(value) not in offered for value in answer))
                or (question['kind'] == 'text' and question.get('most') and len(answer[0]) > question['most'])):
            made.open.append({**question, 'misfit': True})
            continue
        made.entries.append((question, answer))
    return made


async def _read(session: Browser) -> dict[str, Any] | None:
    result = await session.call_tool('browser_evaluate', {'expression': FIELDS})
    try:
        page = None if result.isError else json.loads(tool_text(result))
    except ValueError:
        return None
    return page if isinstance(page, dict) else None


async def _do(session: Browser, name: str, label: str, **arguments: Any) -> None:
    result = await session.call_tool(name, arguments)
    if result.isError:
        raise LocalPause(f'The browser could not complete this field. {label[:140]}.')


def _css(identity: str) -> str:
    return f'[id={json.dumps(identity)}]'


async def _listed(session: Browser, identity: str) -> list[list[str]]:
    """The options of an open list, each as its identifier and its words."""
    prefix = json.dumps(f'react-select-{identity}-option-')
    expression = f"Array.from(document.querySelectorAll('[id^=' + JSON.stringify({prefix}) + ']')).map(el => [el.id, el.innerText.replace(/\\s+/g, ' ').trim()])"
    result = await session.call_tool('browser_evaluate', {'expression': expression})
    try:
        return [] if result.isError else list(json.loads(tool_text(result)))
    except ValueError:
        return []


async def _choices(session: Browser, identity: str) -> list[str]:
    """Every choice a list offers, read by opening it and choosing nothing. Empty when it shows none."""
    found: list[list[str]] = []
    for _ in range(TRIES):
        await session.call_tool('browser_click', {'selector': f'.select__control:has({_css(identity)})'})
        for _ in range(LOOKS // TRIES):
            await asyncio.sleep(PAUSE_S)
            before, found = found, await _listed(session, identity)
            if found and found == before:
                break
        await session.call_tool('browser_press_key', {'key': 'Escape'})
        await asyncio.sleep(PAUSE_S)
        if found:
            break
    return [text for _, text in found]


async def _offered(session: Browser, identity: str, value: str) -> str:
    """The option of an open list that says `value`, once it is there: some are looked up while the person types. "" when it never is."""
    for _ in range(LOOKS):
        await asyncio.sleep(PAUSE_S)
        for option, text in await _listed(session, identity):
            # A country is listed with its calling code.
            if words(re.sub(r'\s*\+\d+$', '', text) if identity == 'country' else text) == words(value):
                return str(option)
    return ''


async def _choose(session: Browser, question: dict[str, Any], answer: tuple[str, ...], trial: bool) -> None:
    identity, label = question['id'], question['label']
    if identity == 'candidate-location' and trial:
        # Its options are looked up from what is typed, and a dry run types nothing of the person's.
        return
    for value in answer:
        pick = ''
        for _ in range(TRIES):
            # The page moves as a list opens or closes, and a click can miss: what the list shows decides, not the click's own answer.
            if identity == 'candidate-location':
                await session.call_tool('browser_type', {'selector': _css(identity), 'text': value.removesuffix(f', {COUNTRY}')})
            else:
                await session.call_tool('browser_click', {'selector': f'.select__control:has({_css(identity)})'})
            pick = await _offered(session, identity, value)
            if pick and not trial:
                await session.call_tool('browser_click', {'selector': _css(pick)})
                await asyncio.sleep(PAUSE_S)
                form = await _read(session) or {'fields': []}
                if any(row['id'] == identity and _shows(row, value) for row in form['fields']):
                    break
            await session.call_tool('browser_press_key', {'key': 'Escape'})
            await asyncio.sleep(PAUSE_S)
            if pick and trial:
                break
        else:
            if not pick and identity not in ('country', 'candidate-location'):
                raise Unanswered([{**question, 'misfit': True}])
            raise LocalPause(f'{"The browser could not complete this field" if pick else "The approved answer is not offered for this question"}. {label[:140]}.')


def _shows(question: dict[str, Any], value: str) -> bool:
    """Whether a list shows the value as chosen. A country shows as a flag and a code; it was picked by its name."""
    return bool(question['value']) if question['id'] == 'country' else words(value) in {words(item) for item in question['value']}


def _holds(question: dict[str, Any], answer: tuple[str, ...]) -> bool:
    """Whether the field now holds the answer and nothing else."""
    value = question['value']
    if question['id'] == 'phone':
        return re.sub(r'\D', '', value)[-10:] == re.sub(r'\D', '', answer[0])[-10:]
    if question['id'] == 'country':
        # Shown as a flag and a code once chosen; the list was matched by name when it was open.
        return bool(value)
    if question['kind'] == 'text':
        return ' '.join(value.split()) == ' '.join(answer[0].split())
    return {words(item) for item in value} == {words(item) for item in answer}


def _named(questions: list[dict[str, Any]]) -> str:
    return ' '.join(f'({number}) {" ".join(question["label"].split()).rstrip("* ")[:110]}' for number, question in enumerate(questions, 1))


async def apply(session: Browser, client: Any, model: str, local: LocalApplication, screening: tuple[Screening, ...], shot: Path) -> Outcome:
    """Fill the form the browser is on and send it, or in a trial check it all and enter nothing."""
    try:
        ready = await _fill(session, local, screening)
    except Unanswered as error:
        try:
            asked = await _asked(session, local, error.questions)
        except Exception:  # noqa: BLE001  Reading the choices must not turn a form known to be unsent into an unclear one.
            asked = ()
        return Outcome('blocked', str(error), reason=NOT_SENT, questions=asked)
    except LocalPause as error:
        # Only submit_and_verify, below, touches the send control, so a stop here is known to have sent nothing.
        return Outcome('blocked', str(error), reason=NOT_SENT)
    if local.trial:
        return Outcome('blocked', ready, reason=DRY_RUN)
    return await submit_and_verify(session, client, model, SendControl(SUBMIT), '', '', shot, local=local)


async def _asked(session: Browser, local: LocalApplication, questions: list[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    """The questions as the person has to see them: whole, with every choice the form offers."""
    board, number = _place(local.url)
    labels = [words(question['label']) for question in questions]
    asked = []
    for question in questions:
        options = [text for _, text in question['options']]
        if question['kind'] == 'list' and question['id'] not in ('country', 'candidate-location'):
            options = await _choices(session, question['id'])
        asked.append({'id': question['id'], 'label': ' '.join(question['label'].split()).rstrip('* '), 'kind': question['kind'], 'options': options,
                      'many': bool(question.get('many')), 'most': question.get('most', 0), 'misfit': bool(question.get('misfit')),
                      'repeated': labels.count(words(question['label'])) > 1, 'board': board, 'number': number})
    return tuple(asked)


def _place(url: str) -> tuple[str, str]:
    """The employer's board and the job's number, as a posting's address names them."""
    match = re.fullmatch(r'/([\w-]+)/jobs/(\d+)/?', urlsplit(url).path)
    return (match[1], match[2]) if match else ('', '')


async def _fill(session: Browser, local: LocalApplication, screening: tuple[Screening, ...]) -> str:
    form = None
    for _ in range(LOOKS):
        form = await _read(session)
        if form:
            break
        await asyncio.sleep(PAUSE_S)
    page = await _page(session)
    url = str((page or {}).get('url', ''))
    board, number = _place(local.url)
    if page is None or not serves(url) or 'error=true' in url or not number or _place(url) != (board, number):
        raise LocalPause('This posting is closed or opened a different page.')
    if not form:
        raise LocalPause('This posting did not show a Greenhouse application form.')
    # An older board address leads to the current one on the same job.
    local.url = url
    if local.job_title and f' {words(local.job_title)} ' not in f' {words(form["title"])} ':
        raise LocalPause('Check the requisition manually. This form did not show the approved job title.')
    if CHALLENGE.search(page['text']):
        raise LocalPause('Complete the verification challenge manually.')
    if len(form['buttons']) != 1 or not FINAL_CONTROL.fullmatch(form['buttons'][0]):
        raise LocalPause('An explicit final Submit application button on the employer’s form is required.')
    if not any(question['id'] == 'resume' for question in form['fields']):
        raise LocalPause('The recommended résumé could not be attached through this form.')
    # An answer for this job goes before one for the employer, and that before one for any employer.
    reaches = [f'{board}/{number}', board, '']
    made = plan(form['fields'], local.answers, tuple(sorted((row for row in screening if row.board in reaches), key=lambda row: reaches.index(row.board))))
    if made.open:
        raise Unanswered(made.open)
    # Before the application is reserved: a page that cannot take a file costs no attempt, and nothing of the person's is on it yet.
    await uploads_ready(session, url)
    if local.trial:
        for question, answer in made.entries:
            if question['kind'] == 'list':
                await _choose(session, question, answer, True)
        return f'Dry run checked the form. {len(made.entries)} approved answers and {local.resume.name} are ready, and no required question is open.'
    if not local.armed:
        if not local.arm():
            raise LocalPause('The application was already reserved or sent.')
        local.armed = True
    await attach(session, local.resume)
    for question, answer in made.entries:
        if question['kind'] == 'list':
            await _choose(session, question, answer, False)
        elif question['kind'] == 'text':
            await _do(session, 'browser_type', question['label'], selector=_css(question['id']), text=answer[0])
        else:
            chosen = {words(value) for value in answer}
            for option, label in question['options']:
                if words(label) in chosen:
                    await _do(session, 'browser_click', question['label'], selector=_css(option))
    await _check(session, local, made)
    return ''


async def _resume_box(session: Browser) -> str:
    """What the form's résumé field says: the file's name once it holds one, or its buttons, or an error."""
    expression = f"(document.querySelector({json.dumps(RESUME)}) || {{innerText: ''}}).innerText.replace(/\\s+/g, ' ').trim()"
    result = await session.call_tool('browser_evaluate', {'expression': expression})
    try:
        return '' if result.isError else str(json.loads(tool_text(result)))
    except ValueError:
        return ''


async def uploads_ready(session: Browser, url: str) -> None:
    """Wait until the page can take a file; a page whose own request for that failed is opened again."""
    last = 'no answer'
    for _ in range(TRIES):
        for _ in range(int(UPLOADS_WAIT_S / PAUSE_S)):
            result = await session.call_tool('browser_network', {'url_contains': UPLOADS, 'strip_query': True})
            try:
                entries = [] if result.isError else json.loads(tool_text(result))['entries']
            except (ValueError, KeyError, TypeError):
                entries = []
            answered = [entry for entry in entries if entry.get('status') or entry.get('failure')]
            if answered:
                last = str(answered[-1].get('failure') or f'HTTP {answered[-1]["status"]}')
                if answered[-1].get('status') == 200 and not answered[-1].get('failure'):
                    await asyncio.sleep(PAUSE_S)
                    return
                break
            await asyncio.sleep(PAUSE_S)
        await session.call_tool('browser_network_clear', {})
        await asyncio.sleep(PAUSE_S * 4)
        await session.call_tool('browser_navigate', {'url': url})
    raise LocalPause(f'Greenhouse did not open its file upload ({last[:80]}). Nothing was entered.')


async def attach(session: Browser, resume: Path) -> None:
    """Attach the résumé and see it on the form, before anything is typed: a page still starting up can let the file go."""
    shown = said = ''
    for _ in range(TRIES):
        result = await session.call_tool('browser_upload_files', {'selector': f'{RESUME} button', 'paths': [str(resume)]})
        said = tool_text(result) if result.isError else ''
        for _ in range(LOOKS):
            await asyncio.sleep(PAUSE_S)
            shown = await _resume_box(session)
            if resume.name in shown:
                break
        else:
            continue
        # Still there a moment later: the page did not draw itself again without it.
        await asyncio.sleep(PAUSE_S * 2)
        shown = await _resume_box(session)
        if resume.name in shown:
            return
    raise LocalPause(f'The résumé could not be attached. The form showed: {" ".join((shown + " " + said).split())[:240] or "nothing"}.')


async def _check(session: Browser, local: LocalApplication, made: Plan) -> None:
    """The form read again before it is sent: it holds every approved answer, the résumé, and no question that was not there before."""
    form = page = None
    for _ in range(TRIES):
        form, page = await _read(session), await _page(session)
        if form and page is not None:
            break
        await asyncio.sleep(PAUSE_S * 2)
    # A challenge is the person's to answer: it always stops here, and says what the page asked.
    if page is not None and (asked := CHALLENGE.search(page['text'])):
        raise LocalPause(f'Complete the verification challenge manually. The page said: {asked[0]}.')
    if not form or page is None:
        raise LocalPause(f'The {"page" if page is None else "form"} could not be read again before sending. Submit was not clicked.')
    if (not serves(page['url']) or _place(page['url']) != _place(local.url) or len(form['buttons']) != 1
            or not FINAL_CONTROL.fullmatch(form['buttons'][0])):
        raise LocalPause('The posting or Submit button changed before sending.')
    now = {question['id']: question for question in form['fields']}
    answered = {question['id'] for question, _ in made.entries}
    for question, answer in made.entries:
        current = now.get(question['id'])
        if not current or current['label'] != question['label'] or current['kind'] != question['kind'] or not _holds(current, answer):
            raise LocalPause(f'The form did not keep the approved answer. {question["label"][:140]}.')
    shown = await _resume_box(session)
    if local.resume.name not in shown:
        raise LocalPause(f'The résumé was not attached any more before sending. The form showed: {shown[:200] or "nothing"}.')
    added = [question for question in form['fields'] if question['required'] and question['id'] not in answered and question['id'] != 'resume']
    if added:
        raise Unanswered(added)
