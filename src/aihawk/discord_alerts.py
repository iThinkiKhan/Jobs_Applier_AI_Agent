"""Post new 5/5 recommendations to one private Discord webhook."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from pathlib import Path
from tempfile import NamedTemporaryFile

import httpx

from aihawk.config import ConfigError
from aihawk.database import posting_keys
from aihawk.report import Recommendation
from aihawk.store import Store

WEBHOOK_FILE = 'discord-webhook'
WEBHOOK = re.compile(r'https://discord\.com/api/(?:v[0-9]+/)?webhooks/([0-9]{17,22})/[A-Za-z0-9_-]+')
MARKDOWN = re.compile(r'([\\*_~`|<>\[\]@])')


def _webhook_id(url: str) -> str:
    found = WEBHOOK.fullmatch(url)
    if not found:
        raise ConfigError('Use the HTTPS webhook URL copied from the Discord channel settings.')
    return found[1]


def save_webhook(workspace: Path, url: str) -> None:
    url = url.strip()
    _webhook_id(url)
    try:
        workspace.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=workspace, delete=False, mode='w', encoding='utf-8') as stream:
            temporary = Path(stream.name)
            try:
                stream.write(url + '\n')
                stream.close()
                temporary.replace(workspace / WEBHOOK_FILE)
            finally:
                temporary.unlink(missing_ok=True)
    except OSError:
        raise ConfigError('AIHawk could not save the private Discord webhook.') from None


def _plain(value: str, limit: int) -> str:
    return MARKDOWN.sub(r'\\\1', ' '.join(value.split())[:limit])


def _embed(row: Recommendation) -> dict:
    job = row.result
    pay = f'${row.annual_base:,.0f} starting base pay' if row.annual_base is not None else 'Pay unknown · review'
    description = f'{_plain(job.employer, 80)} · {_plain(job.location, 80)}\n{pay} · {row.status}'
    embed = {'title': _plain(job.title, 110), 'description': description}
    try:
        posting = httpx.URL(row.evidence or job.url)
        if posting.scheme in ('https', 'http') and posting.host and not posting.userinfo and len(str(posting)) <= 1024:
            embed['url'] = str(posting)
    except httpx.InvalidURL:
        pass
    return embed


async def send_alerts(workspace: Path, store: Store, rows: list[Recommendation], progress: Callable[[str], None],
                      *, transport: httpx.AsyncBaseTransport | None = None) -> None:
    try:
        url = (workspace / WEBHOOK_FILE).read_text(encoding='utf-8').strip()
        scope = _webhook_id(url)
    except FileNotFoundError:
        progress('Discord alerts can be enabled with --configure-discord.')
        return
    except (OSError, ConfigError, UnicodeError):
        progress('Discord settings could not be read. Run --configure-discord again.')
        return

    matches = [row for row in rows if row.result.score == 5]
    keyed = list(zip(posting_keys([row.evidence or row.result.url for row in matches]), matches, strict=True))
    sent = 0
    async with httpx.AsyncClient(timeout=10.0, trust_env=False, transport=transport) as client:
        # A small batch fits the embed limits even when a posting maximizes every text field.
        for start in range(0, len(keyed), 8):
            claimed = []
            for key, row in keyed[start:start + 8]:
                name = f'discord-alert:{scope}:{key}'
                if store.claim_state(name):
                    claimed.append((name, _embed(row)))
            if not claimed:
                continue
            try:
                async with asyncio.timeout(12):
                    response = await client.post(url, params={'wait': 'true'}, json={
                        'content': 'AIHawk · New 5/5 job matches', 'allowed_mentions': {'parse': []},
                        'embeds': [embed for _, embed in claimed],
                    })
            except (httpx.RequestError, TimeoutError):
                progress('Discord delivery is uncertain. AIHawk will skip resending those alerts to avoid duplicates.')
                return
            if not response.is_success:
                if 300 <= response.status_code < 500:
                    for name, _ in claimed:
                        store.set_state(name, '')
                    progress(f'Discord rejected the alert with HTTP {response.status_code}. The next search can retry it.')
                else:
                    progress(f'Discord delivery is uncertain after HTTP {response.status_code}. AIHawk will skip resending those alerts.')
                return
            for name, _ in claimed:
                store.set_state(name, 'sent')
            sent += len(claimed)
    progress(f'Discord · {sent} new 5/5 alerts sent.')
