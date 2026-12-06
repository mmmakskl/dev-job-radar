from tg_vacancy_bot.telegram.candidate_bot import CandidateBot, _technology_label


def test_ai_role_skill_hints_are_distinct_and_optional():
    applied = CandidateBot._required_skills_hint(
        {'role_id': 'applied_ai_engineer', 'preferences': {}}
    )
    ai = CandidateBot._required_skills_hint(
        {'role_id': 'ai_engineer', 'preferences': {}}
    )
    mlops = CandidateBot._required_skills_hint(
        {'role_id': 'mlops_engineer', 'preferences': {}}
    )
    assert 'RAG' in applied and 'agents' in applied
    assert 'LLM' in ai and 'evaluation' in ai
    assert 'MLflow' in mlops and 'Kubernetes' in mlops
    assert all('не добавит' in hint for hint in (applied, ai, mlops))


def test_ai_technology_labels_preserve_common_acronyms():
    assert _technology_label('llm') == 'LLM'
    assert _technology_label('rag') == 'RAG'
    assert _technology_label('mlflow') == 'MLflow'
