"""Acceptance checks for AI role isolation and upgraded candidate profiles."""

import json
import sqlite3
from types import SimpleNamespace

import pytest

from tg_vacancy_bot.candidate_catalog import PROFILE_CONTRACT, role_path
from tg_vacancy_bot.llm.universal import UniversalDecision
from tg_vacancy_bot.premium_search.templates import (
    list_templates,
    profile_search_queries,
)
from tg_vacancy_bot.profile_matcher import match_profile
from tg_vacancy_bot.telegram.candidate_store import CandidateProfile, CandidateStore


from tg_vacancy_bot.candidate_catalog import AI_ENGINEERING_ENABLED

pytestmark = pytest.mark.skipif(
    not AI_ENGINEERING_ENABLED, reason="AI feature disabled"
)


@pytest.mark.parametrize(
    ('role_id', 'direction'),
    [
        ('ai_engineer', 'ai_engineering'),
        ('applied_ai_engineer', 'ai_engineering'),
        ('ml_engineer', 'data_ai'),
        ('data_scientist', 'data_ai'),
        ('mlops_engineer', 'data_ai'),
    ],
)
def test_roles_have_distinct_public_paths(role_id, direction):
    assert role_path(role_id)[0] == direction


def candidate(role):
    direction, specialization, role = role_path(role)
    return CandidateProfile(
        profile_id=role,
        telegram_user_id=1,
        name=role,
        direction_id=direction,
        specialization_id=specialization,
        role_id=role,
        preferences={'profile_contract': PROFILE_CONTRACT},
        is_active=True,
        version=1,
    )


def vacancy(*roles):
    return UniversalDecision(
        is_vacancy=True,
        classifications=tuple(
            dict(zip(('direction_id', 'specialization_id', 'role_id'), role_path(role)))
            | {'confidence': 99}
            for role in roles
        ),
        analysis=SimpleNamespace(
            required_stack=[],
            work_format='',
            vacancy_language='',
            hiring_geography='',
            country='',
            city='',
        ),
        confidence=99,
        reason_code='vacancy_match',
        needs_review=False,
    )


def test_role_overlap_requires_independent_classification():
    ai = candidate('ai_engineer')
    applied = candidate('applied_ai_engineer')
    ml = candidate('ml_engineer')
    one_role = vacancy('ai_engineer')
    assert match_profile(one_role, ai).status == 'match'
    assert match_profile(one_role, applied).status == 'no_match'
    assert match_profile(one_role, ml).status == 'no_match'
    both = vacancy('ai_engineer', 'applied_ai_engineer')
    assert match_profile(both, ai).status == 'match'
    assert match_profile(both, applied).status == 'match'
    assert match_profile(both, ml).status == 'no_match'


@pytest.mark.parametrize(
    'role', ['ai_engineer', 'applied_ai_engineer', 'mlops_engineer']
)
def test_role_specific_premium_queries_are_bounded_and_preserve_custom_query(role):
    profile = candidate(role)
    templates = list_templates(profile)
    assert templates and templates[0].id == f'role:{role}'
    queries = profile_search_queries(profile, templates[0].main)
    assert 1 <= len(queries) <= 3
    assert len({query.casefold() for query in queries}) == len(queries)
    custom = 'custom search phrase for recruiting'
    assert profile_search_queries(profile, custom)[0] == custom


def test_existing_ai_profile_is_migrated_without_losing_state(tmp_path):
    path = tmp_path / 'candidates.sqlite3'
    CandidateStore(str(path))
    preferences = {
        'profile_contract': PROFILE_CONTRACT,
        'delivery_mode': 'hourly',
        'required_skills': ['RAG'],
        'excluded_skills': ['intern'],
    }
    historical = {
        'name': 'My AI',
        'direction_id': 'data_ai',
        'specialization_id': 'ai_engineer',
        'role_id': 'ai_engineer',
        'preferences': preferences,
        'is_active': True,
    }
    with sqlite3.connect(path) as db:
        db.execute(
            'INSERT INTO candidate_profiles VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (
                'legacy-ai',
                1,
                'My AI',
                'data_ai',
                'ai_engineer',
                'ai_engineer',
                json.dumps(preferences),
                1,
                3,
                '2026-01-01',
                '2026-01-01',
            ),
        )
        db.execute('PRAGMA user_version = 5')
        db.execute(
            'INSERT INTO candidate_profile_versions VALUES (?, ?, ?, ?)',
            ('legacy-ai', 3, json.dumps(historical), '2026-01-01'),
        )
    store = CandidateStore(str(path))
    current = store.get_profile(1, 'legacy-ai')
    assert current.direction_id == 'ai_engineering'
    assert current.role_id == 'ai_engineer'
    assert current.is_active and current.preferences == preferences
    assert any(
        v['snapshot']['direction_id'] == 'data_ai'
        for v in store.get_profile_versions(1, 'legacy-ai')
    )
    repeated = CandidateStore(str(path)).get_profile(1, 'legacy-ai')
    assert repeated == current
