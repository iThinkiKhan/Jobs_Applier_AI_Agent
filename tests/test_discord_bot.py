import asyncio
import json
import time
from pathlib import Path

import httpx
import pytest

from aihawk import application_queue as queue
from aihawk.config import ConfigError
from aihawk.database import Job
from aihawk.discord_alerts import save_webhook
from aihawk.discord_bot import BOT_FILE, Bot, configure, save_matches
from aihawk.session import Session

OWNER, OTHER, CHANNEL = '111111111111111111', '222222222222222222', '333333333333333333'
WEBHOOK = 'https://discord.com/api/webhooks/123456789012345678/test-only'


class Channel:
    """Discord as the bot sees it: one channel's messages."""

    def __init__(self) -> None:
        self.messages: list[dict] = []
        self.sent: list[dict] = []

    def type(self, text: str, author: str = OWNER, about: str = '', ago: float = 0, **extra) -> None:
        identity = (int((time.time() - ago) * 1000 - 1420070400000) << 22) + len(self.messages)
        message = {'id': str(identity), 'content': text, 'author': {'id': author}, **extra}
        if about:
            message['message_reference'] = {'message_id': about}
        self.messages.append(message)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers['Authorization'] == 'Bot secret'
        assert request.url.path == f'/api/v10/channels/{CHANNEL}/messages'
        if request.method == 'GET':
            after = int(request.url.params.get('after', 0))
            found = [message for message in self.messages if int(message['id']) > after]
            return httpx.Response(200, json=found[::-1][:int(request.url.params['limit'])])
        body = json.loads(request.content)
        assert body['allowed_mentions'] == {'parse': []}
        self.sent.append({**body, 'id': str(900 + len(self.sent))})
        return httpx.Response(200, json=self.sent[-1])


def match(number: int, score: float = 5) -> dict:
    return {'url': f'https://hire.example/jobs/{number}', 'employer': 'Employer', 'title': f'Engineer {number}', 'location': 'Elgin, IL',
            'description': 'Networks.', 'score': score, 'resume': 'cv.pdf', 'status': 'Unverified lead', 'pay': '$80,000 starting base pay', 'limits': ''}


@pytest.fixture
def made(tmp_path: Path) -> Path:
    workspace = tmp_path / 'micro'
    workspace.mkdir()
    (workspace / 'aihawk.yaml').write_text('local_base_url: http://127.0.0.1:8080/v1\nmodel: local\n', encoding='utf-8')
    (workspace / BOT_FILE).write_text(json.dumps({'token': 'secret', 'channel': CHANNEL, 'owner': OWNER}), encoding='utf-8')
    return workspace


def play(workspace: Path, channel: Channel, scene, act=lambda command: 0) -> list[list[str]]:
    ran: list[list[str]] = []

    async def run(command, *_):
        ran.append(command)
        return act(command)

    async def go() -> None:
        bot = Bot(workspace, workspace, transport=httpx.MockTransport(channel), run=run)
        bot.store.set_state('discord-bot-last', '1')
        try:
            await scene(bot)
        finally:
            await bot.close()

    asyncio.run(go())
    return ran


async def settle(bot: Bot) -> None:
    await bot.poll()
    await asyncio.gather(*bot.tasks)


def test_search_posts_matches_and_replies_decide_each_job(made: Path) -> None:
    channel = Channel()

    def act(command):
        if 'run-job-search.sh' in command:
            save_matches(made, [match(1), match(2, 4), match(3, 3)])
        return 0

    async def scene(bot: Bot) -> None:
        channel.type('Search')
        await settle(bot)
        jobs = [message for message in channel.sent if message.get('embeds')]
        assert [job['embeds'][0]['title'] for job in jobs] == ['Engineer 1', 'Engineer 2']
        assert [row.state for row in bot.store.queued()] == ['pending', 'pending']
        channel.type('apply', about=jobs[0]['id'])
        channel.type('skip', about=jobs[1]['id'])
        await settle(bot)
        assert [row.state for row in bot.store.queued()] == ['approved', 'rejected']
        assert await bot.post_matches() == 0

    ran = play(made, channel, scene, act)
    assert ran[0] == ['sh', 'run-job-search.sh']
    assert ran[1][:5] == ['xvfb-run', '-a', 'sh', 'run-micro.sh', '--apply-job']
    assert len(ran) == 2
    assert any('dry-run mode' in message['content'] for message in channel.sent)


def test_only_the_owners_exact_replies_are_commands(made: Path) -> None:
    channel = Channel()
    save_matches(made, [match(1)])

    async def scene(bot: Bot) -> None:
        await bot.post_matches()
        about, before = channel.sent[-1]['id'], len(channel.sent)
        channel.type('apply', OTHER, about)
        channel.type('search', OTHER)
        channel.type('apply', about=about, webhook_id='5')
        await settle(bot)
        assert len(channel.sent) == before
        channel.type('apply')
        channel.type('do not apply to this', about=about)
        await settle(bot)
        assert [row.state for row in bot.store.queued()] == ['pending']
        assert 'Reply directly' in channel.sent[before]['content']

    assert play(made, channel, scene) == []


def test_old_commands_and_repeats_are_not_carried_out(made: Path) -> None:
    channel = Channel()

    async def scene(bot: Bot) -> None:
        channel.type('search', ago=3600)
        await settle(bot)
        assert channel.sent == []
        channel.type('search')
        await settle(bot)
        await settle(bot)

    assert len(play(made, channel, scene)) == 1


def test_first_start_ignores_what_is_already_in_the_channel(made: Path) -> None:
    channel = Channel()
    channel.type('search')

    async def scene(bot: Bot) -> None:
        bot.store.set_state('discord-bot-last', '')
        await settle(bot)
        await settle(bot)

    assert play(made, channel, scene) == []


def test_a_failed_search_says_so(made: Path) -> None:
    channel = Channel()

    async def scene(bot: Bot) -> None:
        channel.type('search')
        await settle(bot)
        assert not bot.searching

    play(made, channel, scene, lambda command: 1)
    assert 'The search stopped' in channel.sent[-1]['content']


def test_apply_job_processes_only_that_job(made: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session(made)
    monkeypatch.setattr(queue, 'load_candidate', lambda *_: None)
    tried = []

    async def process(_session, entry, *_):
        tried.append(entry.key)

    monkeypatch.setattr(queue, '_process', process)
    try:
        for number in (1, 2):
            job = Job(f'https://hire.example/jobs/{number}', 'Employer', 'Engineer', 'Elgin, IL', f'https://hire.example/jobs/{number}', '', '')
            session.store.add(job)
            session.store.queue_add(session.store.get(job.id))
        keys = [row.key for row in session.store.queued()]
        for key in keys:
            session.store.queue_decide(key, True)
        asyncio.run(queue.run_approved(session, lambda _: None, keys[1]))
        assert tried == [keys[1]]
    finally:
        session.close()


@pytest.mark.parametrize(('flags', 'reachable', 'told'), [(1 << 19, True, 'READY'), (0, True, 'Message Content Intent'), (1 << 19, False, 'client_id=44')])
def test_configure_takes_owner_and_channel_and_names_what_is_left(tmp_path: Path, flags: int, reachable: bool, told: str) -> None:
    save_webhook(tmp_path, WEBHOOK)
    said: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if '/webhooks/' in request.url.path:
            assert 'Authorization' not in request.headers
            return httpx.Response(200, json={'channel_id': CHANNEL})
        if request.url.path.endswith('/applications/@me'):
            return httpx.Response(200, json={'id': '44', 'flags': flags, 'owner': {'id': OWNER}})
        return httpx.Response(200 if reachable else 403, json=[])

    asyncio.run(configure(tmp_path, ' secret\n', said.append, httpx.MockTransport(answer)))
    assert json.loads((tmp_path / BOT_FILE).read_text(encoding='utf-8')) == {'token': 'secret', 'channel': CHANNEL, 'owner': OWNER}
    assert told in ' '.join(said)
    assert 'secret' not in ' '.join(said)
    assert ('READY' in ' '.join(said)) == (bool(flags) and reachable)


def test_configure_refuses_a_bad_token_without_saving(tmp_path: Path) -> None:
    save_webhook(tmp_path, WEBHOOK)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={'channel_id': CHANNEL}) if '/webhooks/' in request.url.path
                                    else httpx.Response(401))
    with pytest.raises(ConfigError, match='refused this bot token'):
        asyncio.run(configure(tmp_path, 'secret', lambda _: None, transport))
    assert not (tmp_path / BOT_FILE).exists()
