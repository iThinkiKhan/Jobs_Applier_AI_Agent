"""One private Discord channel as AIHawk's remote: its owner starts a search, gets the matches, and replies apply or skip.

The bot reads the channel over Discord's web API, so nothing on this host listens for connections. Only the owner's own
messages in that one channel are commands. A search or an application runs as its own process, under the launcher's memory
ceiling, one at a time."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import signal
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Coroutine
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import httpx

from aihawk import questions
from aihawk.application_profile import forget_answer, save_answer, saved_answers
from aihawk.application_queue import QUESTION_RUN, QUESTIONS
from aihawk.config import ConfigError, dry_run, load_config
from aihawk.database import Job, posting_keys
from aihawk.discord_alerts import WEBHOOK_FILE, _plain, _webhook_id
from aihawk.greenhouse import Screening, words
from aihawk.pay import plain_posting
from aihawk.search_rules import SearchRequest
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
HELP = (
    '**Find jobs** · `search` · `search remote network engineer` · `search local support`\n'
    '**Browse** · `results` or `results 2` · `queue` · `status` · `history`\n'
    '**Reply to a job** · `details` · `apply` · `skip` · `questions`\n'
    '**Auto apply** · `auto apply 3` previews up to three strong matches. Reply `confirm` to that list within 10 minutes.\n'
    'Reply to each screening question with your answer. The last answer resumes the job. Use `skip` to stop it.'
)
PAGE_SIZE = 5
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
        self.applying: set[str] = set()
        self.preview: tuple[str, float, str, list[str], int] | None = None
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
        content = re.sub(r'<@!?\d+>', ' ', str(message.get('content', ''))).strip()
        said = content.strip('!/. ').casefold()
        identity = str(message['id'])
        about = str((message.get('message_reference') or {}).get('message_id') or '')
        key = self.store.state(f'discord-message:{about}') if about else ''
        question = self.store.state(f'discord-question:{about}') if about else ''
        answer = self.store.state(f'discord-answer:{about}') if about else ''
        if question and said.split(' ', 1)[0] not in ('search', 'queue', 'help', 'status', 'questions', 'results', 'history', 'confirm', 'auto', 'details'):
            # Yes and no on a question are always answers, never job approvals.
            reference = json.loads(question)
            if len(reference) != 4:
                await self.say('Old question. Reply **questions** to the job in **queue** for a fresh copy.', reply=identity)
            else:
                await self.answered(*reference, content, identity)
        elif answer and said in ('forget', 'everywhere'):
            await self.change(about, json.loads(answer), said, identity)
        elif said == 'search' or said.startswith('search '):
            query = ' '.join(said.split()[1:])
            try:
                SearchRequest.parse(query)
            except ConfigError as error:
                await self.say(str(error), reply=identity)
                return
            await self.start_search(identity, query)
        elif page := re.fullmatch(r'(queue|history|results)(?: +([1-9]\d{0,3}))?', said):
            await self.browse(identity, page[1], int(page[2] or 1))
        elif said == 'status':
            await self.status(identity)
        elif batch := re.fullmatch(r'auto apply(?: ([1-5]))?', said):
            await self.auto_preview(identity, int(batch[1] or 3))
        elif said == 'confirm':
            await self.confirm(about, identity)
        elif said in ('questions', 'details'):
            entry = self.entry(key) if key else None
            if not entry:
                await self.say('Reply directly to a job card from **queue**.', reply=identity)
            elif said == 'details':
                await self.post_job(entry, _plain(plain_posting(entry.item.job.description), 1400) or 'Open the posting for details.')
            elif entry.state == 'paused' and (asked := self.remaining(key)):
                await self.ask(entry, asked, identity)
            else:
                await self.say('No unanswered questions for that job.', reply=identity)
        elif said in APPLY | SKIP:
            if key and said in APPLY and self.store.state(f'discord-mode:{about}') != self.mode():
                await self.say('Review the current application mode on a fresh card from **queue** before applying.', reply=identity)
            else:
                await self.decide(key, said in APPLY, identity)
        elif said == 'help' or said.startswith('auto ') or key or answer:
            await self.say(HELP, reply=identity)

    def mode(self) -> str:
        return 'dry-run' if dry_run() else load_config(self.workspace).local_application_mode

    async def status(self, identity: str) -> None:
        counts = Counter(row.state for row in self.store.queued())
        states = ' · '.join(f'{count} {STATES.get(state, state)}' for state, count in sorted(counts.items()))
        search = 'Searching' if self.searching else 'Search idle'
        await self.say(f'**{self.mode().upper()}** · {search} · {len(self.applying)} applications scheduled or running\n'
                       f'{states or "Empty queue"}\nUse **queue** for open jobs or **history** for outcomes.', reply=identity)

    async def decide(self, key: str, approve: bool, identity: str) -> None:
        mode = self.mode()
        entry = self.entry(key) if key else None
        if not key:
            await self.say('Reply directly to the job you mean, so I know which one.', reply=identity)
        elif approve and key in self.applying:
            await self.say('Already scheduled or running.', reply=identity)
        elif approve and entry and entry.state == 'paused' and (asked := self.remaining(key)):
            await self.ask(entry, asked, identity)
        elif not self.store.queue_decide(key, approve, trial_only=mode == 'dry-run'):
            await self.say(self.cannot(key), reply=identity)
        elif not approve:
            await self.say("Skipped. I won't apply to it.", reply=identity)
        else:
            self.schedule(key, identity, mode)
            await self.say("Approved. Live mode can submit this application. I'll post the outcome." if mode == 'live' else
                           "Approved. AIHawk is in dry-run mode, so I'll check the form and send nothing.", reply=identity)

    def schedule(self, key: str, identity: str, mode: str) -> None:
        self.applying.add(key)
        self.background(self.apply(key, identity, mode))

    def remaining(self, key: str) -> list[dict[str, Any]]:
        return [row for row in self.open_questions(key) if not row.get('answered')]

    # The employer's questions.

    def open_questions(self, key: str) -> list[dict[str, Any]]:
        return list(json.loads(self.store.state(QUESTIONS + key) or '[]'))

    def question_id(self, key: str, question: dict[str, Any]) -> str:
        fields = {k: v for k, v in question.items() if k != 'answered'}
        data = json.dumps([self.store.state(QUESTION_RUN + key), fields], sort_keys=True)
        return hashlib.sha256(data.encode()).hexdigest()

    async def ask(self, entry: Queued, asked: list[dict[str, Any]], identity: str) -> None:
        job, company = entry.item.job, _plain(entry.item.job.company, 80)
        mode = self.mode()
        blocked = [(question, why) for question in asked if (why := questions.unanswerable(question))]
        if blocked:
            lines = '\n'.join(f'• {_plain(question["label"], 200) or "A question with no words"}: {why}.' for question, why in blocked[:6])
            await self.say(f"**{company}** · Not sent. The form asks for something I can't take from here, so apply on its site.\n{lines}\n<{job.url}>", reply=identity)
            return
        count = 'a question' if len(asked) == 1 else f'{len(asked)} questions'
        await self.say(f'**{company}** · {mode.upper()} · Not sent yet. The employer asks {count} you have not answered before.\n'
                       "Reply to each one below. I'll save your answers, and the last one continues the application.", reply=identity)
        for number, question in enumerate(asked, 1):
            embed = {'title': _plain(f'{number} of {len(asked)} · {job.company}', 200), 'description': self.shown(question), 'url': job.url}
            reference = [entry.key, question['id'], self.question_id(entry.key, question), mode]
            message = await self.say('', embed=embed)
            self.store.set_state(f'discord-question:{message}', json.dumps(reference))

    def shown(self, question: dict[str, Any]) -> str:
        """The question in the employer's words, with its choices."""
        text = _plain(question['label'], questions.MOST_TEXT)
        if not question['options']:
            return f'{text}\n\nReply with your answer' + (f', up to {question["most"]} characters.' if question.get('most') else '.')
        by_number = questions.numbered(question)
        how = ('its number' if by_number else 'its exact words') if not questions.several(question) else (
            'one or more numbers, such as 1, 3' if by_number else 'the exact words of one or more, with commas between')
        lines, left = [], 3900 - len(text)
        for number, option in enumerate(question['options'], 1):
            line = f'**{number}.** {_plain(option, 1000)}' if by_number else f'• {_plain(option, 1000)}'
            left -= len(line) + 1
            if left < 0:
                lines.append(f'and {len(question["options"]) - number + 1} more. Reply with the exact words of one of those.')
                break
            lines.append(line)
        return f'{text}\n\n' + '\n'.join(lines) + f'\n\nReply with {how}.'

    async def answered(self, key: str, name: str, fingerprint: str, mode: str, content: str, identity: str) -> None:
        said = content.strip('!/. ').casefold()
        entry, asked = self.entry(key), self.open_questions(key)
        question = next((row for row in asked if row['id'] == name), None)
        if (entry is None or question is None or entry.state not in ('paused', 'approved') or mode != self.mode()
                or self.question_id(key, question) != fingerprint or questions.unanswerable(question)):
            await self.say('That question is no longer open. Use **queue** to check the current job.', reply=identity)
            return
        if said == 'skip':
            await self.decide(key, False, identity)
            return
        if said == 'apply':
            await self.say('Reply with your answer. I continue the application after the last one.', reply=identity)
            return
        try:
            answer = questions.reading(question, content)
            board = questions.reach(question, entry.item.job.company)
            save_answer(self.workspace, Screening(answer, question['label'], board=board))
        except (ConfigError, OSError):
            await self.say('Could not save that answer. Check saved-answers.yaml on the host.', reply=identity)
            return
        except ValueError as error:
            await self.say(str(error), reply=identity)
            return
        question['answered'] = True
        self.store.set_state(QUESTIONS + key, json.dumps(asked))
        left = sum(not row.get('answered') for row in asked)
        if left:
            then = f'{left} more to answer for this job.'
        elif entry.state == 'approved':
            then = 'The application has not started yet, so it will use this.'
        elif mode == 'live' and self.store.state('trial-only:' + key):
            then = 'The previous attempt was a trial. Reply **apply** to a new card from **queue** to approve live mode.'
        elif not self.store.queue_decide(key, True, trial_only=mode == 'dry-run'):
            then = self.cannot(key)
        else:
            wait = 'as soon as the current work is done' if self.busy.locked() else 'now'
            self.schedule(key, identity, mode)
            then = f"That was the last one. Applying {wait}; I'll post what happens."
        about = {'question': question['label'], 'board': board, 'digest': hashlib.sha256(json.dumps(answer).encode()).hexdigest()}
        message = await self.say(f'Saved: {_plain(" · ".join(answer), 1000)}\n{self.used(board, entry.item.job.company)}\n{then}', reply=identity)
        self.store.set_state(f'discord-answer:{message}', json.dumps(about))

    @staticmethod
    def used(board: str, company: str) -> str:
        if not board:
            return "I'll use it for any employer that asks exactly this. Reply **forget** here to remove it."
        where = 'this job' if '/' in board else _plain(company, 80)
        return f"I'll use it only for {where}. Reply **everywhere** here to use it for any employer, or **forget** to remove it."

    async def change(self, about: str, saved: dict[str, str], said: str, identity: str) -> None:
        try:
            row = next((row for row in saved_answers(self.workspace) if words(row.question) == words(saved['question']) and row.board == saved['board']), None)
            if row is None or saved.get('digest') != hashlib.sha256(json.dumps(row.answer).encode()).hexdigest():
                await self.say('That answer is no longer saved.', reply=identity)
                return
            if said == 'everywhere':
                save_answer(self.workspace, Screening(row.answer, row.question))
            if said == 'forget' or row.board:
                forget_answer(self.workspace, row.question, row.board)
        except (ConfigError, OSError):
            await self.say('Check saved-answers.yaml on the host before changing answers.', reply=identity)
            return
        if said == 'everywhere':
            self.store.set_state(f'discord-answer:{about}', json.dumps({**saved, 'board': ''}))
        await self.say("Done. I'll use it for any employer that asks exactly this." if said == 'everywhere' else
                       "Forgotten. I'll ask again next time. An application already running may still use it.", reply=identity)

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

    async def start_search(self, identity: str, query: str = '') -> None:
        if self.searching:
            await self.say('A search is already running.', reply=identity)
            return
        self.searching = True
        self.preview = None
        self.background(self.search(identity, query))
        target = _plain(query, 200) if query else 'near home and U.S. remote'
        await self.say(f'Searching · {target}. This can take up to 40 minutes. Matches will appear here.', reply=identity)

    async def search(self, identity: str, query: str = '') -> None:
        log = self.workspace.parent / 'reports' / 'discord-search.log'
        try:
            async with self.busy:
                command = ['sh', 'run-job-search.sh']
                if query:
                    command.extend(['--query', query])
                code = await self.run(command, self.project, log, SEARCH_SECONDS)
            if code:
                await self.say('The search stopped. Check discord-search.log on the host.', reply=identity)
            elif not await self.post_matches():
                await self.say('Search finished. No new matches at 4/5 or higher. Use **results** to see the shortlist, including 3/5 jobs.', reply=identity)
        except OSError:
            await self.say('Could not run the search. Check the launcher and workspace on the host.', reply=identity)
        except TimeoutError:
            await self.say('The search took too long and was stopped.', reply=identity)
        finally:
            self.searching = False

    async def apply(self, key: str, identity: str, mode: str = '') -> None:
        try:
            await self.process(key, identity, mode or self.mode())
        finally:
            self.applying.discard(key)

    async def process(self, key: str, identity: str, mode: str) -> None:
        log = self.workspace.parent / 'reports' / 'discord-apply.log'
        try:
            async with self.busy:
                entry = self.entry(key)
                if not entry or entry.state != 'approved':
                    return
                if mode != self.mode():
                    await self.say('Application mode changed. Review **queue** before approving again.', reply=identity)
                    return
                command = ['xvfb-run', '-a', 'sh', 'run-micro.sh', '--apply-job', key]
                if mode == 'dry-run':
                    command.append('--trial')
                await self.run(command, self.project, log, APPLY_SECONDS)
        except OSError:
            await self.say('Could not start the browser launcher. Check **queue** and the host.', reply=identity)
            return
        except TimeoutError:
            await self.say("That application took too long and was stopped. Check the employer's site before trying again.", reply=identity)
            return
        entry = self.entry(key)
        if entry is None:
            return
        if entry.state == 'approved':
            await self.say('AIHawk could not start that application. It is still approved and nothing was sent.', reply=identity)
            return
        if entry.state == 'paused' and (asked := self.open_questions(key)):
            await self.ask(entry, asked, identity)
            return
        result = RESULTS.get(entry.state, STATES.get(entry.state, entry.state))
        await self.say(f'**{_plain(entry.item.job.company, 80)}** · {result}\n{_plain(entry.note, 400)}\n<{entry.item.job.url}>', reply=identity)

    async def post_job(self, entry: Queued, detail: str) -> None:
        job = entry.item.job
        embed = {'title': _plain(job.title, 110), 'description': f'{_plain(job.company, 80)} · {_plain(job.location, 80)}\n{detail}'}
        mode = self.mode()
        resume = f' · Suggested résumé · {Path(entry.resume).name[:100]}' if entry.resume else ''
        embed['footer'] = {'text': mode.upper() + resume}
        if job.url.startswith('https://') and len(job.url) <= 1024:
            embed['url'] = job.url
        message = await self.say('', embed=embed)
        self.store.set_state(f'discord-mode:{message}', mode)
        self.store.set_state(f'discord-message:{message}', entry.key)

    def matches(self) -> dict[str, dict[str, Any]]:
        try:
            rows = json.loads((self.workspace / MATCHES_FILE).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}
        keys = posting_keys([row['url'] for row in rows])
        return dict(zip(keys, rows, strict=True))

    @staticmethod
    def notes(match: dict[str, Any]) -> str:
        lines = [f'{match["score"]:g}/5 · {match["pay"]} · {match["status"]}', match['limits']]
        return '\n'.join(_plain(line, 200) for line in lines if line)

    async def browse(self, identity: str, which: str, page: int) -> None:
        matches = self.matches() if which == 'results' else {}
        if which == 'results':
            entries = [row for key, match in matches.items() if (row := self.waiting(match, key))]
        else:
            states = {'pending', 'approved', 'paused', 'dry_run'} if which == 'queue' else {'submitted', 'armed', 'unconfirmed', 'rejected', 'dry_run'}
            entries = [row for row in reversed(self.store.queued()) if row.state in states]
        start = (page - 1) * PAGE_SIZE
        if start >= len(entries):
            await self.say(f'No jobs on this page of **{which}**. Try **search** or **status**.', reply=identity)
            return
        next_page = f' · Next **{which} {page + 1}**' if start + PAGE_SIZE < len(entries) else ''
        await self.say(f'**{which.title()}** · {len(entries)} jobs · Page {page}{next_page}', reply=identity)
        for entry in entries[start:start + PAGE_SIZE]:
            state = STATES.get(entry.state, entry.state)
            detail = self.notes(matches[entry.key]) if which == 'results' else _plain(f'{state.capitalize()}. {entry.note}', 400)
            if entry.state == 'paused' and self.remaining(entry.key):
                detail += '\nReply **questions** to continue.'
            await self.post_job(entry, detail)

    def waiting(self, match: dict[str, Any], key: str) -> Queued | None:
        """Find the exact requisition even if it was first recorded through another link."""
        job = Job(match['url'], match['employer'], match['title'], match['location'], match['url'], match['url'], match['description'])
        if self.store.add(job):
            self.store.set_score(job.id, match['score'])
        item = self.store.by_posting_key(key)
        if item is not None:
            self.store.queue_add(item, resume=match['resume'])
        entry = self.entry(key)
        return entry if entry and entry.state == 'pending' else None

    def stamp(self) -> int:
        try:
            return (self.workspace / MATCHES_FILE).stat().st_mtime_ns
        except FileNotFoundError:
            return 0

    async def auto_preview(self, identity: str, limit: int) -> None:
        """Only the owner can turn this one short-lived list into approvals."""
        self.preview = None
        stamp = self.stamp()
        if self.searching or not 0 <= time.time() - stamp / 1e9 < 86400:
            await self.say('Wait for a fresh **search**. Auto apply uses results from the past day.', reply=identity)
            return
        config = load_config(self.workspace)
        keys, lines = [], []
        for key, match in self.matches().items():
            if (match['score'] < MINIMUM or match['limits'] or (match.get('annual_base') or 0) < max(70_000, config.minimum_annual_pay)
                    or not match['url'].startswith('https://')):
                continue
            entry = self.waiting(match, key)
            if not entry:
                continue
            job = entry.item.job
            if (job.company, job.title, job.location, job.description) != (match['employer'], match['title'], match['location'], match['description']):
                continue
            keys.append(key)
            lines.append(f'**{len(keys)}.** {_plain(job.title, 75)} · {_plain(job.company, 50)} · {_plain(job.location, 45)}\n{self.notes(match)}')
            if len(keys) == limit:
                break
        if not keys:
            await self.say('No pending 4/5+ jobs with qualifying pay and no location warnings. Use **results** for individual review.', reply=identity)
            return
        mode = self.mode()
        intent = 'LIVE · Can submit these applications' if mode == 'live' else 'DRY-RUN · Checks forms only'
        text = f'**{intent}**\n' + '\n'.join(lines) + '\nReply **confirm** here within 10 minutes to process this list once.'
        if len(text) > 1900:
            await self.say('That list is too long to show safely. Try **auto apply 2**.', reply=identity)
            return
        message = await self.say(text, reply=identity)
        self.preview = (message, time.monotonic() + STALE_SECONDS, mode, keys, stamp)

    async def confirm(self, about: str, identity: str) -> None:
        preview = self.preview
        if not preview or about != preview[0]:
            await self.say('Reply **confirm** directly to the latest **auto apply** preview.', reply=identity)
            return
        self.preview = None
        _, until, mode, keys, stamp = preview
        if time.monotonic() > until or mode != self.mode() or self.searching or self.stamp() != stamp:
            await self.say('That preview expired or changed. Run **auto apply** again.', reply=identity)
            return
        approved = [key for key in keys if key not in self.applying and self.store.queue_decide(key, True, pending_only=True, trial_only=mode == 'dry-run')]
        for key in approved:
            self.schedule(key, identity, mode)
        await self.say(f'**{mode.upper()}** · Scheduled {len(approved)} of {len(keys)}. Jobs already decided are left alone.', reply=identity)

    async def post_matches(self) -> int:
        """The last search's matches not shown before, the best first, each waiting in the queue for an answer."""
        posted = 0
        for key, match in self.matches().items():
            if posted == MOST:
                break
            if match['score'] < MINIMUM:
                continue
            name = f'discord-match:{self.channel}:{key}'
            if self.store.state(name):
                continue
            entry = self.waiting(match, key)
            if entry is None or not self.store.claim_state(name):
                continue
            try:
                if not posted:
                    await self.say(f'**{self.mode().upper()}** · Reply **details**, **apply** or **skip**. Use **auto apply 3** for a batch preview.')
                await self.post_job(entry, self.notes(match))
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
                stamp = self.stamp()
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
