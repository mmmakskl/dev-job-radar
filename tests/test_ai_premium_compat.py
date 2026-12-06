"""Compatibility of queued searches across the AI direction migration."""

import asyncio
import json

import pytest

from tests.test_candidate_integration import latest_button, search_setup
from tests.test_universal_analysis import _payload
from tg_vacancy_bot.llm.universal import _validate
from tg_vacancy_bot.premium_search.analyzer import adapt_universal
from tg_vacancy_bot.telegram.candidate_store import CandidateStore


from tg_vacancy_bot.candidate_catalog import AI_ENGINEERING_ENABLED

pytestmark = pytest.mark.skipif(
    not AI_ENGINEERING_ENABLED, reason="AI feature disabled"
)


def test_queued_ai_snapshot_matches_new_classification():
    payload = _payload()
    payload['classifications'] = [
        {
            'direction_id': 'ai_engineering',
            'specialization_id': 'ai_engineer',
            'role_id': 'ai_engineer',
            'confidence': 95,
        }
    ]
    profile = {
        'profile_id': 'old',
        'telegram_user_id': 1,
        'name': 'AI',
        'direction_id': 'data_ai',
        'specialization_id': 'ai_engineer',
        'role_id': 'ai_engineer',
        'preferences': {'profile_contract': 'catalog-v3'},
        'is_active': True,
        'version': 1,
    }
    result = adapt_universal(_validate(payload), profile, source_text='AI engineer')
    assert result.is_track_match
    assert profile['direction_id'] == 'data_ai'


def test_old_search_remains_accessible_only_until_profile_edit(tmp_path, monkeypatch):
    store, _, _, searches, api, ui = search_setup(tmp_path, monkeypatch)
    profile = store.create_profile(
        1,
        name='AI',
        direction_id='ai_engineering',
        specialization_id='ai_engineer',
        role_id='ai_engineer',
        preferences={
            'profile_contract': 'catalog-v3',
            'premium_template_id': 'role:ai_engineer',
        },
    )
    with store._connect() as db:
        db.execute(
            "UPDATE candidate_profiles SET direction_id='data_ai' WHERE profile_id=?",
            (profile.profile_id,),
        )
        row = db.execute(
            'SELECT snapshot_json FROM candidate_profile_versions WHERE profile_id=? AND version=?',
            (profile.profile_id, profile.version),
        ).fetchone()
        snapshot = json.loads(row['snapshot_json'])
        snapshot['direction_id'] = 'data_ai'
        db.execute(
            'UPDATE candidate_profile_versions SET snapshot_json=? WHERE profile_id=? AND version=?',
            (json.dumps(snapshot), profile.profile_id, profile.version),
        )
        db.execute('PRAGMA user_version=5')
    old = store.get_profile(1, profile.profile_id)
    asyncio.run(ui.preview(1, old))
    start = latest_button(api, 'Запустить поиск').split(':')
    assert asyncio.run(ui.callback(1, start))
    run = searches.list_runs()[0]
    assert run['profile_snapshot']['direction_id'] == 'data_ai'
    migrated_store = CandidateStore(store.path)
    ui.candidates = migrated_store
    migrated = migrated_store.get_profile(1, profile.profile_id)
    assert migrated.version == old.version + 1
    assert asyncio.run(ui.callback(1, ['cs', 'results', start[2], '0']))
    migrated_store.update_profile(1, profile.profile_id, name='Changed')
    assert not asyncio.run(ui.callback(1, ['cs', 'results', start[2], '0']))


def test_recovered_premium_run_uses_old_ai_snapshot(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from tests.test_premium_search import channel, message, setup
    from tg_vacancy_bot.llm import universal
    from tg_vacancy_bot.premium_search.service import normalize_result

    monkeypatch.setenv('PREMIUM_GLOBAL_SEARCH_ENABLED', 'true')
    monkeypatch.setenv('CANDIDATE_CATALOG_SEARCH_ENABLED', 'true')
    monkeypatch.setenv('CANDIDATE_BOT_ALLOWED_USER_IDS', '1')
    service, store, _, client, _, _ = setup(tmp_path)
    snapshot = {
        'profile_id': 'old',
        'telegram_user_id': 1,
        'name': 'AI',
        'direction_id': 'data_ai',
        'specialization_id': 'ai_engineer',
        'role_id': 'ai_engineer',
        'preferences': {'profile_contract': 'catalog-v3'},
        'is_active': True,
        'version': 1,
    }
    run = store.create_run(
        query='AI engineer',
        track='catalog',
        owner='candidate:1',
        profile_snapshot=snapshot,
    )
    run_id = run['search_run_id']
    store.claim_next_run()
    item = normalize_result(message(text='Hiring AI engineer'), channel(), 7, 'catalog')
    store.retain_search(run_id, [item])
    store.update_run(run_id, phase='analyzing')
    store.recover()
    payload = _payload()
    payload['classifications'] = [
        {
            'direction_id': 'ai_engineering',
            'specialization_id': 'ai_engineer',
            'role_id': 'ai_engineer',
            'confidence': 95,
        }
    ]
    analyze = AsyncMock(return_value=_validate(payload))
    monkeypatch.setattr(universal, 'analyze_universal_text', analyze)
    service._save = AsyncMock()
    asyncio.run(service.tick())
    assert store.get_run(run_id)['status'] == 'completed'
    assert store.list_results(run_id, status='accepted')['total'] == 1
    assert not client.calls
    assert analyze.await_count == service._save.await_count == 1
    assert store.get_run(run_id)['profile_snapshot']['direction_id'] == 'data_ai'
