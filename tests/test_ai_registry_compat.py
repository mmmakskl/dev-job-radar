"""Registry read compatibility across the AI direction migration."""

import json
from dataclasses import replace

import pytest

from tests.test_universal_analysis import _payload
from tg_vacancy_bot.llm.universal import _validate
from tg_vacancy_bot.registry import VacancyRegistry


from tg_vacancy_bot.candidate_catalog import AI_ENGINEERING_ENABLED

pytestmark = pytest.mark.skipif(
    not AI_ENGINEERING_ENABLED, reason="AI feature disabled"
)


@pytest.mark.parametrize('version', ['catalog-classifier.v6', 'catalog-classifier.v7'])
def test_migrated_ai_feed_includes_historical_classification(tmp_path, version):
    db_path = str(tmp_path / 'candidate.sqlite3')
    registry = VacancyRegistry(db_path)
    store = registry.candidates
    profile = store.create_profile(
        1,
        name='AI',
        direction_id='ai_engineering',
        specialization_id='ai_engineer',
        role_id='ai_engineer',
        preferences={'profile_contract': 'catalog-v3'},
    )
    store.create_profile(
        2,
        name='Applied AI',
        direction_id='ai_engineering',
        specialization_id='applied_ai_engineer',
        role_id='applied_ai_engineer',
        preferences={'profile_contract': 'catalog-v3'},
    )
    payload = _payload()
    payload['classifications'] = [
        {
            'direction_id': 'ai_engineering',
            'specialization_id': 'ai_engineer',
            'role_id': 'ai_engineer',
            'confidence': 95,
        }
    ]
    old_decision = replace(
        _validate(payload),
        prompt_version=version,
        classifications=(
            {
                'direction_id': 'data_ai',
                'specialization_id': 'ai_engineer',
                'role_id': 'ai_engineer',
                'confidence': 95,
            },
        ),
    )
    registry.ingest(
        vacancy_id='jobs_1',
        post_link='https://t.me/jobs/1',
        raw_text='Hiring AI engineer',
        decision=old_decision,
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
    reopened = VacancyRegistry(db_path)
    assert (
        reopened.candidates.get_profile(1, profile.profile_id).direction_id
        == 'ai_engineering'
    )
    assert [item.vacancy_id for item in reopened.list_personal_matches(1)] == ['jobs_1']
    assert reopened.count_personal_matches(1) == 1
    assert reopened.list_personal_matches(2) == []
