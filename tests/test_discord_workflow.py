import json
import os
from pathlib import Path

import pytest

from aihawk.application_profile import saved_answers
from aihawk.application_queue import QUESTION_RUN, QUESTIONS
from aihawk.config import ConfigError
from aihawk.database import Job
from aihawk.discord_bot import MATCHES_FILE, Bot, save_matches
from aihawk.search_rules import SearchRequest
from test_discord_bot import OTHER, Channel, made, match, play, settle  # noqa: F401
from test_questions import TWO, asked, waiting


def good(number: int) -> dict:
    return {**match(number), 'annual_base': 80_000}


def test_query_changes_only_the_requested_title_and_location():
    request = SearchRequest.parse('Remote Network Engineer')
    job = Job('1', 'Example', 'Network Security Engineer', 'Telework', '', '', '')
    assert request.accepts(job)
    assert not SearchRequest.parse('local engineer').accepts(job)
    assert not SearchRequest.parse('remote support').accepts(job)
    with pytest.raises(ConfigError):
        SearchRequest.parse('remote --apply-job')


def test_search_and_browse_without_a_second_model_run(made: Path):  # noqa: F811
    channel = Channel()

    async def scene(bot: Bot):
        channel.type('search remote network engineer')
        await settle(bot)
        channel.type('search remote ;whoami')
        await settle(bot)
        assert 'six title words' in channel.sent[-1]['content']
        save_matches(made, [match(i, 3) for i in range(6)])
        channel.type('results 2')
        await settle(bot)
        card = channel.sent[-1]
        assert card['embeds'][0]['title'] == 'Engineer 5'
        channel.type('details', about=card['id'])
        await settle(bot)
        assert 'Networks.' in channel.sent[-1]['embeds'][0]['description']
        channel.type('skip', about=channel.sent[-1]['id'])
        channel.type('history')
        await settle(bot)
        assert 'Rejected' in channel.sent[-1]['embeds'][0]['description']
        channel.type('status')
        await settle(bot)
        assert '1 rejected' in channel.sent[-1]['content']

    assert play(made, channel, scene) == [['sh', 'run-job-search.sh', '--query', 'remote network engineer']]


def test_batch_only_approves_previewed_pending_jobs_once(made: Path):  # noqa: F811
    channel = Channel()
    save_matches(made, [match(1), {**good(2), 'limits': 'check residency'}, {**good(3), 'annual_base': 60000},
                        {**good(4), 'score': 3}, good(5), good(6), good(7)])

    async def scene(bot: Bot):
        channel.type('auto apply 2')
        await settle(bot)
        preview = channel.sent[-1]
        assert 'DRY-RUN' in preview['content'] and 'Engineer 5' in preview['content'] and 'Engineer 6' in preview['content']
        assert all(f'Engineer {i}' not in preview['content'] for i in (1, 2, 3, 4, 7))
        channel.type('confirm', OTHER, preview['id'])
        channel.type('confirm')
        await settle(bot)
        assert all(row.state == 'pending' for row in bot.store.queued())
        bot.store.queue_decide(bot.store.queued()[0].key, False)
        channel.type('confirm', about=preview['id'])
        channel.type('confirm', about=preview['id'])
        await settle(bot)
        assert [row.state for row in bot.store.queued()] == ['rejected', 'approved']

    ran = play(made, channel, scene)
    assert len(ran) == 1 and ran[0][-2:] == ['hire.example/jobs/6', '--trial']


@pytest.mark.parametrize('change', ['mode', 'search', 'expired', 'restart'])
def test_batch_cannot_survive_changes(made: Path, change: str, monkeypatch: pytest.MonkeyPatch):  # noqa: F811
    monkeypatch.delenv('AIHAWK_DRY_RUN', raising=False)
    channel = Channel()
    save_matches(made, [good(1)])

    async def scene(bot: Bot):
        channel.type('auto apply')
        await settle(bot)
        preview = channel.sent[-1]
        if change == 'mode':
            with (made / 'aihawk.yaml').open('a') as stream:
                stream.write('local_application_mode: live\n')
        elif change == 'search':
            os.utime(made / MATCHES_FILE, (1, 1))
        elif change == 'expired':
            bot.preview = (bot.preview[0], 0, *bot.preview[2:])
        else:
            bot.preview = None
        channel.type('confirm', about=preview['id'])
        await settle(bot)
        assert bot.store.queued()[0].state == 'pending'

    assert play(made, channel, scene) == []


def test_question_recovery_and_stale_replies(made: Path):  # noqa: F811
    channel = Channel()

    async def scene(bot: Bot):
        key = waiting(bot, *TWO)
        channel.type('queue')
        await settle(bot)
        card = channel.sent[-1]
        channel.type('questions', about=card['id'])
        await settle(bot)
        first, last = channel.sent[-2:]
        channel.type('yes', about=first['id'])
        await settle(bot)
        channel.type('questions', about=card['id'])
        await settle(bot)
        assert '1 of 1' in channel.sent[-1]['embeds'][0]['title']
        bot.store.set_state(QUESTION_RUN + key, 'another attempt')
        channel.type('old answer', about=last['id'])
        await settle(bot)
        assert 'no longer open' in channel.sent[-1]['content']
        bot.store.set_state(QUESTIONS + key, json.dumps([asked('I agree to the privacy policy', ('Yes', 'No'))]))
        channel.type('questions', about=card['id'])
        await settle(bot)
        assert 'apply on its site' in channel.sent[-1]['content']
        assert len(saved_answers(made)) == 1
        assert bot.entry(key).state == 'paused'

    assert play(made, channel, scene) == []


def test_double_reply_and_forced_dry_run(made: Path, monkeypatch: pytest.MonkeyPatch):  # noqa: F811
    with (made / 'aihawk.yaml').open('a') as stream:
        stream.write('local_application_mode: live\n')
    monkeypatch.setenv('AIHAWK_DRY_RUN', '1')
    channel = Channel()
    save_matches(made, [good(1)])

    async def scene(bot: Bot):
        await bot.post_matches()
        card = channel.sent[-1]
        assert 'DRY-RUN' in card['embeds'][0]['footer']['text']
        channel.type('apply', about=card['id'])
        channel.type('apply', about=card['id'])
        await settle(bot)

    ran = play(made, channel, scene)
    assert len(ran) == 1 and ran[0][-1] == '--trial'


def test_a_discord_trial_needs_a_new_approval_to_go_live(made: Path):  # noqa: F811
    channel = Channel()
    save_matches(made, [good(1)])

    async def scene(bot: Bot):
        await bot.post_matches()
        channel.type('apply', about=channel.sent[-1]['id'])
        await settle(bot)
        entry, = bot.store.queued()
        assert not bot.store.queue_claim(entry.key, live=True)
        claim = bot.store.queue_claim(entry.key, live=False)
        assert claim
        bot.store.queue_finish(entry, claim, 'dry_run', 'Checked')
        assert not bot.store.queue_claim(entry.key, live=True)
        assert bot.store.queue_decide(entry.key, True)
        assert bot.store.queue_claim(entry.key, live=True)

    play(made, channel, scene)


def test_live_batch_pauses_for_an_answer_and_never_resubmits(made: Path, monkeypatch: pytest.MonkeyPatch):  # noqa: F811
    """Real queue and Discord adapter, with a local fake in place of each external service."""
    from aihawk import application_queue as queue
    from aihawk.application_profile import Candidate
    from aihawk.apply import NOT_SENT, Outcome
    from aihawk.session import Session

    channel = Channel()
    monkeypatch.delenv('AIHAWK_DRY_RUN', raising=False)
    with (made / 'aihawk.yaml').open('a') as stream:
        stream.write('local_application_mode: live\n')
    sent = []

    async def attempt(session, entry, claim, candidate, live):
        assert live
        if entry.item.job.title == 'Engineer 1' and not candidate.screening:
            return 'Network', Outcome('blocked', 'Please answer', reason=NOT_SENT, questions=(TWO[0],))
        assert session.store.queue_arm(entry.key, claim)
        sent.append(entry.key)
        return 'Network', Outcome('submitted', 'Synthetic receipt')

    monkeypatch.setattr(queue, '_attempt', attempt)
    monkeypatch.setattr(queue, 'load_candidate', lambda path: Candidate((), {}, {}, saved_answers(path)))

    async def scene(bot: Bot):
        async def run(command, *_):
            if 'run-job-search.sh' in command:
                save_matches(made, [good(1), good(2)])
            else:
                session = Session(made)
                try:
                    session.store.set_state(queue.VALIDATION, queue._validation_key(session))
                    await queue.run_approved(session, lambda _: None, command[-1])
                finally:
                    session.close()
            return 0

        bot.run = run
        channel.type('search')
        await settle(bot)
        first = next(row for row in channel.sent if row.get('embeds'))
        channel.type('auto apply 2')
        await settle(bot)
        assert 'LIVE' in channel.sent[-1]['content']
        channel.type('confirm', about=channel.sent[-1]['id'])
        await settle(bot)
        assert [row.state for row in bot.store.queued()] == ['paused', 'submitted']
        question = next(row for row in channel.sent if 'Cloud?' in row.get('embeds', [{}])[0].get('description', ''))
        channel.type('2', about=question['id'])
        await settle(bot)
        assert saved_answers(made)[0].answer == ('No',)
        channel.type('apply', about=first['id'])
        channel.type('1', about=question['id'])
        await settle(bot)
        assert [row.state for row in bot.store.queued()] == ['submitted', 'submitted']
        assert len(sent) == len(set(sent)) == 2
        assert saved_answers(made)[0].answer == ('No',)

    play(made, channel, scene)
