"""Transaction-scoped admission gate shared by hosted sign-up and hosted quotas."""
from __future__ import annotations

from sqlalchemy import insert, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import SettingEntry, new_id, utcnow

_SCOPE_TYPE = "system"
_SCOPE_ID = "global"


def lock_gate(db: Session, key: str) -> None:
    """Hold an exclusive lock on a named gate until the caller's transaction ends.

    Counting rows and then inserting one is only a real limit when no other
    transaction can count in between. Every hosted admission decision takes its
    gate before it reads the rows it is about to judge: the write serializes
    callers through the database write lock on SQLite and through a row lock on
    PostgreSQL. The caller's commit or rollback releases it.
    """
    touch = (
        update(SettingEntry)
        .where(
            SettingEntry.scope_type == _SCOPE_TYPE,
            SettingEntry.scope_id == _SCOPE_ID,
            SettingEntry.key == key,
        )
        .values(updated_at=utcnow())
        .execution_options(synchronize_session=False)
    )
    if db.execute(touch).rowcount:
        return
    # Flush the caller's own pending rows first so that their errors are never
    # mistaken for a lost race on the gate row.
    db.flush()
    now = utcnow()
    try:
        with db.begin_nested():
            db.execute(
                insert(SettingEntry).values(
                    id=new_id("set"),
                    scope_type=_SCOPE_TYPE,
                    scope_id=_SCOPE_ID,
                    key=key,
                    value_json="true",
                    created_at=now,
                    updated_at=now,
                )
            )
    except IntegrityError:
        pass
    db.execute(touch)
