"""Enable Row-Level Security on corporate_payment_links.

Revision ID: j1f2a3b4c5d6
Revises: i0e1f2a3b4c5
Create Date: 2026-11-29 22:22:00.000000
"""
from typing import Sequence, Union
from alembic import op

revision: str = "j1f2a3b4c5d6"
down_revision: Union[str, Sequence[str], None] = "i0e1f2a3b4c5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE public.corporate_payment_links ENABLE ROW LEVEL SECURITY;")

    op.execute(
        """
        DROP POLICY IF EXISTS corporate_payment_links_select_policy ON public.corporate_payment_links;
        CREATE POLICY corporate_payment_links_select_policy ON public.corporate_payment_links
        FOR SELECT TO PUBLIC
        USING (public.app_is_trusted_backend() OR public.app_current_role() = 'admin');
        """
    )
    op.execute(
        """
        DROP POLICY IF EXISTS corporate_payment_links_insert_policy ON public.corporate_payment_links;
        CREATE POLICY corporate_payment_links_insert_policy ON public.corporate_payment_links
        FOR INSERT TO PUBLIC
        WITH CHECK (public.app_is_trusted_backend() OR public.app_current_role() = 'admin');
        """
    )
    op.execute(
        """
        DROP POLICY IF EXISTS corporate_payment_links_update_policy ON public.corporate_payment_links;
        CREATE POLICY corporate_payment_links_update_policy ON public.corporate_payment_links
        FOR UPDATE TO PUBLIC
        USING (public.app_is_trusted_backend() OR public.app_current_role() = 'admin')
        WITH CHECK (public.app_is_trusted_backend() OR public.app_current_role() = 'admin');
        """
    )
    op.execute(
        """
        DROP POLICY IF EXISTS corporate_payment_links_delete_policy ON public.corporate_payment_links;
        CREATE POLICY corporate_payment_links_delete_policy ON public.corporate_payment_links
        FOR DELETE TO PUBLIC
        USING (public.app_is_trusted_backend() OR public.app_current_role() = 'admin');
        """
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS corporate_payment_links_delete_policy ON public.corporate_payment_links;")
    op.execute("DROP POLICY IF EXISTS corporate_payment_links_update_policy ON public.corporate_payment_links;")
    op.execute("DROP POLICY IF EXISTS corporate_payment_links_insert_policy ON public.corporate_payment_links;")
    op.execute("DROP POLICY IF EXISTS corporate_payment_links_select_policy ON public.corporate_payment_links;")
    op.execute("ALTER TABLE public.corporate_payment_links DISABLE ROW LEVEL SECURITY;")
