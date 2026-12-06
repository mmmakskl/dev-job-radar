"""Activation survives restart with the environment flag turned off."""

import os
import subprocess
import sys


def test_sticky_rollout_across_process_restarts(tmp_path):
    path = tmp_path / 'candidate.sqlite3'
    script = '''
import os, sqlite3
from tg_vacancy_bot.candidate_catalog import AI_ENGINEERING_ENABLED
from tg_vacancy_bot.llm.universal import PROMPT_VERSION
from tg_vacancy_bot.telegram.candidate_store import CandidateStore
path = os.environ['CANDIDATE_BOT_DB_PATH']
phase = os.environ['TEST_PHASE']
store = CandidateStore(path)
if phase == 'before':
    assert not AI_ENGINEERING_ENABLED
    assert PROMPT_VERSION == 'catalog-classifier.v7'
    store.create_profile(1, name='AI', direction_id='data_ai', specialization_id='ai_engineer', role_id='ai_engineer', preferences={'profile_contract':'catalog-v3'})
    with sqlite3.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 5
elif phase == 'enable':
    assert AI_ENGINEERING_ENABLED and PROMPT_VERSION == 'catalog-classifier.v8'
    assert store.list_profiles(1)[0].direction_id == 'ai_engineering'
    store.create_profile(2, name='Applied', direction_id='ai_engineering', specialization_id='applied_ai_engineer', role_id='applied_ai_engineer', preferences={'profile_contract':'catalog-v3'})
else:
    assert AI_ENGINEERING_ENABLED and PROMPT_VERSION == 'catalog-classifier.v8'
    assert store.list_profiles(2)[0].role_id == 'applied_ai_engineer'
    from tg_vacancy_bot.llm.universal import _validate
    from tg_vacancy_bot.llm.schemas import EXPECTED_FIELDS
    from tg_vacancy_bot.registry import VacancyRegistry
    analysis={key:None for key in EXPECTED_FIELDS}
    analysis.update(is_match=True,primary_roles=[],specializations=[],required_stack=[],preferred_stack=[])
    result=_validate(dict(schema_version='vacancy-analysis.v1',prompt_version=PROMPT_VERSION,is_vacancy=True,classifications=[dict(direction_id='ai_engineering',specialization_id='applied_ai_engineer',role_id='applied_ai_engineer',confidence=95)],analysis=analysis,confidence=95,reason_code='vacancy_match',needs_review=False))
    registry=VacancyRegistry(path)
    registry.ingest(vacancy_id='v1',post_link='https://t.me/jobs/1',raw_text='Hiring Applied AI Engineer',decision=result)
    assert len(registry.list_personal_matches(2)) == 1
'''
    for phase, flag in [('before', 'false'), ('enable', 'true'), ('after', 'false')]:
        env = {
            **os.environ,
            'CANDIDATE_BOT_DB_PATH': str(path),
            'AI_ENGINEERING_ENABLED': flag,
            'TEST_PHASE': phase,
        }
        subprocess.run([sys.executable, '-c', script], env=env, check=True, timeout=20)
