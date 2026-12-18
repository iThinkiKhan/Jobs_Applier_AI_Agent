import asyncio
from pathlib import Path

import pytest

from aihawk import application_queue as queue
from aihawk.apply import LocalApplication, LocalPause
from aihawk.config import ConfigError
from aihawk.database import Job
from aihawk.session import Session
from aihawk.store import Proof, Store
from fakes import ScriptedBrowser


def job(identifier: int) -> Job:
    url = f'https://www.governmentjobs.com/careers/city/jobs/{identifier}/engineer'
    return Job(url, 'City', 'IT Engineer', 'Elgin, IL', url, url, 'Maintain city networks.')


def test_approvals_persist_and_unconfirmed_application_cannot_repeat(tmp_path: Path) -> None:
    path = tmp_path / 'jobs.db'
    store = Store(path)
    original = job(42)
    store.add(original)
    assert store.queue_add(store.get(original.id))
    row, = store.queued()
    assert not store.queue_claim(row.key, live=True)
    assert store.queue_decide(row.key, False)
    assert not store.queue_claim(row.key, live=True)
    assert store.queue_decide(row.key, True)
    store.forget_untried()
    store.close()

    store, other = Store(path), Store(path)
    try:
        approved, = store.queued()
        assert approved.state == 'approved'
        claim = store.queue_claim(row.key, live=True)
        assert claim
        assert not other.queue_claim(row.key, live=True)
        assert not other.queue_arm(row.key, 'stale claim')
        assert store.queue_arm(row.key, claim)
        assert not other.queue_decide(row.key, True)
        assert store.queue_finish(approved, claim, 'paused', 'Verification unavailable.', 'Security') == 'unconfirmed'
        assert store.sent()[0].status == 'unconfirmed'
        assert not other.queue_decide(row.key, True)
        assert not other.queue_add(store.get(original.id))
    finally:
        store.close()
        other.close()


def test_live_requires_validation_and_one_failure_does_not_stop_the_queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / 'aihawk.yaml').write_text('local_base_url: http://127.0.0.1:8080/v1\nmodel: local\nlocal_application_mode: live\n', encoding='utf-8')
    monkeypatch.delenv('AIHAWK_DRY_RUN', raising=False)
    session = Session(tmp_path)
    visited = []
    monkeypatch.setattr(queue, 'load_candidate', lambda *_: None)

    async def attempt(_session, entry, claim, _candidate, live):
        assert live
        visited.append(entry.key)
        if len(visited) == 1:
            raise TimeoutError
        assert session.store.queue_arm(entry.key, claim)
        return 'Municipal', queue.Outcome('submitted', 'Application received.', Proof('now', entry.item.job.url, 'submitted', 'Receipt AB1234'))

    monkeypatch.setattr(queue, '_attempt', attempt)
    try:
        for posting in (job(1), job(2)):
            session.store.add(posting)
            session.store.queue_add(session.store.get(posting.id))
        for entry in session.store.queued():
            session.store.queue_decide(entry.key, True)
        with pytest.raises(ConfigError, match='validate-applications'):
            asyncio.run(queue.run_approved(session, lambda _: None))
        session.store.set_state(queue.VALIDATION, queue._validation_key(session))
        asyncio.run(queue.run_approved(session, lambda _: None))
        assert [row.state for row in session.store.queued()] == ['paused', 'submitted']
        assert session.store.sent()[0].proof.evidence == 'Receipt AB1234'
        assert len(visited) == 2
    finally:
        session.close()


def test_local_form_rejects_invented_values_legal_fields_and_arbitrary_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = 'https://employer.example/apply'
    browser = ScriptedBrowser(page={'url': url, 'text': ''})
    local = LocalApplication(url, tmp_path / 'cv.pdf', frozenset({'Candidate name'}), False, lambda: True)
    attributes = {'type': 'text', 'label': 'Full name', 'tag': 'INPUT', 'action': url, 'method': 'post', 'formTarget': '',
                  'required': [{'type': 'checkbox', 'label': 'I certify these statements'}]}

    async def control(*_):
        return attributes

    monkeypatch.setattr(local, 'control', control)
    with pytest.raises(LocalPause, match='unsupported'):
        asyncio.run(local.action(browser, 'browser_evaluate', {'expression': 'document.forms[0].submit()'}))
    with pytest.raises(LocalPause, match='verified answer'):
        asyncio.run(local.action(browser, 'browser_type', {'selector': '#name', 'text': 'Invented name'}))
    with pytest.raises(LocalPause, match='certify'):
        asyncio.run(local.action(browser, 'browser_type', {'selector': '#name', 'text': 'Candidate name'}))
    assert not any(name in {'browser_click', 'browser_type', 'browser_upload_files'} for name, _ in browser.calls)


def test_a_stop_known_to_be_before_the_send_leaves_no_hold_and_costs_no_attempt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / 'aihawk.yaml').write_text('local_base_url: http://127.0.0.1:8080/v1\nmodel: local\nlocal_application_mode: live\n', encoding='utf-8')
    monkeypatch.delenv('AIHAWK_DRY_RUN', raising=False)
    session = Session(tmp_path)
    session.store.set_state(queue.VALIDATION, queue._validation_key(session))
    monkeypatch.setattr(queue, 'load_candidate', lambda *_: None)
    outcomes = [queue.Outcome('blocked', 'The page asked something.', reason=queue.NOT_SENT)] * 3 + [queue.Outcome('unconfirmed', 'Clicked.')]

    async def attempt(_session, entry, claim, _candidate, _live):
        assert session.store.queue_arm(entry.key, claim)
        return 'Municipal', outcomes.pop(0)

    monkeypatch.setattr(queue, '_attempt', attempt)
    try:
        session.store.add(job(1))
        session.store.queue_add(session.store.get(job(1).id))
        key = session.store.queued()[0].key
        for _ in range(3):
            assert session.store.queue_decide(key, True)
            asyncio.run(queue.run_approved(session, lambda _: None, key))
            entry, = session.store.queued()
            assert (entry.state, entry.attempts, entry.note) == ('paused', 0, 'The page asked something.')
            assert session.store.sent() == []
        # Once it may have gone, it is held as before.
        assert session.store.queue_decide(key, True)
        asyncio.run(queue.run_approved(session, lambda _: None, key))
        assert session.store.queued()[0].state == 'unconfirmed'
        assert not session.store.queue_decide(key, True)
    finally:
        session.close()


def test_the_model_is_loaded_before_the_clock_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    tries, said = [], []

    async def chat(_client, **request):
        tries.append(request['model'])
        if len(tries) < 2:
            raise ConnectionError

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(queue, 'chat', chat)
    monkeypatch.setattr(queue, 'not_answering', lambda error: isinstance(error, ConnectionError))
    monkeypatch.setattr(queue.asyncio, 'sleep', no_wait)
    session = SimpleNamespace(client=None, config=SimpleNamespace(decision_model='m'))
    asyncio.run(queue.wake(session, said.append))
    assert tries == ['m', 'm'] and said == ['Waiting for the local model.']
    tries.clear()
    monkeypatch.setattr(queue, 'WAKES', 1)
    with pytest.raises(ConfigError, match='nothing was sent'):
        asyncio.run(queue.wake(session, said.append))
