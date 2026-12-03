import json
import os
import re
from contextlib import contextmanager

import psycopg2
import psycopg2.extras


def _db_url() -> str:
    url = os.environ.get("DATABASE_URL", "")
    # psycopg2 requires postgresql://, Railway provides postgres://
    return url.replace("postgres://", "postgresql://", 1) if url.startswith("postgres://") else url


@contextmanager
def _conn():
    conn = psycopg2.connect(_db_url())
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS seen_articles (
                    id TEXT PRIMARY KEY,
                    seen_at TIMESTAMP DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS pipeline_runs (
                    id SERIAL PRIMARY KEY,
                    run_at TIMESTAMP DEFAULT NOW(),
                    articles_fetched INTEGER DEFAULT 0,
                    articles_new INTEGER DEFAULT 0,
                    articles_classified INTEGER DEFAULT 0,
                    articles_enriched INTEGER DEFAULT 0,
                    articles_routed INTEGER DEFAULT 0,
                    duration_seconds REAL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS article_events (
                    article_id TEXT PRIMARY KEY,
                    run_id INTEGER NOT NULL,
                    feed_name TEXT,
                    company_name TEXT,
                    erp_likelihood INTEGER,
                    erp_signals TEXT,
                    in_tam_geography INTEGER,
                    firmographics_score REAL,
                    should_route INTEGER,
                    exclusion_reason TEXT,
                    hq_state TEXT,
                    hq_country TEXT,
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """)
            # Backfill columns for the leads page (added after initial launch)
            cur.execute("ALTER TABLE article_events ADD COLUMN IF NOT EXISTS article_url TEXT")
            cur.execute("ALTER TABLE article_events ADD COLUMN IF NOT EXISTS article_title TEXT")
            cur.execute("ALTER TABLE article_events ADD COLUMN IF NOT EXISTS website TEXT")
            cur.execute("ALTER TABLE article_events ADD COLUMN IF NOT EXISTS employee_count TEXT")
            cur.execute("ALTER TABLE article_events ADD COLUMN IF NOT EXISTS estimated_revenue TEXT")
            cur.execute("ALTER TABLE article_events ADD COLUMN IF NOT EXISTS industry TEXT")
            cur.execute("ALTER TABLE article_events ADD COLUMN IF NOT EXISTS signal_summary TEXT")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS company_cache (
                    company_key TEXT PRIMARY KEY,
                    data JSONB NOT NULL,
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """)
            # Prune old analytics data
            cur.execute("DELETE FROM seen_articles WHERE seen_at < NOW() - INTERVAL '30 days'")
            cur.execute("DELETE FROM pipeline_runs WHERE run_at < NOW() - INTERVAL '60 days'")
            cur.execute("DELETE FROM article_events WHERE created_at < NOW() - INTERVAL '60 days'")


def is_seen(article_id: str) -> bool:
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM seen_articles WHERE id = %s", (article_id,))
            return cur.fetchone() is not None


_COMPANY_SUFFIXES = {"inc", "incorporated", "llc", "ltd", "limited", "corp", "corporation",
                     "co", "company", "holdings", "group", "the"}


def _normalize_company(name: str) -> str:
    words = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower()).split()
    return " ".join(w for w in words if w not in _COMPANY_SUFFIXES)


def was_recently_routed(company_name: str, days: int = 14) -> bool:
    """True if this company (or a name variant, e.g. 'Talus Bio' / 'Talus Bioscience, Inc.') routed recently."""
    target = _normalize_company(company_name)
    if not target:
        return False
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT company_name FROM article_events "
                "WHERE should_route = 1 AND created_at >= NOW() - %s * INTERVAL '1 day'",
                (days,),
            )
            for (name,) in cur.fetchall():
                other = _normalize_company(name)
                if other == target or (
                    min(len(other), len(target)) >= 6
                    and (other.startswith(target) or target.startswith(other))
                ):
                    return True
    return False


def mark_seen(article_id: str):
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO seen_articles (id) VALUES (%s) ON CONFLICT DO NOTHING",
                (article_id,),
            )


def start_run() -> int:
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO pipeline_runs (run_at) VALUES (NOW()) RETURNING id")
            return cur.fetchone()[0]


def finish_run(
    run_id: int,
    fetched: int,
    new: int,
    classified: int,
    enriched: int,
    routed: int,
    duration: float,
):
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE pipeline_runs
                SET articles_fetched=%s, articles_new=%s, articles_classified=%s,
                    articles_enriched=%s, articles_routed=%s, duration_seconds=%s
                WHERE id=%s
                """,
                (fetched, new, classified, enriched, routed, round(duration, 2), run_id),
            )


def record_article_event(run_id: int, article: dict, result: dict):
    location = result.get("location") or {}
    enrichment = result.get("enrichment") or {}
    hq_state = location.get("state_or_province") or enrichment.get("hq_state_or_province")
    hq_country = location.get("country") or enrichment.get("hq_country")
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO article_events (
                    article_id, run_id, feed_name, company_name,
                    erp_likelihood, erp_signals, in_tam_geography,
                    firmographics_score, should_route, exclusion_reason,
                    hq_state, hq_country, article_url, article_title,
                    website, employee_count, estimated_revenue, industry,
                    signal_summary
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (article_id) DO NOTHING
                """,
                (
                    article["id"],
                    run_id,
                    article.get("source"),
                    result.get("company_name"),
                    result.get("erp_likelihood"),
                    json.dumps(result.get("erp_signals") or []),
                    1 if result.get("in_tam_geography") else 0,
                    result.get("firmographics_score"),
                    1 if result.get("should_route") else 0,
                    result.get("exclusion_reason"),
                    hq_state,
                    hq_country,
                    article.get("url"),
                    article.get("title"),
                    enrichment.get("website"),
                    enrichment.get("employee_count"),
                    enrichment.get("estimated_revenue") or result.get("revenue_estimate"),
                    result.get("sub_industry") or enrichment.get("industry"),
                    result.get("signal_summary"),
                ),
            )


def get_cached_company(company_key: str) -> dict | None:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT data FROM company_cache WHERE company_key = %s", (company_key,))
            row = cur.fetchone()
            return dict(row["data"]) if row else None


def set_cached_company(company_key: str, data: dict):
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO company_cache (company_key, data) VALUES (%s, %s)
                ON CONFLICT (company_key) DO UPDATE SET data = EXCLUDED.data
                """,
                (company_key, json.dumps(data)),
            )
