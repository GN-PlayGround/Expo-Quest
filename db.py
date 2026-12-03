"""PostgreSQL database layer, schema migrations, exhibition schedule, and ranking engine."""

from __future__ import annotations

import atexit
import hashlib
import hmac
import json
import os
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


def _migrate_existing_schema(conn: Connection[dict[str, Any]]) -> None:
    """Safely upgrade existing PostgreSQL tables from earlier versions."""
    # Allow role = 'dosen' in users
    conn.execute("ALTER TABLE users DROP CONSTRAINT IF EXISTS users_role_check")
    conn.execute(
        "ALTER TABLE users ADD CONSTRAINT users_role_check CHECK (role IN ('visitor', 'owner', 'admin', 'dosen'))"
    )
    conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS nip TEXT")
    conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS device_id TEXT")
    conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_path TEXT")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_device_visitor ON users (device_id) WHERE role = 'visitor' AND device_id IS NOT NULL"
    )

    # Tenant rich profile fields
    conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS members TEXT NOT NULL DEFAULT ''")
    conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS features TEXT NOT NULL DEFAULT ''")
    conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS user_limit TEXT NOT NULL DEFAULT ''")
    conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS target_users TEXT NOT NULL DEFAULT ''")
    conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS zone TEXT NOT NULL DEFAULT 'Zona A'")
    conn.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS route_order INTEGER NOT NULL DEFAULT 1")

    # Normalize legacy categories to IS Capstone / IoT
    conn.execute(
        "UPDATE products SET category = 'IoT' WHERE category NOT IN ('IS Capstone', 'IoT') AND (LOWER(category) LIKE '%iot%' OR LOWER(category) LIKE '%tekno%' OR LOWER(category) LIKE '%agro%' OR LOWER(category) LIKE '%robo%')"
    )
    conn.execute(
        "UPDATE products SET category = 'IS Capstone' WHERE category NOT IN ('IS Capstone', 'IoT')"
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

    # Dynamic QR setting & secret on exhibition_settings
    conn.execute(
        "ALTER TABLE exhibition_settings ADD COLUMN IF NOT EXISTS require_dynamic_qr BOOLEAN NOT NULL DEFAULT TRUE"
    )
    conn.execute(
        "ALTER TABLE exhibition_settings ADD COLUMN IF NOT EXISTS qr_secret TEXT NOT NULL DEFAULT ''"
    )
    conn.execute(
        "UPDATE exhibition_settings SET qr_secret = %s WHERE id = 1 AND (qr_secret IS NULL OR qr_secret = '')",
        (secrets.token_hex(24),),
    )


def init_db() -> None:
    _preflight_database()
    ddl_statements = [
        """
        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            role TEXT NOT NULL CHECK (role IN ('visitor', 'owner', 'admin', 'dosen')),
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT,
            password_salt TEXT,
            nama TEXT NOT NULL,
            nim TEXT UNIQUE,
            nip TEXT,
            fakultas TEXT,
            prodi TEXT,
            device_id TEXT,
            avatar_path TEXT,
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
            product_name TEXT NOT NULL,
            category TEXT NOT NULL,
            members TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL,
            features TEXT NOT NULL DEFAULT '',
            user_limit TEXT NOT NULL DEFAULT '',
            target_users TEXT NOT NULL DEFAULT '',
            zone TEXT NOT NULL DEFAULT 'Zona A',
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
        CREATE TABLE IF NOT EXISTS exhibition_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            enforce_schedule BOOLEAN NOT NULL DEFAULT FALSE,
            start_time TEXT NOT NULL DEFAULT '08:00',
            end_time TEXT NOT NULL DEFAULT '17:00',
            queue_burst_limit INTEGER NOT NULL DEFAULT 5,
            queue_window_seconds INTEGER NOT NULL DEFAULT 10,
            require_dynamic_qr BOOLEAN NOT NULL DEFAULT TRUE,
            qr_secret TEXT NOT NULL DEFAULT '',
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
        VALUES (1, FALSE, '08:00', '17:00', 5, 10, TRUE, %s)
        ON CONFLICT (id) DO NOTHING
        """,
        (secrets.token_hex(24),),
    )

    existing_admin = conn.execute(
        "SELECT id FROM users WHERE role = 'admin' LIMIT 1"
    ).fetchone()
    if existing_admin is None:
        now = utc_now()
        admin_hash, admin_salt = hash_password("admin123")
        conn.execute(
            """
            INSERT INTO users (role, username, password_hash, password_salt, nama, nip, created_at)
            VALUES ('admin', 'admin', %s, %s, 'Koordinator Pameran (Super Admin)', 'ADM-001', %s)
            """,
            (admin_hash, admin_salt, now),
        )

        dosen_hash, dosen_salt = hash_password("dosen123")
        conn.execute(
            """
            INSERT INTO users (role, username, password_hash, password_salt, nama, nip, created_at)
            VALUES ('dosen', 'dosen1', %s, %s, 'Dr. Hendra Wijaya (Kaprodi / Dosen)', '198501012010121001', %s)
            ON CONFLICT (username) DO NOTHING
            """,
            (dosen_hash, dosen_salt, now),
        )

        demo_owners = [
            (
                "owner1",
                "owner123",
                "Tim EcoVision",
                "STAND-01",
                "SmartTrash AI",
                "IoT",
                "Rina Putri, Daffa Pratama, Bagas Adi",
                "Tempat sampah pintar berbasis kamera & sensor ultrasonik untuk pemilahan otomatis sampah organik & anorganik.",
                "Deteksi kamera AI, Sensor kapasitas penuh, Notifikasi Telegram, Dashboard kebersihan",
                "Maks 500 pengguna / hari",
                "Pengelola Gedung Kampus & Mahasiswa",
                "Zona A - Pintu Masuk",
                1,
                "",
            ),
            (
                "owner2",
                "owner123",
                "Tim Studio Karya",
                "STAND-02",
                "Nusantara Quest",
                "IS Capstone",
                "Siti Aulia, Kevin Halim, Nadia Kusuma",
                "Platform sistem informasi & game edukasi interaktif untuk pelestarian budaya daerah Indonesia.",
                "Mode kuis adaptif, Peta budaya 34 provinsi, Leaderboard kelas, Analitik dosen",
                "1.000 siswa bersamaan",
                "Sekolah Menengah & Pengunjung Umum",
                "Zona A - Tengah",
                2,
                "",
            ),
            (
                "owner3",
                "owner123",
                "Tim AgroLab",
                "STAND-03",
                "TaniTrack IoT",
                "IoT",
                "Fajar Nugroho, Laila Sari",
                "Perangkat sensor kelembaban tanah & kontrol penyiraman otomatis untuk kebun hidroponik kampus.",
                "Sensor kelembaban & pH real-time, Pompa otomatis, Peringatan kekeringan",
                "50 node sensor per gateway",
                "Petani Urban & Lab Agroteknologi",
                "Zona B - Taman Tengah",
                3,
                "",
            ),
            (
                "owner4",
                "owner123",
                "Tim CampusFlow",
                "STAND-04",
                "CampusFlow ERP",
                "IS Capstone",
                "Arif Rahman, Maya Dewi, Yoga Pratama",
                "Sistem informasi manajemen organisasi kemahasiswaan, peminjaman ruang, dan pelaporan anggaran.",
                "Pengajuan proposal digital, Approval Dekan/Kaprodi, Pelacakan SPJ otomatis",
                "Seluruh civitas akademika (5.000 user)",
                "ORMAWA, Sekprodi, Kaprodi, dan Dekan",
                "Zona B - Sayap Timur",
                4,
                "",
            ),
        ]

        for (
            username,
            raw_pw,
            nama,
            stand_code,
            product_name,
            category,
            members,
            description,
            features,
            user_limit,
            target_users,
            zone,
            route_order,
            badge_icon,
        ) in demo_owners:
            pw_hash, pw_salt = hash_password(raw_pw)
            row = conn.execute(
                """
                INSERT INTO users (role, username, password_hash, password_salt, nama, created_at)
                VALUES ('owner', %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (username, pw_hash, pw_salt, nama, now),
            ).fetchone()
            assert row is not None
            owner_id = int(row["id"])
            conn.execute(
                """
                INSERT INTO products (
                    owner_id, stand_code, product_name, category, members, description,
                    features, user_limit, target_users, zone, route_order,
                    badge_name, badge_icon, created_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    owner_id,
                    stand_code,
                    product_name,
                    category,
                    members,
                    description,
                    features,
                    user_limit,
                    target_users,
                    zone,
                    route_order,
                    f"Stand {stand_code}",
                    badge_icon,
                    now,
                ),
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
            "updated_at": to_iso(utc_now()),
        }
    return {
        "enforce_schedule": bool(row["enforce_schedule"]),
        "start_time": row["start_time"],
        "end_time": row["end_time"],
        "queue_burst_limit": int(row["queue_burst_limit"]),
        "queue_window_seconds": int(row["queue_window_seconds"]),
        "require_dynamic_qr": bool(row.get("require_dynamic_qr", True)),
        "updated_at": to_iso(row["updated_at"]),
    }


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
        SELECT id, stand_code, product_name, category, description, features, badge_icon
        FROM products
        ORDER BY route_order ASC, id ASC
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
                product_name=p["product_name"],
                category=p["category"],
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
                "is_capstone_rankings": payload.get("is_capstone_rankings", []),
                "iot_rankings": payload.get("iot_rankings", []),
            }
