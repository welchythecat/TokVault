"""sound cover media role

Adds the ``sound_cover`` value to the ``mediakind`` enum so the artwork of a post's
attached sound can be stored separately from the post's own cover image. (Alembic
cannot autogenerate enum-label changes: PostgreSQL enum labels are not part of
table reflection.)

Revision ID: e31cdd849deb
Revises: 32854eadd527
Create Date: 2026-12-07
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "e31cdd849deb"
down_revision: Union[str, None] = "32854eadd527"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ADD VALUE cannot run inside a transaction block on older PostgreSQL versions;
    # on PostgreSQL 12+ it is allowed, and IF NOT EXISTS makes re-runs harmless.
    op.execute("ALTER TYPE mediakind ADD VALUE IF NOT EXISTS 'sound_cover' AFTER 'cover'")


def downgrade() -> None:
    # PostgreSQL cannot remove a value from an enum. If the label is unused it is
    # left in place; if rows reference it, the downgrade would fail, which is the
    # correct outcome -- those rows would otherwise be silently relabelled.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM snapshot_media WHERE role = 'sound_cover') THEN
                RAISE EXCEPTION 'cannot downgrade: snapshot_media rows use sound_cover';
            END IF;
        END $$;
        """
    )
