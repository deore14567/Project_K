"""
Database engine and session management.
Uses SQLAlchemy ORM with a PostgreSQL cloud database (Aiven / Neon / etc.).
"""
import os
from typing import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base, Session

from .config import settings

# `pool_pre_ping` enables connection health checks before use — important
# for serverless / cloud PostgreSQL where idle connections may be dropped.
# `pool_recycle` keeps connections fresh (Aiven/Neon typically drop at 30 min).
# On Vercel (serverless), we use a small pool with NullPool fallback so each
# invocation can get a fresh connection without leaking sockets.
_db_url = settings.DATABASE_URL
_is_sqlite = _db_url.startswith("sqlite")

if _is_sqlite:
    # SQLite (local dev / tests) — no pooling needed
    engine = create_engine(_db_url, connect_args={"check_same_thread": False})
else:
    # PostgreSQL
    # On Vercel serverless, use NullPool to avoid leaking connections across
    # invocations. NullPool is stateless — opens a fresh connection per request
    # and closes it when returned to the pool.
    _is_serverless = bool(os.environ.get("VERCEL") or os.environ.get("AWS_EXECUTION_ENV"))

    if _is_serverless:
        from sqlalchemy.pool import NullPool
        engine = create_engine(
            _db_url,
            poolclass=NullPool,
            pool_pre_ping=True,
            echo=False,
        )
    else:
        # Long-lived server (uvicorn / Railway / VPS) — use a real pool
        engine = create_engine(
            _db_url,
            pool_pre_ping=True,
            pool_recycle=1800,        # 30 minutes — Aiven drops idle conns
            pool_size=5,
            max_overflow=10,
            pool_timeout=30,
            echo=False,
        )

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency that yields a scoped DB session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """Create all tables (idempotent). Called on application startup."""
    # Import models so SQLAlchemy registers them on Base.metadata.
    from . import models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    _auto_migrate(engine)


def _auto_migrate(eng) -> None:
    """Auto-migrate the database schema.

    Handles two cases:
    1. ADD COLUMN — columns that exist in the ORM but are missing in the DB.
    2. ALTER COLUMN TYPE — columns that are too short (e.g. VARCHAR(32) → VARCHAR(255))
       to prevent 'value too long for type character varying(N)' errors.

    Safe to run repeatedly (checks current schema before making changes).
    """
    from sqlalchemy import text, inspect
    try:
        inspector = inspect(eng)
        if not inspector.has_table("residents"):
            return  # Fresh DB — create_all already made everything

        existing_cols = {c["name"] for c in inspector.get_columns("residents")}

        # Columns that need to be ADDED if missing
        needed_new_columns = {
            "farmer_id": "VARCHAR(255)",
            "gat_number": "VARCHAR(255)",
        }

        # Columns that need their TYPE widened (fixes StringDataRightTruncation)
        # Only applies to PostgreSQL — SQLite doesn't enforce VARCHAR lengths
        is_postgres = eng.dialect.name == "postgresql"
        widen_columns = {
            "resident_id": "VARCHAR(64)",
            "gender": "VARCHAR(32)",
            "mobile_number": "VARCHAR(32)",
            "alternate_number": "VARCHAR(32)",
            "pin_code": "VARCHAR(20)",
            "ward_number": "VARCHAR(255)",
            "pan_number": "VARCHAR(64)",
            "voter_id": "VARCHAR(255)",
            "ration_card_number": "VARCHAR(255)",
            "farmer_id": "VARCHAR(255)",
            "gat_number": "VARCHAR(255)",
            "religion": "VARCHAR(128)",
            "category": "VARCHAR(128)",
            "caste": "VARCHAR(255)",
            "family_id": "VARCHAR(64)",
        }

        with eng.begin() as conn:
            # 1. Add missing columns
            for col_name, col_type in needed_new_columns.items():
                if col_name not in existing_cols:
                    conn.execute(text(
                        f'ALTER TABLE residents ADD COLUMN "{col_name}" {col_type}'
                    ))

            # 2. Widen existing columns (PostgreSQL only)
            if is_postgres:
                for col_name, new_type in widen_columns.items():
                    if col_name in existing_cols:
                        try:
                            conn.execute(text(
                                f'ALTER TABLE residents ALTER COLUMN "{col_name}" TYPE {new_type}'
                            ))
                        except Exception:
                            # Column might already be the right type, or
                            # another constraint prevents alteration — skip
                            pass
    except Exception as e:
        import logging
        logging.getLogger("village_setu").warning(f"Auto-migrate skipped: {e}")


def seed_admin_if_missing() -> None:
    """Create the bootstrap admin user + hidden super admin if missing."""
    from . import models, auth
    from .config import settings
    import secrets as _secrets

    db = SessionLocal()
    try:
        # Ensure roles exist
        for role_name, role_desc in [
            ("admin", "Full access"),
            ("operator", "Limited access"),
            ("super_admin", "Hidden super administrator — no audit logs"),
        ]:
            role = db.query(models.Role).filter(models.Role.name == role_name).first()
            if not role:
                role = models.Role(name=role_name, description=role_desc)
                db.add(role)
                db.commit()
                db.refresh(role)

        admin_role = db.query(models.Role).filter(models.Role.name == "admin").first()
        operator_role = db.query(models.Role).filter(models.Role.name == "operator").first()
        super_admin_role = db.query(models.Role).filter(models.Role.name == "super_admin").first()

        # Seed regular admin
        existing = db.query(models.User).filter(models.User.email == settings.ADMIN_EMAIL).first()
        if not existing:
            user = models.User(
                email=settings.ADMIN_EMAIL,
                full_name="System Administrator",
                password_hash=auth.hash_password(settings.ADMIN_PASSWORD),
                role_id=admin_role.id,
                is_active=True,
            )
            db.add(user)
            db.commit()

        # Seed hidden super admin — Rohit Deore
        # Password is set via /api/auth/setup-super-admin using a secret key.
        # Initial password is a random 64-char string that nobody knows.
        super_email = "rohit.deore@ashapuricomputer.in"
        super_existing = db.query(models.User).filter(models.User.email == super_email).first()
        if not super_existing:
            random_pw = _secrets.token_urlsafe(48)  # unusable until set via key
            super_user = models.User(
                email=super_email,
                full_name="Rohit Deore",
                password_hash=auth.hash_password(random_pw),
                role_id=super_admin_role.id,
                is_active=True,
            )
            db.add(super_user)
            db.commit()
    finally:
        db.close()
