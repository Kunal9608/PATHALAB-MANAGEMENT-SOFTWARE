"""Add can_create_admins, yearly_admin_counters with RLS, admin_create OTP enum, and backfill admin codes.

Revision ID: k2a3b4c5d6e7
Revises: j1f2a3b4c5d6
Create Date: 2026-11-30 22:50:00.000000
"""
from datetime import datetime, timezone
import re
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "k2a3b4c5d6e7"
down_revision: Union[str, Sequence[str], None] = "j1f2a3b4c5d6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name

    if dialect == "postgresql":
        with op.get_context().autocommit_block():
            op.execute("ALTER TYPE otp_purpose_enum ADD VALUE IF NOT EXISTS 'admin_create'")

    inspector = sa.inspect(bind)
    existing_user_cols = {c["name"] for c in inspector.get_columns("users")}
    if "can_create_admins" not in existing_user_cols:
        op.add_column(
            "users",
            sa.Column(
                "can_create_admins",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false"),
            ),
        )

    # Preserve admin-creation authority for all existing administrators
    op.execute(sa.text("UPDATE users SET can_create_admins = true WHERE role = 'admin'"))

    existing_tables = set(inspector.get_table_names())
    if "yearly_admin_counters" not in existing_tables:
        op.create_table(
            "yearly_admin_counters",
            sa.Column("year", sa.Integer(), primary_key=True),
            sa.Column("last_seq", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("now()"),
            ),
        )

    if dialect == "postgresql":
        op.execute("ALTER TABLE public.yearly_admin_counters ENABLE ROW LEVEL SECURITY;")
        op.execute(
            """
            DROP POLICY IF EXISTS yearly_admin_counters_rls_policy ON public.yearly_admin_counters;
            CREATE POLICY yearly_admin_counters_rls_policy ON public.yearly_admin_counters
            FOR ALL TO PUBLIC
            USING (public.app_is_trusted_backend() OR public.app_current_role() = 'admin')
            WITH CHECK (public.app_is_trusted_backend() OR public.app_current_role() = 'admin');
            """
        )

    # Backfill ADM{yy}{seq} for existing admins missing an ADM code and sync yearly_admin_counters
    rows = bind.execute(
        sa.text(
            "SELECT id, staff_code, created_at FROM users WHERE role = 'admin' ORDER BY created_at ASC, id ASC"
        )
    ).fetchall()

    year_max_seq: dict[int, int] = {}
    adm_pattern = re.compile(r"^ADM(\d{2})(\d+)$")
    missing_rows = []
    for row in rows:
        code = (row[1] or "").strip()
        m = adm_pattern.match(code)
        if m:
            yr = 2000 + int(m.group(1))
            seq = int(m.group(2))
            if seq > year_max_seq.get(yr, 0):
                year_max_seq[yr] = seq
        elif not code:
            missing_rows.append(row)

    now_year = datetime.now(timezone.utc).year
    for row in missing_rows:
        created_at = row[2]
        yr = created_at.year if isinstance(created_at, datetime) else now_year
        if yr < 2000:
            yr = now_year
        next_seq = year_max_seq.get(yr, 0) + 1
        year_max_seq[yr] = next_seq
        new_code = f"ADM{str(yr)[-2:]}{str(next_seq).zfill(3)}"
        bind.execute(
            sa.text("UPDATE users SET staff_code = :code WHERE id = :uid"),
            {"code": new_code, "uid": row[0]},
        )

    for yr, max_seq in year_max_seq.items():
        if dialect == "postgresql":
            bind.execute(
                sa.text(
                    """
                    INSERT INTO yearly_admin_counters (year, last_seq, updated_at)
                    VALUES (:yr, :seq, now())
                    ON CONFLICT (year) DO UPDATE
                        SET last_seq = GREATEST(yearly_admin_counters.last_seq, EXCLUDED.last_seq),
                            updated_at = now()
                    """
                ),
                {"yr": yr, "seq": max_seq},
            )
        else:
            existing = bind.execute(
                sa.text("SELECT last_seq FROM yearly_admin_counters WHERE year = :yr"),
                {"yr": yr},
            ).scalar()
            if existing is None:
                bind.execute(
                    sa.text(
                        "INSERT INTO yearly_admin_counters (year, last_seq, updated_at) VALUES (:yr, :seq, CURRENT_TIMESTAMP)"
                    ),
                    {"yr": yr, "seq": max_seq},
                )
            elif existing < max_seq:
                bind.execute(
                    sa.text("UPDATE yearly_admin_counters SET last_seq = :seq WHERE year = :yr"),
                    {"yr": yr, "seq": max_seq},
                )


def downgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name
    inspector = sa.inspect(bind)

    if "yearly_admin_counters" in inspector.get_table_names():
        if dialect == "postgresql":
            op.execute("DROP POLICY IF EXISTS yearly_admin_counters_rls_policy ON public.yearly_admin_counters;")
            op.execute("ALTER TABLE public.yearly_admin_counters DISABLE ROW LEVEL SECURITY;")
        op.drop_table("yearly_admin_counters")

    existing_user_cols = {c["name"] for c in inspector.get_columns("users")}
    if "can_create_admins" in existing_user_cols:
        op.drop_column("users", "can_create_admins")
