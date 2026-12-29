"""store user emails in lowercase, as the application now looks them up

Fails if a company has two users whose emails differ only by case: merge them first.

Revision ID: 012_lowercase_emails
Revises: 011_booking_integrity
Create Date: 2026-12-29

"""

from collections.abc import Sequence

from alembic import op

revision: str = "012_lowercase_emails"
down_revision: str | None = "011_booking_integrity"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("UPDATE users SET email = lower(email) WHERE email <> lower(email)")


def downgrade() -> None:
    pass  # The original casing is not kept.
