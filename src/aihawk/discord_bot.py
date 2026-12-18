"""One private Discord channel as AIHawk's remote: its owner starts a search, gets the matches, and replies apply or skip.

The bot reads the channel over Discord's web API, so nothing on this host listens for connections. Only the owner's own
messages in that one channel are commands. A search or an application runs as its own process, under the launcher's memory
ceiling, one at a time."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
from collections.abc import Awaitable, Callable, Coroutine
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import httpx

from aihawk.config import ConfigError, load_config
from aihawk.database import Job, posting_keys
from aihawk.discord_alerts import WEBHOOK_FILE, _plain, _webhook_id
from aihawk.store import Queued, Store

API = 'https://discord.com/api/v10'
BOT_FILE = 'discord-bot.json'
MATCHES_FILE = 'latest-matches.json'
MINIMUM = 4
MOST = 15
POLL_SECONDS = 4
# A command left unread while the bot was off is not carried out long after it was typed.
STALE_SECONDS = 600
SEARCH_SECONDS, APPLY_SECONDS = 2400, 600
# See the channel, send, embed, read its history.
PERMISSIONS = 1024 + 2048 + 16384 + 65536
CONTENT_FLAGS = (1 << 18) | (1 << 19)
APPLY, SKIP = {'apply', 'yes'}, {'skip', 'no'}
HELP = ('**search** starts a job search · **queue** lists jobs waiting for you · **help** shows this.\n'
        'Reply to a job with **apply** or **skip**.')
STATES = {'dry_run': 'dry run complete', 'armed': 'check employer', 'unconfirmed': 'sent, not confirmed'}
RESULTS = {'submitted': 'Submitted.', 'dry_run': 'Dry run complete. Nothing was sent.', 'paused': 'Not sent. This one needs you.',
           'unconfirmed': "Started but not confirmed. Check the employer's site."}


class Refused(Exception):
    """Discord answered that it did not do it."""

    def __init__(self, status: int) -> None:
        super().__init__(f'Discord answered HTTP {status}')
        self.status = status


class Discord:
    def __init__(self, token: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.http = httpx.AsyncClient(timeout=15, trust_env=False, transport=transport, headers={
            'Authorization': f'Bot {token}', 'User-Agent': 'DiscordBot (https://github.com/feder-cr/Jobs_Applier_AI_Agent, 1)'})

    async def call(self, method: str, path: str, **options: Any) -> Any:
        for _ in range(4):
            response = await self.http.request(method, API + path, **options)
            if response.status_code != 429:
                break
            await asyncio.sleep(min(float(response.json().get('retry_after', 2)), 30))
        if not response.is_success:
            raise Refused(response.status_code)
        return response.json() if response.content else None


async def configure(workspace: Path, token: str, say: Callable[[str], None], transport: httpx.AsyncBaseTransport | None = None) -> None:
    """Check the token, take the channel from the saved webhook and the owner from the application, and save the three."""
    token = token.strip()
    try:
        webhook = (workspace / WEBHOOK_FILE).read_text(encoding='utf-8').strip()
    except OSError:
        raise ConfigError("Run --configure-discord first: the bot uses that webhook's channel.") from None
    _webhook_id(webhook)
    discord = Discord(token, transport)
    try:
        async with httpx.AsyncClient(timeout=15, trust_env=False, transport=transport) as plain:
            answer = await plain.get(webhook)
        if not answer.is_success:
            raise ConfigError('Discord no longer accepts the saved webhook. Run --configure-discord again.')
        channel = str(answer.json()['channel_id'])
        try:
            application = await discord.call('GET', '/applications/@me')
        except Refused as error:
            raise ConfigError(f'Discord refused this bot token (HTTP {error.status}). Copy it again from the Bot page.') from None
        owner = str((application.get('owner') or {}).get('id', ''))
        if application.get('team') or not owner:
            raise ConfigError('Create the Discord application under your own account, not a team: its owner is who the bot obeys.')
        _save(workspace / BOT_FILE, {'token': token, 'channel': channel, 'owner': owner})
        say("Saved. The bot obeys only the Discord account that owns it, in the webhook's channel.")
        ready = True
        if not int(application.get('flags') or 0) & CONTENT_FLAGS:
            ready = False
            say('TODO On the Bot page, turn on Message Content Intent and save. Without it the bot cannot read your commands.')
        try:
            await discord.call('GET', f'/channels/{channel}/messages', params={'limit': 1})
        except Refused:
            ready = False
            say('TODO Open this link and add the bot to your server. If the channel is private, also give the bot access to it:')
            say(f'https://discord.com/oauth2/authorize?client_id={application["id"]}&scope=bot&permissions={PERMISSIONS}')
        if ready:
            say('READY The bot can read your channel.')
    except httpx.RequestError:
        raise ConfigError('Discord could not be reached. Try again in a moment.') from None
    finally:
        await discord.http.aclose()


def _save(path: Path, value: Any) -> None:
    """In one rename, readable by this user only: a temporary file is made that way."""
    with NamedTemporaryFile(dir=path.parent, delete=False, mode='w', encoding='utf-8') as stream:
        json.dump(value, stream)
    Path(stream.name).replace(path)


def save_matches(workspace: Path, matches: list[dict[str, Any]]) -> None:
    _save(workspace / MATCHES_FILE, matches)


def _settings(workspace: Path) -> dict[str, str]:
    try:
        settings = json.loads((workspace / BOT_FILE).read_text(encoding='utf-8'))
        return {name: str(settings[name]) for name in ('token', 'channel', 'owner')}
    except (OSError, ValueError, KeyError, TypeError):
        raise ConfigError('Run --configure-discord-bot first.') from None


async def _run(command: list[str], folder: Path, log: Path, seconds: int) -> int:
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open('wb') as out:
        process = await asyncio.create_subprocess_exec(*command, cwd=folder, stdin=asyncio.subprocess.DEVNULL, stdout=out, stderr=out,
                                                       start_new_session=True)
        try:
            return await asyncio.wait_for(process.wait(), seconds)
        except (TimeoutError, asyncio.CancelledError):
            os.killpg(process.pid, signal.SIGTERM)  # type: ignore[attr-defined]
            raise


class Bot:
    def __init__(self, workspace: Path, project: Path, *, transport: httpx.AsyncBaseTransport | None = None,
                 run: Callable[[list[str], Path, Path, int], Awaitable[int]] = _run) -> None:
        settings = _settings(workspace)
        self.workspace, self.project, self.run = workspace, project, run
        self.channel, self.owner = settings['channel'], settings['owner']
        self.discord = Discord(settings['token'], transport)
        self.store = Store(load_config(workspace).store_file)
        self.busy = asyncio.Lock()
        self.searching = False
        self.tasks: set[asyncio.Task[None]] = set()

    async def close(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.store.close()
        await self.discord.http.aclose()

    async def say(self, text: str, *, embed: dict[str, Any] | None = None, reply: str = '') -> str:
        body: dict[str, Any] = {'content': text[:1900], 'allowed_mentions': {'parse': []}}
        if embed:
            body['embeds'] = [embed]
        if reply:
            body['message_reference'] = {'message_id': reply, 'fail_if_not_exists': False}
        return str((await self.discord.call('POST', f'/channels/{self.channel}/messages', json=body))['id'])

    # The owner's commands.

    async def poll(self) -> None:
        last = self.store.state('discord-bot-last')
        if not last:
            # The first start: what is already in the channel was not said to the bot.
            newest = await self.discord.call('GET', f'/channels/{self.channel}/messages', params={'limit': 1})
            self.store.set_state('discord-bot-last', str(newest[0]['id']) if newest else '1')
            return
        messages = await self.discord.call('GET', f'/channels/{self.channel}/messages', params={'after': last, 'limit': 50})
        for message in sorted(messages, key=lambda item: int(item['id'])):
            # Marked read before it is carried out: a command that stops the bot is not carried out again when it is back.
            self.store.set_state('discord-bot-last', str(message['id']))
            author = message.get('author') or {}
            sent = datetime.fromtimestamp(((int(message['id']) >> 22) + 1420070400000) / 1000, UTC)
            if (str(author.get('id')) != self.owner or author.get('bot') or message.get('webhook_id')
                    or (datetime.now(UTC) - sent).total_seconds() > STALE_SECONDS):
                continue
            await self.obey(message)

    async def obey(self, message: dict[str, Any]) -> None:
        words = re.sub(r'<@!?\d+>', ' ', str(message.get('content', ''))).strip().strip('!/. ').casefold()
        identity = str(message['id'])
        about = str((message.get('message_reference') or {}).get('message_id') or '')
        key = self.store.state(f'discord-message:{about}') if about else ''
        if words == 'search':
            await self.start_search(identity)
        elif words == 'queue':
            await self.show_queue(identity)
        elif words in APPLY | SKIP:
            await self.decide(key, words in APPLY, identity)
        elif words == 'help' or key:
            await self.say(HELP, reply=identity)

    async def decide(self, key: str, approve: bool, identity: str) -> None:
        if not key:
            await self.say('Reply directly to the job you mean, so I know which one.', reply=identity)
        elif not self.store.queue_decide(key, approve):
            await self.say(self.cannot(key), reply=identity)
        elif not approve:
            await self.say("Skipped. I won't apply to it.", reply=identity)
        else:
            live = load_config(self.workspace).local_application_mode == 'live'
            # The work is put in hand first: the answer to the owner failing must not leave an approval with nothing following it.
            self.background(self.apply(key, identity))
            await self.say("Approved. Applying now; I'll post what happens." if live else
                           "Approved. AIHawk is in dry-run mode, so I'll check the form and send nothing.", reply=identity)

    def entry(self, key: str) -> Queued | None:
        return next((row for row in self.store.queued() if row.key == key), None)

    def cannot(self, key: str) -> str:
        entry = self.entry(key)
        if entry is None:
            return 'That job is no longer in the queue.'
        return _plain(f"That job can't change now. It is {STATES.get(entry.state, entry.state)}. {entry.note}", 400)

    def background(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(self.told(work))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def told(self, work: Coroutine[Any, Any, None]) -> None:
        """Work whose last message Discord did not take: the queue holds the outcome, and the bot goes on."""
        try:
            await work
        except (httpx.RequestError, Refused) as error:
            print(f'Discord did not take a message: {type(error).__name__}', flush=True)

    # The work.

    async def start_search(self, identity: str) -> None:
        if self.searching:
            await self.say('A search is already running.', reply=identity)
            return
        self.searching = True
        self.background(self.search(identity))
        await self.say('Searching near home and U.S. remote. This can take up to 40 minutes. Matches will appear here.', reply=identity)

    async def search(self, identity: str) -> None:
        log = self.workspace.parent / 'reports' / 'discord-search.log'
        try:
            async with self.busy:
                code = await self.run(['sh', 'run-job-search.sh'], self.project, log, SEARCH_SECONDS)
            if code:
                lines = log.read_text(encoding='utf-8', errors='replace').strip().splitlines() if log.is_file() else []
                await self.say(f'The search stopped. {_plain(lines[-1], 300) if lines else ""}', reply=identity)
            elif not await self.post_matches():
                await self.say('Search finished. No new matches at 4/5 or higher.', reply=identity)
        except TimeoutError:
            await self.say('The search took too long and was stopped.', reply=identity)
        finally:
            self.searching = False

    async def apply(self, key: str, identity: str) -> None:
        log = self.workspace.parent / 'reports' / 'discord-apply.log'
        try:
            async with self.busy:
                await self.run(['xvfb-run', '-a', 'sh', 'run-micro.sh', '--apply-job', key], self.project, log, APPLY_SECONDS)
        except TimeoutError:
            await self.say("That application took too long and was stopped. Check the employer's site before trying again.", reply=identity)
            return
        entry = self.entry(key)
        if entry is None:
            return
        if entry.state == 'approved':
            await self.say('AIHawk could not start that application. It is still approved and nothing was sent.', reply=identity)
            return
        result = RESULTS.get(entry.state, STATES.get(entry.state, entry.state))
        await self.say(f'**{_plain(entry.item.job.company, 80)}** · {result}\n{_plain(entry.note, 400)}\n<{entry.item.job.url}>', reply=identity)

    async def post_job(self, entry: Queued, detail: str) -> None:
        job = entry.item.job
        embed = {'title': _plain(job.title, 110), 'description': f'{_plain(job.company, 80)} · {_plain(job.location, 80)}\n{detail}'}
        if job.url.startswith('https://') and len(job.url) <= 1024:
            embed['url'] = job.url
        message = await self.say('', embed=embed)
        self.store.set_state(f'discord-message:{message}', entry.key)

    async def show_queue(self, identity: str) -> None:
        waiting = [row for row in self.store.queued() if row.state in ('pending', 'approved', 'paused', 'dry_run')]
        await self.say(f'{len(waiting)} in the queue. Reply to one with **apply** or **skip**.' if waiting else 'The queue is empty.', reply=identity)
        for entry in waiting[-MOST:]:
            await self.post_job(entry, _plain(f'{STATES.get(entry.state, entry.state).capitalize()}. {entry.note}', 400))

    def waiting(self, match: dict[str, Any], key: str) -> Queued | None:
        """The match in the queue, put there when it is new; None when it was decided before."""
        job = Job(match['url'], match['employer'], match['title'], match['location'], match['url'], match['url'], match['description'])
        if self.store.add(job):
            self.store.set_score(job.id, match['score'])
        item = self.store.get(job.id)
        if item is None:
            # Known under another of its links.
            known = self.store.all()
            item = next((row for row, other in zip(known, posting_keys([row.job.url for row in known]), strict=True) if other == key), None)
        if item is not None:
            self.store.queue_add(item, resume=match['resume'])
        entry = self.entry(key)
        return entry if entry and entry.state == 'pending' else None

    async def post_matches(self) -> int:
        """The last search's matches not shown before, the best first, each waiting in the queue for an answer."""
        try:
            matches = json.loads((self.workspace / MATCHES_FILE).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return 0
        posted = 0
        for match in matches:
            if posted == MOST:
                break
            if match['score'] < MINIMUM:
                continue
            key, = posting_keys([match['url']])
            name = f'discord-match:{self.channel}:{key}'
            if self.store.state(name):
                continue
            entry = self.waiting(match, key)
            if entry is None or not self.store.claim_state(name):
                continue
            notes = [f'{match["score"]:g}/5 · {match["pay"]} · {match["status"]}', match['limits']]
            try:
                if not posted:
                    await self.say('New matches. Reply to a job with **apply** or **skip**.')
                await self.post_job(entry, '\n'.join(_plain(note, 200) for note in notes if note))
            except Refused:
                self.store.set_state(name, '')
                raise
            posted += 1
        return posted

    async def watch(self) -> None:
        seen = None
        while True:
            try:
                await self.poll()
                # A search started from the desktop reports here too.
                path = self.workspace / MATCHES_FILE
                stamp = path.stat().st_mtime_ns if path.is_file() else 0
                if stamp != seen and not self.searching:
                    await self.post_matches()
                    seen = stamp
            except (httpx.RequestError, Refused) as error:
                if isinstance(error, Refused) and error.status in (401, 403):
                    raise ConfigError(f'{error}. Run --configure-discord-bot again.') from error
                await asyncio.sleep(30)
            await asyncio.sleep(POLL_SECONDS)


async def serve(workspace: Path, project: Path) -> None:
    bot = Bot(workspace, project)
    try:
        await bot.watch()
    finally:
        await bot.close()
