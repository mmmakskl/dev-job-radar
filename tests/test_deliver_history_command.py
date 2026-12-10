import asyncio
from contextlib import contextmanager
from types import SimpleNamespace

from scripts import deliver_history
from tg_vacancy_bot.telegram.delivery_gate import hold_generation, set_delivery_hold


def test_reconciliation_cannot_release_hold_with_incomplete_recovery(
    tmp_path, monkeypatch
):
    hold = tmp_path / 'candidate-delivery.hold'
    set_delivery_hold(hold)
    marker = tmp_path / 'admin' / 'live-backfill-required'
    marker.parent.mkdir()
    marker.touch()
    monkeypatch.setattr(deliver_history.config, 'DATA_DIR', str(tmp_path))

    class Store:
        @contextmanager
        def connect(self):
            yield SimpleNamespace(
                execute=lambda *args: SimpleNamespace(fetchone=lambda: [0])
            )

    class Worker:
        def __init__(self, *args, **kwargs):
            self.store = Store()

        async def deliver_history(self, **kwargs):
            return {'unknown': 0, 'rejected': 0}

    monkeypatch.setattr(deliver_history, 'TelegramBotApi', lambda *args: None)
    monkeypatch.setattr(deliver_history, 'VacancyRegistry', lambda *args: None)
    monkeypatch.setattr(deliver_history, 'PersonalDeliveryStore', lambda *args: None)
    monkeypatch.setattr(deliver_history, 'CandidateDeliveryWorker', Worker)
    asyncio.run(deliver_history.reconcile(hold, hold_generation(hold), True))
    assert hold.exists()


def test_reconciliation_cannot_release_hold_after_rejection(tmp_path, monkeypatch):
    hold = tmp_path / 'candidate-delivery.hold'
    set_delivery_hold(hold)
    monkeypatch.setattr(deliver_history.config, 'DATA_DIR', str(tmp_path))

    class Store:
        @contextmanager
        def connect(self):
            yield SimpleNamespace(
                execute=lambda *args: SimpleNamespace(fetchone=lambda: [0])
            )

    class Worker:
        def __init__(self, *args, **kwargs):
            self.store = Store()

        async def deliver_history(self, **kwargs):
            return {'unknown': 0, 'rejected': 1}

    monkeypatch.setattr(deliver_history, 'TelegramBotApi', lambda *args: None)
    monkeypatch.setattr(deliver_history, 'VacancyRegistry', lambda *args: None)
    monkeypatch.setattr(deliver_history, 'PersonalDeliveryStore', lambda *args: None)
    monkeypatch.setattr(deliver_history, 'CandidateDeliveryWorker', Worker)
    asyncio.run(deliver_history.reconcile(hold, hold_generation(hold), True))
    assert hold.exists()
