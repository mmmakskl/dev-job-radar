"""Shared vacancy analysis registry in the existing Candidate SQLite database.

Ingestion owns source/analysis writes. Candidate reads reuse that analysis and
cache local matches by immutable profile and matcher versions. Identity is an
explicit source ID or exact URL, never inferred from text or stack similarity.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from tg_vacancy_bot.candidate_catalog import (
    AI_ENGINEERING_ENABLED,
    PROFILE_CONTRACT,
    classification_matches_direction,
)
from tg_vacancy_bot.llm.universal import (
    CURRENT_COMPATIBLE_PROMPT_VERSIONS,
    NEW_PROMPT_VERSION,
    PROMPT_VERSION,
    SCHEMA_VERSION,
    UniversalDecision,
    decision_to_dict,
    decision_from_dict,
)
from tg_vacancy_bot.llm.schemas import InvalidAnalysisResultError
from tg_vacancy_bot.models import VacancyAnalysis
from tg_vacancy_bot.telegram.candidate_store import (
    CandidateProfile,
    CandidateStore,
    callback_key_for,
)

MATCHER_VERSION = 'profile-match.v8'
REGISTRY_VERSION = 2


def _timestamp(value: datetime | str | None) -> str | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if value is None or value.tzinfo is None:
        return None
    return value.astimezone(timezone.utc).isoformat()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def decision_payload(decision: UniversalDecision) -> dict:
    return decision_to_dict(decision)


def decision_from_payload(payload: dict) -> UniversalDecision:
    return decision_from_dict(payload)


@dataclass(frozen=True)
class RegistryVacancy:
    vacancy_id: str
    post_link: str
    published_at: str | None
    discovered_at: str
    eligible_at: str | None
    decision: UniversalDecision | None
    analysis_id: int | None
    unavailable_reason: str | None
    raw_text: str | None = None
    prompt_version: str | None = None


@dataclass(frozen=True)
class RegistryMatch:
    vacancy_id: str
    analysis: VacancyAnalysis
    decision: UniversalDecision
    published_at: str | None
    post_link: str
    eligible_at: str
    matched_profiles: tuple[CandidateProfile, ...]
    callback_key: str
    sort_at: str | None = None
    raw_text: str | None = None


def _profile_classification_scope(profile: CandidateProfile) -> tuple[str, list[str]]:
    """Build an indexed, conservative analysis scope for one profile."""
    current_contract = profile.preferences.get('profile_contract') == PROFILE_CONTRACT
    directions = [profile.direction_id]
    if current_contract and profile.role_id == 'ai_engineer':
        for direction in ('data_ai', 'ai_engineering'):
            if classification_matches_direction(
                direction, profile.direction_id, profile.role_id
            ):
                directions.append(direction)

    directions = list(dict.fromkeys(directions))
    placeholders = ','.join('?' for _ in directions)
    predicate = f'direction_id IN ({placeholders})'
    parameters = list(directions)
    if current_contract:
        predicate += ' AND role_id=?'
        parameters.append(profile.role_id)
    return (
        '''WITH profile_analysis_scope AS (
            SELECT DISTINCT analysis_id FROM registry_classifications
            WHERE ''' + predicate + ')',
        parameters,
    )


class VacancyRegistry:
    """Additive, versioned registry; connections use WAL and short transactions."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.candidates = CandidateStore(path)
        self._migrate()

    def _connect(self) -> sqlite3.Connection:
        return self.candidates._connect()

    def _migrate(self) -> None:
        with self._connect() as c:
            c.executescript('''
                CREATE TABLE IF NOT EXISTS registry_schema_versions (
                    version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS registry_vacancies (
                    vacancy_id TEXT PRIMARY KEY,
                    post_link TEXT NOT NULL,
                    published_at TEXT,
                    discovered_at TEXT NOT NULL,
                    eligible_at TEXT,
                    latest_analysis_id INTEGER,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS registry_aliases (
                    alias_vacancy_id TEXT PRIMARY KEY REFERENCES registry_vacancies(vacancy_id),
                    canonical_vacancy_id TEXT NOT NULL REFERENCES registry_vacancies(vacancy_id),
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS registry_sources (
                    source_type TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    vacancy_id TEXT NOT NULL REFERENCES registry_vacancies(vacancy_id),
                    post_link TEXT NOT NULL,
                    published_at TEXT,
                    discovered_at TEXT NOT NULL,
                    channel_name TEXT NOT NULL,
                    text_hash TEXT NOT NULL,
                    schema_version INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY(source_type, external_id)
                );
                CREATE INDEX IF NOT EXISTS registry_source_link
                    ON registry_sources(post_link);
                CREATE INDEX IF NOT EXISTS registry_eligible_latest
                    ON registry_vacancies(eligible_at, latest_analysis_id);
                CREATE INDEX IF NOT EXISTS registry_profile_matching_order
                    ON registry_vacancies(
                        eligible_at DESC, discovered_at DESC, vacancy_id DESC,
                        latest_analysis_id
                    );
                CREATE INDEX IF NOT EXISTS registry_vacancies_latest_analysis
                    ON registry_vacancies(latest_analysis_id);
                CREATE TABLE IF NOT EXISTS registry_analyses (
                    analysis_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    vacancy_id TEXT NOT NULL REFERENCES registry_vacancies(vacancy_id),
                    payload_hash TEXT NOT NULL,
                    decision_json TEXT,
                    status TEXT NOT NULL,
                    confidence INTEGER,
                    reason_code TEXT NOT NULL,
                    needs_review INTEGER NOT NULL,
                    schema_version TEXT NOT NULL,
                    prompt_version TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(vacancy_id, payload_hash)
                );
                CREATE TABLE IF NOT EXISTS registry_classifications (
                    analysis_id INTEGER NOT NULL REFERENCES registry_analyses(analysis_id),
                    direction_id TEXT NOT NULL,
                    specialization_id TEXT NOT NULL,
                    role_id TEXT NOT NULL,
                    confidence INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    PRIMARY KEY(analysis_id,direction_id,specialization_id,role_id)
                );
                CREATE INDEX IF NOT EXISTS registry_classifications_profile_scope
                    ON registry_classifications(direction_id,role_id,analysis_id);
                CREATE TABLE IF NOT EXISTS registry_profile_matches (
                    analysis_id INTEGER NOT NULL REFERENCES registry_analyses(analysis_id),
                    profile_id TEXT NOT NULL,
                    profile_version INTEGER NOT NULL,
                    matcher_version TEXT NOT NULL,
                    telegram_user_id INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    evidence_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(analysis_id,profile_id,profile_version,matcher_version)
                );
                CREATE INDEX IF NOT EXISTS registry_profile_matches_lookup
                    ON registry_profile_matches(profile_id,profile_version,matcher_version,status,analysis_id);
                CREATE TABLE IF NOT EXISTS registry_projections (
                    vacancy_id TEXT NOT NULL REFERENCES registry_vacancies(vacancy_id),
                    projection TEXT NOT NULL,
                    state TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    version INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(vacancy_id,projection)
                );
                CREATE TABLE IF NOT EXISTS registry_dedupe_keys (
                    kind TEXT NOT NULL CHECK(kind IN ('link','id','hash')),
                    key TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT,
                    PRIMARY KEY(kind,key)
                );
                CREATE TABLE IF NOT EXISTS registry_deferred_reanalysis (
                    vacancy_id TEXT PRIMARY KEY,
                    post_link TEXT NOT NULL,
                    published_at TEXT,
                    source_type TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    channel_name TEXT NOT NULL,
                    raw_text TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS registry_deferred_conflicts (
                    vacancy_id TEXT NOT NULL,
                    text_hash TEXT NOT NULL,
                    post_link TEXT NOT NULL,
                    published_at TEXT,
                    source_type TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    channel_name TEXT NOT NULL,
                    raw_text TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(vacancy_id,text_hash)
                );
            ''')
            self.candidates._add_column_if_missing(
                c, 'registry_analyses', 'raw_text', 'TEXT'
            )
            c.execute(
                'INSERT OR IGNORE INTO registry_schema_versions VALUES (?,?)',
                (REGISTRY_VERSION, _now()),
            )

    def ingest(
        self,
        *,
        vacancy_id: str,
        post_link: str,
        decision: UniversalDecision | None,
        source_type: str = 'telegram',
        external_id: str | None = None,
        published_at: datetime | str | None = None,
        discovered_at: datetime | str | None = None,
        eligible_at: datetime | str | None = None,
        raw_text: str = '',
        channel_name: str = '',
        unavailable_reason: str | None = None,
        eligible: bool = True,
        proven_canonical_id: str | None = None,
    ) -> RegistryVacancy:
        """Persist admitted source evidence. Preview must never call this method."""
        external_id = external_id or vacancy_id
        now = _now()
        published = _timestamp(published_at)
        discovered = _timestamp(discovered_at) or now
        confirmed = bool(
            decision
            and decision.is_vacancy
            and not decision.needs_review
            and decision.confidence >= 90
            and any(item['confidence'] >= 90 for item in decision.classifications)
        )
        ready = (_timestamp(eligible_at) or now) if eligible and confirmed else None
        payload = decision_payload(decision) if decision else None
        serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        reason = (
            decision.reason_code
            if decision
            else (unavailable_reason or 'legacy_no_analysis')
        )
        digest = hashlib.sha256(
            (
                serialized + reason + hashlib.sha256(raw_text.encode()).hexdigest()
            ).encode()
        ).hexdigest()
        with self._connect() as c:
            c.execute('BEGIN IMMEDIATE')
            # Exact identity is safe across Premium/live imports. Text hashes are
            # audit evidence only; the established pipeline retains TTL dedupe.
            known = c.execute(
                '''SELECT vacancy_id FROM registry_sources
                   WHERE (source_type=? AND external_id=?) OR (post_link=? AND post_link!='')
                   ORDER BY discovered_at LIMIT 1''',
                (source_type, external_id, post_link),
            ).fetchone()
            previous_id = known['vacancy_id'] if known else None
            if proven_canonical_id is not None:
                vacancy_id = proven_canonical_id
            elif known:
                vacancy_id = known['vacancy_id']
            alias = c.execute(
                'SELECT canonical_vacancy_id FROM registry_aliases WHERE alias_vacancy_id=?',
                (vacancy_id,),
            ).fetchone()
            if alias:
                vacancy_id = alias['canonical_vacancy_id']
            previous = c.execute(
                '''SELECT a.prompt_version,a.raw_text FROM registry_vacancies v
                   JOIN registry_analyses a ON a.analysis_id=v.latest_analysis_id
                   WHERE v.vacancy_id=?''',
                (vacancy_id,),
            ).fetchone()
            deferred = c.execute(
                'SELECT raw_text FROM registry_deferred_reanalysis WHERE vacancy_id=?',
                (vacancy_id,),
            ).fetchone()
            if deferred is not None and deferred['raw_text'] != raw_text:
                if previous is None or (previous['raw_text'] or '') != raw_text:
                    c.execute(
                        '''INSERT OR IGNORE INTO registry_deferred_conflicts
                        (vacancy_id,text_hash,post_link,published_at,source_type,external_id,channel_name,raw_text,updated_at)
                        VALUES (?,?,?,?,?,?,?,?,?)''',
                        (
                            vacancy_id,
                            hashlib.sha256(raw_text.encode()).hexdigest(),
                            post_link,
                            published,
                            source_type,
                            external_id,
                            channel_name,
                            raw_text,
                            now,
                        ),
                    )
                c.commit()
                return self.get(vacancy_id)
            conflict = c.execute(
                'SELECT 1 FROM registry_deferred_conflicts WHERE vacancy_id=? LIMIT 1',
                (vacancy_id,),
            ).fetchone()
            if conflict:
                c.commit()
                return self.get(vacancy_id)
            if (
                deferred is not None
                and decision is not None
                and decision.prompt_version == NEW_PROMPT_VERSION
                and deferred['raw_text'] != raw_text
            ):
                # A delayed v8 worker must not unhide the stale version while
                # newer source evidence is waiting for analysis.
                c.commit()
                return self.get(vacancy_id)
            if (
                previous is not None
                and previous['prompt_version'] == NEW_PROMPT_VERSION
                and (decision is None or decision.prompt_version != NEW_PROMPT_VERSION)
            ):
                # An older process may still be draining work during rollout.
                # Preserve v8. If source text changed, hide stale results until
                # a v8-capable worker reanalyses the new source.
                if (previous['raw_text'] or '') != raw_text:
                    c.execute(
                        '''INSERT INTO registry_deferred_reanalysis
                        (vacancy_id,post_link,published_at,source_type,external_id,channel_name,raw_text,updated_at)
                        VALUES (?,?,?,?,?,?,?,?)
                        ON CONFLICT(vacancy_id) DO UPDATE SET
                          post_link=excluded.post_link,published_at=excluded.published_at,
                          source_type=excluded.source_type,external_id=excluded.external_id,
                          channel_name=excluded.channel_name,raw_text=excluded.raw_text,
                          updated_at=excluded.updated_at''',
                        (
                            vacancy_id,
                            post_link,
                            published,
                            source_type,
                            external_id,
                            channel_name,
                            raw_text,
                            now,
                        ),
                    )
                    c.execute(
                        'UPDATE registry_vacancies SET eligible_at=NULL WHERE vacancy_id=?',
                        (vacancy_id,),
                    )
                c.commit()
                return self.get(vacancy_id)
            c.execute(
                '''INSERT INTO registry_vacancies
                   (vacancy_id,post_link,published_at,discovered_at,eligible_at,updated_at)
                   VALUES (?,?,?,?,?,?) ON CONFLICT(vacancy_id) DO UPDATE SET
                   published_at=COALESCE(registry_vacancies.published_at,excluded.published_at),
                   eligible_at=COALESCE(registry_vacancies.eligible_at,excluded.eligible_at),
                   updated_at=excluded.updated_at''',
                (vacancy_id, post_link, published, discovered, ready, now),
            )
            if proven_canonical_id and previous_id and previous_id != vacancy_id:
                # A new proven group identity may supersede an earlier review row.
                # Keep cards, callbacks, analyses and private history intact.
                c.execute(
                    'INSERT OR REPLACE INTO registry_aliases VALUES (?,?,?)',
                    (previous_id, vacancy_id, now),
                )
                c.execute(
                    'UPDATE registry_aliases SET canonical_vacancy_id=? WHERE canonical_vacancy_id=?',
                    (vacancy_id, previous_id),
                )
                c.execute(
                    'UPDATE registry_sources SET vacancy_id=? WHERE vacancy_id=?',
                    (vacancy_id, previous_id),
                )
                c.execute(
                    'UPDATE registry_vacancies SET eligible_at=NULL WHERE vacancy_id=?',
                    (previous_id,),
                )
                c.execute(
                    'UPDATE vacancies SET go_visible=0 WHERE vacancy_id=?',
                    (previous_id,),
                )
                if c.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='candidate_personal_deliveries'"
                ).fetchone():
                    # Reserved has no network side effect. In-flight/uncertain/sent
                    # history stays untouched and blocks canonical redelivery.
                    c.execute(
                        "UPDATE candidate_personal_deliveries SET state='pending',token=NULL WHERE vacancy_id=? AND state='reserved'",
                        (previous_id,),
                    )
                    c.execute(
                        """UPDATE candidate_personal_deliveries AS canonical
                        SET state='pending',token=NULL
                        WHERE vacancy_id=? AND state='reserved' AND EXISTS (
                            SELECT 1 FROM candidate_personal_deliveries prior
                            JOIN registry_aliases a ON a.alias_vacancy_id=prior.vacancy_id
                            WHERE a.canonical_vacancy_id=canonical.vacancy_id
                            AND prior.telegram_user_id=canonical.telegram_user_id
                            AND prior.state!='pending')""",
                        (vacancy_id,),
                    )
            c.execute(
                '''INSERT INTO registry_sources
                   (source_type,external_id,vacancy_id,post_link,published_at,discovered_at,channel_name,text_hash)
                   VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(source_type,external_id) DO UPDATE SET
                   vacancy_id=excluded.vacancy_id,
                   published_at=COALESCE(excluded.published_at,registry_sources.published_at),
                   channel_name=excluded.channel_name,text_hash=excluded.text_hash''',
                (
                    source_type,
                    external_id,
                    vacancy_id,
                    post_link,
                    published,
                    discovered,
                    channel_name,
                    hashlib.sha256(raw_text.encode()).hexdigest(),
                ),
            )
            status = (
                'unavailable'
                if decision is None
                else ('review' if decision.needs_review else 'available')
            )
            c.execute(
                '''INSERT OR IGNORE INTO registry_analyses
                   (vacancy_id,payload_hash,decision_json,status,confidence,reason_code,needs_review,
                   schema_version,prompt_version,created_at,raw_text) VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
                (
                    vacancy_id,
                    digest,
                    serialized if decision else None,
                    status,
                    decision.confidence if decision else None,
                    reason,
                    int(decision.needs_review) if decision else 1,
                    SCHEMA_VERSION,
                    decision.prompt_version if decision else PROMPT_VERSION,
                    now,
                    raw_text or None,
                ),
            )
            analysis_id = c.execute(
                'SELECT analysis_id FROM registry_analyses WHERE vacancy_id=? AND payload_hash=?',
                (vacancy_id, digest),
            ).fetchone()[0]
            # Re-importing a legacy record must not erase a later full analysis.
            if decision is not None or unavailable_reason != 'legacy_no_analysis':
                c.execute(
                    'UPDATE registry_vacancies SET latest_analysis_id=? WHERE vacancy_id=?',
                    (analysis_id, vacancy_id),
                )
            else:
                c.execute(
                    'UPDATE registry_vacancies SET latest_analysis_id=COALESCE(latest_analysis_id,?) WHERE vacancy_id=?',
                    (analysis_id, vacancy_id),
                )
            if decision:
                for item in decision.classifications:
                    accepted = (
                        decision.is_vacancy
                        and not decision.needs_review
                        and decision.confidence >= 90
                        and item['confidence'] >= 90
                    )
                    c.execute(
                        'INSERT OR IGNORE INTO registry_classifications VALUES (?,?,?,?,?,?)',
                        (
                            analysis_id,
                            item['direction_id'],
                            item['specialization_id'],
                            item['role_id'],
                            item['confidence'],
                            'accepted' if accepted else 'review',
                        ),
                    )
            if decision and decision.prompt_version == NEW_PROMPT_VERSION:
                c.execute(
                    'DELETE FROM registry_deferred_reanalysis WHERE vacancy_id=? AND raw_text=?',
                    (vacancy_id, raw_text),
                )
        registered = self.get(vacancy_id)
        if decision and decision.is_vacancy:
            a = decision.analysis
            self.candidates.register_vacancy(
                vacancy_id=vacancy_id,
                title=a.title,
                company=a.company,
                summary=a.summary,
                post_link=registered.post_link,
                apply_link=a.apply_link,
                published_at=registered.published_at,
                go_visible=False,
            )
        return registered

    def reusable_decision(
        self, vacancy_id: str, raw_text: str
    ) -> UniversalDecision | None:
        """Reuse unchanged text, including v8 on the feature-disabled bridge."""
        digest = hashlib.sha256(raw_text.encode()).hexdigest()
        with self._connect() as c:
            row = c.execute(
                """SELECT a.decision_json FROM registry_vacancies v
                JOIN registry_analyses a ON a.analysis_id=v.latest_analysis_id
                WHERE v.vacancy_id=? AND a.schema_version=?
                AND (a.prompt_version=? OR (? AND a.prompt_version=?))
                AND EXISTS (SELECT 1 FROM registry_sources s WHERE s.vacancy_id=v.vacancy_id AND s.text_hash=?)""",
                (
                    vacancy_id,
                    SCHEMA_VERSION,
                    PROMPT_VERSION,
                    not AI_ENGINEERING_ENABLED,
                    NEW_PROMPT_VERSION,
                    digest,
                ),
            ).fetchone()
        return (
            decision_from_payload(json.loads(row['decision_json']))
            if row and row['decision_json']
            else None
        )

    def get(self, vacancy_id: str) -> RegistryVacancy | None:
        with self._connect() as c:
            row = c.execute(
                '''SELECT v.*,a.decision_json,a.reason_code,a.raw_text,a.prompt_version FROM registry_vacancies v
                LEFT JOIN registry_analyses a ON a.analysis_id=v.latest_analysis_id
                WHERE v.vacancy_id=?''',
                (vacancy_id,),
            ).fetchone()
        return self._vacancy(row) if row else None

    @staticmethod
    def _vacancy(row: sqlite3.Row) -> RegistryVacancy:
        decision = None
        invalid_saved_analysis = False
        if row['decision_json']:
            try:
                decision = decision_from_payload(json.loads(row['decision_json']))
            except (InvalidAnalysisResultError, ValueError, TypeError):
                invalid_saved_analysis = True
        return RegistryVacancy(
            row['vacancy_id'],
            row['post_link'],
            row['published_at'],
            row['discovered_at'],
            row['eligible_at'],
            decision,
            row['latest_analysis_id'],
            (
                'invalid_saved_analysis'
                if invalid_saved_analysis
                else row['reason_code'] if decision is None else None
            ),
            row['raw_text'],
            row['prompt_version'],
        )

    def list_vacancies(self, *, eligible_only: bool = True) -> list[RegistryVacancy]:
        with self._connect() as c:
            rows = c.execute(
                '''SELECT v.*,a.decision_json,a.reason_code,a.raw_text,a.prompt_version FROM registry_vacancies v
                LEFT JOIN registry_analyses a ON a.analysis_id=v.latest_analysis_id'''
                + (' WHERE v.eligible_at IS NOT NULL' if eligible_only else '')
                + ' ORDER BY COALESCE(v.published_at,v.discovered_at) DESC,v.vacancy_id'
            ).fetchall()
        return [self._vacancy(row) for row in rows]

    def list_personal_matches(
        self,
        telegram_user_id: int,
        *,
        vacancy_ids: set[str] | None = None,
        pending_only: bool = False,
        limit: int | None = None,
        offset: int = 0,
        match_batch_limit: int | None = None,
    ) -> list[RegistryMatch]:
        """Owner-scoped confirmed matches, recomputed locally after profile edits.

        Missing cache rows are filled in one batch. Warm reads use one indexed
        join instead of opening a connection for each vacancy.
        """
        from tg_vacancy_bot.profile_matcher import ProfileMatch, match_profile

        profiles = [
            p for p in self.candidates.list_profiles(telegram_user_id) if p.is_active
        ]
        # A legacy owner can have several active rows. Preserve them during
        # migration and suppress personal results until the owner explicitly picks.
        if len(profiles) != 1:
            return []
        if vacancy_ids is not None and not vacancy_ids:
            return []
        profile = profiles[0]
        current_contract = (
            profile.preferences.get('profile_contract') == PROFILE_CONTRACT
        )
        scope_cte, scope_parameters = _profile_classification_scope(profile)
        with self._connect() as c:
            # Profile edits create a new immutable version. Compute only rows
            # in its taxonomy scope that miss this exact version.
            missing_query = (
                scope_cte
                + ''' SELECT v.*,a.decision_json,a.reason_code,a.raw_text,a.prompt_version
                FROM profile_analysis_scope scope
                CROSS JOIN registry_analyses a ON a.analysis_id=scope.analysis_id
                CROSS JOIN registry_vacancies v ON v.latest_analysis_id=a.analysis_id
                WHERE v.eligible_at IS NOT NULL AND a.decision_json IS NOT NULL
                  AND NOT EXISTS (SELECT 1 FROM registry_profile_matches m
                    WHERE m.analysis_id=a.analysis_id AND m.profile_id=?
                      AND m.profile_version=? AND m.matcher_version=?)'''
            )
            missing_parameters: list[object] = [
                *scope_parameters,
                profile.profile_id,
                profile.version,
                MATCHER_VERSION,
            ]
            if current_contract:
                missing_query += ' AND a.prompt_version IN (?,?,?) AND a.raw_text IS NOT NULL AND a.raw_text != ?'
                missing_parameters.extend((*CURRENT_COMPATIBLE_PROMPT_VERSIONS, ''))
            if vacancy_ids is not None:
                marks = ','.join('?' for _ in vacancy_ids)
                missing_query += f' AND v.vacancy_id IN ({marks})'
                missing_parameters.extend(sorted(vacancy_ids))
            if match_batch_limit is not None:
                batch_limit = max(0, match_batch_limit)
                if batch_limit == 0:
                    missing = []
                elif vacancy_ids is None and batch_limit > 1:
                    newest = c.execute(
                        missing_query
                        + ''' ORDER BY v.eligible_at DESC,v.discovered_at DESC,
                            v.vacancy_id DESC LIMIT ?''',
                        [*missing_parameters, batch_limit - 1],
                    ).fetchall()
                    oldest = c.execute(
                        missing_query
                        + ''' ORDER BY v.eligible_at ASC,v.discovered_at ASC,
                            v.vacancy_id ASC LIMIT 1''',
                        missing_parameters,
                    ).fetchall()
                    selected = {row['latest_analysis_id'] for row in newest}
                    missing = [
                        *newest,
                        *(
                            row
                            for row in oldest
                            if row['latest_analysis_id'] not in selected
                        ),
                    ]
                else:
                    missing = c.execute(
                        missing_query
                        + ''' ORDER BY v.eligible_at DESC,v.discovered_at DESC,
                            v.vacancy_id DESC LIMIT ?''',
                        [*missing_parameters, batch_limit],
                    ).fetchall()
            else:
                missing = c.execute(
                    missing_query
                    + ''' ORDER BY v.eligible_at DESC,v.discovered_at DESC,
                        v.vacancy_id DESC''',
                    missing_parameters,
                ).fetchall()
            for row in missing:
                if current_contract and (
                    row['prompt_version'] not in CURRENT_COMPATIBLE_PROMPT_VERSIONS
                    or not row['raw_text']
                ):
                    continue
                vacancy = self._vacancy(row)
                decision = vacancy.decision
                if decision is None:
                    if vacancy.unavailable_reason == 'invalid_saved_analysis':
                        c.execute(
                            '''INSERT OR IGNORE INTO registry_profile_matches
                            VALUES (?,?,?,?,?,?,?,?,?)''',
                            (
                                vacancy.analysis_id,
                                profile.profile_id,
                                profile.version,
                                MATCHER_VERSION,
                                telegram_user_id,
                                'review',
                                'invalid_analysis_payload',
                                json.dumps(
                                    {
                                        'status': 'review',
                                        'reason_code': 'invalid_analysis_payload',
                                    }
                                ),
                                _now(),
                            ),
                        )
                    continue
                classification = next(
                    (
                        item
                        for item in decision.classifications
                        if classification_matches_direction(
                            item['direction_id'], profile.direction_id, item['role_id']
                        )
                        and (not current_contract or item['role_id'] == profile.role_id)
                    ),
                    None,
                )
                match = match_profile(decision, profile, source_text=vacancy.raw_text)
                if match.status == 'match' and (
                    decision.confidence < 90
                    or classification is None
                    or classification['confidence'] < 90
                ):
                    match = ProfileMatch('review', 'classification_uncertain')
                c.execute(
                    '''INSERT OR IGNORE INTO registry_profile_matches
                    VALUES (?,?,?,?,?,?,?,?,?)''',
                    (
                        vacancy.analysis_id,
                        profile.profile_id,
                        profile.version,
                        MATCHER_VERSION,
                        telegram_user_id,
                        match.status,
                        match.reason_code,
                        json.dumps(asdict(match)),
                        _now(),
                    ),
                )
            query = '''SELECT v.*,a.decision_json,a.reason_code,a.raw_text,a.prompt_version,
                    COALESCE(v.published_at,v.discovered_at) AS feed_sort_at,
                    card.callback_key,m.evidence_json
                FROM registry_vacancies v
                JOIN registry_analyses a ON a.analysis_id=v.latest_analysis_id
                JOIN registry_profile_matches m ON m.analysis_id=a.analysis_id
                LEFT JOIN vacancies card ON card.vacancy_id=v.vacancy_id
                WHERE v.eligible_at IS NOT NULL AND m.profile_id=?
                  AND m.profile_version=? AND m.matcher_version=? AND m.status='match'
                  AND a.decision_json IS NOT NULL'''
            parameters: list[object] = [
                profile.profile_id,
                profile.version,
                MATCHER_VERSION,
            ]
            if vacancy_ids is not None:
                marks = ','.join('?' for _ in vacancy_ids)
                query += f' AND v.vacancy_id IN ({marks})'
                parameters.extend(sorted(vacancy_ids))
            if current_contract:
                query += ' AND a.prompt_version IN (?,?,?) AND a.raw_text IS NOT NULL'
                parameters.extend(CURRENT_COMPATIBLE_PROMPT_VERSIONS)
            delivery_table = c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='candidate_personal_deliveries'"
            ).fetchone()
            if pending_only and delivery_table:
                query = query.replace(
                    'LEFT JOIN vacancies card ON card.vacancy_id=v.vacancy_id',
                    '''LEFT JOIN vacancies card ON card.vacancy_id=v.vacancy_id
                    LEFT JOIN candidate_personal_deliveries delivery
                      ON delivery.vacancy_id=v.vacancy_id AND delivery.telegram_user_id=?''',
                )
                query += (
                    " AND (delivery.vacancy_id IS NULL OR delivery.state='pending')"
                )
                parameters.insert(0, telegram_user_id)
            query += (
                ' ORDER BY v.eligible_at DESC,v.discovered_at DESC,v.vacancy_id DESC'
                if pending_only
                else ' ORDER BY COALESCE(v.published_at,v.discovered_at) DESC,v.vacancy_id'
            )
            if limit is not None:
                query += ' LIMIT ? OFFSET ?'
                parameters.extend((max(0, limit), max(0, offset)))
            rows = c.execute(query, parameters).fetchall()

        result = []
        for row in rows:
            try:
                decision = decision_from_payload(json.loads(row['decision_json']))
            except (InvalidAnalysisResultError, ValueError, TypeError):
                continue
            result.append(
                RegistryMatch(
                    row['vacancy_id'],
                    decision.analysis,
                    decision,
                    row['published_at'],
                    row['post_link'],
                    row['eligible_at'],
                    (profile,),
                    row['callback_key'] or callback_key_for(row['vacancy_id']),
                    row['feed_sort_at'],
                    row['raw_text'],
                )
            )
        return result

    def personal_matching_complete(
        self, telegram_user_id: int, profile_id: str, profile_version: int
    ) -> bool:
        """Check whether every compatible eligible analysis has a current cache row."""
        profile = self.candidates.get_active_profile(telegram_user_id)
        if not profile or (profile.profile_id, profile.version) != (
            profile_id,
            profile_version,
        ):
            return False
        scope_cte, scope_parameters = _profile_classification_scope(profile)
        query = scope_cte + ''' SELECT 1 FROM profile_analysis_scope scope
            CROSS JOIN registry_analyses a ON a.analysis_id=scope.analysis_id
            CROSS JOIN registry_vacancies v ON v.latest_analysis_id=a.analysis_id
            WHERE v.eligible_at IS NOT NULL AND a.decision_json IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM registry_profile_matches m
                WHERE m.analysis_id=a.analysis_id AND m.profile_id=?
                  AND m.profile_version=? AND m.matcher_version=?)'''
        parameters: list[object] = [
            *scope_parameters,
            profile_id,
            profile_version,
            MATCHER_VERSION,
        ]
        if profile.preferences.get('profile_contract') == PROFILE_CONTRACT:
            query += ' AND a.prompt_version IN (?,?,?) AND a.raw_text IS NOT NULL AND a.raw_text != ?'
            parameters.extend((*CURRENT_COMPATIBLE_PROMPT_VERSIONS, ''))
        query += ' LIMIT 1'
        with self._connect() as connection:
            return connection.execute(query, parameters).fetchone() is None

    def personal_matching_progress(self, profile: CandidateProfile) -> tuple[int, int]:
        """Return processed and eligible analysis counts in the profile's scope."""
        scope_cte, scope_parameters = _profile_classification_scope(profile)
        where = ''' FROM profile_analysis_scope scope
            CROSS JOIN registry_analyses a ON a.analysis_id=scope.analysis_id
            CROSS JOIN registry_vacancies v ON v.latest_analysis_id=a.analysis_id
            WHERE v.eligible_at IS NOT NULL AND a.decision_json IS NOT NULL'''
        parameters: list[object] = list(scope_parameters)
        if profile.preferences.get('profile_contract') == PROFILE_CONTRACT:
            where += ' AND a.prompt_version IN (?,?,?) AND a.raw_text IS NOT NULL AND a.raw_text != ?'
            parameters.extend((*CURRENT_COMPATIBLE_PROMPT_VERSIONS, ''))
        with self._connect() as connection:
            total = int(
                connection.execute(
                    scope_cte + ' SELECT COUNT(*)' + where, parameters
                ).fetchone()[0]
            )
            processed = int(
                connection.execute(
                    scope_cte + ''' SELECT COUNT(*)''' + where + ''' AND EXISTS (
                        SELECT 1 FROM registry_profile_matches m
                        WHERE m.analysis_id=a.analysis_id AND m.profile_id=?
                          AND m.profile_version=? AND m.matcher_version=?)''',
                    [
                        *parameters,
                        profile.profile_id,
                        profile.version,
                        MATCHER_VERSION,
                    ],
                ).fetchone()[0]
            )
        return processed, total

    def personal_feed_page(
        self,
        profile: CandidateProfile,
        *,
        bucket: str,
        filters: dict,
        now: datetime,
        older_days: int,
        limit: int,
        offset: int,
        cursor: tuple[str, str] | None = None,
    ) -> tuple[list[RegistryMatch], int, bool]:
        """Count and page confirmed current-version matches after feed filters."""
        from tg_vacancy_bot.profile_matcher import match_candidate_filters

        def published_epoch(value: str | None) -> float | None:
            parsed = CandidateStore._trusted_published_datetime(value)
            return parsed.timestamp() if parsed is not None else None

        def filter_match(payload: str) -> int:
            try:
                analysis = decision_from_payload(json.loads(payload)).analysis
                return int(
                    match_candidate_filters(analysis, filters).status != 'no_match'
                )
            except (InvalidAnalysisResultError, ValueError, TypeError):
                return 0

        # Keep vacancies outermost: the existing match index supports a full
        # key lookup per vacancy; the reverse join scans vacancies per match.
        where = ''' FROM registry_vacancies v
            CROSS JOIN registry_analyses a
            CROSS JOIN registry_profile_matches m
            LEFT JOIN vacancies card ON card.vacancy_id=v.vacancy_id
            WHERE a.analysis_id=v.latest_analysis_id AND m.analysis_id=a.analysis_id
              AND m.profile_id=? AND m.profile_version=? AND m.matcher_version=?
              AND m.status='match' AND v.eligible_at IS NOT NULL
              AND a.decision_json IS NOT NULL'''
        parameters: list[object] = [
            profile.profile_id,
            profile.version,
            MATCHER_VERSION,
        ]
        if profile.preferences.get('profile_contract') == PROFILE_CONTRACT:
            where += ' AND a.prompt_version IN (?,?,?) AND a.raw_text IS NOT NULL'
            parameters.extend(CURRENT_COMPATIBLE_PROMPT_VERSIONS)
        if bucket == 'undated':
            where += ' AND candidate_published_epoch(v.published_at) IS NULL'
        elif bucket in {'new', 'older'}:
            from datetime import timedelta

            recent = (now - timedelta(hours=24)).timestamp()
            if bucket == 'new':
                where += (
                    ' AND candidate_published_epoch(v.published_at) BETWEEN ? AND ?'
                )
                parameters.extend((recent, now.timestamp()))
            else:
                where += ' AND candidate_published_epoch(v.published_at)>=? AND candidate_published_epoch(v.published_at)<?'
                parameters.extend(
                    ((now - timedelta(days=older_days)).timestamp(), recent)
                )
        if any(
            filters.get(key) for key in ('formats', 'geography', 'vacancy_languages')
        ):
            where += ' AND candidate_filter_match(a.decision_json)=1'
        with self._connect() as connection:
            connection.create_function('candidate_published_epoch', 1, published_epoch)
            connection.create_function('candidate_filter_match', 1, filter_match)
            total = int(
                connection.execute('SELECT COUNT(*)' + where, parameters).fetchone()[0]
            )
            page_where = where
            page_parameters = list(parameters)
            if cursor is not None:
                page_where += ''' AND (
                    COALESCE(v.published_at,v.discovered_at) < ?
                    OR (COALESCE(v.published_at,v.discovered_at) = ? AND v.vacancy_id > ?)
                )'''
                page_parameters.extend((cursor[0], cursor[0], cursor[1]))
            page_offset = 0 if cursor is not None else max(0, offset)
            rows = connection.execute(
                '''SELECT v.*,a.decision_json,a.reason_code,a.raw_text,a.prompt_version,
                    COALESCE(v.published_at,v.discovered_at) AS feed_sort_at,
                    card.callback_key,m.evidence_json'''
                + page_where
                + ' ORDER BY COALESCE(v.published_at,v.discovered_at) DESC,v.vacancy_id LIMIT ? OFFSET ?',
                [*page_parameters, max(0, limit) + 1, page_offset],
            ).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        matches = []
        for row in rows:
            decision = decision_from_payload(json.loads(row['decision_json']))
            matches.append(
                RegistryMatch(
                    row['vacancy_id'],
                    decision.analysis,
                    decision,
                    row['published_at'],
                    row['post_link'],
                    row['eligible_at'],
                    (profile,),
                    row['callback_key'] or callback_key_for(row['vacancy_id']),
                    row['feed_sort_at'],
                    row['raw_text'],
                )
            )
        return matches, total, has_more

    def count_personal_matches(self, telegram_user_id: int) -> int:
        """Count the active profile's confirmed matches without loading cards."""
        profiles = [
            profile
            for profile in self.candidates.list_profiles(telegram_user_id)
            if profile.is_active
        ]
        if len(profiles) != 1:
            return 0
        profile = profiles[0]
        query = '''SELECT COUNT(*) FROM registry_vacancies v
            JOIN registry_analyses a ON a.analysis_id=v.latest_analysis_id
            JOIN registry_profile_matches m ON m.analysis_id=a.analysis_id
            WHERE v.eligible_at IS NOT NULL AND m.profile_id=?
              AND m.profile_version=? AND m.matcher_version=? AND m.status='match'
              AND a.decision_json IS NOT NULL'''
        parameters: list[object] = [
            profile.profile_id,
            profile.version,
            MATCHER_VERSION,
        ]
        if profile.preferences.get('profile_contract') == PROFILE_CONTRACT:
            query += ' AND a.prompt_version IN (?,?,?) AND a.raw_text IS NOT NULL'
            parameters.extend(CURRENT_COMPATIBLE_PROMPT_VERSIONS)
        with self._connect() as connection:
            return int(connection.execute(query, parameters).fetchone()[0])

    def set_projection(
        self, vacancy_id: str, projection: str, state: str, **metadata
    ) -> None:
        with self._connect() as c:
            c.execute(
                '''INSERT INTO registry_projections
                (vacancy_id,projection,state,metadata_json,updated_at) VALUES (?,?,?,?,?)
                ON CONFLICT(vacancy_id,projection) DO UPDATE SET state=excluded.state,
                metadata_json=excluded.metadata_json,updated_at=excluded.updated_at''',
                (vacancy_id, projection, state, json.dumps(metadata), _now()),
            )
