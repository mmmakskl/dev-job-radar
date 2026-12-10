"""The login throttles use Uvicorn's trusted proxy boundary."""

import ipaddress
import re
from pathlib import Path

from fastapi.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from tg_vacancy_bot.admin.api import create_app

COMPOSE = Path(__file__).resolve().parents[1] / 'compose.yaml'
CADDYFILE = Path(__file__).resolve().parents[1] / 'deploy/caddy/Caddyfile'
PROXY_IP = '172.30.42.2'


def _trusted_proxy() -> str:
    match = re.search(
        r'--forwarded-allow-ips(?:=|"\s*,\s*")([0-9.]+)', COMPOSE.read_text()
    )
    return match.group(1) if match else '127.0.0.1'


def _admin(tmp_path, monkeypatch, source: str) -> TestClient:
    monkeypatch.setenv('ADMIN_PASSWORD', 'correct')
    monkeypatch.setenv('ADMIN_SESSION_SECRET', 'test-secret')
    app = ProxyHeadersMiddleware(
        create_app(str(tmp_path)), trusted_hosts=_trusted_proxy()
    )
    return TestClient(app, client=(source, 12345))


def test_caddy_clients_have_separate_admin_login_budgets(tmp_path, monkeypatch):
    client = _admin(tmp_path, monkeypatch, PROXY_IP)
    for _ in range(5):
        assert (
            client.post(
                '/api/v1/auth/login',
                headers={'X-Forwarded-For': '198.51.100.10'},
                json={'password': 'wrong'},
            ).status_code
            == 401
        )
    assert (
        client.post(
            '/api/v1/auth/login',
            headers={'X-Forwarded-For': '198.51.100.10'},
            json={'password': 'wrong'},
        ).status_code
        == 429
    )
    assert (
        client.post(
            '/api/v1/auth/login',
            headers={'X-Forwarded-For': '198.51.100.11'},
            json={'password': 'wrong'},
        ).status_code
        == 401
    )


def test_direct_local_client_cannot_spoof_admin_budget_with_forwarded_for(
    tmp_path, monkeypatch
):
    client = _admin(tmp_path, monkeypatch, '127.0.0.1')
    for index in range(5):
        assert (
            client.post(
                '/api/v1/auth/login',
                headers={'X-Forwarded-For': f'198.51.100.{index}'},
                json={'password': 'wrong'},
            ).status_code
            == 401
        )
    assert (
        client.post(
            '/api/v1/auth/login',
            headers={'X-Forwarded-For': '198.51.100.99'},
            json={'password': 'wrong'},
        ).status_code
        == 429
    )


def test_caddy_clients_have_separate_candidate_code_budgets(tmp_path, monkeypatch):
    monkeypatch.setenv('CANDIDATE_BOT_TOKEN', '123456:test-token')
    monkeypatch.setenv('CANDIDATE_BOT_ALLOWED_USER_IDS', '1')
    monkeypatch.setenv('CANDIDATE_BOT_DB_PATH', str(tmp_path / 'candidate.sqlite3'))
    client = _admin(tmp_path, monkeypatch, PROXY_IP)
    endpoint = '/api/v1/candidate/auth/code'
    body = {'code': '0000000000'}
    for _ in range(20):
        assert (
            client.post(
                endpoint, headers={'X-Forwarded-For': '198.51.100.10'}, json=body
            ).status_code
            == 401
        )
    assert (
        client.post(
            endpoint, headers={'X-Forwarded-For': '198.51.100.10'}, json=body
        ).status_code
        == 429
    )
    assert (
        client.post(
            endpoint, headers={'X-Forwarded-For': '198.51.100.11'}, json=body
        ).status_code
        == 401
    )


def test_proxy_configuration_uses_exact_caddy_peer_and_overwrites_client_header():
    compose = COMPOSE.read_text()
    caddy = CADDYFILE.read_text()
    assert f'--forwarded-allow-ips={PROXY_IP}' in compose
    assert f'ipv4_address: {PROXY_IP}' in compose
    assert 'reverse_proxy admin-proxy-internal:8080' in caddy
    assert 'header_up X-Forwarded-For {remote_host}' in caddy


def test_admin_and_proxy_reserve_distinct_addresses_on_internal_network():
    compose = COMPOSE.read_text()
    admin = compose.split('\n  admin:', 1)[1].split('\n  proxy:', 1)[0]
    proxy = compose.split('\n  proxy:', 1)[1].split('\n  candidate-bot:', 1)[0]
    subnet = ipaddress.ip_network(re.search(r'subnet: ([0-9./]+)', compose).group(1))
    admin_ip = ipaddress.ip_address(
        re.search(r'ipv4_address: ([0-9.]+)', admin).group(1)
    )
    proxy_ip = ipaddress.ip_address(
        re.search(r'ipv4_address: ([0-9.]+)', proxy).group(1)
    )
    assert admin_ip in subnet and proxy_ip in subnet
    assert admin_ip != proxy_ip
    assert str(proxy_ip) == _trusted_proxy()
