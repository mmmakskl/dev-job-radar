from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier
from time import sleep

from fastapi.testclient import TestClient

from tg_vacancy_bot.admin import api as admin_api

from tg_vacancy_bot.admin.api import create_app
from tg_vacancy_bot.admin.control import claim_action, finish_action
from tg_vacancy_bot.admin.settings import SettingsStore
from tg_vacancy_bot.admin.telemetry import TelemetryStore


def _client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setenv('ADMIN_PASSWORD', 'test-password')
    monkeypatch.setenv('ADMIN_SESSION_SECRET', 'session-secret-for-tests')
    monkeypatch.setenv('ADMIN_COOKIE_SECURE', 'false')
    monkeypatch.setenv('TARGET_CHANNELS', '-100111,@public_jobs')

    return TestClient(create_app(str(tmp_path)))


def _login(client: TestClient) -> str:
    response = client.post('/api/v1/auth/login', json={'password': 'test-password'})
    assert response.status_code == 200
    return client.cookies.get('admin_csrf', '')


def test_api_requires_authentication(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    assert client.get('/api/v1/settings').status_code == 401
    assert client.get('/healthz').json()['status'] == 'ok'


def test_auth_status_requires_non_empty_credentials_only(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv('ADMIN_PASSWORD', 'short')
    monkeypatch.setenv('ADMIN_SESSION_SECRET', 'x')
    client = TestClient(create_app(str(tmp_path)))

    assert client.get('/api/v1/auth/status').json()['configured'] is True
    assert (
        client.post('/api/v1/auth/login', json={'password': 'short'}).status_code == 200
    )

    monkeypatch.delenv('ADMIN_PASSWORD')
    assert client.get('/api/v1/auth/status').json()['configured'] is False

    monkeypatch.setenv('ADMIN_PASSWORD', 'short')
    monkeypatch.delenv('ADMIN_SESSION_SECRET')
    assert client.get('/api/v1/auth/status').json()['configured'] is False


def test_request_diagnostics_log_bounded_route_and_memory_only(
    tmp_path, monkeypatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    measurements = iter((51_200, 64_000))
    records: list[str] = []

    monkeypatch.setattr(admin_api, '_process_rss_kib', lambda: next(measurements))
    monkeypatch.setattr(
        admin_api._REQUEST_LOGGER,
        'info',
        lambda message, *args: records.append(message % args),
    )

    response = client.get(
        '/api/v1/candidate/vacancies/private-vacancy-id/text?cursor=private-cursor'
    )

    assert response.status_code == 401
    assert len(records) == 2
    assert all('candidate/vacancies' in record for record in records)
    assert all('rss_' in record for record in records)
    assert all('private-vacancy-id' not in record for record in records)
    assert all('private-cursor' not in record for record in records)


def test_login_csrf_and_redacted_channels(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    csrf = _login(client)
    settings = client.get('/api/v1/settings').json()

    assert settings['telegram']['channels'][0]['label'].startswith('Приватный')
    assert '-100111' not in str(settings)
    forbidden = client.put('/api/v1/settings', json={'filters': {'keywords': ['go']}})
    assert forbidden.status_code == 403
    saved = client.put(
        '/api/v1/settings',
        headers={'X-CSRF-Token': csrf},
        json={
            'revision': settings['revision'],
            'filters': {'keywords': ['go', 'golang'], 'exclude_keywords': ['резюме']},
        },
    )
    assert saved.status_code == 200
    assert saved.json()['filters']['exclude_keywords'] == ['резюме']

    stale = client.put(
        '/api/v1/settings',
        headers={'X-CSRF-Token': csrf},
        json={'revision': settings['revision'], 'filters': {'keywords': ['rust']}},
    )
    assert stale.status_code == 409


def test_login_throttle_and_host_validation(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    for _ in range(5):
        assert (
            client.post('/api/v1/auth/login', json={'password': 'wrong'}).status_code
            == 401
        )
    throttled = client.post('/api/v1/auth/login', json={'password': 'wrong'})
    assert throttled.status_code == 429
    assert throttled.headers['Retry-After'] == '900'
    assert (
        client.get('/healthz', headers={'Host': 'attacker.example'}).status_code == 400
    )


def test_simultaneous_guesses_reserve_only_five_attempts(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    barrier = Barrier(8)
    original_compare = admin_api.hmac.compare_digest

    def slow_compare(left, right):
        if left == 'wrong' and right == 'test-password':
            sleep(0.05)
        return original_compare(left, right)

    monkeypatch.setattr(admin_api.hmac, 'compare_digest', slow_compare)

    def guess(_):
        barrier.wait(timeout=5)
        return client.post('/api/v1/auth/login', json={'password': 'wrong'}).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(guess, range(8)))
    assert sorted(statuses) == [401] * 5 + [429] * 3


def test_login_limit_is_shared_across_app_instances(tmp_path, monkeypatch) -> None:
    first = _client(tmp_path, monkeypatch)
    second = TestClient(create_app(str(tmp_path)))
    for index in range(5):
        client = first if index % 2 else second
        assert (
            client.post('/api/v1/auth/login', json={'password': 'wrong'}).status_code
            == 401
        )
    assert (
        first.post('/api/v1/auth/login', json={'password': 'test-password'}).status_code
        == 429
    )


def test_logout_revokes_copied_cookie_across_app_instances(
    tmp_path, monkeypatch
) -> None:
    first = _client(tmp_path, monkeypatch)
    csrf = _login(first)
    copied = TestClient(create_app(str(tmp_path)))
    copied.cookies.set('admin_session', first.cookies['admin_session'])
    copied.cookies.set('admin_csrf', csrf)
    assert copied.get('/api/v1/auth/status').json()['authenticated'] is True
    assert (
        first.post('/api/v1/auth/logout', headers={'X-CSRF-Token': csrf}).status_code
        == 200
    )
    assert copied.get('/api/v1/auth/status').json()['authenticated'] is False
    assert copied.get('/api/v1/settings').status_code == 401


def test_legacy_signed_cookie_is_rejected_after_session_migration(
    tmp_path, monkeypatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    payload = admin_api._b64(json.dumps({'exp': 4_000_000_000, 'csrf': 'old'}).encode())
    client.cookies.set(
        'admin_session',
        f'{payload}.{admin_api._sign(payload, "session-secret-for-tests")}',
    )
    assert client.get('/api/v1/auth/status').json()['authenticated'] is False
    assert client.get('/api/v1/settings').status_code == 401


def test_password_change_revokes_all_existing_sessions(tmp_path, monkeypatch) -> None:
    first = _client(tmp_path, monkeypatch)
    _login(first)
    second = TestClient(create_app(str(tmp_path)))
    _login(second)
    monkeypatch.setenv('ADMIN_PASSWORD', 'new-password')
    assert first.get('/api/v1/auth/status').json()['authenticated'] is False
    assert second.get('/api/v1/settings').status_code == 401
    assert (
        second.post('/api/v1/auth/login', json={'password': 'new-password'}).status_code
        == 200
    )
    monkeypatch.setenv('ADMIN_PASSWORD', 'test-password')
    assert second.get('/api/v1/auth/status').json()['authenticated'] is False


def test_session_expires_at_exact_ttl_boundary(tmp_path, monkeypatch) -> None:
    clock = [1_000_000.0]
    monkeypatch.setattr(admin_api.time, 'time', lambda: clock[0])
    client = _client(tmp_path, monkeypatch)
    _login(client)
    clock[0] += admin_api.SESSION_MAX_AGE - 0.01
    assert client.get('/api/v1/auth/status').json()['authenticated'] is True
    clock[0] += 0.01
    assert client.get('/api/v1/auth/status').json()['authenticated'] is False


def test_login_limit_reopens_at_exact_window_boundary(tmp_path, monkeypatch) -> None:
    clock = [1_000_000.0]
    monkeypatch.setattr(admin_api.time, 'time', lambda: clock[0])
    monkeypatch.setattr(admin_api.time, 'monotonic', lambda: clock[0])
    client = _client(tmp_path, monkeypatch)
    for _ in range(5):
        assert (
            client.post('/api/v1/auth/login', json={'password': 'wrong'}).status_code
            == 401
        )
    assert (
        client.post(
            '/api/v1/auth/login', json={'password': 'test-password'}
        ).status_code
        == 429
    )
    clock[0] += 900
    assert (
        client.post(
            '/api/v1/auth/login', json={'password': 'test-password'}
        ).status_code
        == 200
    )


def test_dangerous_action_requires_confirmation(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    csrf = _login(client)
    assert (
        client.post(
            '/api/v1/actions',
            headers={'X-CSRF-Token': csrf},
            json={'action': 'restart'},
        ).status_code
        == 400
    )
    response = client.post(
        '/api/v1/actions',
        headers={'X-CSRF-Token': csrf},
        json={'action': 'restart', 'confirmed': True},
    )
    assert response.status_code == 202


def test_metrics_errors_logs_prompt_and_sources_api(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    csrf = _login(client)
    telemetry = TelemetryStore(str(tmp_path))
    telemetry.record_metric('post_processed')
    telemetry.record_metric('vacancy_saved')
    telemetry.record_log('ERROR', 'llm', 'token=must-not-leak')
    error = telemetry.record_error('llm', 'LLM временно недоступен')

    assert client.get('/api/v1/metrics/today').json()['counts']['posts_processed'] == 1
    assert client.get('/api/v1/dashboard').json()['latest_export_at'] is not None
    logs = client.get('/api/v1/logs?level=ERROR&period=all').json()
    assert 'must-not-leak' not in str(logs)
    errors = client.get('/api/v1/errors').json()
    assert errors[0]['id'] == error['id']
    assert (
        client.post(
            f'/api/v1/errors/{error["id"]}/resolve',
            headers={'X-CSRF-Token': csrf},
            json={'confirmed': True},
        ).status_code
        == 200
    )
    prompt = client.get('/api/v1/prompt').json()
    assert prompt['is_custom'] is False
    assert (
        client.put(
            '/api/v1/prompt',
            headers={'X-CSRF-Token': csrf},
            json={
                'instructions': 'Определи только вакансии Go и не возвращай резюме кандидатов.'
            },
        ).status_code
        == 200
    )
    assert (
        client.put(
            '/api/v1/prompt',
            headers={'X-CSRF-Token': csrf},
            json={'instructions': 'api_key=do-not-accept-this-secret-value'},
        ).status_code
        == 422
    )
    assert (
        client.post(
            '/api/v1/prompt/reset',
            headers={'X-CSRF-Token': csrf},
            json={'confirmed': False},
        ).status_code
        == 400
    )

    added_response = client.post(
        '/api/v1/sources',
        headers={'X-CSRF-Token': csrf},
        json={'identifier': 'https://t.me/go_jobs'},
    )
    assert added_response.status_code == 202
    added = added_response.json()
    token = added['item']['token']
    assert added['item']['identifier'] == '@go_jobs'
    assert added['item']['verification_status'] == 'unverified'
    assert added['item']['enabled'] is False
    assert (
        client.post(
            f'/api/v1/sources/{token}/verify',
            headers={'X-CSRF-Token': csrf},
        ).status_code
        == 202
    )
    assert (
        client.post(
            '/api/v1/sources',
            headers={'X-CSRF-Token': csrf},
            json={'identifier': '@go_jobs'},
        ).status_code
        == 409
    )
    assert (
        client.patch(
            f'/api/v1/sources/{token}',
            headers={'X-CSRF-Token': csrf},
            json={'enabled': False},
        ).json()['item']['enabled']
        is False
    )
    assert (
        client.request(
            'DELETE',
            f'/api/v1/sources/{token}',
            headers={'X-CSRF-Token': csrf},
            json={'confirmed': True},
        ).status_code
        == 200
    )


def test_source_verification_is_queued_for_bot_owned_session(
    tmp_path, monkeypatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    csrf = _login(client)

    response = client.post(
        '/api/v1/sources',
        headers={'X-CSRF-Token': csrf},
        json={'identifier': '@missing_source'},
    )

    assert response.status_code == 202
    action = claim_action(str(tmp_path))
    assert action['action'] == 'verify_source'
    assert action['target_id'] == response.json()['item']['token']


def test_source_verification_marks_managed_source_invalid(
    tmp_path, monkeypatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    csrf = _login(client)
    added = client.post(
        '/api/v1/sources',
        headers={'X-CSRF-Token': csrf},
        json={'identifier': '@go_jobs'},
    ).json()

    action = claim_action(str(tmp_path))
    SettingsStore(str(tmp_path)).mark_source_invalid(added['item']['token'])
    finish_action(
        action['id'],
        succeeded=False,
        data_dir=str(tmp_path),
        error='Проверка Telegram не выполнена',
        counts={'failed': 1},
    )
    items = client.get('/api/v1/sources').json()['items']
    source = next(item for item in items if item['token'] == added['item']['token'])
    assert source['verification_status'] == 'invalid'


def test_groups_api_lists_safe_metadata_and_unlinks(tmp_path, monkeypatch) -> None:
    from datetime import datetime, timezone

    from tg_vacancy_bot.llm.schemas import validate_analysis_result
    from tg_vacancy_bot.storage.vacancy_groups import VacancyGroupStore
    from tests.test_llm_schemas import valid_payload

    group_store = VacancyGroupStore(str(tmp_path / 'vacancy_groups.sqlite3'), 14)
    first = group_store.register_publication(
        vacancy_id='jobs_1',
        post_link='https://t.me/jobs/1',
        channel_name='jobs',
        data=validate_analysis_result(valid_payload()),
        published_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
        text_hash='one',
    )
    group_store.register_publication(
        vacancy_id='jobs_2',
        post_link='https://t.me/other/2',
        channel_name='other',
        data=validate_analysis_result(valid_payload()),
        published_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
        text_hash='two',
    )
    client = _client(tmp_path, monkeypatch)
    csrf = _login(client)

    listing = client.get('/api/v1/vacancy-groups').json()
    assert listing['items'][0]['publication_count'] == 2
    detail = client.get(f'/api/v1/vacancy-groups/{first.group_id}').json()
    assert 'raw_text' not in str(detail)
    response = client.post(
        f'/api/v1/vacancy-groups/{first.group_id}/publications/jobs_2/unlink',
        headers={'X-CSRF-Token': csrf},
        json={'confirmed': True},
    )
    assert response.json() == {'ok': True}
