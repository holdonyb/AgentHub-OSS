"""Canonical digest equivalence for the compact SQLite timeline reader."""
from __future__ import annotations

from datetime import datetime
import sqlite3
from types import SimpleNamespace

import pytest

from app.core.space_changelog import _hash_sqlite_timeline_cursor_single_sid, _item_d32
from app.services import timeline_item_out


@pytest.mark.parametrize(("field", "new_value"), [
    (None, None), ("item_type", "tool_result"), ("role", "Assistant"),
    ("tool_call_id", ""), ("tool_name", "读取"), ("status", None),
    ("payload_json", '{"text":"另一个结果"}'), ("payload_json", "not-json"),
    ("created_at", "2026-01-01 10:01:03.000000"),
    ("updated_at", "2026-01-01 10:01:03.000001"),
])
def test_compact_timeline_matches_canonical_digest_when_metadata_changes(field, new_value):
    db = sqlite3.connect(":memory:")
    try:
        db.execute("""CREATE TABLE agent_timeline (
          space_id TEXT, session_id TEXT, seq INTEGER, text TEXT, item_type TEXT,
          role TEXT COLLATE NOCASE, tool_call_id TEXT, tool_name TEXT, status TEXT,
          payload_json TEXT, created_at DATETIME, updated_at DATETIME,
          UNIQUE (space_id, session_id, seq)
        )""")
        db.execute("BEGIN")

        def snapshot():
            return _hash_sqlite_timeline_cursor_single_sid(
                db, space_id="sp", sid="sid", payload_cache={}, str_cache={}, ts_cache={},
            )

        assert snapshot() is None
        rows = []
        for i, body in enumerate(["", "中文\\\n🙌\x00", "[٣١mred", '\x1b[31m"\x1b[0m', "tail"]):
            row = dict(
                space_id="sp", session_id="sid", seq=5 * i - 2, text=body,
                item_type="assistant_message", role="assistant", tool_call_id=None,
                tool_name=None, status="completed", payload_json='{"result":"[१२mhello"}',
                created_at="2026-01-01 10:01:01.000000", updated_at="2026-01-01 10:01:02.000000",
            )
            if field and i == 3:
                row[field] = new_value
            rows.append(row)
        # Physical row order differs from sequence order. A later row returns
        # to the original metadata after the compact reader switches modes.
        for row in [*reversed(rows), {**rows[-1], "space_id": "other"}, {**rows[0], "session_id": "other"}]:
            db.execute("INSERT INTO agent_timeline VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", tuple(row.values()))
        expected = []
        for row in rows:
            item = SimpleNamespace(**row)
            item.created_at = datetime.fromisoformat(item.created_at)
            item.updated_at = datetime.fromisoformat(item.updated_at)
            expected.append(_item_d32(timeline_item_out(item)))
        canonical = (len(rows), rows[-1]["seq"], b"".join(expected))
        assert snapshot() == canonical
        db.commit()
        assert not db.in_transaction
        assert snapshot() == canonical
    finally:
        db.close()
