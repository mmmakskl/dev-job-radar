"""Offline release provenance checks for isolated GitHub runners."""

from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[1] / '.github/workflows/deploy.yml'
DOCKERFILE = Path(__file__).resolve().parents[1] / 'Dockerfile'


def test_deploy_uses_the_checked_image_without_rebuilding() -> None:
    workflow = WORKFLOW.read_text(encoding='utf-8')
    checks = workflow.split('\n  checks:', 1)[1].split('\n  deploy:', 1)[0]
    deploy = workflow.split('\n  deploy:', 1)[1]

    assert checks.index('Test bridge activation and rollback') < checks.index(
        'actions/upload-artifact@v4'
    )
    assert (
        'docker save -o release-image/dev-job-radar-bot.tar ' 'dev-job-radar-bot:latest'
    ) in checks
    assert 'sha256sum' in checks
    assert 'actions/download-artifact@v4' in deploy
    assert deploy.index('actions/download-artifact@v4') < deploy.index('docker load')
    assert 'sha256sum -c' in deploy
    assert 'docker build' not in deploy
    assert 'docker image inspect --format' in deploy
    assert 'expected_image_id' in deploy
    assert '[[ "${remote_image_id}" == "${EXPECTED_IMAGE_ID}" ]]' in deploy
    assert deploy.index('remote_image_id=') < deploy.index(
        'Running VPS deployment script'
    )
    assert 'SKIP_IMAGE_BUILD=1' in deploy
    assert 'verified-image-${{ github.sha }}' in checks
    assert 'verified-image-${{ github.sha }}' in deploy


def test_build_uses_resolved_base_image_digests() -> None:
    dockerfile = DOCKERFILE.read_text(encoding='utf-8')
    assert (
        'FROM node:22-bookworm-slim@sha256:'
        'bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070'
    ) in dockerfile
    assert (
        'FROM python:3.12-slim@sha256:'
        '5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016'
    ) in dockerfile
