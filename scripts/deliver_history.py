#!/usr/bin/env python3
"""Deliver confirmed backfill matches while normal personal delivery is held."""

import argparse
import asyncio
from pathlib import Path

from tg_vacancy_bot import config
from tg_vacancy_bot.registry import VacancyRegistry
from tg_vacancy_bot.telegram.bot_api import TelegramBotApi
from tg_vacancy_bot.telegram.delivery_gate import (
    RecoveryInProgress,
    hold_generation,
    recovery_session,
    release_delivery_hold,
)
from tg_vacancy_bot.telegram.candidate_delivery_worker import (
    CandidateDeliveryWorker,
    PersonalDeliveryStore,
)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        '--release',
        action='store_true',
        help='Resume normal delivery after reconciliation',
    )
    args = parser.parse_args()
    hold = Path(config.DATA_DIR) / 'candidate-delivery.hold'
    try:
        with recovery_session(hold, exclusive=True):
            generation = hold_generation(hold)
            if generation is None:
                parser.error('Run history with --hold-delivery first')
            await reconcile(hold, generation, args.release)
    except RecoveryInProgress:
        parser.error('Recovery or another reconciliation is running')


async def reconcile(hold: Path, generation: str, release: bool) -> None:
    incomplete = Path(config.DATA_DIR) / 'admin' / 'live-backfill-required'
    if incomplete.exists():
        print('Delivery remains held: recovery is incomplete')
        return
    api = TelegramBotApi(config.CANDIDATE_BOT_TOKEN)
    registry = VacancyRegistry(config.CANDIDATE_BOT_DB_PATH)
    worker = CandidateDeliveryWorker(
        api,
        registry,
        PersonalDeliveryStore(config.CANDIDATE_BOT_DB_PATH),
        allowed_user_ids=config.CANDIDATE_BOT_ALLOWED_USER_IDS,
        enabled=True,
        hold_path=str(hold),
    )
    counts = await worker.deliver_history(hold_generation=generation)
    print(counts)
    if release and incomplete.exists():
        print('Delivery remains held: recovery is incomplete')
    elif release and counts.get('rejected', 0):
        print('Delivery remains held: Telegram rejected a delivery')
    elif release and counts['unknown'] == 0:
        with worker.store.connect() as connection:
            unresolved = connection.execute(
                "SELECT COUNT(*) FROM candidate_personal_deliveries WHERE state IN ('sending','unknown')"
            ).fetchone()[0]
        if unresolved:
            print(
                f'Delivery remains held: {unresolved} uncertain sends require reconciliation'
            )
        elif not await asyncio.to_thread(
            release_delivery_hold, hold, generation, blocked_path=incomplete
        ):
            print('Delivery remains held: hold changed during reconciliation')


if __name__ == '__main__':
    asyncio.run(main())
