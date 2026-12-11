"""PostgreSQL database layer, schema migrations, exhibition schedule, and ranking engine."""

from __future__ import annotations

import atexit
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import psycopg
from dotenv import load_dotenv
from psycopg import Connection, errors, sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from ranking import StandDocument, analyze_sentiment_keywords, compute_global_ranking

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

WIB = timezone(timedelta(hours=7))
RANKING_INTERVAL_SECONDS = 3600  # 1 hour

CLASS_ORDER = ("Kelas C", "Kelas B", "Kelas A")
DEFAULT_CLASS_SCHEDULES: dict[str, dict[str, str]] = {
    "Kelas C": {"present_start": "08:00", "present_end": "10:00", "close_reminder": "12:00"},
    "Kelas B": {"present_start": "12:00", "present_end": "13:30", "close_reminder": "14:00"},
    "Kelas A": {"present_start": "14:00", "present_end": "16:00", "close_reminder": "16:00"},
}
_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


DEFAULT_SITE_CONFIG: dict[str, Any] = {
    "site_name": "ExpoQuest",
    "event_subtitle": "Presentasi Streaming SI UINSA",
    "page_titles": {
        "index": "ExpoQuest",
        "visitor": "ExpoQuest — Presentasi Streaming",
        "visitor_login": "ExpoQuest — Masuk Penilai",
        "owner": "Dashboard Kelompok — ExpoQuest",
        "owner_login": "Portal Kelompok — ExpoQuest",
        "pj": "Dashboard PJ Kelas — ExpoQuest",
        "pj_login": "Portal PJ Kelas — ExpoQuest",
        "admin": "Dashboard Admin — ExpoQuest",
        "admin_login": "Portal Admin & Dosen — ExpoQuest",
    },
}


def normalize_site_config(raw: Any) -> dict[str, Any]:
    parsed: Any = raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    default_titles = DEFAULT_SITE_CONFIG["page_titles"]
    raw_titles = parsed.get("page_titles") if isinstance(parsed.get("page_titles"), dict) else {}
    site_name = str(parsed.get("site_name") or DEFAULT_SITE_CONFIG["site_name"]).strip()[:80] or DEFAULT_SITE_CONFIG["site_name"]
    event_subtitle = (
        str(parsed.get("event_subtitle") or DEFAULT_SITE_CONFIG["event_subtitle"]).strip()[:140]
        or DEFAULT_SITE_CONFIG["event_subtitle"]
    )
    titles: dict[str, str] = {}
    for key, fallback in default_titles.items():
        val = str(raw_titles.get(key) or fallback).strip()[:120]
        titles[key] = val or fallback
    return {
        "site_name": site_name,
        "event_subtitle": event_subtitle,
        "page_titles": titles,
    }


def normalize_locked_classes(raw: Any) -> dict[str, bool]:
    parsed: Any = raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    return {cls_name: bool(parsed.get(cls_name, False)) for cls_name in CLASS_ORDER}


def normalize_class_schedules(raw: Any) -> dict[str, dict[str, str]]:
    parsed: Any = raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    out: dict[str, dict[str, str]] = {}
    for cls_name in CLASS_ORDER:
        defaults = DEFAULT_CLASS_SCHEDULES[cls_name]
        entry = parsed.get(cls_name) if isinstance(parsed.get(cls_name), dict) else {}
        p_start = str(entry.get("present_start") or defaults["present_start"]).strip()
        p_end = str(entry.get("present_end") or defaults["present_end"]).strip()
        c_rem = str(entry.get("close_reminder") or defaults["close_reminder"]).strip()
        out[cls_name] = {
            "present_start": p_start if _HHMM_RE.match(p_start) else defaults["present_start"],
            "present_end": p_end if _HHMM_RE.match(p_end) else defaults["present_end"],
            "close_reminder": c_rem if _HHMM_RE.match(c_rem) else defaults["close_reminder"],
        }
    return out

_POOL_LOCK = threading.Lock()
_RANKING_LOCK = threading.Lock()
_POOL: ConnectionPool | None = None

UniqueViolation = errors.UniqueViolation


def get_db_config() -> dict[str, Any]:
    """Read split PostgreSQL connection parameters from environment / .env."""
    host = (os.environ.get("DB_HOST") or os.environ.get("PGHOST") or "localhost").strip()
    port = int((os.environ.get("DB_PORT") or os.environ.get("PGPORT") or "5432").strip())
    dbname = (os.environ.get("DB_NAME") or os.environ.get("PGDATABASE") or "pameran").strip()
    user = (os.environ.get("DB_USER") or os.environ.get("PGUSER") or "postgres").strip()
    password = os.environ.get("DB_PASSWORD")
    if password is None:
        password = os.environ.get("PGPASSWORD", "")

    cfg: dict[str, Any] = {
        "host": host,
        "port": port,
        "dbname": dbname,
        "user": user,
    }
    if password != "":
        cfg["password"] = password
    return cfg


def get_conninfo() -> str:
    return make_conninfo(**get_db_config())


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def wib_now() -> datetime:
    return datetime.now(WIB)


def parse_dt(value: datetime | str) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def to_iso(value: datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()
    return str(value)


def get_pool() -> ConnectionPool:
    global _POOL
    if _POOL is None:
        with _POOL_LOCK:
            if _POOL is None:
                _POOL = ConnectionPool(
                    conninfo=get_conninfo(),
                    min_size=2,
                    max_size=28,
                    kwargs={"row_factory": dict_row},
                    open=True,
                )
    return _POOL


def close_pool() -> None:
    global _POOL
    with _POOL_LOCK:
        if _POOL is not None:
            _POOL.close()
            _POOL = None


atexit.register(close_pool)


@contextmanager
def get_conn() -> Iterator[Connection[dict[str, Any]]]:
    with get_pool().connection() as conn:
        yield conn


def hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    if salt is None:
        salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        120_000,
    ).hex()
    return digest, salt


def verify_password(password: str, expected_hash: str | None, salt: str | None) -> bool:
    if not expected_hash or not salt:
        return False
    digest, _ = hash_password(password, salt)
    return hmac.compare_digest(digest, expected_hash)


def _preflight_database() -> None:
    """Fail fast with clear diagnostics and auto-create DB if missing."""
    cfg = get_db_config()
    try:
        with psycopg.connect(make_conninfo(**cfg), connect_timeout=5):
            return
    except errors.OperationalError as exc:
        msg = str(exc)
        target_db = cfg["dbname"]
        if f'database "{target_db}" does not exist' in msg:
            admin_cfg = {**cfg, "dbname": "postgres"}
            with psycopg.connect(make_conninfo(**admin_cfg), autocommit=True, connect_timeout=5) as admin_conn:
                admin_conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target_db)))
            return
        if "password authentication failed" in msg:
            raise RuntimeError(
                f"Password PostgreSQL salah untuk user '{cfg['user']}' "
                f"(DB_HOST={cfg['host']}, DB_PORT={cfg['port']}). "
                "Periksa DB_USER dan DB_PASSWORD di file .env."
            ) from exc
        raise RuntimeError(
            f"Gagal terhubung ke PostgreSQL ({cfg['host']}:{cfg['port']}/{cfg['dbname']}): {msg}"
        ) from exc


def generate_unique_url_slug(stand_code: str) -> str:
    """Generate a static, non-sequential URL slug for a presentation group."""
    cleaned = "".join(ch.lower() if ch.isalnum() else "-" for ch in (stand_code or "grp")).strip("-")
    while "--" in cleaned:
        cleaned = cleaned.replace("--", "-")
    prefix = (cleaned[:14] or "grp").strip("-")
    return f"{prefix}-{secrets.token_hex(3)}"


def _migrate_existing_schema(conn: Connection[dict[str, Any]]) -> None:
    """Safely upgrade existing PostgreSQL tables from earlier versions."""
    # Allow role = 'dosen' and 'pj_kelas' in users
    conn.execute("ALTER TABLE users DROP CONSTRAINT IF EXISTS users_role_check")
    conn.execute(
        "ALTER TABLE users ADD CONSTRAINT users_role_check CHECK (role IN ('visitor', 'owner', 'pj_kelas', 'admin', 'dosen'))"
    )
    conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS nip TEXT")
    conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS assigned_class TEXT")
    conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS device_id TEXT")
    conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_path TEXT")
    conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS has_shared BOOLEAN NOT NULL DEFAULT FALSE")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_device_visitor ON users (device_id) WHERE role = 'visitor' AND device_id IS NOT NULL"
    )

    # Group presentation profile fields (3 classes x 3 sessions + static unique URL slug)
    conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS members TEXT NOT NULL DEFAULT ''")
    conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS members_json TEXT NOT NULL DEFAULT '[]'")
    conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS features TEXT NOT NULL DEFAULT ''")
    conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS user_limit TEXT NOT NULL DEFAULT ''")
    conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS target_users TEXT NOT NULL DEFAULT ''")
    conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS images_json TEXT NOT NULL DEFAULT '[]'")
    conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS url_unlocked BOOLEAN NOT NULL DEFAULT FALSE")
    conn.execute(
        "ALTER TABLE products ADD COLUMN IF NOT EXISTS presentation_status TEXT NOT NULL DEFAULT 'pending'"
    )
    conn.execute("ALTER TABLE products DROP CONSTRAINT IF EXISTS products_presentation_status_check")
    conn.execute(
        "ALTER TABLE products ADD CONSTRAINT products_presentation_status_check CHECK (presentation_status IN ('pending', 'open', 'closed'))"
    )
    conn.execute(
        "UPDATE products SET presentation_status = 'open' WHERE url_unlocked = TRUE AND presentation_status <> 'open'"
    )
    conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS zone TEXT NOT NULL DEFAULT 'Sesi 1'")
    conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS route_order INTEGER NOT NULL DEFAULT 1")
    conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS session_number INTEGER NOT NULL DEFAULT 1")
    conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS url_slug TEXT NOT NULL DEFAULT ''")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_products_url_slug ON products (LOWER(url_slug)) WHERE url_slug <> ''"
    )

    # Ensure route_order is unique within each (category, session_number)
    has_dup_order = conn.execute(
        """
        SELECT 1 FROM products
        GROUP BY category, session_number, route_order
        HAVING COUNT(*) > 1
        LIMIT 1
        """
    ).fetchone()
    if has_dup_order is not None:
        conn.execute(
            """
            WITH ranked AS (
                SELECT id,
                       ROW_NUMBER() OVER (
                           PARTITION BY category, session_number
                           ORDER BY route_order ASC, id ASC
                       ) AS new_order
                FROM products
            )
            UPDATE products p
            SET route_order = ranked.new_order
            FROM ranked
            WHERE p.id = ranked.id AND p.route_order IS DISTINCT FROM ranked.new_order
            """
        )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_products_class_session_order ON products (category, session_number, route_order)"
    )

    # Backfill static url_slug for any group rows missing one
    missing_slugs = conn.execute(
        "SELECT id, stand_code FROM products WHERE url_slug IS NULL OR url_slug = ''"
    ).fetchall()
    for row in missing_slugs:
        conn.execute(
            "UPDATE products SET url_slug = %s WHERE id = %s",
            (generate_unique_url_slug(row["stand_code"]), row["id"]),
        )

    # Normalize categories to Kelas A / Kelas B / Kelas C
    conn.execute(
        "UPDATE products SET category = 'Kelas C' WHERE category NOT IN ('Kelas A', 'Kelas B', 'Kelas C') AND (LOWER(category) LIKE '%kelas c%' OR LOWER(category) = 'c')"
    )
    conn.execute(
        "UPDATE products SET category = 'Kelas B' WHERE category NOT IN ('Kelas A', 'Kelas B', 'Kelas C') AND (LOWER(category) LIKE '%kelas b%' OR LOWER(category) = 'b')"
    )
    conn.execute(
        "UPDATE products SET category = 'Kelas A' WHERE category NOT IN ('Kelas A', 'Kelas B', 'Kelas C')"
    )

    # Reviews rating constraint (1..10 stars) & sentiment keyword columns
    conn.execute("ALTER TABLE reviews DROP CONSTRAINT IF EXISTS reviews_rating_check")
    conn.execute("ALTER TABLE reviews ADD CONSTRAINT reviews_rating_check CHECK (rating BETWEEN 1 AND 10)")
    conn.execute("ALTER TABLE reviews ADD COLUMN IF NOT EXISTS pos_keywords_json TEXT NOT NULL DEFAULT '[]'")
    conn.execute("ALTER TABLE reviews ADD COLUMN IF NOT EXISTS neg_keywords_json TEXT NOT NULL DEFAULT '[]'")
    conn.execute("ALTER TABLE reviews ADD COLUMN IF NOT EXISTS pos_count INTEGER NOT NULL DEFAULT 0")
    conn.execute("ALTER TABLE reviews ADD COLUMN IF NOT EXISTS neg_count INTEGER NOT NULL DEFAULT 0")

    # Backfill sentiment for any existing reviews that haven't been analyzed
    old_reviews = conn.execute(
        "SELECT id, comment FROM reviews WHERE pos_count = 0 AND neg_count = 0 AND pos_keywords_json = '[]' AND neg_keywords_json = '[]'"
    ).fetchall()
    for r in old_reviews:
        sent = analyze_sentiment_keywords(r["comment"])
        if sent["pos_count"] or sent["neg_count"]:
            conn.execute(
                """
                UPDATE reviews
                SET pos_keywords_json = %s, neg_keywords_json = %s, pos_count = %s, neg_count = %s
                WHERE id = %s
                """,
                (
                    json.dumps(sent["pos_keywords"], ensure_ascii=False),
                    json.dumps(sent["neg_keywords"], ensure_ascii=False),
                    sent["pos_count"],
                    sent["neg_count"],
                    r["id"],
                ),
            )

    # Ensure existing demo owners have password 'owner123' if previously created passwordless
    owners_without_pw = conn.execute(
        "SELECT id FROM users WHERE role = 'owner' AND password_hash IS NULL"
    ).fetchall()
    if owners_without_pw:
        pw_hash, pw_salt = hash_password("owner123")
        for ow in owners_without_pw:
            conn.execute(
                "UPDATE users SET password_hash = %s, password_salt = %s WHERE id = %s",
                (pw_hash, pw_salt, ow["id"]),
            )

    # Snapshot payload column on ranking_meta for Combined + IS Capstone + IoT
    conn.execute(
        "ALTER TABLE ranking_meta ADD COLUMN IF NOT EXISTS snapshot_payload_json TEXT NOT NULL DEFAULT '{}'"
    )

    # Dynamic QR setting & secret on exhibition_settings (default FALSE for static URL mode)
    conn.execute(
        "ALTER TABLE exhibition_settings ADD COLUMN IF NOT EXISTS require_dynamic_qr BOOLEAN NOT NULL DEFAULT FALSE"
    )
    conn.execute(
        "ALTER TABLE exhibition_settings ADD COLUMN IF NOT EXISTS qr_secret TEXT NOT NULL DEFAULT ''"
    )
    conn.execute(
        "UPDATE exhibition_settings SET qr_secret = %s WHERE id = 1 AND (qr_secret IS NULL OR qr_secret = '')",
        (secrets.token_hex(24),),
    )
    conn.execute(
        "ALTER TABLE exhibition_settings ADD COLUMN IF NOT EXISTS class_schedules_json TEXT NOT NULL DEFAULT '{}'"
    )
    existing_sched = conn.execute(
        "SELECT class_schedules_json FROM exhibition_settings WHERE id = 1"
    ).fetchone()
    if existing_sched is not None and (not existing_sched.get("class_schedules_json") or existing_sched.get("class_schedules_json") == "{}"):
        conn.execute(
            "UPDATE exhibition_settings SET class_schedules_json = %s WHERE id = 1",
            (json.dumps(DEFAULT_CLASS_SCHEDULES, ensure_ascii=False),),
        )
    conn.execute(
        "ALTER TABLE exhibition_settings ADD COLUMN IF NOT EXISTS site_config_json TEXT NOT NULL DEFAULT '{}'"
    )
    existing_site = conn.execute(
        "SELECT site_config_json FROM exhibition_settings WHERE id = 1"
    ).fetchone()
    if existing_site is not None and (not existing_site.get("site_config_json") or existing_site.get("site_config_json") == "{}"):
        conn.execute(
            "UPDATE exhibition_settings SET site_config_json = %s WHERE id = 1",
            (json.dumps(DEFAULT_SITE_CONFIG, ensure_ascii=False),),
        )
    conn.execute(
        "ALTER TABLE exhibition_settings ADD COLUMN IF NOT EXISTS locked_classes_json TEXT NOT NULL DEFAULT '{}'"
    )


def init_db() -> None:
    _preflight_database()
    ddl_statements = [
        """
        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            role TEXT NOT NULL CHECK (role IN ('visitor', 'owner', 'pj_kelas', 'admin', 'dosen')),
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT,
            password_salt TEXT,
            nama TEXT NOT NULL,
            nim TEXT UNIQUE,
            nip TEXT,
            assigned_class TEXT,
            fakultas TEXT,
            prodi TEXT,
            device_id TEXT,
            avatar_path TEXT,
            has_shared BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username_lower ON users (LOWER(username))",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_nim_lower ON users (LOWER(nim)) WHERE nim IS NOT NULL",
        """
        CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            expires_at TIMESTAMPTZ NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_sessions_expires_at ON sessions (expires_at)",
        """
        CREATE TABLE IF NOT EXISTS products (
            id SERIAL PRIMARY KEY,
            owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            stand_code TEXT NOT NULL UNIQUE,
            url_slug TEXT NOT NULL DEFAULT '',
            product_name TEXT NOT NULL,
            category TEXT NOT NULL,
            session_number INTEGER NOT NULL DEFAULT 1,
            members TEXT NOT NULL DEFAULT '',
            members_json TEXT NOT NULL DEFAULT '[]',
            description TEXT NOT NULL,
            features TEXT NOT NULL DEFAULT '',
            user_limit TEXT NOT NULL DEFAULT '',
            target_users TEXT NOT NULL DEFAULT '',
            images_json TEXT NOT NULL DEFAULT '[]',
            url_unlocked BOOLEAN NOT NULL DEFAULT FALSE,
            presentation_status TEXT NOT NULL DEFAULT 'pending' CHECK (presentation_status IN ('pending', 'open', 'closed')),
            zone TEXT NOT NULL DEFAULT 'Sesi 1',
            route_order INTEGER NOT NULL DEFAULT 1,
            badge_name TEXT NOT NULL,
            badge_icon TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS reviews (
            id SERIAL PRIMARY KEY,
            product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
            visitor_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 10),
            comment TEXT NOT NULL,
            pos_keywords_json TEXT NOT NULL DEFAULT '[]',
            neg_keywords_json TEXT NOT NULL DEFAULT '[]',
            pos_count INTEGER NOT NULL DEFAULT 0,
            neg_count INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (product_id, visitor_id)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_reviews_product_id ON reviews (product_id)",
        "CREATE INDEX IF NOT EXISTS idx_reviews_visitor_id ON reviews (visitor_id)",
        """
        CREATE TABLE IF NOT EXISTS member_reviews (
            id SERIAL PRIMARY KEY,
            review_id INTEGER NOT NULL REFERENCES reviews(id) ON DELETE CASCADE,
            product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
            visitor_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            member_name TEXT NOT NULL,
            member_nim TEXT NOT NULL,
            comment TEXT NOT NULL,
            pos_keywords_json TEXT NOT NULL DEFAULT '[]',
            neg_keywords_json TEXT NOT NULL DEFAULT '[]',
            pos_count INTEGER NOT NULL DEFAULT 0,
            neg_count INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (review_id, member_nim)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_member_reviews_review_id ON member_reviews (review_id)",
        "CREATE INDEX IF NOT EXISTS idx_member_reviews_product_id ON member_reviews (product_id)",
        """
        CREATE TABLE IF NOT EXISTS exhibition_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            enforce_schedule BOOLEAN NOT NULL DEFAULT FALSE,
            start_time TEXT NOT NULL DEFAULT '08:00',
            end_time TEXT NOT NULL DEFAULT '17:00',
            queue_burst_limit INTEGER NOT NULL DEFAULT 5,
            queue_window_seconds INTEGER NOT NULL DEFAULT 10,
            require_dynamic_qr BOOLEAN NOT NULL DEFAULT FALSE,
            qr_secret TEXT NOT NULL DEFAULT '',
            class_schedules_json TEXT NOT NULL DEFAULT '{}',
            site_config_json TEXT NOT NULL DEFAULT '{}',
            locked_classes_json TEXT NOT NULL DEFAULT '{}',
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS ranking_meta (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            last_updated_at TIMESTAMPTZ NOT NULL,
            next_update_at TIMESTAMPTZ NOT NULL,
            interval_seconds INTEGER NOT NULL DEFAULT 3600,
            global_query_terms_json TEXT NOT NULL DEFAULT '[]',
            snapshot_payload_json TEXT NOT NULL DEFAULT '{}'
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS ranking_snapshots (
            rank_pos INTEGER PRIMARY KEY,
            product_id INTEGER NOT NULL,
            stand_code TEXT NOT NULL,
            product_name TEXT NOT NULL,
            category TEXT NOT NULL,
            badge_icon TEXT NOT NULL,
            avg_rating DOUBLE PRECISION NOT NULL,
            bayesian_rating DOUBLE PRECISION NOT NULL,
            review_count INTEGER NOT NULL,
            bm25f_score DOUBLE PRECISION NOT NULL,
            global_score DOUBLE PRECISION NOT NULL,
            breakdown_json TEXT NOT NULL DEFAULT '{}'
        )
        """,
    ]
    with get_conn() as conn:
        for stmt in ddl_statements:
            conn.execute(stmt)
        _migrate_existing_schema(conn)
        _seed_defaults(conn)

    ensure_ranking_snapshot(force=True)


def _seed_defaults(conn: Connection[dict[str, Any]]) -> None:
    conn.execute(
        """
        INSERT INTO exhibition_settings (id, enforce_schedule, start_time, end_time, queue_burst_limit, queue_window_seconds, require_dynamic_qr, qr_secret)
        VALUES (1, FALSE, '08:00', '17:00', 5, 10, FALSE, %s)
        ON CONFLICT (id) DO NOTHING
        """,
        (secrets.token_hex(24),),
    )

    env_user = (os.environ.get("ADMIN_USERNAME") or "").strip()
    env_pass = (os.environ.get("ADMIN_PASSWORD") or "").strip()
    env_name = (os.environ.get("ADMIN_NAME") or "").strip()

    existing_admin = conn.execute(
        "SELECT id, username, password_hash, password_salt, nama FROM users WHERE role = 'admin' ORDER BY id ASC LIMIT 1"
    ).fetchone()
    if existing_admin is None:
        now = utc_now()
        admin_username = env_user or "admin"
        admin_password = env_pass or "admin123"
        admin_name = env_name or "Koordinator Pameran (Super Admin)"
        admin_hash, admin_salt = hash_password(admin_password)
        conn.execute(
            """
            INSERT INTO users (role, username, password_hash, password_salt, nama, nip, created_at)
            VALUES ('admin', %s, %s, %s, %s, 'ADM-001', %s)
            """,
            (admin_username, admin_hash, admin_salt, admin_name, now),
        )
    else:
        if env_user and env_user != existing_admin["username"]:
            conflict = conn.execute(
                "SELECT 1 FROM users WHERE LOWER(username) = LOWER(%s) AND id <> %s LIMIT 1",
                (env_user, existing_admin["id"]),
            ).fetchone()
            if conflict is None:
                conn.execute(
                    "UPDATE users SET username = %s WHERE id = %s",
                    (env_user, existing_admin["id"]),
                )
        if env_pass and not verify_password(
            env_pass, existing_admin["password_hash"], existing_admin["password_salt"]
        ):
            new_hash, new_salt = hash_password(env_pass)
            conn.execute(
                "UPDATE users SET password_hash = %s, password_salt = %s WHERE id = %s",
                (new_hash, new_salt, existing_admin["id"]),
            )
        if env_name and env_name != existing_admin["nama"]:
            conn.execute(
                "UPDATE users SET nama = %s WHERE id = %s",
                (env_name, existing_admin["id"]),
            )


def get_exhibition_settings(conn: Connection[dict[str, Any]] | None = None) -> dict[str, Any]:
    if conn is None:
        with get_conn() as c:
            return get_exhibition_settings(c)
    row = conn.execute("SELECT * FROM exhibition_settings WHERE id = 1").fetchone()
    if row is None:
        return {
            "enforce_schedule": False,
            "start_time": "08:00",
            "end_time": "17:00",
            "queue_burst_limit": 5,
            "queue_window_seconds": 10,
            "require_dynamic_qr": True,
            "class_schedules": normalize_class_schedules(None),
            "site_config": normalize_site_config(None),
            "locked_classes": normalize_locked_classes(None),
            "updated_at": to_iso(utc_now()),
        }
    return {
        "enforce_schedule": bool(row["enforce_schedule"]),
        "start_time": row["start_time"],
        "end_time": row["end_time"],
        "queue_burst_limit": int(row["queue_burst_limit"]),
        "queue_window_seconds": int(row["queue_window_seconds"]),
        "require_dynamic_qr": bool(row.get("require_dynamic_qr", True)),
        "class_schedules": normalize_class_schedules(row.get("class_schedules_json")),
        "site_config": normalize_site_config(row.get("site_config_json")),
        "locked_classes": normalize_locked_classes(row.get("locked_classes_json")),
        "updated_at": to_iso(row["updated_at"]),
    }


def compute_class_schedule_alerts(
    conn: Connection[dict[str, Any]],
    class_schedules: dict[str, dict[str, str]] | None = None,
    locked_classes: dict[str, bool] | None = None,
) -> list[dict[str, Any]]:
    """Compute per-class open/closed status, admin lock state, and overdue reminders (WIB)."""
    cfg = get_exhibition_settings(conn) if (class_schedules is None or locked_classes is None) else {}
    schedules = class_schedules or cfg["class_schedules"]
    locks = locked_classes if locked_classes is not None else cfg["locked_classes"]
    rows = conn.execute(
        """
        SELECT category, url_unlocked, presentation_status
        FROM products
        """
    ).fetchall()
    counts: dict[str, dict[str, int]] = {
        cls_name: {"total": 0, "open": 0, "closed": 0, "pending": 0}
        for cls_name in CLASS_ORDER
    }
    for r in rows:
        cat = str(r.get("category") or "Kelas A")
        if cat not in counts:
            counts[cat] = {"total": 0, "open": 0, "closed": 0, "pending": 0}
        counts[cat]["total"] += 1
        is_admin_locked = bool(locks.get(cat, False))
        st = str(r.get("presentation_status") or ("open" if r.get("url_unlocked") else "pending"))
        if not is_admin_locked and (bool(r.get("url_unlocked")) or st == "open"):
            counts[cat]["open"] += 1
        elif is_admin_locked or st == "closed":
            counts[cat]["closed"] += 1
        else:
            counts[cat]["pending"] += 1

    now_hhmm = wib_now().strftime("%H:%M")
    alerts: list[dict[str, Any]] = []
    for cls_name in CLASS_ORDER:
        sched = schedules.get(cls_name, DEFAULT_CLASS_SCHEDULES[cls_name])
        c_stats = counts[cls_name]
        close_rem = sched["close_reminder"]
        is_admin_locked = bool(locks.get(cls_name, False))
        is_overdue = (not is_admin_locked) and c_stats["open"] > 0 and now_hhmm >= close_rem
        alerts.append(
            {
                "category": cls_name,
                "present_start": sched["present_start"],
                "present_end": sched["present_end"],
                "close_reminder": close_rem,
                "now_wib": now_hhmm,
                "total_groups": c_stats["total"],
                "open_count": c_stats["open"],
                "closed_count": c_stats["closed"],
                "pending_count": c_stats["pending"],
                "admin_locked": is_admin_locked,
                "is_overdue": is_overdue,
            }
        )
    return alerts


def get_qr_secret(conn: Connection[dict[str, Any]] | None = None) -> str:
    if conn is None:
        with get_conn() as c:
            return get_qr_secret(c)
    row = conn.execute("SELECT qr_secret FROM exhibition_settings WHERE id = 1").fetchone()
    if row and row.get("qr_secret"):
        return str(row["qr_secret"])
    new_secret = secrets.token_hex(24)
    conn.execute("UPDATE exhibition_settings SET qr_secret = %s WHERE id = 1", (new_secret,))
    return new_secret


def check_exhibition_open(settings: dict[str, Any] | None = None) -> tuple[bool, str]:
    """Check whether current WIB (UTC+7) time falls within exhibition schedule."""
    cfg = settings or get_exhibition_settings()
    if not cfg.get("enforce_schedule"):
        return True, "Pameran sedang berlangsung."

    start_str = cfg["start_time"]
    end_str = cfg["end_time"]
    now_hhmm = wib_now().strftime("%H:%M")

    if start_str <= end_str:
        is_open = start_str <= now_hhmm <= end_str
    else:
        # Overnight window fallback
        is_open = now_hhmm >= start_str or now_hhmm <= end_str

    if not is_open:
        return (
            False,
            f"Akses pameran ditutup di luar jam operasional ({start_str} – {end_str} WIB). Waktu saat ini: {now_hhmm} WIB.",
        )
    return True, f"Pameran aktif ({start_str} – {end_str} WIB)."


def load_stand_documents(
    conn: Connection[dict[str, Any]],
) -> tuple[list[StandDocument], dict[int, list[dict[str, Any]]]]:
    products = conn.execute(
        """
        SELECT p.id, p.stand_code, p.url_slug, p.product_name, p.category, p.session_number,
               p.description, p.features, p.badge_icon, u.nama AS owner_name
        FROM products p
        JOIN users u ON u.id = p.owner_id
        ORDER BY p.session_number ASC, p.route_order ASC, p.id ASC
        """
    ).fetchall()
    reviews = conn.execute(
        """
        SELECT product_id, visitor_id, rating, comment,
               pos_keywords_json, neg_keywords_json, pos_count, neg_count
        FROM reviews
        ORDER BY id ASC
        """
    ).fetchall()

    comments_map: dict[int, list[str]] = {}
    ratings_map: dict[int, list[int]] = {}
    pos_counts: dict[int, int] = {}
    neg_counts: dict[int, int] = {}
    pos_kw_counter: dict[int, Counter[str]] = {}
    neg_kw_counter: dict[int, Counter[str]] = {}
    visitor_reviews_map: dict[int, list[dict[str, Any]]] = {}

    for r in reviews:
        pid = int(r["product_id"])
        vid = int(r["visitor_id"])
        comments_map.setdefault(pid, []).append(r["comment"])
        ratings_map.setdefault(pid, []).append(int(r["rating"]))
        pos_counts[pid] = pos_counts.get(pid, 0) + int(r.get("pos_count") or 0)
        neg_counts[pid] = neg_counts.get(pid, 0) + int(r.get("neg_count") or 0)

        p_kws = json.loads(r.get("pos_keywords_json") or "[]")
        n_kws = json.loads(r.get("neg_keywords_json") or "[]")
        pos_kw_counter.setdefault(pid, Counter()).update(p_kws)
        neg_kw_counter.setdefault(pid, Counter()).update(n_kws)

        visitor_reviews_map.setdefault(vid, []).append(
            {
                "product_id": pid,
                "rating": int(r["rating"]),
                "comment": r["comment"],
            }
        )

    docs: list[StandDocument] = []
    for p in products:
        pid = int(p["id"])
        docs.append(
            StandDocument(
                product_id=pid,
                stand_code=p["stand_code"],
                owner_name=p.get("owner_name") or p["stand_code"],
                url_slug=p.get("url_slug") or "",
                product_name=p["product_name"] or p.get("owner_name") or p["stand_code"],
                category=p["category"],
                session_number=int(p.get("session_number") or 1),
                description=p["description"],
                features=p.get("features") or "",
                badge_icon=p["badge_icon"],
                comments=comments_map.get(pid, []),
                ratings=ratings_map.get(pid, []),
                pos_count=pos_counts.get(pid, 0),
                neg_count=neg_counts.get(pid, 0),
                pos_keywords_top=[k for k, _ in pos_kw_counter.get(pid, Counter()).most_common(5)],
                neg_keywords_top=[k for k, _ in neg_kw_counter.get(pid, Counter()).most_common(5)],
            )
        )
    return docs, visitor_reviews_map


def compute_live_ranking() -> dict[str, Any]:
    """Compute real-time ranking directly from PostgreSQL (for Super Admin & Dosen)."""
    with get_conn() as conn:
        docs, visitor_reviews_map = load_stand_documents(conn)
    computed = compute_global_ranking(docs, visitor_reviews_map)
    return {
        **computed,
        "generated_at": to_iso(utc_now()),
        "mode": "live",
    }


def ensure_ranking_snapshot(force: bool = False) -> dict[str, Any]:
    """Refresh the 1-hour snapshot (Combined, IS Capstone, IoT) for Tenants & Public."""
    with _RANKING_LOCK:
        with get_conn() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(90210)")
            meta = conn.execute(
                """
                SELECT last_updated_at, next_update_at, interval_seconds,
                       global_query_terms_json, snapshot_payload_json
                FROM ranking_meta WHERE id = 1
                """
            ).fetchone()
            now = utc_now()
            should_refresh = force or meta is None or not (meta.get("snapshot_payload_json") or "").strip() or meta.get("snapshot_payload_json") == "{}"
            if not should_refresh and meta is not None:
                next_dt = parse_dt(meta["next_update_at"])
                if now >= next_dt:
                    should_refresh = True

            if should_refresh:
                docs, visitor_reviews_map = load_stand_documents(conn)
                computed = compute_global_ranking(docs, visitor_reviews_map)

                conn.execute("DELETE FROM ranking_snapshots")
                for item in computed["rankings"]:
                    conn.execute(
                        """
                        INSERT INTO ranking_snapshots (
                            rank_pos, product_id, stand_code, product_name,
                            category, badge_icon, avg_rating, bayesian_rating,
                            review_count, bm25f_score, global_score, breakdown_json
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            item["rank_pos"],
                            item["product_id"],
                            item["stand_code"],
                            item["product_name"],
                            item["category"],
                            item["badge_icon"],
                            float(item["avg_rating"]),
                            float(item["bayesian_rating"]),
                            int(item["review_count"]),
                            float(item["bm25f_score"]),
                            float(item["global_score"]),
                            json.dumps(item["breakdown"], ensure_ascii=False),
                        ),
                    )

                next_dt = now + timedelta(seconds=RANKING_INTERVAL_SECONDS)
                terms_json = json.dumps(computed["global_query_terms"], ensure_ascii=False)
                payload_json = json.dumps(computed, ensure_ascii=False)
                conn.execute(
                    """
                    INSERT INTO ranking_meta (
                        id, last_updated_at, next_update_at, interval_seconds,
                        global_query_terms_json, snapshot_payload_json
                    )
                    VALUES (1, %s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO UPDATE SET
                        last_updated_at = EXCLUDED.last_updated_at,
                        next_update_at = EXCLUDED.next_update_at,
                        interval_seconds = EXCLUDED.interval_seconds,
                        global_query_terms_json = EXCLUDED.global_query_terms_json,
                        snapshot_payload_json = EXCLUDED.snapshot_payload_json
                    """,
                    (now, next_dt, RANKING_INTERVAL_SECONDS, terms_json, payload_json),
                )

            meta_row = conn.execute(
                """
                SELECT last_updated_at, next_update_at, interval_seconds, snapshot_payload_json
                FROM ranking_meta WHERE id = 1
                """
            ).fetchone()
            assert meta_row is not None
            payload = json.loads(meta_row["snapshot_payload_json"] or "{}")

            return {
                "algorithm": payload.get("algorithm", "Sentiment + TF-IDF + BM25F"),
                "eligible_personal_voters": payload.get("eligible_personal_voters", 0),
                "last_updated_at": to_iso(meta_row["last_updated_at"]),
                "next_update_at": to_iso(meta_row["next_update_at"]),
                "interval_seconds": int(meta_row["interval_seconds"]),
                "global_query_terms": payload.get("global_query_terms", []),
                "rankings": payload.get("rankings", []),
                "kelas_a_rankings": payload.get("kelas_a_rankings", []),
                "kelas_b_rankings": payload.get("kelas_b_rankings", []),
                "kelas_c_rankings": payload.get("kelas_c_rankings", []),
            }
