#!/usr/bin/env python3
"""Inspect or reanalyse a bounded batch of recent AI/ML registry entries."""

import argparse
import asyncio
import hashlib
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tg_vacancy_bot import config
from tg_vacancy_bot.candidate_catalog import AI_ENGINEERING_ENABLED
from tg_vacancy_bot.llm.universal import PROMPT_VERSION, analyze_universal_text
from tg_vacancy_bot.registry import VacancyRegistry


def _ai_evidence(text: str) -> bool:
    return bool(
        re.search(
            r'(?<!\w)(?:ai|ml|llm|rag|mlops)(?!\w)|machine learning|'
            r'искусственн\w* интеллект|машинн\w* обучен',
            text.casefold(),
        )
    )


def _review_key(vacancy_id: str) -> str:
    return hashlib.sha256(vacancy_id.encode()).hexdigest()


def conflict_summary(path: str) -> list[dict]:
    """Expose stable hashes only; source text remains in private SQLite."""
    uri = Path(path).resolve().as_uri() + '?mode=ro'
    with sqlite3.connect(uri, uri=True) as conn:
        conn.row_factory = sqlite3.Row
        has_tables = conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('registry_deferred_reanalysis','registry_deferred_conflicts')"
        ).fetchone()[0]
        if has_tables != 2:
            return []
        rows = conn.execute(
            '''SELECT d.vacancy_id,d.raw_text FROM registry_deferred_reanalysis d
               WHERE EXISTS (SELECT 1 FROM registry_deferred_conflicts c WHERE c.vacancy_id=d.vacancy_id)
               ORDER BY d.vacancy_id'''
        ).fetchall()
        result = []
        for row in rows:
            choices = {_review_key(row['raw_text'])}
            choices.update(
                item['text_hash']
                for item in conn.execute(
                    'SELECT text_hash FROM registry_deferred_conflicts WHERE vacancy_id=?',
                    (row['vacancy_id'],),
                )
            )
            result.append(
                {
                    'review_key': _review_key(row['vacancy_id']),
                    'text_hashes': sorted(choices),
                }
            )
        return result


def resolve_conflict(path: str, review_key: str, text_hash: str) -> None:
    """Select explicitly reviewed text; keep the vacancy hidden until analysis."""
    uri = Path(path).resolve().as_uri() + '?mode=rw'
    with sqlite3.connect(uri, uri=True) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('BEGIN IMMEDIATE')
        rows = conn.execute('SELECT * FROM registry_deferred_reanalysis').fetchall()
        selected = [row for row in rows if _review_key(row['vacancy_id']) == review_key]
        if len(selected) != 1:
            raise ValueError('Unknown conflict review key')
        pending = selected[0]
        choices = conn.execute(
            'SELECT * FROM registry_deferred_conflicts WHERE vacancy_id=?',
            (pending['vacancy_id'],),
        ).fetchall()
        if not choices:
            raise ValueError('No conflict remains for review key')
        conn.execute('''CREATE TABLE IF NOT EXISTS registry_resolved_conflicts (
            vacancy_id TEXT NOT NULL, text_hash TEXT NOT NULL, post_link TEXT NOT NULL,
            published_at TEXT, source_type TEXT NOT NULL, external_id TEXT NOT NULL,
            channel_name TEXT NOT NULL, raw_text TEXT NOT NULL, updated_at TEXT NOT NULL,
            resolved_at TEXT NOT NULL
        )''')
        resolved_at = datetime.now(timezone.utc).isoformat()
        for row in [pending, *choices]:
            conn.execute(
                'INSERT INTO registry_resolved_conflicts VALUES (?,?,?,?,?,?,?,?,?,?)',
                (
                    row['vacancy_id'],
                    _review_key(row['raw_text']),
                    row['post_link'],
                    row['published_at'],
                    row['source_type'],
                    row['external_id'],
                    row['channel_name'],
                    row['raw_text'],
                    row['updated_at'],
                    resolved_at,
                ),
            )
        if _review_key(pending['raw_text']) != text_hash:
            matching = [row for row in choices if row['text_hash'] == text_hash]
            if len(matching) != 1:
                raise ValueError('Unknown reviewed text hash')
            choice = matching[0]
            conn.execute(
                '''UPDATE registry_deferred_reanalysis SET post_link=?,published_at=?,source_type=?,
                   external_id=?,channel_name=?,raw_text=?,updated_at=? WHERE vacancy_id=?''',
                (
                    choice['post_link'],
                    choice['published_at'],
                    choice['source_type'],
                    choice['external_id'],
                    choice['channel_name'],
                    choice['raw_text'],
                    choice['updated_at'],
                    pending['vacancy_id'],
                ),
            )
        conn.execute(
            'DELETE FROM registry_deferred_conflicts WHERE vacancy_id=?',
            (pending['vacancy_id'],),
        )


def candidates(path: str, limit: int, skip: frozenset[str] = frozenset()) -> list[dict]:
    """Read only current, dated entries with AI/ML evidence and source text."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=60)).isoformat()
    uri = Path(path).resolve().as_uri() + '?mode=ro'
    with sqlite3.connect(uri, uri=True) as conn:
        conn.row_factory = sqlite3.Row
        conn.create_function('ai_evidence', 1, _ai_evidence)
        conn.create_function('skip_review', 1, lambda value: _review_key(value) in skip)
        has_deferred = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='registry_deferred_reanalysis'"
        ).fetchone()
        has_conflicts = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='registry_deferred_conflicts'"
        ).fetchone()
        conflict_filter = (
            'AND NOT EXISTS (SELECT 1 FROM registry_deferred_conflicts c WHERE c.vacancy_id=d.vacancy_id)'
            if has_conflicts
            else ''
        )
        deferred = (
            conn.execute(
                f'''SELECT vacancy_id,post_link,published_at,raw_text,source_type,external_id,channel_name
                   FROM registry_deferred_reanalysis d WHERE NOT skip_review(vacancy_id)
                   {conflict_filter}
                   ORDER BY updated_at,vacancy_id LIMIT ?''',
                (limit,),
            ).fetchall()
            if has_deferred
            else []
        )
        if len(deferred) >= limit:
            return [dict(row) for row in deferred]
        deferred_filter = (
            'AND NOT EXISTS (SELECT 1 FROM registry_deferred_reanalysis d WHERE d.vacancy_id=v.vacancy_id)'
            if has_deferred
            else ''
        )
        rows = conn.execute(
            f'''SELECT v.vacancy_id, v.post_link, v.published_at, a.raw_text,
                      s.source_type, s.external_id, s.channel_name
               FROM registry_vacancies v
               JOIN registry_analyses a ON a.analysis_id=v.latest_analysis_id
               JOIN registry_sources s ON s.rowid=(
                   SELECT s2.rowid FROM registry_sources s2
                   WHERE s2.vacancy_id=v.vacancy_id ORDER BY s2.rowid LIMIT 1)
               WHERE julianday(v.published_at)>=julianday(?)
                 AND julianday(v.published_at)<=julianday('now')
                 AND a.raw_text IS NOT NULL AND trim(a.raw_text)!=''
                 AND a.prompt_version != ?
                 {deferred_filter}
                 AND NOT skip_review(v.vacancy_id)
                 AND (EXISTS (SELECT 1 FROM registry_classifications c
                              WHERE c.analysis_id=a.analysis_id
                              AND c.direction_id IN ('data_ai','ai_engineering'))
                      OR ai_evidence(a.raw_text))
               ORDER BY v.published_at DESC, v.vacancy_id LIMIT ?''',
            (cutoff, PROMPT_VERSION, limit - len(deferred)),
        ).fetchall()
    return [dict(row) for row in (*deferred, *rows)]


async def run_batch(path: str, limit: int, skip: frozenset[str] = frozenset()) -> int:
    """Stop on errors; successfully persisted current analyses are resumable."""
    if not AI_ENGINEERING_ENABLED:
        raise RuntimeError('AI Engineering must be enabled before applying reanalysis')
    registry = VacancyRegistry(path)
    done = 0
    for row in candidates(path, limit, skip):
        decision = await analyze_universal_text(row['raw_text'])
        if (
            not decision.is_vacancy
            or decision.needs_review
            or decision.confidence < 90
            or not any(item['confidence'] >= 90 for item in decision.classifications)
        ):
            raise RuntimeError(
                'Reanalysis was not confirmed; previous analysis retained; '
                f"manual review required; review key {_review_key(row['vacancy_id'])}"
            )
        registry.ingest(
            vacancy_id=row['vacancy_id'],
            post_link=row['post_link'],
            published_at=row['published_at'],
            raw_text=row['raw_text'],
            source_type=row['source_type'],
            external_id=row['external_id'],
            channel_name=row['channel_name'],
            decision=decision,
        )
        done += 1
    return done


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidate-db', required=True)
    parser.add_argument('--batch-size', type=int, default=25)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--skip-review-key', action='append', default=[])
    parser.add_argument('--workers-stopped', action='store_true')
    parser.add_argument('--list-conflicts', action='store_true')
    parser.add_argument(
        '--resolve-conflict', nargs=2, metavar=('REVIEW_KEY', 'TEXT_HASH')
    )
    args = parser.parse_args()
    if not 1 <= args.batch_size <= 100:
        parser.error('--batch-size must be between 1 and 100')
    if any(not re.fullmatch('[a-f0-9]{64}', key) for key in args.skip_review_key):
        parser.error('--skip-review-key must be a 64-character lowercase hex key')
    skip = frozenset(args.skip_review_key)
    if args.list_conflicts and (args.apply or args.resolve_conflict):
        parser.error('--list-conflicts cannot be combined with a write action')
    if args.resolve_conflict and args.apply:
        parser.error('--resolve-conflict and --apply must be separate operations')
    if args.list_conflicts:
        print(json.dumps({'conflicts': conflict_summary(args.candidate_db)}))
        return
    if args.resolve_conflict:
        if not AI_ENGINEERING_ENABLED or not args.workers_stopped:
            parser.error(
                '--resolve-conflict requires AI enabled and all workers stopped'
            )
        if not (Path(config.DATA_DIR or 'data') / 'candidate-delivery.hold').is_file():
            parser.error('--resolve-conflict requires candidate-delivery.hold')
        if any(not re.fullmatch('[a-f0-9]{64}', key) for key in args.resolve_conflict):
            parser.error('review key and text hash must be lowercase SHA-256 hashes')
        try:
            resolve_conflict(args.candidate_db, *args.resolve_conflict)
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps({'resolved': True}))
        return
    if args.apply:
        if not AI_ENGINEERING_ENABLED:
            parser.error('--apply requires AI_ENGINEERING_ENABLED=true')
        if not args.workers_stopped:
            parser.error('--apply requires all writers and delivery workers stopped')
        if not (Path(config.DATA_DIR or 'data') / 'candidate-delivery.hold').is_file():
            parser.error(
                '--apply requires candidate-delivery.hold before restarting workers'
            )
        count = asyncio.run(run_batch(args.candidate_db, args.batch_size, skip))
        print(json.dumps({'reanalyzed': count}))
    else:
        print(
            json.dumps(
                {
                    'eligible_in_batch': len(
                        candidates(args.candidate_db, args.batch_size, skip)
                    ),
                    'conflicts_requiring_review': len(
                        conflict_summary(args.candidate_db)
                    ),
                }
            )
        )


if __name__ == '__main__':
    main()
