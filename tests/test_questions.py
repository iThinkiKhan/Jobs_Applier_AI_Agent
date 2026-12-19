import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from aihawk import application_queue as queue
from aihawk import questions
from aihawk.application_profile import Candidate, forget_answer, save_answer, saved_answers
from aihawk.apply import NOT_SENT, Outcome
from aihawk.database import Job
from aihawk.discord_bot import Bot
from aihawk.greenhouse import Screening
from aihawk.session import Session
from test_discord_bot import OTHER, Channel, made, play, settle  # noqa: F401


def asked(label: str, options: tuple[str, ...] = (), kind: str = '', **extra: Any) -> dict[str, Any]:
    return {'id': 'question_1', 'label': label, 'kind': kind or ('list' if options else 'text'), 'options': list(options), 'many': False, 'most': 0,
            'misfit': False, 'repeated': False, 'board': 'acme', 'number': '1234567', **extra}


SHIFT = asked('Which tools do you use?', ('Intune', 'Jamf, Pro', 'None'), many=True)


@pytest.mark.parametrize(('question', 'reply', 'answer'), [
    (asked('Why?'), ' I like\n networks. ', ('I like networks.',)),
    (asked('Cloud?', ('Yes', 'No')), 'yes', ('Yes',)),
    (asked('Cloud?', ('Yes', 'No')), '2', ('No',)),
    (SHIFT, '1, 2', ('Intune', 'Jamf, Pro')),
    (SHIFT, 'jamf, pro', ('Jamf, Pro',)),
    # A choice that is a number is meant by its words, never by its place.
    (asked('Years?', ('0', '1', '2')), '1', ('1',)),
])
def test_a_reply_gives_the_persons_words_or_the_forms_choice(question: dict, reply: str, answer: tuple[str, ...]) -> None:
    assert questions.reading(question, reply) == answer


@pytest.mark.parametrize(('question', 'reply'), [
    (asked('Why?'), '  '), (asked('Why?', most=4), 'longer'), (asked('Cloud?', ('Yes', 'No')), '3'), (asked('Cloud?', ('Yes', 'No')), '0'),
    (asked('Cloud?', ('Yes', 'No')), 'yes, no'), (SHIFT, '1, 9'), (asked('Years?', ('0', '5')), '2'), (asked('Cloud?', ('Yes', 'No')), 'probably yes'),
])
def test_a_reply_that_fits_no_choice_is_refused(question: dict, reply: str) -> None:
    with pytest.raises(ValueError):
        questions.reading(question, reply)


@pytest.mark.parametrize(('label', 'board'), [
    ('How many years have you used Microsoft 365?', ''),
    ('Are you authorized to work in the US?', ''),
    ('Why do you want to work with us?', 'acme'),
    ('Have you ever been employed by Acme Corp?', 'acme'),
    ('Do you have relatives on the team?', 'acme'),
    ('I agree to the privacy policy', 'acme'),
    ('What is your desired salary?', 'acme/1234567'),
    ('If yes, please explain', 'acme/1234567'),
    ('Why are you interested in this role?', 'acme/1234567'),
])
def test_an_answer_about_one_employer_or_job_stays_there(label: str, board: str) -> None:
    assert questions.reach(asked(label), 'Acme Corp') == board


def test_an_answer_that_did_not_fit_this_form_is_kept_for_it_alone() -> None:
    assert questions.reach(asked('Cloud?', misfit=True), 'Acme') == 'acme'


@pytest.mark.parametrize('question', [
    asked('Social Security Number'), asked('Résumé in Word', kind='file'), asked(''), asked('Explain', repeated=True), asked('Language?', ('C++', 'C#')),
    asked('Pick', kind='list'), asked('Phone', id='phone'), asked('Date', kind='other'),
])
def test_what_discord_cannot_answer_is_said(question: dict) -> None:
    assert questions.unanswerable(question)


def test_a_yes_or_no_about_a_licence_can_be_answered() -> None:
    assert not questions.unanswerable(asked("Do you have a valid driver's license?", ('Yes', 'No')))


def test_saved_answers_replace_their_own_question_and_can_be_forgotten(tmp_path: Path) -> None:
    save_answer(tmp_path, Screening(('Yes',), 'Cloud?'))
    save_answer(tmp_path, Screening(('No',), 'Cloud?', board='acme'))
    save_answer(tmp_path, Screening(('No',), 'cloud'))
    assert saved_answers(tmp_path) == (Screening(('No',), 'cloud'), Screening(('No',), 'Cloud?', board='acme'))
    assert forget_answer(tmp_path, 'Cloud?', '') and not forget_answer(tmp_path, 'Cloud?', '')
    assert [row.board for row in saved_answers(tmp_path)] == ['acme']


def waiting(bot: Bot, *rows: dict[str, Any]) -> str:
    """One approved job, whose application will find these questions open."""
    url = 'https://job-boards.greenhouse.io/acme/jobs/1234567'
    bot.store.add(Job(url, 'Acme', 'Engineer', 'Elgin, IL', url, url, 'Networks.'))
    bot.store.queue_add(bot.store.get(url))
    key = bot.store.queued()[0].key
    bot.store.queue_decide(key, True)
    stopped(bot, key, rows)
    return key


def stopped(bot: Bot, key: str, rows: tuple[dict[str, Any], ...]) -> None:
    entry = bot.entry(key)
    claim = bot.store.queue_claim(key, live=True)
    bot.store.set_state(queue.QUESTIONS + key, json.dumps(rows))
    bot.store.queue_finish(entry, claim, 'not_sent', 'Needs your answer')


TWO = (asked('Cloud?', ('Yes', 'No'), id='a'), asked('Why us?', id='b'))


def test_answers_are_saved_and_the_last_one_continues_the_application(made: Path) -> None:  # noqa: F811
    channel = Channel()

    async def scene(bot: Bot) -> None:
        key = waiting(bot, *TWO)
        await bot.ask(bot.entry(key), bot.open_questions(key), '1')
        first, second = (message for message in channel.sent if message.get('embeds'))
        assert '**2.** No' in first['embeds'][0]['description']
        channel.type('yes', OTHER, first['id'])
        await settle(bot)
        assert saved_answers(made) == ()
        channel.type('maybe', about=first['id'])
        await settle(bot)
        assert 'not one of the choices' in channel.sent[-1]['content'] and saved_answers(made) == ()
        channel.type('no', about=first['id'])
        await settle(bot)
        assert bot.entry(key).state == 'paused' and '1 more' in channel.sent[-1]['content']
        channel.type('I like Networks.', about=second['id'])
        await settle(bot)
        assert bot.entry(key).state == 'approved'
        assert saved_answers(made) == (Screening(('I like Networks.',), 'Why us?', board='acme'), Screening(('No',), 'Cloud?'))
        # Corrected before it started: saved, and not started a second time.
        channel.type('yes', about=first['id'])
        await settle(bot)
        assert saved_answers(made)[0].answer == ('Yes',)
        reply = next(message for message in channel.sent if 'I like Networks' in message['content'])
        channel.type('everywhere', about=reply['id'])
        await settle(bot)
        assert [row.board for row in saved_answers(made)] == ['', '']
        channel.type('forget', about=reply['id'])
        await settle(bot)
        assert [row.question for row in saved_answers(made)] == ['Cloud?']

    ran = play(made, channel, scene)
    assert len(ran) == 1 and ran[0][4] == '--apply-job'


def test_skip_or_a_started_application_leaves_nothing_to_answer(made: Path) -> None:  # noqa: F811
    channel = Channel()

    async def scene(bot: Bot) -> None:
        key = waiting(bot, TWO[0])
        await bot.ask(bot.entry(key), bot.open_questions(key), '1')
        about = channel.sent[-1]['id']
        channel.type('skip', about=about)
        await settle(bot)
        assert bot.entry(key).state == 'rejected'
        channel.type('yes', about=about)
        await settle(bot)
        assert bot.entry(key).state == 'rejected' and saved_answers(made) == ()
        assert 'no longer open' in channel.sent[-1]['content']

    assert play(made, channel, scene) == []


def test_a_form_with_one_unanswerable_question_asks_none(made: Path) -> None:  # noqa: F811
    channel = Channel()

    async def scene(bot: Bot) -> None:
        key = waiting(bot, *TWO, asked('Transcript', kind='file', id='c'))
        await bot.ask(bot.entry(key), bot.open_questions(key), '1')

    play(made, channel, scene)
    assert len(channel.sent) == 1 and 'another file' in channel.sent[0]['content']


def test_a_long_list_stays_within_one_message(made: Path) -> None:  # noqa: F811
    async def scene(bot: Bot) -> None:
        shown = bot.shown(asked('School?', tuple(f'University number {n} of somewhere' for n in range(900))))
        assert len(shown) < 4096 and 'more. Reply with the exact words' in shown

    play(made, Channel(), scene)


def test_apply_asks_what_the_form_asked_and_a_new_try_clears_it(made: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    channel = Channel()

    async def scene(bot: Bot) -> None:
        key = waiting(bot)
        bot.store.queue_decide(key, True)

        async def run(*_: Any) -> int:
            stopped(bot, key, TWO)
            return 0

        bot.run = run
        await bot.apply(key, '1')
        assert [len(message.get('embeds', [])) for message in channel.sent] == [0, 1, 1]

    play(made, channel, scene)
    session = Session(made)
    entry, = session.store.queued()

    async def attempt(*_: Any):
        return 'A', outcomes.pop(0)

    monkeypatch.setattr(queue, '_attempt', attempt)
    outcomes = [Outcome('blocked', 'x', reason=NOT_SENT, questions=(TWO[1],)), Outcome('blocked', 'x', reason=NOT_SENT)]
    try:
        for left in ([TWO[1]], []):
            session.store.queue_decide(entry.key, True)
            claim = session.store.queue_claim(entry.key, live=True)
            asyncio.run(queue._process(session, entry, claim, Candidate((), {}, {}), True, lambda _: None))
            assert json.loads(session.store.state(queue.QUESTIONS + entry.key) or '[]') == left
    finally:
        session.close()
