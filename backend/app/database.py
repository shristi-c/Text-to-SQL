import os
import json
from threading import Lock

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker


BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_FILE = os.path.join(BASE_DIR, ".env")

load_dotenv(ENV_FILE)

DATABASE_URL = os.getenv("DATABASE_URL")

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is not set")


engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
)


SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
)

_query_history_schema_lock = Lock()
_query_history_schema_ready = False


def _ensure_query_history_domain_can_store_dataset_ids():
    """Widen the legacy domain column for UUID dataset identifiers.

    Older deployments created this column as VARCHAR(20), which is enough for
    the built-in domain names but too short for uploaded dataset UUIDs.
    Widening to TEXT preserves existing rows and is safe to run repeatedly.
    """
    global _query_history_schema_ready
    if _query_history_schema_ready:
        return
    with _query_history_schema_lock:
        if _query_history_schema_ready:
            return
        with engine.begin() as connection:
            connection.execute(text("SELECT pg_advisory_xact_lock(8675309, 1)"))
            column_type = connection.execute(text("""
                SELECT data_type
                FROM information_schema.columns
                WHERE table_schema = 'app'
                  AND table_name = 'query_history'
                  AND column_name = 'domain'
            """)).scalar_one_or_none()
            if column_type and column_type != "text":
                connection.execute(text("""
                    ALTER TABLE app.query_history
                    ALTER COLUMN domain TYPE TEXT
                """))

            constraint_definition = connection.execute(text("""
                SELECT pg_get_constraintdef(oid)
                FROM pg_constraint
                WHERE conrelid = 'app.query_history'::regclass
                  AND conname = 'query_history_domain_check'
            """)).scalar_one_or_none()
            if constraint_definition and "~*" not in constraint_definition:
                connection.execute(text("""
                    ALTER TABLE app.query_history
                    DROP CONSTRAINT query_history_domain_check
                """))
                constraint_definition = None
            if not constraint_definition:
                connection.execute(text("""
                    ALTER TABLE app.query_history
                    ADD CONSTRAINT query_history_domain_check
                    CHECK (
                        domain IN ('it', 'retail', 'airline')
                        OR domain ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
                    )
                """))
        _query_history_schema_ready = True


def get_db():
    db = SessionLocal()

    try:
        yield db
    finally:
        db.close()


def save_query_history(
    question,
    domain,
    sql,
    answer,
    result,
    row_count,
    execution_time_ms,
    original_sql=None,
    original_error=None,
    corrected=False,
):
    _ensure_query_history_domain_can_store_dataset_ids()
    with engine.begin() as connection:
        connection.execute(
            text("""
                INSERT INTO app.query_history (
                    question,
                    domain,
                    sql,
                    answer,
                    result,
                    row_count,
                    execution_time_ms,
                    original_sql,
                    original_error,
                    corrected
                )
                VALUES (
                    :question,
                    :domain,
                    :sql,
                    :answer,
                    CAST(:result AS JSONB),
                    :row_count,
                    :execution_time_ms,
                    :original_sql,
                    :original_error,
                    :corrected
                )
            """),
            {
                "question": question,
                "domain": domain,
                "sql": sql,
                "answer": answer,
                "result": json.dumps(result, default=str),
                "row_count": row_count,
                "execution_time_ms": execution_time_ms,
                "original_sql": original_sql,
                "original_error": original_error,
                "corrected": corrected,
            },
        )


def get_query_history(limit=50, domain=None):
    with engine.connect() as connection:
        result = connection.execute(
            text("""
                SELECT
                    id,
                    question,
                    domain,
                    sql,
                    answer,
                    result,
                    row_count,
                    execution_time_ms,
                    original_sql,
                    original_error,
                    corrected,
                    created_at
                FROM app.query_history
                WHERE (
                    (CAST(:domain AS TEXT) IS NULL AND domain IN ('it', 'retail', 'airline'))
                    OR domain = :domain
                )
                ORDER BY created_at DESC
                LIMIT :limit
            """),
            {
                "limit": limit,
                "domain": domain,
            },
        )

        rows = result.mappings().all()

    return [dict(row) for row in rows]
