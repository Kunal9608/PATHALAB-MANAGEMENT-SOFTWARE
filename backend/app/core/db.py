"""
Database engine, session factory, and base model.
"""
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker, DeclarativeBase
from sqlalchemy.pool import NullPool, QueuePool
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))))
from backend.app.config import settings


class Base(DeclarativeBase):
    pass


# Dialect compatibility: Enable SQLite compilation for PostgreSQL-specific column types (used in tests/migrations)
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.dialects.postgresql import BYTEA, INET, JSONB

@compiles(BYTEA, "sqlite")
def _compile_bytea_sqlite(type_, compiler, **kw):
    return "BLOB"

@compiles(INET, "sqlite")
def _compile_inet_sqlite(type_, compiler, **kw):
    return "VARCHAR(45)"

@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "JSON"



import time
import logging

logger = logging.getLogger("akriti.db")

is_sqlite = settings.DATABASE_URL.startswith("sqlite")

engine_kwargs = {
    "poolclass": QueuePool if not is_sqlite else (NullPool if settings.DATABASE_URL not in ("sqlite://", "sqlite:///:memory:") else None),
    "echo": False,
}

if not is_sqlite:
    db_provider = (settings.DB_PROVIDER or "auto").strip().lower()
    db_pooler_mode = (settings.DB_POOLER_MODE or "auto").strip().lower()
    is_constrained_cloud = (
        db_provider in ("supabase", "aiven", "voroa", "render")
        or (
            db_provider == "auto"
            and (
                "aivencloud.com" in settings.DATABASE_URL
                or "getvoroa.com" in settings.DATABASE_URL
                or "supabase" in settings.DATABASE_URL
                or "render.com" in settings.DATABASE_URL
                or "neon.tech" in settings.DATABASE_URL
            )
        )
    )
    is_transaction_pooler = (
        db_pooler_mode == "transaction"
        or (
            db_pooler_mode == "auto"
            and "pooler.supabase.com" in settings.DATABASE_URL
            and ":6543" in settings.DATABASE_URL
        )
    )
    if is_constrained_cloud:
        # Cloud PostgreSQL providers (Supabase, Aiven, Voroa) enforce an upstream connection limit (typically 15-20 clients).
        # Keeping local pool at 4 base + 2 overflow = 6 max connections per worker ensures
        # multi-worker deployments and tests stay safely within budget with ample headroom.
        p_size = settings.DB_POOL_SIZE if settings.DB_POOL_SIZE is not None else 4
        p_overflow = settings.DB_MAX_OVERFLOW if settings.DB_MAX_OVERFLOW is not None else 2
        p_timeout = settings.DB_POOL_TIMEOUT if settings.DB_POOL_TIMEOUT is not None else 30
    else:
        p_size = settings.DB_POOL_SIZE if settings.DB_POOL_SIZE is not None else 10
        p_overflow = settings.DB_MAX_OVERFLOW if settings.DB_MAX_OVERFLOW is not None else 5
        p_timeout = settings.DB_POOL_TIMEOUT if settings.DB_POOL_TIMEOUT is not None else 45

    p_recycle = settings.DB_POOL_RECYCLE

    pg_connect_args = {
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 5,
    }
    if not is_transaction_pooler:
        timeout_opts = []
        if settings.DB_STATEMENT_TIMEOUT_MS > 0:
            timeout_opts.append(f"-c statement_timeout={settings.DB_STATEMENT_TIMEOUT_MS}")
        if settings.DB_LOCK_TIMEOUT_MS > 0:
            timeout_opts.append(f"-c lock_timeout={settings.DB_LOCK_TIMEOUT_MS}")
        if settings.DB_IDLE_IN_TX_TIMEOUT_MS > 0:
            timeout_opts.append(f"-c idle_in_transaction_session_timeout={settings.DB_IDLE_IN_TX_TIMEOUT_MS}")
        if timeout_opts:
            pg_connect_args["options"] = " ".join(timeout_opts)

    engine_kwargs.update({
        "pool_size": p_size,
        "max_overflow": p_overflow,
        "pool_timeout": p_timeout,
        "pool_recycle": p_recycle,  # Recycle periodically to prevent stale sockets/leaks on cloud DBs
        "pool_pre_ping": True,
        "pool_use_lifo": True,  # Reuse most recently used connections first to allow idle overflow connections to close
        "connect_args": pg_connect_args,
    })
else:
    engine_kwargs.update({
        "connect_args": {"check_same_thread": False, "timeout": 30}
    })

engine = create_engine(settings.DATABASE_URL, **engine_kwargs)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@event.listens_for(engine, "before_cursor_execute")
def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
    conn.info.setdefault("query_start_time", []).append(time.time())


@event.listens_for(engine, "after_cursor_execute")
def after_cursor_execute(conn, cursor, statement, parameters, context, executemany):
    times = conn.info.get("query_start_time", [])
    if times:
        start_time = times.pop(-1)
        duration = time.time() - start_time
        clean_stmt = statement.strip()
        if duration > 2.5 and not clean_stmt.startswith("SELECT 1"):  # Log actual slow queries exceeding 2.5s
            param_count = len(parameters) if parameters is not None and hasattr(parameters, "__len__") else (1 if parameters else 0)
            logger.warning(
                f"SLOW SQL [{duration:.3f}s]: {clean_stmt[:200]} | param_count: {param_count}"
            )


@event.listens_for(engine, "checkout")
def receive_checkout(dbapi_connection, connection_record, connection_proxy):
    connection_record.info["checkout_time"] = time.time()


@event.listens_for(engine, "checkin")
def receive_checkin(dbapi_connection, connection_record):
    checkout_time = connection_record.info.pop("checkout_time", None)
    if checkout_time:
        duration = time.time() - checkout_time
        if duration > 5.0:
            logger.warning(
                f"LONG CONNECTION HOLD [{duration:.3f}s]: Database connection was checked out for >5s"
            )


def get_pool_status() -> dict:
    """Return runtime connection pool statistics for health & monitoring."""
    if is_sqlite or not hasattr(engine, "pool"):
        return {"status": "sqlite_or_no_pool"}
    pool = engine.pool
    return {
        "pool_size": pool.size(),
        "checkedin": pool.checkedin(),
        "checkedout": pool.checkedout(),
        "overflow": pool.overflow(),
        "total_connections": pool.checkedin() + pool.checkedout(),
    }


def set_db_rls_context(db, current_user) -> None:
    """Bind current authenticated user identity and role into transaction-local PostgreSQL GUCs in 1 round trip."""
    if current_user is None or is_sqlite:
        return
    try:
        from sqlalchemy import text as _rls_text
        uid = str(getattr(current_user, "id", "") or "")
        role_val = getattr(getattr(current_user, "role", None), "value", getattr(current_user, "role", "")) or ""
        scope_val = getattr(getattr(current_user, "view_scope", None), "value", getattr(current_user, "view_scope", "own")) or "own"
        db.execute(
            _rls_text(
                "SELECT "
                "set_config('app.current_user_id', :uid, true), "
                "set_config('app.current_role', :r, true), "
                "set_config('app.current_view_scope', :s, true)"
            ),
            {"uid": uid, "r": str(role_val), "s": str(scope_val)},
        )
    except Exception as exc:
        logger.critical("Failed to bind PostgreSQL RLS context for user %s: %s", getattr(current_user, "id", None), exc)
        raise


def get_db():
    """FastAPI dependency — yields a DB session and ensures it's closed."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def enable_pgvector(db_session):
    """Enable pgvector extension if available."""
    try:
        db_session.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        db_session.execute(text("CREATE EXTENSION IF NOT EXISTS pgcrypto"))
        db_session.commit()
    except Exception:
        db_session.rollback()


def init_db():
    """Create all tables (used in development/testing; production uses Alembic migrations)."""
    if getattr(settings, "is_production", False):
        logger.info("Production mode: skipping Base.metadata.create_all() — schema evolution is driven via Alembic.")
        return

    from backend.app.models import (  # noqa: F401 — import all models for metadata
        user, patient, patient_test,
        test, test_price_history, doctor, franchise, report, expense,
        login_history, active_session, audit_log, otp_request,
        test_parameter, patient_test_result, cached_patient_registration,
        admin_vault_item, copilot_message, corporate_billing, reliability, payment
    )
    Base.metadata.create_all(bind=engine)
    if not is_sqlite:
        try:
            from datetime import datetime, timezone
            curr_yr = datetime.now(timezone.utc).year
            with engine.connect() as conn:
                conn.execute(text(f"CREATE SEQUENCE IF NOT EXISTS patient_seq_{curr_yr} START 1"))
                conn.execute(text(f"CREATE SEQUENCE IF NOT EXISTS patient_seq_{curr_yr + 1} START 1"))
                # Ensure encrypted corporate_companies columns are TEXT (not narrow VARCHAR(20))
                conn.execute(text("""
                    DO $$
                    BEGIN
                        IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_name = 'corporate_companies') THEN
                            ALTER TABLE corporate_companies
                                ALTER COLUMN phone TYPE TEXT,
                                ALTER COLUMN alternate_phone TYPE TEXT,
                                ALTER COLUMN address_line1 TYPE TEXT,
                                ALTER COLUMN address_line2 TYPE TEXT,
                                ALTER COLUMN gstin TYPE TEXT,
                                ALTER COLUMN pan TYPE TEXT,
                                ALTER COLUMN registration_number TYPE TEXT;
                        END IF;
                    END $$;
                """))
                conn.commit()
        except Exception as e:
            logger.debug(f"Sequence pre-creation notice: {e}")
