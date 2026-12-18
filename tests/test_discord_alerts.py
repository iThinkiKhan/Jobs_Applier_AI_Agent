import asyncio
import json
import os
import stat
from decimal import Decimal

import httpx
import pytest

from aihawk.config import ConfigError
from aihawk.discord_alerts import WEBHOOK_FILE, save_webhook, send_alerts
from aihawk.report import Recommendation, Result
from aihawk.store import Store

WEBHOOK = 'https://discord.com/api/webhooks/123456789012345678/test-only'


def recommendation(fit: float, slug: str, **values) -> Recommendation:
    job = Result('private-resume.pdf', f'@everyone {slug}', 'Employer', 'Chicago', f'https://hire.example/{slug}', fit,
                 description='private scoring material')
    return Recommendation(job, values.get('pay'), values.get('status', 'Unverified lead'))


def test_discord_sends_only_new_fives_without_candidate_data(tmp_path):
    save_webhook(tmp_path, WEBHOOK)
    rows = [recommendation(5, 'network', pay=Decimal(70000)), recommendation(4, 'support'), recommendation(5, 'admin')]
    requests = []

    def receive(request):
        assert request.url.params['wait'] == 'true'
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={'id': 'message'})

    for _ in range(2):
        store = Store(tmp_path / 'jobs.db')
        try:
            asyncio.run(send_alerts(tmp_path, store, rows, lambda _: None, transport=httpx.MockTransport(receive)))
        finally:
            store.close()

    assert len(requests) == 1
    message = requests[0]
    assert message['allowed_mentions'] == {'parse': []}
    assert [item['url'] for item in message['embeds']] == ['https://hire.example/network', 'https://hire.example/admin']
    assert '$70,000' in message['embeds'][0]['description']
    assert 'Pay unknown · review' in message['embeds'][1]['description']
    assert 'private' not in json.dumps(message)
    if os.name == 'posix':
        assert stat.S_IMODE((tmp_path / WEBHOOK_FILE).stat().st_mode) == 0o600


def test_discord_retries_rejections_but_deduplicates_uncertain_deliveries(tmp_path):
    save_webhook(tmp_path, WEBHOOK)
    rows = [recommendation(5, 'network')]
    store, updates = Store(tmp_path / 'jobs.db'), []
    codes = iter((429, 502))
    transport = httpx.MockTransport(lambda _: httpx.Response(next(codes)))
    try:
        for _ in range(3):
            asyncio.run(send_alerts(tmp_path, store, rows, updates.append, transport=transport))
    finally:
        store.close()
    assert '429' in updates[0]
    assert 'uncertain' in updates[1]
    assert '0 new 5/5' in updates[2]
    assert all(WEBHOOK not in update for update in updates)


def test_discord_rejects_non_discord_webhook_without_creating_file(tmp_path):
    with pytest.raises(ConfigError, match='Discord channel settings'):
        save_webhook(tmp_path, WEBHOOK.replace('discord.com', 'discord.com.invalid'))
    assert not (tmp_path / WEBHOOK_FILE).exists()
