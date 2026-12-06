"""Opt-in Docker exercise of rollback across real processes and SQLite files."""

import os
import io
import subprocess
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

PROBE = r'''
import asyncio, json, os, sqlite3
from datetime import datetime, timedelta, timezone
from tg_vacancy_bot.candidate_catalog import AI_ENGINEERING_ENABLED, PROFILE_CONTRACT
from tg_vacancy_bot.llm.schemas import EXPECTED_FIELDS
from tg_vacancy_bot.llm.universal import SCHEMA_VERSION, PROMPT_VERSION, _validate
from tg_vacancy_bot.premium_search.store import PremiumSearchStore
from tg_vacancy_bot.registry import VacancyRegistry
from tg_vacancy_bot.telegram.candidate_delivery_worker import CandidateDeliveryWorker, PersonalDeliveryStore
from tg_vacancy_bot.telegram.candidate_store import CandidateStore
from tg_vacancy_bot.deploy_health import bot_is_ready
from pathlib import Path

db='/data/candidate.sqlite3'
store=CandidateStore(db)
registry=VacancyRegistry(db)
delivery=PersonalDeliveryStore(db)
premium=PremiumSearchStore('/data/premium.sqlite3')
phase=os.environ['PHASE']
now=datetime.now(timezone.utc)
heartbeat=Path('/data/heartbeat.json')
heartbeat.write_text(json.dumps({'status':'running','updated_at':now.isoformat()}))
assert bot_is_ready(heartbeat, (now-timedelta(seconds=1)).isoformat(), now=now)
assert not bot_is_ready(heartbeat, (now+timedelta(seconds=1)).isoformat(), now=now)
if phase == 'init':
    assert not AI_ENGINEERING_ENABLED and PROMPT_VERSION == 'catalog-classifier.v7'
    store.create_profile(1, name='AI', direction_id='data_ai', specialization_id='ai_engineer', role_id='ai_engineer', preferences={'profile_contract':PROFILE_CONTRACT})
    with delivery.connect() as c:
        for state in ('sent', 'sending', 'unknown'):
            c.execute('INSERT INTO candidate_personal_deliveries VALUES (?,?,?,?,?,?)', (1,state,state,'token',now.isoformat(),1 if state=='sent' else None))
    run=premium.create_run(query='golang backend')
    with open('/data/run_id','w') as f: f.write(run['search_run_id'])
elif phase == 'enabled':
    assert AI_ENGINEERING_ENABLED and PROMPT_VERSION == 'catalog-classifier.v8'
    assert store.list_profiles(1)[0].direction_id == 'ai_engineering'
    store.create_profile(2, name='Applied', direction_id='ai_engineering', specialization_id='applied_ai_engineer', role_id='applied_ai_engineer', preferences={'profile_contract':PROFILE_CONTRACT,'delivery_mode':'immediate'})
    analysis={key: None for key in EXPECTED_FIELDS}
    analysis.update(is_match=True,primary_roles=[],specializations=[],required_stack=[],preferred_stack=[])
    payload=dict(schema_version=SCHEMA_VERSION,prompt_version=PROMPT_VERSION,is_vacancy=True,classifications=[dict(direction_id='ai_engineering',specialization_id='applied_ai_engineer',role_id='applied_ai_engineer',confidence=99)],analysis=analysis,confidence=99,reason_code='vacancy_match',needs_review=False)
    registry.ingest(vacancy_id='ai-vacancy',post_link='https://t.me/example/1',decision=_validate(payload),raw_text='Applied AI Engineer vacancy')
    for index,state in enumerate(('sent','sending','unknown'), start=2):
        vacancy_id='job-'+state
        registry.ingest(vacancy_id=vacancy_id,post_link=f'https://t.me/example/{index}',decision=_validate(payload),raw_text='Applied AI Engineer vacancy '+state)
        with delivery.connect() as c:
            c.execute('INSERT INTO candidate_personal_deliveries VALUES (?,?,?,?,?,?)',(2,vacancy_id,state,'token-'+state,now.isoformat(),1 if state=='sent' else None))
    class MockTelegram:
        def __init__(self): self.messages=[]
        async def send_message(self, user, text, **kwargs):
            self.messages.append((user,text)); return {'message_id':42}
    api=MockTelegram()
    asyncio.run(CandidateDeliveryWorker(api,registry,delivery,allowed_user_ids={2},enabled=True).tick(now+timedelta(minutes=1)))
    assert len(api.messages)==1, api.messages
else:
    assert AI_ENGINEERING_ENABLED and PROMPT_VERSION == 'catalog-classifier.v8'
    assert store.list_profiles(1)[0].direction_id == 'ai_engineering'
    assert store.list_profiles(2)[0].role_id == 'applied_ai_engineer'
    assert registry.get('ai-vacancy').decision.prompt_version == 'catalog-classifier.v8'
    analysis={key: None for key in EXPECTED_FIELDS}
    analysis.update(is_match=True,primary_roles=[],specializations=[],required_stack=[],preferred_stack=[])
    payload=dict(schema_version=SCHEMA_VERSION,prompt_version=PROMPT_VERSION,is_vacancy=True,classifications=[dict(direction_id='ai_engineering',specialization_id='applied_ai_engineer',role_id='applied_ai_engineer',confidence=99)],analysis=analysis,confidence=99,reason_code='vacancy_match',needs_review=False)
    registry.ingest(vacancy_id='ai-vacancy',post_link='https://t.me/example/1',decision=_validate(payload),raw_text='Applied AI Engineer vacancy')
    assert registry.get('ai-vacancy').decision.prompt_version == 'catalog-classifier.v8'
    assert premium.get_run(open('/data/run_id').read())['status'] == 'queued'
    with sqlite3.connect(db) as c:
        assert c.execute('PRAGMA user_version').fetchone()[0] >= 6
    class MockTelegram:
        def __init__(self): self.messages=[]
        def send(self, vacancy_id): self.messages.append(vacancy_id)
    api=MockTelegram()
    token, claimed=delivery.reserve(1,('sent','sending','unknown'),now)
    for vacancy_id in claimed: api.send(vacancy_id)
    assert not claimed and not api.messages
    class MockBotApi:
        def __init__(self): self.messages=[]
        async def send_message(self, user, text, **kwargs):
            self.messages.append((user,text)); return {'message_id':42}
    bot=MockBotApi()
    asyncio.run(CandidateDeliveryWorker(bot,registry,delivery,allowed_user_ids={2},enabled=True).tick(now))
    assert not bot.messages
'''

LEGACY_PROBE = r'''
from datetime import datetime, timezone
from tg_vacancy_bot.telegram.candidate_store import CandidateStore
from tg_vacancy_bot.telegram.candidate_delivery_worker import PersonalDeliveryStore
from tg_vacancy_bot.premium_search.store import PremiumSearchStore
store=CandidateStore('/data/candidate.sqlite3')
assert store.list_profiles(1)[0].direction_id == 'data_ai'
delivery=PersonalDeliveryStore('/data/candidate.sqlite3')
_, claimed=delivery.reserve(1,('sent','sending','unknown'),datetime.now(timezone.utc))
assert not claimed
assert PremiumSearchStore('/data/premium.sqlite3').get_run(open('/data/run_id').read())['status'] == 'queued'
'''


@pytest.mark.skipif(
    os.getenv('RUN_BRIDGE_DOCKER_TEST') != '1', reason='requires local Docker image'
)
def test_bridge_activation_and_two_rollbacks(tmp_path):
    probe = tmp_path / 'probe.py'
    probe.write_text(PROBE)
    image = os.getenv('BRIDGE_DOCKER_IMAGE', 'dev-job-radar-bot:verification')
    built_images = os.getenv('BRIDGE_LEGACY_IMAGE')
    active_image = os.getenv('BRIDGE_ACTIVE_IMAGE', image)
    legacy = tmp_path / 'legacy'
    legacy.mkdir()
    archive = subprocess.run(
        [
            'git',
            'archive',
            '--format=tar',
            'c6a230a54d8a9e858fa0bae635ae8083c79a984d',
            'src',
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as source:
        source.extractall(legacy, filter='data')
    (tmp_path / 'legacy_probe.py').write_text(LEGACY_PROBE)
    deploy = (ROOT / 'scripts' / 'deploy.sh').read_text()
    start = deploy.index('"${PREVIOUS_IMAGE}" -c \'') + len('"${PREVIOUS_IMAGE}" -c \'')
    guard = deploy[start : deploy.index("' >/dev/null 2>&1", start)]
    subprocess.run(
        [
            'docker',
            'run',
            '--rm',
            '--network',
            'none',
            '--user',
            'root',
            '-e',
            'AI_ENGINEERING_ENABLED=false',
            '-e',
            'CANDIDATE_BOT_DB_PATH=/data/candidate.sqlite3',
            *([] if built_images else ['-v', f'{ROOT / "src"}:/app/src:ro']),
            '-v',
            f'{tmp_path}:/data',
            '--entrypoint',
            'python',
            image,
            '-c',
            guard,
        ],
        check=True,
        timeout=120,
    )
    for phase, enabled in [
        ('init', 'false'),
        ('legacy', 'false'),
        ('enabled', 'true'),
        ('rollback', 'false'),
    ]:
        source = legacy / 'src' if phase == 'legacy' else ROOT / 'src'
        entry = '/data/legacy_probe.py' if phase == 'legacy' else '/data/probe.py'
        current_image = (
            built_images
            if phase == 'legacy'
            else active_image if phase == 'enabled' else image
        ) or image
        source_mount = [] if built_images else ['-v', f'{source}:/app/src:ro']
        subprocess.run(
            [
                'docker',
                'run',
                '--rm',
                '--network',
                'none',
                '--user',
                'root',
                '-e',
                f'PHASE={phase}',
                '-e',
                f'AI_ENGINEERING_ENABLED={enabled}',
                '-e',
                'CANDIDATE_BOT_DB_PATH=/data/candidate.sqlite3',
                *source_mount,
                '-v',
                f'{tmp_path}:/data',
                '--entrypoint',
                'python',
                current_image,
                entry,
            ],
            check=True,
            timeout=120,
        )
