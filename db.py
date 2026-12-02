"""SQLite database layer, password hashing, and 1-hour BM25F ranking snapshot logic."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ranking import StandDocument, compute_global_ranking

DB_PATH = Path(__file__).resolve().parent / "pameran.db"
RANKING_INTERVAL_SECONDS = 3600  # 1 hour

_DB_LOCK = threading.Lock()
_RANKING_LOCK = threading.Lock()


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utc_now().isoformat()


def parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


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


def _migrate_schema_if_needed(conn: sqlite3.Connection) -> None:
    """Safely upgrade existing tables if an older DB file already exists."""
    user_cols = {
        row["name"]: dict(row) for row in conn.execute("PRAGMA table_info(users)").fetchall()
    }
    if user_cols and user_cols.get("password_hash", {}).get("notnull", 0) == 1:
        conn.execute("PRAGMA foreign_keys = OFF;")
        conn.executescript(
            """
            CREATE TABLE users_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                role TEXT NOT NULL CHECK (role IN ('visitor', 'owner', 'admin')),
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT,
                password_salt TEXT,
                nama TEXT NOT NULL,
                nim TEXT UNIQUE,
                fakultas TEXT,
                prodi TEXT,
                created_at TEXT NOT NULL
            );
            INSERT INTO users_new (id, role, username, password_hash, password_salt, nama, nim, fakultas, prodi, created_at)
            SELECT id, role, username, password_hash, password_salt, nama, nim, fakultas, prodi, created_at FROM users;
            DROP TABLE users;
            ALTER TABLE users_new RENAME TO users;
            """
        )
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.commit()

    meta_cols = {
        row["name"] for row in conn.execute("PRAGMA table_info(ranking_meta)").fetchall()
    }
    if meta_cols and "global_query_terms_json" not in meta_cols:
        conn.execute(
            "ALTER TABLE ranking_meta ADD COLUMN global_query_terms_json TEXT NOT NULL DEFAULT '[]'"
        )
        conn.commit()

    snap_cols = {
        row["name"] for row in conn.execute("PRAGMA table_info(ranking_snapshots)").fetchall()
    }
    if snap_cols and "global_score" not in snap_cols:
        conn.executescript(
            """
            DROP TABLE IF EXISTS ranking_snapshots;
            CREATE TABLE ranking_snapshots (
                rank_pos INTEGER PRIMARY KEY,
                product_id INTEGER NOT NULL,
                stand_code TEXT NOT NULL,
                product_name TEXT NOT NULL,
                category TEXT NOT NULL,
                badge_icon TEXT NOT NULL,
                avg_rating REAL NOT NULL,
                bayesian_rating REAL NOT NULL,
                review_count INTEGER NOT NULL,
                bm25f_score REAL NOT NULL,
                global_score REAL NOT NULL,
                breakdown_json TEXT NOT NULL DEFAULT '{}'
            );
            """
        )
        # Force snapshot rebuild on next ensure_ranking_snapshot
        conn.execute("DELETE FROM ranking_meta")
        conn.commit()


def init_db() -> None:
    with _DB_LOCK:
        conn = get_conn()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    role TEXT NOT NULL CHECK (role IN ('visitor', 'owner', 'admin')),
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT,
                    password_salt TEXT,
                    nama TEXT NOT NULL,
                    nim TEXT UNIQUE,
                    fakultas TEXT,
                    prodi TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS products (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    stand_code TEXT NOT NULL UNIQUE,
                    product_name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    description TEXT NOT NULL,
                    badge_name TEXT NOT NULL,
                    badge_icon TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS reviews (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
                    visitor_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
                    comment TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE (product_id, visitor_id)
                );

                CREATE TABLE IF NOT EXISTS ranking_meta (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    last_updated_at TEXT NOT NULL,
                    next_update_at TEXT NOT NULL,
                    interval_seconds INTEGER NOT NULL DEFAULT 3600,
                    global_query_terms_json TEXT NOT NULL DEFAULT '[]'
                );

                CREATE TABLE IF NOT EXISTS ranking_snapshots (
                    rank_pos INTEGER PRIMARY KEY,
                    product_id INTEGER NOT NULL,
                    stand_code TEXT NOT NULL,
                    product_name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    badge_icon TEXT NOT NULL,
                    avg_rating REAL NOT NULL,
                    bayesian_rating REAL NOT NULL,
                    review_count INTEGER NOT NULL,
                    bm25f_score REAL NOT NULL,
                    global_score REAL NOT NULL,
                    breakdown_json TEXT NOT NULL DEFAULT '{}'
                );
                """
            )
            conn.commit()
            _migrate_schema_if_needed(conn)
            _seed_defaults(conn)
        finally:
            conn.close()

    ensure_ranking_snapshot(force=False)


def _seed_defaults(conn: sqlite3.Connection) -> None:
    existing_admin = conn.execute(
        "SELECT id FROM users WHERE role = 'admin' LIMIT 1"
    ).fetchone()
    if existing_admin is not None:
        return

    now = iso_now()
    admin_hash, admin_salt = hash_password("admin123")
    conn.execute(
        """
        INSERT INTO users (role, username, password_hash, password_salt, nama, created_at)
        VALUES ('admin', 'admin', ?, ?, 'Super Admin Pameran', ?)
        """,
        (admin_hash, admin_salt, now),
    )

    demo_owners = [
        (
            "owner1",
            "owner123",
            "Tim EcoVision",
            "STAND-01",
            "SmartTrash AI",
            "Teknologi & AI",
            "Tempat sampah pintar berbasis kamera untuk pemilahan otomatis sampah organik & anorganik.",
            "Lencana EcoTech",
            "♻️",
        ),
        (
            "owner2",
            "owner123",
            "Tim Studio Karya",
            "STAND-02",
            "Nusantara Quest",
            "Game & Multimedia",
            "Game edukasi petualangan budaya daerah Indonesia dengan teka-teki interaktif.",
            "Lencana GameDev",
            "🎮",
        ),
        (
            "owner3",
            "owner123",
            "Tim AgroLab",
            "STAND-03",
            "TaniTrack IoT",
            "Agroteknologi",
            "Sensor kelembaban tanah dan penyiraman otomatis untuk kebun hidroponik kampus.",
            "Lencana AgroSmart",
            "🌱",
        ),
    ]

    for (
        username,
        raw_pw,
        nama,
        stand_code,
        product_name,
        category,
        description,
        badge_name,
        badge_icon,
    ) in demo_owners:
        pw_hash, pw_salt = hash_password(raw_pw)
        cur = conn.execute(
            """
            INSERT INTO users (role, username, password_hash, password_salt, nama, created_at)
            VALUES ('owner', ?, ?, ?, ?, ?)
            """,
            (username, pw_hash, pw_salt, nama, now),
        )
        owner_id = cur.lastrowid
        conn.execute(
            """
            INSERT INTO products (
                owner_id, stand_code, product_name, category, description,
                badge_name, badge_icon, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                owner_id,
                stand_code,
                product_name,
                category,
                description,
                badge_name,
                badge_icon,
                now,
            ),
        )

    conn.commit()


def _load_stand_documents(conn: sqlite3.Connection) -> list[StandDocument]:
    products = conn.execute(
        """
        SELECT id, stand_code, product_name, category, description, badge_icon
        FROM products
        ORDER BY id ASC
        """
    ).fetchall()
    reviews = conn.execute(
        "SELECT product_id, rating, comment FROM reviews ORDER BY id ASC"
    ).fetchall()

    comments_map: dict[int, list[str]] = {}
    ratings_map: dict[int, list[int]] = {}
    for r in reviews:
        pid = int(r["product_id"])
        comments_map.setdefault(pid, []).append(r["comment"])
        ratings_map.setdefault(pid, []).append(int(r["rating"]))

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
                badge_icon=p["badge_icon"],
                comments=comments_map.get(pid, []),
                ratings=ratings_map.get(pid, []),
            )
        )
    return docs


def ensure_ranking_snapshot(force: bool = False) -> dict[str, Any]:
    """Refresh the TF-IDF + BM25F ranking snapshot if 1 hour has elapsed or if forced."""
    with _RANKING_LOCK:
        with _DB_LOCK:
            conn = get_conn()
            try:
                meta = conn.execute(
                    """
                    SELECT last_updated_at, next_update_at, interval_seconds, global_query_terms_json
                    FROM ranking_meta WHERE id = 1
                    """
                ).fetchone()
                now = utc_now()
                should_refresh = force or meta is None
                if not should_refresh and meta is not None:
                    next_dt = parse_iso(meta["next_update_at"])
                    if now >= next_dt:
                        should_refresh = True

                if should_refresh:
                    docs = _load_stand_documents(conn)
                    computed = compute_global_ranking(docs)

                    conn.execute("DELETE FROM ranking_snapshots")
                    for item in computed["rankings"]:
                        conn.execute(
                            """
                            INSERT INTO ranking_snapshots (
                                rank_pos, product_id, stand_code, product_name,
                                category, badge_icon, avg_rating, bayesian_rating,
                                review_count, bm25f_score, global_score, breakdown_json
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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

                    last_iso = now.isoformat()
                    next_iso = (now + timedelta(seconds=RANKING_INTERVAL_SECONDS)).isoformat()
                    terms_json = json.dumps(
                        computed["global_query_terms"], ensure_ascii=False
                    )
                    conn.execute(
                        """
                        INSERT INTO ranking_meta (
                            id, last_updated_at, next_update_at, interval_seconds, global_query_terms_json
                        )
                        VALUES (1, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            last_updated_at = excluded.last_updated_at,
                            next_update_at = excluded.next_update_at,
                            interval_seconds = excluded.interval_seconds,
                            global_query_terms_json = excluded.global_query_terms_json
                        """,
                        (last_iso, next_iso, RANKING_INTERVAL_SECONDS, terms_json),
                    )
                    conn.commit()

                meta_row = conn.execute(
                    """
                    SELECT last_updated_at, next_update_at, interval_seconds, global_query_terms_json
                    FROM ranking_meta WHERE id = 1
                    """
                ).fetchone()
                snapshot_rows = conn.execute(
                    "SELECT * FROM ranking_snapshots ORDER BY rank_pos ASC"
                ).fetchall()

                rankings = []
                for r in snapshot_rows:
                    item = dict(r)
                    item["breakdown"] = json.loads(item.pop("breakdown_json", "{}") or "{}")
                    rankings.append(item)

                return {
                    "algorithm": "TF-IDF + BM25F Hybrid Multi-Field Global Ranking",
                    "last_updated_at": meta_row["last_updated_at"],
                    "next_update_at": meta_row["next_update_at"],
                    "interval_seconds": int(meta_row["interval_seconds"]),
                    "global_query_terms": json.loads(
                        meta_row["global_query_terms_json"] or "[]"
                    ),
                    "rankings": rankings,
                }
            finally:
                conn.close()
