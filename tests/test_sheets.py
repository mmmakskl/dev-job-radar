import asyncio
from datetime import datetime, timezone

import pytest

from tg_vacancy_bot import config
from tg_vacancy_bot.llm.schemas import validate_analysis_result
from tg_vacancy_bot.storage import sheets
from tests.test_llm_schemas import valid_payload


def test_legacy_link_read_has_bounded_deadline_without_external_access(monkeypatch):
    async def stalled(_operation, _description):
        await asyncio.Event().wait()

    monkeypatch.setattr(sheets, '_run_google_operation', stalled)
    monkeypatch.setattr(sheets, 'SHEETS_READ_DEADLINE_SECONDS', 0.01, raising=False)
    monkeypatch.setattr(config, 'GOOGLE_SHEET_URL', 'https://example.invalid/sheet')
    with pytest.raises(TimeoutError, match='legacy Sheets read deadline'):
        asyncio.run(asyncio.wait_for(sheets.get_existing_links(), timeout=0.1))


def test_legacy_link_read_configures_http_timeout(monkeypatch):
    timeouts = []
    worksheet = type('Worksheet', (), {'col_values': lambda self, column: ['link']})()
    spreadsheet = type('Spreadsheet', (), {'sheet1': worksheet})()
    client = type(
        'Client',
        (),
        {
            'set_timeout': lambda self, value: timeouts.append(value),
            'open_by_url': lambda self, url: spreadsheet,
        },
    )()
    monkeypatch.setattr(sheets.gspread, 'service_account', lambda **kwargs: client)
    assert sheets._get_existing_links_sync() == {'link'}
    assert timeouts and all(value > 0 for value in timeouts[0])


def test_full_and_short_rows(monkeypatch) -> None:
    monkeypatch.setattr(config, "OUTPUT_TIMEZONE", "Europe/Moscow")
    data = validate_analysis_result(valid_payload())
    published_at = datetime(2026, 7, 22, 15, 30, tzinfo=timezone.utc)
    added_at = datetime(2026, 7, 22, 16, 45, tzinfo=timezone.utc)

    full = sheets.build_full_row(
        vacancy_id="jobs_123",
        post_link="https://t.me/jobs/123",
        channel_name="jobs",
        data=data,
        raw_text="Full vacancy",
        published_at=published_at,
        added_at=added_at,
    )
    short = sheets.build_short_row(
        post_link="https://t.me/jobs/123",
        data=data,
        published_at=published_at,
    )

    assert len(sheets.FULL_HEADERS) == len(full) == 37
    assert len(sheets.SHORT_HEADERS) == len(short) == 13
    assert full[0] == "jobs_123"
    assert full[1:3] == ["2026-07-22 18:30", "2026-07-22 19:45"]
    assert full[18:20] == [3000, 4500]
    assert short[3] == "Senior"
    assert short[8] == "3000–4500 USD/Month"
    assert short[11] == "https://example.com/apply"
    assert "Full vacancy" not in short


def test_existing_legacy_full_headers_remain_compatible(monkeypatch) -> None:
    class Worksheet:
        id = 1

        def row_values(self, _row):
            return sheets.LEGACY_FULL_HEADERS

    worksheet = Worksheet()

    class Spreadsheet:
        def worksheet(self, _title):
            return worksheet

    monkeypatch.setattr(sheets, "_format_worksheet", lambda *args, **kwargs: None)
    sheets._FORMATTED_WORKSHEET_IDS.clear()
    result = sheets._get_or_create_worksheet(
        Spreadsheet(), config.GOOGLE_SHEET_FULL_TITLE, sheets.FULL_HEADERS, full=True
    )
    assert result is worksheet


def test_header_formatting_artifacts_remain_compatible(monkeypatch) -> None:
    class Worksheet:
        id = 2

        def row_values(self, _row):
            headers = sheets.LEGACY_FULL_HEADERS.copy()
            headers[0] = "\ufeff ID вакансии  "
            return headers

    worksheet = Worksheet()

    class Spreadsheet:
        def worksheet(self, _title):
            return worksheet

    monkeypatch.setattr(sheets, "_format_worksheet", lambda *args, **kwargs: None)
    sheets._FORMATTED_WORKSHEET_IDS.clear()
    result = sheets._get_or_create_worksheet(
        Spreadsheet(), config.GOOGLE_SHEET_FULL_TITLE, sheets.FULL_HEADERS, full=True
    )
    assert result is worksheet


def test_partial_sheet_failure_is_recovered(monkeypatch) -> None:
    class FakeWorksheet:
        def __init__(self, title: str, fail_once: bool = False) -> None:
            self.title = title
            self.rows = []
            self.notes = {}
            self.fail_once = fail_once

        def col_values(self, _column: int):
            return [sheets.FULL_HEADERS[0]] + [row[0] for row in self.rows]

        def get_notes(self, grid_range: str):
            return [[note] for note in self.notes.values()]

        def append_rows(self, rows, **_kwargs):
            if self.fail_once:
                self.fail_once = False
                raise RuntimeError("temporary short-sheet failure")
            self.rows.extend(rows)
            row_number = len(self.rows) + 1
            return {
                "updates": {
                    "updatedRange": f"'{self.title}'!A{row_number}:M{row_number}"
                }
            }

        def insert_note(self, cell: str, note: str):
            self.notes[cell] = note

        def get_all_values(self):
            return [["header"]] + self.rows

    full_sheet = FakeWorksheet(config.GOOGLE_SHEET_FULL_TITLE)
    short_sheet = FakeWorksheet(config.GOOGLE_SHEET_SHORT_TITLE, fail_once=True)
    spreadsheet = object()
    client = type(
        "Client",
        (),
        {
            "open_by_url": lambda self, _url: spreadsheet,
            "set_timeout": lambda self, _value: None,
        },
    )()

    monkeypatch.setattr(sheets.gspread, "service_account", lambda **_kwargs: client)
    monkeypatch.setattr(
        sheets,
        "_get_or_create_worksheet",
        lambda _book, title, _headers, full: (
            full_sheet if title == config.GOOGLE_SHEET_FULL_TITLE else short_sheet
        ),
    )
    data = validate_analysis_result(valid_payload())
    kwargs = {
        "vacancy_id": "jobs_123",
        "post_link": "https://t.me/jobs/123",
        "channel_name": "jobs",
        "data": data,
        "raw_text": "Go vacancy",
        "published_at": datetime(2026, 7, 22, tzinfo=timezone.utc),
    }

    with pytest.raises(RuntimeError):
        sheets._export_to_sheets_sync(**kwargs)

    assert len(full_sheet.rows) == 1
    assert len(short_sheet.rows) == 0
    assert sheets._export_to_sheets_sync(**kwargs)
    assert len(full_sheet.rows) == 1
    assert len(short_sheet.rows) == 1
    assert "vacancy_id:jobs_123" in short_sheet.notes.values()


def test_append_uses_raw_values_to_prevent_formula_injection() -> None:
    calls = []

    class Worksheet:
        def append_rows(self, rows, **kwargs):
            calls.append((rows, kwargs))
            return {'updates': {'updatedRange': 'Sheet!A2:A2'}}

        def get_all_values(self):
            return [['header'], ['=IMPORTXML("https://example.com")']]

    sheets._append_row(Worksheet(), ['=IMPORTXML("https://example.com")'])

    assert calls[0][1]['value_input_option'] == 'RAW'


def test_google_export_does_not_retry_ambiguous_connection_failure(monkeypatch) -> None:
    attempts = 0

    def export(**_kwargs) -> bool:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise ConnectionError('Google endpoint is temporarily unavailable')
        return True

    async def no_wait(_seconds: float) -> None:
        return None

    monkeypatch.setattr(sheets, '_export_to_sheets_sync', export)
    monkeypatch.setattr(asyncio, 'sleep', no_wait)
    monkeypatch.setattr(config, 'GOOGLE_SHEET_URL', 'https://example.com/sheet')
    data = validate_analysis_result(valid_payload())

    saved = asyncio.run(
        sheets.append_to_google_sheet(
            vacancy_id='jobs_123',
            post_link='https://t.me/jobs/123',
            channel_name='jobs',
            data=data,
            raw_text='Go vacancy',
            published_at=datetime(2026, 7, 22, tzinfo=timezone.utc),
        )
    )

    assert saved is False
    assert attempts == 1
