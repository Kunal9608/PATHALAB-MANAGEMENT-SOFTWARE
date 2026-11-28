"""widen encrypted corporate_companies columns to TEXT

Revision ID: c4d5e6f7a8b9
Revises: b3c4d5e6f7a8
Create Date: 2026-11-28 13:10:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.engine.reflection import Inspector


# revision identifiers, used by Alembic.
revision = 'c4d5e6f7a8b9'
down_revision = 'b3c4d5e6f7a8'
branch_labels = None
depends_on = None


_ENCRYPTED_COLS = [
    ("phone", False),
    ("alternate_phone", True),
    ("address_line1", False),
    ("address_line2", True),
    ("gstin", True),
    ("pan", True),
    ("registration_number", True),
]


def upgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name != "postgresql":
        return

    inspector = Inspector.from_engine(conn)
    if "corporate_companies" not in inspector.get_table_names():
        return

    for col_name, nullable in _ENCRYPTED_COLS:
        op.alter_column(
            "corporate_companies",
            col_name,
            existing_type=sa.String(255),
            type_=sa.Text(),
            existing_nullable=nullable,
        )


def downgrade() -> None:
    # Intentionally non-destructive: encrypted ciphertext exceeds VARCHAR(20).
    pass
