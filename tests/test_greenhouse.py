import asyncio
import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest

import aihawk.apply as applying
from aihawk import greenhouse
from aihawk.apply import DRY_RUN, LocalApplication, apply_to_job
from aihawk.database import Job
from aihawk.greenhouse import Screening, approved, plan, serves
from fakes import ScriptedModel

ANSWERS = {'first_name': 'Ada', 'last_name': 'Rossi', 'email': 'ada@example.com', 'phone': '312-555-0100', 'city': 'Elgin', 'state': 'Illinois',
           'linkedin': 'https://www.linkedin.com/in/ada-example/'}
SYSTEMS = 'Which systems have you administered? Select all that apply.'
SCREENING = (Screening(('No',), topic='sponsorship'), Screening(('Intune', 'Other'), question=SYSTEMS), Screening(('I wrote the manual.',), question='Describe one process.'),
             Screening(('$1',), question='Desired salary', board='another-employer'))


def question(label: str, kind: str = 'text', required: bool = True, options: tuple[str, ...] = (), name: str = 'question_1') -> dict[str, Any]:
    return {'id': name, 'kind': kind, 'label': label, 'required': required, 'options': [[f'o{n}', text] for n, text in enumerate(options)], 'value': '', 'most': 0}


@pytest.mark.parametrize(('label', 'answer'), [
    ('Do you currently require or will you need sponsorship for employment visa status now or in the future?*', ('No',)),
    ('Will you now or in the future require visa sponsorship?', ('No',)),
    # Here "No" would say the opposite, or might: the person answers.
    ('Are you authorized to work in the U.S. without sponsorship?', ()),
    ('Will you be able to work without the need for sponsorship?', ()),
    ('Are you legally authorized to work, and will you require sponsorship?', ()),
    ('City', ('Elgin',)),
    ('LinkedIn Profile*', ('https://www.linkedin.com/in/ada-example/',)),
    ('Who referred you on LinkedIn?', ()),
    ('Describe one process. *', ('I wrote the manual.',)),
    ('Describe one process you own.', ()),
    ('What is your desired salary?', ()),
])
def test_a_question_takes_only_its_own_approved_answer(label: str, answer: tuple[str, ...]) -> None:
    assert approved(question(label), ANSWERS, SCREENING) == answer


def test_plan_names_every_required_question_without_an_answer_and_leaves_optional_ones() -> None:
    made = plan([question('Salary?', name='a'), question('Nickname', required=False, name='b'), question('Portfolio file', 'file', name='c'),
                 question(SYSTEMS, 'checkbox', options=('Intune', 'None'), name='d'), question(SYSTEMS, 'checkbox', options=('Intune', 'Other'), name='e')], ANSWERS, SCREENING)
    # "Other" is not offered by the fourth: an approved answer is never shortened to fit.
    assert [row['id'] for row in made.open] == ['a', 'c', 'd']
    assert [row['id'] for row, _ in made.entries] == ['e']


def test_only_greenhouse_itself_is_served() -> None:
    assert serves('https://job-boards.greenhouse.io/acme/jobs/12345')
    assert not serves('https://job-boards.greenhouse.io.example.com/acme/jobs/12345')
    assert not serves('http://job-boards.greenhouse.io/acme/jobs/12345')


def control(name: str, label: str, options: tuple[str, ...]) -> str:
    """A list as Greenhouse draws it: a text input in a box, whose options exist only while it is open."""
    return f'''<label id="{name}-label" for="{name}">{label}<span aria-hidden="true">*</span></label><div class="box" data-options='{json.dumps(options)}'>
<div class="select__control" style="width:400px;height:34px;border:1px solid"><span class="shown"></span><input id="{name}" role="combobox" aria-required="true" style="width:4px"></div>
<input required tabindex="-1" aria-hidden="true" class="need" style="opacity:0"></div>'''


FORM = f'''<!doctype html><meta charset="utf-8"><title>Job</title><h1>Systems Administrator</h1><form id="application-form" method="get">
<label for="first_name">First Name*</label><input id="first_name" type="text" aria-required="true" maxlength="255">
<label for="last_name">Last Name*</label><input id="last_name" type="text" aria-required="true">
<label for="nick">Preferred First Name</label><input id="nick" type="text">
<label for="email">Email*</label><input id="email" type="text" aria-required="true">
{control('country', 'Country', ('United Kingdom +44', 'United States +1'))}
<label for="phone">Phone*</label><input id="phone" type="tel" aria-required="true">
{control('candidate-location', 'Location (City)', ('South Elgin, Illinois, United States', 'Elgin, Illinois, United States'))}
<div role="group" aria-labelledby="upload-label-resume" aria-required="true"><div id="upload-label-resume">Resume/CV*</div>
<button type="button" onclick="document.getElementById('resume').click()">Attach</button><input id="resume" type="file" style="display:none"><p id="kept"></p></div>
{control('question_5', 'Do you require sponsorship?', ('Yes', 'No')).replace('Do you require', 'Will you require')}
<fieldset id="question_6[]" aria-required="true"><legend>{SYSTEMS}*</legend>
{''.join(f'<input type="checkbox" required id="question_6[]_{n}"><label for="question_6[]_{n}">{text}</label>' for n, text in enumerate(('Okta', 'Intune', 'Other')))}</fieldset>
<label for="question_7">Describe one process.*</label><textarea id="question_7" aria-required="true"></textarea>EXTRA
<button type="submit">Submit application</button></form>
<script>
let files = 0, uploads = false;
fetch('/presigned_fields?fields[]=resume').then(answer => uploads = answer.ok);
document.getElementById('resume').onchange = event => {{ if (uploads && files++) {{ document.getElementById('kept').textContent = event.target.files[0].name; event.target.previousElementSibling.remove(); event.target.remove(); }} }};
for (const box of document.querySelectorAll('.box')) {{
  const input = box.querySelector('[role=combobox]'), all = JSON.parse(box.dataset.options);
  const shut = () => box.querySelectorAll('.option').forEach(item => item.remove());
  const open = () => {{ shut(); all.forEach((text, n) => {{ const item = document.createElement('div'); item.className = 'option'; item.id = `react-select-${{input.id}}-option-${{n}}`; item.textContent = text;
    item.onclick = () => {{ box.querySelector('.shown').innerHTML = '<span class="select__single-value"></span>'; box.querySelector('.select__single-value').textContent = text; input.value = ''; box.querySelector('.need').remove(); shut(); }}; box.append(item); }}); }};
  box.querySelector('.select__control').onclick = open; input.oninput = open; input.onkeydown = event => {{ if (event.key === 'Escape') shut(); }};
}}
// As on Greenhouse, the button's own script sends: the ticked group's other boxes stay `required`, which the browser's check would refuse.
document.querySelector('[type=submit]').onclick = event => {{
  event.preventDefault();
  const held = {{shown: [...document.querySelectorAll('.select__single-value')].map(x => x.textContent), ticked: [...document.querySelectorAll(':checked')].map(x => x.labels[0].innerText),
    text: [...document.querySelectorAll('input[type=text],input[type=tel],textarea')].map(x => x.value), file: document.getElementById('kept').textContent}};
  fetch('/sent', {{method: 'POST', body: JSON.stringify(held)}}).then(() => document.body.innerHTML = '<h1>Thank you for applying.</h1><p>Your application has been received.</p>');
}};
</script>'''


class Board(BaseHTTPRequestHandler):
    posts: ClassVar[list[dict]] = []
    extra: ClassVar[str] = ''

    asked: ClassVar[int] = 0
    refused: ClassVar[int] = 1

    def do_GET(self) -> None:
        if self.path.startswith('/presigned_fields'):
            # Refused the first time: the page does not ask again until it is opened again.
            Board.asked += 1
            self.send_response(503 if Board.asked <= Board.refused else 200)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.end_headers()
        self.wfile.write(FORM.replace('EXTRA', self.extra).encode())

    def do_POST(self) -> None:
        Board.posts.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args: Any) -> None:
        pass


def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, trial: bool, extra: str = '', arm: bool = True, refused: int = 1):
    Board.posts, Board.extra, Board.asked, Board.refused = [], extra, 0, refused
    server = ThreadingHTTPServer(('127.0.0.1', 0), Board)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{server.server_port}/acme/jobs/1234567'
    monkeypatch.setattr(greenhouse, 'serves', lambda address: address.startswith(url))
    real = applying.server_parameters

    def headless(*folders: Path):
        parameters = real(*folders)
        parameters.env['STEALTHFOX_HEADLESS'] = '1'
        return parameters

    monkeypatch.setattr(applying, 'server_parameters', headless)
    cv = tmp_path / 'synthetic.pdf'
    cv.write_bytes(b'%PDF-1.4 synthetic')
    armed: list[bool] = []
    policy = LocalApplication(url, cv, frozenset(), trial, lambda: armed.append(True) or arm, answers=ANSWERS, job_title='Systems Administrator', screening=SCREENING)
    model = ScriptedModel(json.dumps({'outcome': 'submitted', 'evidence': 'Your application has been received.'}))
    try:
        outcome = asyncio.run(apply_to_job(model, 'm', Job('test', 'Acme', 'Systems Administrator', 'Elgin', url, url, ''), '', '{}', cv, tmp_path, tmp_path / 'profile', local=policy))
    finally:
        server.shutdown()
    return outcome, armed


@pytest.mark.browser
def test_live_fills_every_kind_of_field_and_sends_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome, armed = run(tmp_path, monkeypatch, trial=False)
    assert outcome.status == 'submitted', outcome.summary
    assert armed == [True]
    assert Board.posts == [{'shown': ['United States +1', 'Elgin, Illinois, United States', 'No'], 'ticked': ['Intune', 'Other'], 'file': 'synthetic.pdf',
                            'text': ['Ada', 'Rossi', '', 'ada@example.com', '312-555-0100', 'I wrote the manual.']}]


@pytest.mark.browser
def test_dry_run_enters_and_sends_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome, armed = run(tmp_path, monkeypatch, trial=True)
    assert outcome.reason == DRY_RUN, outcome.summary
    assert armed == [] and Board.posts == []


@pytest.mark.browser
def test_a_form_that_takes_no_file_costs_no_attempt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome, armed = run(tmp_path, monkeypatch, trial=False, refused=99)
    assert outcome.status == 'blocked' and 'HTTP 503' in outcome.summary
    assert armed == [] and Board.posts == [] and Board.asked == greenhouse.TRIES + 1


@pytest.mark.browser
def test_an_unapproved_question_stops_before_anything_is_entered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome, armed = run(tmp_path, monkeypatch, trial=False, extra='<label for="q9">Desired salary*</label><input id="q9" type="text" required>')
    assert outcome.status == 'blocked' and 'Desired salary' in outcome.summary
    assert armed == [] and Board.posts == []


@pytest.mark.browser
def test_an_open_question_is_reported_whole_with_the_choices_the_form_offers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    extra = control('question_8', 'Which shift suits you?', ('Days', 'Nights')) + '<label for="q9">Why us?*</label><textarea id="q9" maxlength="300" required></textarea>'
    outcome, armed = run(tmp_path, monkeypatch, trial=False, extra=extra)
    assert outcome.reason == applying.NOT_SENT, outcome.summary
    assert [(row['id'], row['label'], row['kind'], row['options'], row['most'], row['board'], row['number']) for row in outcome.questions] == [
        ('question_8', 'Which shift suits you?', 'list', ['Days', 'Nights'], 0, 'acme', '1234567'), ('q9', 'Why us?', 'text', [], 300, 'acme', '1234567')]
    assert armed == [] and Board.posts == []


@pytest.mark.browser
def test_an_approved_choice_the_form_does_not_offer_is_asked_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr('test_greenhouse.SCREENING', (*SCREENING, Screening(('Weekends',), question='Which shift suits you?')))
    outcome, _ = run(tmp_path, monkeypatch, trial=False, extra=control('question_8', 'Which shift suits you?', ('Days', 'Nights')))
    assert outcome.reason == applying.NOT_SENT, outcome.summary
    assert [(row['options'], row['misfit']) for row in outcome.questions] == [(['Days', 'Nights'], True)]
    assert Board.posts == []


@pytest.mark.browser
def test_the_nearest_saved_answer_is_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ask = 'Which shift suits you?'
    rows = [Screening((value,), question=ask, board=board) for value, board in (('Any', ''), ('Days', 'acme'), ('Nights', 'acme/1234567'), ('Late', 'acme/7654321'))]
    monkeypatch.setattr('test_greenhouse.SCREENING', (*SCREENING, *rows))
    outcome, _ = run(tmp_path, monkeypatch, trial=False, extra=control('question_8', ask, ('Any', 'Days', 'Nights', 'Late')))
    assert outcome.status == 'submitted', outcome.summary
    assert Board.posts[0]['shown'][-1] == 'Nights'


def test_a_live_run_sends_the_resume_its_dry_run_chose(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aihawk import application_queue as queue
    from aihawk.application_profile import Candidate
    from aihawk.session import Session

    (tmp_path / 'aihawk.yaml').write_text('local_base_url: http://127.0.0.1:8080/v1\nmodel: local\nlocal_application_mode: live\n', encoding='utf-8')
    session = Session(tmp_path)
    candidate = Candidate(tuple((name, tmp_path / f'{name}.pdf', '') for name in ('A', 'B', 'C')), ANSWERS, {}, SCREENING)
    scored, sent = [], []

    async def best(*_: Any):
        scored.append(True)
        return candidate.resumes[0]

    async def send(*_: Any, local: LocalApplication, **__: Any):
        sent.append((local.resume.name, local.trial))
        return applying.Outcome('blocked', '', reason=DRY_RUN)

    async def open_posting(_item: Any) -> bool:
        return False

    monkeypatch.setattr(queue, '_best_resume', best)
    monkeypatch.setattr(queue, 'apply_to_job', send)
    monkeypatch.setattr(session, '_is_closed', open_posting)
    try:
        url = 'https://job-boards.greenhouse.io/acme/jobs/1234567'
        session.store.add(Job(url, 'Acme', 'Engineer', 'Elgin, IL', url, url, 'Networks.'))
        session.store.queue_add(session.store.get(url))
        entry, = session.store.queued()
        for state in ('approved', 'dry_run'):
            asyncio.run(queue._attempt(session, replace(entry, state=state, resume='B'), 'c', candidate, True))
        assert scored == [True]
        assert sent == [('A.pdf', False), ('B.pdf', False)]
    finally:
        session.close()


def test_the_three_resumes_are_compared_once_side_by_side_with_the_posting(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from aihawk import application_queue as queue
    from aihawk.application_profile import Candidate
    from aihawk.config import ConfigError

    model = ScriptedModel(json.dumps({'reason': 'Networking comes first.', 'resume': 'B'}))
    session = SimpleNamespace(client=model, config=SimpleNamespace(decision_model='m', local_disable_thinking=True))
    candidate = Candidate(tuple((name, tmp_path / f'{name}.pdf', f'text of {name}') for name in ('A', 'B', 'C')), {}, {})
    job = Job('u', 'Acme', 'Network Engineer', 'Elgin, IL', 'u', 'u', 'Own the network.')
    assert asyncio.run(queue._best_resume(session, candidate, job))[0] == 'B'
    request, = model.requests
    assert request['temperature'] == 0
    assert all(f'text of {name}' in request['messages'][1]['content'] for name in ('A', 'B', 'C')) and 'Own the network.' in request['messages'][1]['content']
    with pytest.raises(ConfigError, match='posting text'):
        asyncio.run(queue._best_resume(session, candidate, replace(job, description='')))


def test_posting_text_comes_from_the_public_listing() -> None:
    import httpx

    def answer(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == 'https://boards-api.greenhouse.io/v1/boards/acme/jobs/1234567'
        return httpx.Response(200, json={'content': '&lt;p&gt;Own the network &amp;amp; Wi-Fi.&lt;/p&gt;'})

    url = 'https://job-boards.greenhouse.io/acme/jobs/1234567'
    assert asyncio.run(greenhouse.posting_text(url, httpx.MockTransport(answer))) == 'Own the network & Wi-Fi.'
    assert asyncio.run(greenhouse.posting_text(url, httpx.MockTransport(lambda _: httpx.Response(404)))) == ''


@pytest.mark.parametrize(('forms', 'text', 'said'), [
    ([{'fields': []}], 'Please verify you are human', 'verify you are human'),
    ([None] * greenhouse.TRIES, 'Apply', 'form could not be read again'),
])
def test_a_stop_before_sending_says_what_stopped_it(monkeypatch: pytest.MonkeyPatch, forms: list, text: str, said: str) -> None:
    from aihawk.apply import LocalPause

    left = iter(forms)

    async def read(_session: object) -> object:
        return next(left)

    async def page(_session: object) -> dict[str, str]:
        return {'url': 'u', 'text': text}

    monkeypatch.setattr(greenhouse, '_read', read)
    monkeypatch.setattr(greenhouse, '_page', page)
    monkeypatch.setattr(greenhouse, 'PAUSE_S', 0)
    with pytest.raises(LocalPause, match=said):
        asyncio.run(greenhouse._check(None, None, None))


def test_a_line_break_is_never_typed_into_a_form() -> None:
    field = {'id': 'email', 'kind': 'text', 'label': 'Email*', 'required': True, 'options': [], 'value': '', 'most': 255}
    assert greenhouse.plan([field], {'email': 'ada@example.com'}, ()).entries
    assert greenhouse.plan([field], {'email': 'ada@example.com\nx'}, ()).open == [{**field, 'misfit': True}]
