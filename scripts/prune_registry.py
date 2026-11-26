"""Inspect or prune one conservative registry batch; apply requires backup."""

import argparse
import json
import os

from tg_vacancy_bot.registry_migration import backup_database
from tg_vacancy_bot.registry_retention import prune_registry


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidate-db', required=True)
    parser.add_argument('--batch-size', type=int, default=100)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--backup')
    parser.add_argument(
        '--workers-stopped',
        action='store_true',
        help='Confirm all writers and search workers are stopped',
    )
    args = parser.parse_args()
    if args.apply:
        if not args.backup:
            parser.error('--apply requires --backup')
        if not args.workers_stopped:
            parser.error('--apply requires all workers stopped and --workers-stopped')
        previous_umask = os.umask(0o077)
        try:
            backup_database(args.candidate_db, args.backup)
        finally:
            os.umask(previous_umask)
    print(
        json.dumps(
            prune_registry(
                args.candidate_db, dry_run=not args.apply, batch_size=args.batch_size
            )
        )
    )


if __name__ == '__main__':
    main()
