"""HTTP server & REST API for ExpoQuest (Prodi Sistem Informasi UIN Sunan Ampel Surabaya)."""

from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import io
import json
import mimetypes
import os
import re
import secrets
import threading
import time
from collections import deque
from datetime import timedelta
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

from db import (
    DEFAULT_SITE_CONFIG,
    WIB,
    UniqueViolation,
    check_exhibition_open,
    close_pool,
    compute_class_schedule_alerts,
    compute_live_ranking,
    ensure_ranking_snapshot,
    generate_unique_url_slug,
    get_conn,
    get_exhibition_settings,
    get_qr_secret,
    hash_password,
    init_db,
    load_stand_documents,
    normalize_class_schedules,
    normalize_locked_classes,
    normalize_site_config,
    parse_dt,
    to_iso,
    utc_now,
    verify_password,
    wib_now,
)
from qr import generate_qr_svg
from ranking import (
    analyze_sentiment_keywords,
    compute_local_ranking,
    count_unique_deep_reviews,
    count_words,
)

try:
    from PIL import Image, ImageOps
    from pyzbar.pyzbar import decode as _pyzbar_decode
    _QR_DECODE_AVAILABLE = True
except Exception:
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]
    _pyzbar_decode = None  # type: ignore[assignment]
    _QR_DECODE_AVAILABLE = False

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
AVATAR_DIR = BASE_DIR / "uploads" / "avatars"
AVATAR_DIR.mkdir(parents=True, exist_ok=True)
GROUP_IMAGE_DIR = BASE_DIR / "uploads" / "groups"
GROUP_IMAGE_DIR.mkdir(parents=True, exist_ok=True)
MAX_GROUP_IMAGES = 3

SESSION_COOKIE = "pameran_session"
PENDING_SCAN_COOKIE = "pameran_pending_scan"
SESSION_TTL_HOURS = 24 * 7
HOST = os.environ.get("PAMERAN_HOST", "0.0.0.0")
PORT = int(os.environ.get("PAMERAN_PORT", "8080"))

_NAME_TOKEN_RE = re.compile(r"[a-z0-9]+")
_AVATAR_DATA_RE = re.compile(r"^data:image/(png|jpeg|jpg|webp);base64,([A-Za-z0-9+/=\s]+)$", re.IGNORECASE)
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

QR_SLOT_SECONDS = 60
QR_VALID_PAST_SLOTS = 0
SCAN_PASS_TTL_SECONDS = 600


def generate_dynamic_qr_token(
    stand_code: str, secret: str, now_ts: float | None = None
) -> tuple[str, int]:
    """Generate a 60-second rotating HMAC-signed QR token for a stand."""
    ts = int(now_ts if now_ts is not None else time.time())
    slot = ts // QR_SLOT_SECONDS
    seconds_remaining = QR_SLOT_SECONDS - (ts % QR_SLOT_SECONDS)
    sig = hmac.new(
        secret.encode("utf-8"),
        f"qr:{stand_code.upper()}:{slot}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:12]
    return f"{stand_code.upper()}.{slot}.{sig}", seconds_remaining


def parse_and_verify_qr_input(
    raw_code: str,
    secret: str,
    require_dynamic: bool,
    now_ts: float | None = None,
) -> tuple[str, bool, str | None]:
    """Extract stand_code or static url_slug from URL/text input."""
    cleaned = raw_code.strip()
    if "code=" in cleaned.lower():
        cleaned = parse_qs(urlparse(cleaned).query).get("code", [""])[0].strip()
    elif "/r/" in cleaned.lower():
        parsed_path = urlparse(cleaned).path or cleaned
        idx = parsed_path.lower().find("/r/")
        if idx >= 0:
            cleaned = unquote(parsed_path[idx + 3 :]).strip().strip("/")
    elif "/s/" in cleaned.lower():
        parsed_path = urlparse(cleaned).path or cleaned
        idx = parsed_path.lower().find("/s/")
        if idx >= 0:
            cleaned = unquote(parsed_path[idx + 3 :]).strip().strip("/")
    cleaned = cleaned.strip()
    if not cleaned:
        return "", False, "Tautan atau kode kelompok wajib diisi."

    upper_cleaned = cleaned.upper()
    parts = upper_cleaned.split(".")
    if len(parts) == 3 and parts[1].isdigit():
        stand_code, slot_str, sig = parts[0], parts[1], parts[2].lower()
        slot = int(slot_str)
        ts = int(now_ts if now_ts is not None else time.time())
        current_slot = ts // QR_SLOT_SECONDS

        expected_sig = hmac.new(
            secret.encode("utf-8"),
            f"qr:{stand_code}:{slot}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:12]
        if not hmac.compare_digest(sig, expected_sig):
            return stand_code, False, "Token QR Code tidak valid."

        if (current_slot - QR_VALID_PAST_SLOTS) <= slot <= current_slot:
            return stand_code, True, None
        return (
            stand_code,
            False,
            "Token tautan sudah kedaluwarsa. Gunakan tautan unik statis kelompok.",
        )

    if require_dynamic:
        return (
            upper_cleaned,
            False,
            "Mode dinamis aktif: gunakan token terbaru.",
        )
    return cleaned, True, None


def issue_scan_pass(
    visitor_id: int, stand_code: str, secret: str, now_ts: float | None = None
) -> str:
    """Issue a 10-minute visitor-bound pass after scanning a fresh 60s booth QR."""
    exp = int(now_ts if now_ts is not None else time.time()) + SCAN_PASS_TTL_SECONDS
    sig = hmac.new(
        secret.encode("utf-8"),
        f"pass:{visitor_id}:{stand_code.upper()}:{exp}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:16]
    return f"{stand_code.upper()}.{exp}.{sig}"


def verify_scan_pass(
    scan_pass: str,
    visitor_id: int,
    stand_code: str,
    secret: str,
    now_ts: float | None = None,
) -> bool:
    parts = scan_pass.strip().split(".")
    if len(parts) != 3 or not parts[1].isdigit():
        return False
    p_stand, exp_str, sig = parts[0].upper(), parts[1], parts[2].lower()
    if p_stand != stand_code.upper():
        return False
    exp = int(exp_str)
    ts = int(now_ts if now_ts is not None else time.time())
    if ts > exp:
        return False
    expected = hmac.new(
        secret.encode("utf-8"),
        f"pass:{visitor_id}:{stand_code.upper()}:{exp}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:16]
    return hmac.compare_digest(sig, expected)


def _normalize_category(raw: str) -> str:
    val = raw.strip().lower()
    if "kelas c" in val or val == "c":
        return "Kelas C"
    if "kelas b" in val or val == "b":
        return "Kelas B"
    if "kelas a" in val or val == "a":
        return "Kelas A"
    return "Kelas A"


def _normalize_session_number(raw: Any) -> int:
    text = str(raw or "").strip().lower()
    for s in ("1", "2", "3"):
        if s in text:
            return int(s)
    return 1


def _names_match_flexibly(registered_name: str, input_name: str) -> bool:
    """Allow case-insensitive and abbreviated re-entry (e.g. 'M. Rizky' -> 'Muhammad Rizky Pratama')."""
    reg_tokens = _NAME_TOKEN_RE.findall(registered_name.lower())
    inp_tokens = _NAME_TOKEN_RE.findall(input_name.lower())
    if not reg_tokens or not inp_tokens:
        return False
    if reg_tokens == inp_tokens:
        return True

    def token_matches(reg_tok: str, inp_tok: str) -> bool:
        return reg_tok.startswith(inp_tok) or inp_tok.startswith(reg_tok)

    used: set[int] = set()
    has_substantial_match = False
    search_start = 0

    for inp_tok in inp_tokens:
        matched_idx: int | None = None
        for idx in range(search_start, len(reg_tokens)):
            if idx not in used and token_matches(reg_tokens[idx], inp_tok):
                matched_idx = idx
                search_start = idx + 1
                break
        if matched_idx is None:
            for idx, reg_tok in enumerate(reg_tokens):
                if idx not in used and token_matches(reg_tok, inp_tok):
                    matched_idx = idx
                    break
        if matched_idx is None:
            return False
        used.add(matched_idx)
        reg_tok = reg_tokens[matched_idx]
        if min(len(reg_tok), len(inp_tok)) >= 3 or (reg_tok == inp_tok and len(reg_tok) >= 2):
            has_substantial_match = True

    return has_substantial_match


_ACCOUNT_IMPORT_HEADERS = [
    "jenis_akun",
    "username",
    "password",
    "nama",
    "nip",
    "kode_kelompok",
    "judul_presentasi",
    "kelas",
    "sesi",
    "anggota",
    "deskripsi",
    "fitur_aplikasi",
    "pengguna_sasaran",
    "urutan_tampil",
]

_ACCOUNT_IMPORT_SAMPLES = [
    [
        "pj_kelas",
        "pj_kelas_a",
        "kelasA123",
        "PJ Kelas A",
        "",
        "",
        "",
        "Kelas A",
        "",
        "",
        "",
        "",
        "",
        "",
    ],
    [
        "kelompok",
        "klp_a01",
        "klpA01123",
        "Kelompok 1 Kelas A",
        "",
        "KLP-A01",
        "Sistem Monitoring Belajar Adaptif",
        "Kelas A",
        1,
        "Andi, Budi, Citra, Dina, Eko, Fajar, Gita, Hadi, Indah, Joko",
        "Presentasi pembelajaran daring kelompok 1 Kelas A.",
        "Dashboard materi, Kuis interaktif, Laporan progres",
        "Mahasiswa & Dosen",
        1,
    ],
    [
        "kelompok",
        "klp_a02",
        "klpA02123",
        "Kelompok 2 Kelas A",
        "",
        "KLP-A02",
        "Aplikasi Manajemen Tugas Kuliah",
        "Kelas A",
        1,
        "Kiki, Lala, Maman, Nina, Omar, Putri, Qori, Raka, Sari, Tono",
        "Presentasi pembelajaran daring kelompok 2 Kelas A.",
        "Kanban tugas, Pengingat tenggat, Kolaborasi tim",
        "Mahasiswa",
        2,
    ],
    [
        "dosen",
        "dosen_uji",
        "dosen123",
        "Dr. Budi Santoso, M.Kom.",
        "198203042010121002",
        "",
        "",
        "",
        "",
        "",
        "",
        "",
        "",
        "",
    ],
]


def parse_uploaded_account_rows(filename: str, raw_bytes: bytes) -> list[tuple[Any, ...]]:
    """Parse uploaded .xlsx or .csv bytes into row tuples (header row first)."""
    lower_name = (filename or "").lower().strip()
    if lower_name.endswith(".csv"):
        try:
            text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw_bytes.decode("latin-1")
        sample = text[:4096]
        delimiter = ","
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
            delimiter = dialect.delimiter
        except csv.Error:
            if sample.count(";") > sample.count(","):
                delimiter = ";"
        reader = csv.reader(io.StringIO(text), delimiter=delimiter)
        return [tuple(r) for r in reader]

    wb = load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
    ws = wb.active
    return [tuple(r) for r in ws.iter_rows(values_only=True)]


def parse_page_params(
    query: dict[str, list[str]] | None, default_size: int = 15, max_size: int = 50
) -> tuple[int, int, str]:
    """Parse 1-based page, bounded page_size, and search keyword q from URL query params."""
    if not query:
        return 1, default_size, ""
    try:
        page = max(1, int((query.get("page", ["1"])[0] or "1").strip()))
    except (TypeError, ValueError):
        page = 1
    try:
        raw_size = int((query.get("page_size", [str(default_size)])[0] or str(default_size)).strip())
        page_size = max(1, min(max_size, raw_size))
    except (TypeError, ValueError):
        page_size = default_size
    q = (query.get("q", [""])[0] or "").strip()
    return page, page_size, q


def build_pagination_meta(page: int, page_size: int, total: int) -> dict[str, Any]:
    """Compute bounded page metadata."""
    total_pages = max(1, (total + page_size - 1) // page_size)
    safe_page = min(max(1, page), total_pages)
    return {
        "page": safe_page,
        "page_size": page_size,
        "total": total,
        "total_pages": total_pages,
    }


class LoginQueueManager:
    """Client-visible queue gate when many students log in continuously."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._recent_enters: deque[float] = deque()
        self._tickets: dict[str, float] = {}  # ticket_id -> ready_epoch

    def _prune(self, now: float, window_sec: int) -> None:
        while self._recent_enters and now - self._recent_enters[0] > window_sec:
            self._recent_enters.popleft()
        expired = [t for t, ready_at in self._tickets.items() if now - ready_at > 180]
        for t in expired:
            self._tickets.pop(t, None)

    def acquire_or_enqueue(
        self,
        ticket: str | None,
        burst_limit: int,
        window_seconds: int,
    ) -> tuple[bool, dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            self._prune(now, max(2, window_seconds))
            if ticket and ticket in self._tickets:
                ready_at = self._tickets[ticket]
                if now >= ready_at:
                    self._tickets.pop(ticket, None)
                    self._recent_enters.append(now)
                    return True, {"ready": True}
                wait_sec = max(1, int(round(ready_at - now)))
                ahead = sum(1 for r in self._tickets.values() if r <= ready_at)
                return False, {
                    "queued": True,
                    "ticket": ticket,
                    "position": max(1, ahead),
                    "wait_seconds": wait_sec,
                }

            if len(self._recent_enters) < max(1, burst_limit):
                self._recent_enters.append(now)
                return True, {"ready": True}

            # Issue queued ticket spaced by 2 seconds per waiting slot
            waiting_count = len(self._tickets) + 1
            delay = min(30, waiting_count * 2)
            new_ticket = secrets.token_urlsafe(12)
            self._tickets[new_ticket] = now + delay
            return False, {
                "queued": True,
                "ticket": new_ticket,
                "position": waiting_count,
                "wait_seconds": delay,
                "message": "Antrian login mahasiswa aktif karena trafik padat. Anda akan masuk otomatis.",
            }

    def status(self, ticket: str) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            self._prune(now, 10)
            if ticket not in self._tickets:
                return {"found": False, "ready": False, "position": 0, "wait_seconds": 0}
            ready_at = self._tickets[ticket]
            if now >= ready_at:
                return {"found": True, "ready": True, "position": 0, "wait_seconds": 0}
            wait_sec = max(1, int(round(ready_at - now)))
            ahead = sum(1 for r in self._tickets.values() if r <= ready_at)
            return {
                "found": True,
                "ready": False,
                "position": max(1, ahead),
                "wait_seconds": wait_sec,
            }


LOGIN_QUEUE = LoginQueueManager()


def _compute_visitor_badges(
    visited_rows: list[dict[str, Any]],
    total_stands: int,
    has_pioneer_stand: bool = False,
    has_shared: bool = False,
    session_totals: dict[int, int] | None = None,
) -> list[dict[str, Any]]:
    """Compute the 10 streaming-presentation achievement badges (16 groups across 3 sessions)."""
    visited_count = len(visited_rows)

    session_visited: dict[int, int] = {1: 0, 2: 0, 3: 0}
    for r in visited_rows:
        s_num = int(r.get("session_number") or 1)
        if s_num in session_visited:
            session_visited[s_num] += 1
        else:
            session_visited[s_num] = 1

    sess_totals = session_totals or {1: 0, 2: 0, 3: 0}

    # Chronological comments for deterministic anti-copy-paste uniqueness check
    chrono_rows = sorted(
        visited_rows,
        key=lambda r: (str(r.get("reviewed_at") or ""), int(r.get("review_id") or 0)),
    )
    comments_chrono = [str(r.get("comment") or "").strip() for r in chrono_rows]
    deep_word_reviews = sum(1 for c in comments_chrono if count_words(c) >= 12)
    unique_deep_reviews = count_unique_deep_reviews(comments_chrono, min_words=12)

    pioneer_hit = has_pioneer_stand or any(bool(r.get("is_pioneer_stand")) for r in visited_rows)

    target_all = total_stands if total_stands > 0 else 16
    halfway_target = 8 if (total_stands == 0 or total_stands >= 8) else max(1, (total_stands + 1) // 2)

    # Maraton 1 Sesi: any session (1, 2, or 3) where all groups in that session are reviewed
    marathon_unlocked = any(
        sess_totals.get(s, 0) > 0 and session_visited.get(s, 0) >= sess_totals[s]
        for s in (1, 2, 3)
    )
    best_s = 1
    best_ratio = -1.0
    for s in (1, 2, 3):
        tot_s = sess_totals.get(s, 0)
        vis_s = session_visited.get(s, 0)
        ratio = (vis_s / tot_s) if tot_s > 0 else 0.0
        if tot_s > 0 and (ratio > best_ratio or (ratio == best_ratio and vis_s > session_visited.get(best_s, 0))):
            best_ratio = ratio
            best_s = s
    if marathon_unlocked:
        for s in (1, 2, 3):
            if sess_totals.get(s, 0) > 0 and session_visited.get(s, 0) >= sess_totals[s]:
                marathon_progress = f"{session_visited[s]}/{sess_totals[s]} (Sesi {s} tuntas)"
                break
    elif sess_totals.get(best_s, 0) > 0:
        marathon_progress = f"{session_visited.get(best_s, 0)}/{sess_totals[best_s]} (Sesi {best_s})"
    else:
        marathon_progress = "Belum ada kelompok di sesi"

    sesi_hit_count = sum(1 for s in (1, 2, 3) if session_visited.get(s, 0) >= 1)
    share_unlocked = bool(has_shared) and visited_count >= 3
    if share_unlocked:
        share_progress = "Kartu sudah dibagikan!"
    elif visited_count >= 3:
        share_progress = "Siap! Klik Bagikan Kartu"
    else:
        share_progress = f"{visited_count}/3 ulasan dulu"

    return [
        {
            "id": "first_reviewer",
            "name": "Pengulas Pertama",
            "icon": "compass",
            "category": "Eksplorasi",
            "points": 10,
            "desc": "Selesaikan ulasan pertamamu pada 1 kelompok.",
            "how_to": "Buka salah satu tautan unik kelompok lalu kirim rating (1–10) dan ulasan.",
            "progress": f"{min(visited_count, 1)}/1 kelompok",
            "unlocked": visited_count >= 1,
        },
        {
            "id": "streaming_ambassador",
            "name": "Duta Streaming",
            "icon": "share",
            "category": "Social Sharing",
            "points": 15,
            "desc": "Bagikan Kartu Pencapaian untuk pertama kalinya (setelah min. 3 ulasan).",
            "how_to": "Kumpulkan minimal 3 ulasan kelompok lalu klik tombol Bagikan Kartu.",
            "progress": share_progress,
            "unlocked": share_unlocked,
        },
        {
            "id": "fast_pioneer",
            "name": "Pionir Cepat",
            "icon": "zap",
            "category": "Antusiasme",
            "points": 20,
            "desc": "Masuk dalam 5 pengulas pertama pada salah satu kelompok.",
            "how_to": "Segera buka tautan kelompok saat presentasi dimulai dan kirim ulasan.",
            "progress": "Berhasil jadi 5 pengulas pertama!" if pioneer_hit else "Jadi 5 pengulas pertama di 1 kelompok",
            "unlocked": pioneer_hit,
        },
        {
            "id": "critical_reviewer",
            "name": "Pengulas Kritis",
            "icon": "edit",
            "category": "Kualitas (Tier 1)",
            "points": 25,
            "desc": "Tulis 1 ulasan mendalam (minimal 12 kata).",
            "how_to": "Tuliskan kelebihan presentasi serta saran perbaikan minimal 12 kata di kolom ulasan.",
            "progress": f"{min(deep_word_reviews, 1)}/1 ulasan (≥12 kata)",
            "unlocked": deep_word_reviews >= 1,
        },
        {
            "id": "stay_till_end",
            "name": "Setia Sampai Akhir",
            "icon": "star",
            "category": "Retensi Sesi",
            "points": 25,
            "desc": "Ulas minimal 2 kelompok di Sesi 3 (sesi penutup).",
            "how_to": "Ikuti streaming hingga Sesi 3 dan nilai minimal 2 kelompok pada sesi tersebut.",
            "progress": f"{min(session_visited.get(3, 0), 2)}/2 kelompok Sesi 3",
            "unlocked": session_visited.get(3, 0) >= 2,
        },
        {
            "id": "single_session_marathon",
            "name": "Maraton 1 Sesi",
            "icon": "layers",
            "category": "Fokus Sesi",
            "points": 30,
            "desc": "Ulas seluruh kelompok dalam satu sesi penuh tanpa terlewat (Sesi 1, 2, atau 3).",
            "how_to": "Pilih salah satu sesi penuh lalu selesaikan ulasan untuk semua kelompok di sesi itu.",
            "progress": marathon_progress,
            "unlocked": marathon_unlocked,
        },
        {
            "id": "halfway_explorer",
            "name": "Penjelajah Separuh Jalan",
            "icon": "route",
            "category": "Milestone 50%",
            "points": 40,
            "desc": f"Ulas {halfway_target} dari {target_all} kelompok (sekaligus membuka Ranking Personal).",
            "how_to": f"Lanjutkan memberi penilaian hingga {halfway_target} kelompok berbeda.",
            "progress": f"{min(visited_count, halfway_target)}/{halfway_target} kelompok",
            "unlocked": visited_count >= halfway_target,
        },
        {
            "id": "review_curator",
            "name": "Kurator Ulasan",
            "icon": "file",
            "category": "Kualitas (Tier 2)",
            "points": 45,
            "desc": "Tulis 5 ulasan mendalam yang unik (masing-masing ≥12 kata, tidak copy-paste).",
            "how_to": "Berikan ulasan orisinal minimal 12 kata di 5 kelompok berbeda tanpa menjiplak ulasan sebelumnya.",
            "progress": f"{min(unique_deep_reviews, 5)}/5 ulasan unik",
            "unlocked": unique_deep_reviews >= 5,
        },
        {
            "id": "three_session_warrior",
            "name": "Pejuang 3 Sesi",
            "icon": "sliders",
            "category": "Konsistensi",
            "points": 45,
            "desc": "Kirim minimal 1 ulasan di Sesi 1, Sesi 2, dan Sesi 3 sesuai jadwal sesi.",
            "how_to": "Pastikan Anda menyimak dan menilai minimal 1 kelompok di setiap sesi (Sesi 1, 2, dan 3).",
            "progress": f"{sesi_hit_count}/3 sesi diikuti",
            "unlocked": all(session_visited.get(s, 0) >= 1 for s in (1, 2, 3)),
        },
        {
            "id": "conqueror_16",
            "name": f"Penakluk {target_all} Kelompok",
            "icon": "award",
            "category": "Mastery",
            "points": 100,
            "desc": f"Ulas seluruh {target_all} kelompok yang presentasi!",
            "how_to": f"Tuntaskan penilaian untuk semua {target_all} kelompok dari Kelas A, Kelas B, dan Kelas C.",
            "progress": f"{visited_count}/{target_all} kelompok",
            "unlocked": total_stands > 0 and visited_count >= total_stands,
        },
    ]


def _compute_recommendations(
    conn: Any,
    visited_rows: list[dict[str, Any]],
    badges: list[dict[str, Any]],
    settings: dict[str, Any],
) -> dict[str, Any]:
    """Recommend next presentation groups and badges based on sessions & unreviewed groups."""
    visited_ids = {int(r["product_id"]) for r in visited_rows}
    session_visited: dict[int, int] = {1: 0, 2: 0, 3: 0}
    for r in visited_rows:
        s_num = int(r.get("session_number") or 1)
        session_visited[s_num] = session_visited.get(s_num, 0) + 1

    unvisited = conn.execute(
        """
        SELECT
            p.id, p.stand_code, p.url_slug, p.product_name, p.category,
            p.session_number, p.route_order, p.badge_icon,
            p.members, p.members_json, p.description, p.images_json, p.url_unlocked,
            u.nama AS owner_name,
            COUNT(r.id) AS review_count
        FROM products p
        JOIN users u ON u.id = p.owner_id
        LEFT JOIN reviews r ON r.product_id = p.id
        GROUP BY p.id, u.nama
        ORDER BY p.session_number ASC, p.route_order ASC, review_count ASC, p.stand_code ASC
        """
    ).fetchall()

    locked_classes = settings.get("locked_classes") or {}
    candidates = [
        s for s in unvisited
        if int(s["id"]) not in visited_ids
        and _compute_group_completeness(s)[0]
        and bool(s.get("url_unlocked"))
        and not bool(locked_classes.get(s["category"], False))
    ]
    time_context = (
        f"Streaming Presentasi Online 3 Sesi • Jadwal referensi {settings['start_time']}–{settings['end_time']} WIB."
    )

    def route_priority(stand: dict[str, Any]) -> tuple[int, int, int, int]:
        s_num = int(stand.get("session_number") or 1)
        need_session_boost = 0 if session_visited.get(s_num, 0) == 0 else 1
        pioneer_boost = 0 if int(stand["review_count"]) < 5 else 1
        return (need_session_boost, pioneer_boost, s_num, int(stand["route_order"]))

    candidates.sort(key=route_priority)
    recommended_route = []
    for s in candidates[:4]:
        s_num = int(s.get("session_number") or 1)
        reasons = [f"Sesi {s_num} • {s['category']}"]
        if session_visited.get(s_num, 0) == 0:
            reasons.append(f"Lengkapi lencana Pejuang 3 Sesi (Sesi {s_num})")
        if int(s["review_count"]) < 5:
            reasons.append(f"Peluang Pionir Cepat ({s['review_count']}/5 pengulas)")
        recommended_route.append(
            {
                "stand_code": s["stand_code"],
                "url_slug": s.get("url_slug") or s["stand_code"],
                "owner_name": s.get("owner_name") or "",
                "product_name": s["product_name"],
                "category": s["category"],
                "session_number": s_num,
                "route_order": int(s["route_order"]),
                "badge_icon": s["badge_icon"],
                "review_count": int(s["review_count"]),
                "reason": " • ".join(reasons),
            }
        )

    locked_badges = [b for b in badges if not b["unlocked"]]
    recommended_badges = [
        {
            "id": b["id"],
            "name": b["name"],
            "icon": b["icon"],
            "points": b["points"],
            "progress": b["progress"],
            "how_to": b["how_to"],
        }
        for b in locked_badges[:3]
    ]

    return {
        "time_context": time_context,
        "recommended_route": recommended_route,
        "recommended_badges": recommended_badges,
    }


def _save_image_data(
    target_dir: Path,
    url_prefix: str,
    name_prefix: str,
    image_data: str,
    max_bytes: int = 2 * 1024 * 1024,
    label: str = "gambar",
) -> str:
    match = _AVATAR_DATA_RE.match(image_data.strip())
    if not match:
        raise ValueError(f"Format {label} harus PNG, JPG, atau WEBP.")
    ext = match.group(1).lower()
    if ext == "jpeg":
        ext = "jpg"
    raw_b64 = re.sub(r"\s+", "", match.group(2))
    try:
        raw_bytes = base64.b64decode(raw_b64, validate=True)
    except Exception as exc:
        raise ValueError(f"Data {label} tidak valid.") from exc
    if len(raw_bytes) > max_bytes:
        max_mb = max(1, max_bytes // (1024 * 1024))
        raise ValueError(f"Ukuran {label} maksimal {max_mb} MB.")
    if len(raw_bytes) < 32:
        raise ValueError(f"File {label} terlalu kecil / rusak.")

    safe_prefix = re.sub(r"[^a-zA-Z0-9_-]+", "_", name_prefix)[:24] or "img"
    filename = f"{safe_prefix}_{secrets.token_hex(6)}.{ext}"
    (target_dir / filename).write_bytes(raw_bytes)
    return f"{url_prefix}/{filename}"


def _save_avatar_file(nim: str, avatar_data: str) -> str:
    return _save_image_data(
        AVATAR_DIR,
        "/uploads/avatars",
        nim,
        avatar_data,
        max_bytes=2 * 1024 * 1024,
        label="foto profil",
    )


def _parse_images_json(raw: Any) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item).strip() for item in parsed if str(item).strip()][:MAX_GROUP_IMAGES]


def _parse_members_json(raw: Any) -> list[dict[str, str]]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    if not isinstance(parsed, list):
        return []
    out: list[dict[str, str]] = []
    seen_nims: set[str] = set()
    for item in parsed:
        if not isinstance(item, dict):
            continue
        nama = str(item.get("nama") or "").strip()
        nim = re.sub(r"\s+", "", str(item.get("nim") or "").strip())
        if not nama or not nim:
            continue
        key = nim.lower()
        if key in seen_nims:
            continue
        seen_nims.add(key)
        out.append({"nama": nama, "nim": nim})
    return out


def _format_members_display(members_list: list[dict[str, str]]) -> str:
    return ", ".join(f"{m['nama']} ({m['nim']})" for m in members_list)


def _normalize_members_payload(raw_list: Any) -> tuple[list[dict[str, str]], str, str | None]:
    if not isinstance(raw_list, list) or not raw_list:
        return [], "", "Daftar anggota kelompok (Nama & NIM) minimal 1 orang."
    cleaned: list[dict[str, str]] = []
    seen_nims: set[str] = set()
    for idx, item in enumerate(raw_list, start=1):
        if not isinstance(item, dict):
            return [], "", f"Format data anggota ke-{idx} tidak valid."
        nama = str(item.get("nama") or "").strip()
        nim = re.sub(r"\s+", "", str(item.get("nim") or "").strip())
        if len(nama) < 2:
            return [], "", f"Nama anggota ke-{idx} wajib diisi (minimal 2 karakter)."
        if len(nim) < 3:
            return [], "", f"NIM untuk anggota '{nama}' wajib diisi (minimal 3 karakter)."
        key = nim.lower()
        if key in seen_nims:
            return [], "", f"NIM '{nim}' terduplikasi dalam daftar anggota kelompok ini."
        seen_nims.add(key)
        cleaned.append({"nama": nama, "nim": nim})
    return cleaned, _format_members_display(cleaned), None


def _split_reviewable_members(
    members_list: list[dict[str, str]], visitor_nim: str
) -> tuple[list[dict[str, str]], dict[str, str] | None]:
    norm_nim = re.sub(r"\s+", "", str(visitor_nim or "").strip()).lower()
    reviewable: list[dict[str, str]] = []
    self_member: dict[str, str] | None = None
    for m in members_list:
        m_nim = re.sub(r"\s+", "", str(m.get("nim") or "").strip()).lower()
        if norm_nim and m_nim == norm_nim:
            self_member = m
        else:
            reviewable.append(m)
    return reviewable, self_member


def _build_visitor_member_slots(
    members_list: list[dict[str, str]], visitor_nim: str
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None]:
    """Map real group members to anonymous sequential slots (Anggota 1..N) for reviewers."""
    norm_nim = re.sub(r"\s+", "", str(visitor_nim or "").strip()).lower()
    slots_by_key: dict[str, dict[str, Any]] = {}
    reviewable_aliases: list[dict[str, Any]] = []
    self_alias: dict[str, Any] | None = None

    for idx, m in enumerate(members_list, start=1):
        m_nim = str(m.get("nim") or "").strip()
        m_nim_norm = re.sub(r"\s+", "", m_nim).lower()
        member_key = f"anggota-{idx}"
        alias = f"Anggota {idx}"
        is_self = bool(norm_nim and m_nim_norm == norm_nim)

        slots_by_key[member_key] = {
            "member_key": member_key,
            "alias": alias,
            "order": idx,
            "nama": str(m.get("nama") or "").strip(),
            "nim": m_nim,
            "nim_norm": m_nim_norm,
            "is_self": is_self,
        }
        public_slot = {
            "member_key": member_key,
            "alias": alias,
            "order": idx,
        }
        if is_self:
            self_alias = public_slot
        else:
            reviewable_aliases.append(public_slot)

    return slots_by_key, reviewable_aliases, self_alias


def _anonymize_member_reviews_for_visitor(
    member_reviews: list[dict[str, Any]], members_list: list[dict[str, str]]
) -> list[dict[str, Any]]:
    """Replace real member names & NIMs with Anggota 1..N aliases in visitor-facing payloads."""
    order_by_nim: dict[str, int] = {}
    for idx, m in enumerate(members_list, start=1):
        nim_norm = re.sub(r"\s+", "", str(m.get("nim") or "").strip()).lower()
        if nim_norm:
            order_by_nim[nim_norm] = idx

    anonymized: list[dict[str, Any]] = []
    for pos, mr in enumerate(member_reviews, start=1):
        nim_norm = re.sub(r"\s+", "", str(mr.get("member_nim") or "").strip()).lower()
        order = order_by_nim.get(nim_norm, pos)
        anonymized.append(
            {
                "member_name": f"Anggota {order}",
                "member_nim": "",
                "comment": mr.get("comment") or "",
                "pos_keywords": mr.get("pos_keywords") or [],
                "neg_keywords": mr.get("neg_keywords") or [],
            }
        )
    return anonymized


def _fetch_member_reviews_map(conn: Any, review_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    if not review_ids:
        return {}
    rows = conn.execute(
        """
        SELECT review_id, member_name, member_nim, comment, pos_keywords_json, neg_keywords_json
        FROM member_reviews
        WHERE review_id = ANY(%s)
        ORDER BY id ASC
        """,
        (review_ids,),
    ).fetchall()
    grouped: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        rid = int(row["review_id"])
        grouped.setdefault(rid, []).append(
            {
                "member_name": row["member_name"],
                "member_nim": row["member_nim"],
                "comment": row["comment"],
                "pos_keywords": json.loads(row.get("pos_keywords_json") or "[]"),
                "neg_keywords": json.loads(row.get("neg_keywords_json") or "[]"),
            }
        )
    return grouped


def _compute_group_completeness(row: dict[str, Any]) -> tuple[bool, list[str]]:
    """Check whether a group has completed all required profile fields before URL sharing."""
    missing: list[str] = []
    if not str(row.get("product_name") or "").strip():
        missing.append("Judul Presentasi")
    if not _parse_members_json(row.get("members_json")):
        missing.append("Anggota Kelompok (Nama & NIM)")
    if not str(row.get("description") or "").strip():
        missing.append("Deskripsi Singkat Materi")
    img_count = len(_parse_images_json(row.get("images_json")))
    if img_count < MAX_GROUP_IMAGES:
        missing.append(f"3 Gambar ({img_count}/{MAX_GROUP_IMAGES})")
    return (len(missing) == 0), missing


def _delete_group_image_files(paths: list[str]) -> None:
    root = GROUP_IMAGE_DIR.resolve()
    for path_str in paths:
        if not path_str.startswith("/uploads/groups/"):
            continue
        rel = path_str.removeprefix("/uploads/groups/").lstrip("/")
        target = (GROUP_IMAGE_DIR / rel).resolve()
        if root in target.parents and target.is_file():
            try:
                target.unlink()
            except OSError:
                pass


def _process_group_images_payload(
    stand_code: str, existing_images: list[str], raw_images: Any
) -> list[str]:
    if not isinstance(raw_images, list):
        raise ValueError("Daftar gambar harus berupa array.")
    if len(raw_images) > MAX_GROUP_IMAGES:
        raise ValueError(f"Maksimal {MAX_GROUP_IMAGES} gambar per kelompok.")

    existing_set = set(existing_images)
    result: list[str] = []
    for item in raw_images:
        val = str(item or "").strip()
        if not val:
            continue
        if val in existing_set:
            if val not in result:
                result.append(val)
            continue
        saved_url = _save_image_data(
            GROUP_IMAGE_DIR,
            "/uploads/groups",
            stand_code,
            val,
            max_bytes=3 * 1024 * 1024,
            label="gambar presentasi",
        )
        result.append(saved_url)

    removed = [old for old in existing_images if old not in result]
    _delete_group_image_files(removed)
    return result[:MAX_GROUP_IMAGES]


class PameranHTTPServer(ThreadingHTTPServer):
    """Tuned threaded server for 150+ concurrent exhibition visitors."""

    request_queue_size = 128
    daemon_threads = True
    allow_reuse_address = True


class PameranHandler(BaseHTTPRequestHandler):
    server_version = "PameranKaryaHTTP/2.0"

    def log_message(self, format: str, *args: Any) -> None:
        print(f"[{self.log_date_time_string()}] {self.address_string()} - {format % args}")

    def _send_json(
        self,
        status: int,
        payload: Any,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for key, value in extra_headers:
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for key, value in extra_headers:
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self, max_bytes: int = 4_194_304) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "Header Content-Length tidak valid."})
            return None
        if length <= 0 or length > max_bytes:
            self._send_json(400, {"error": "Payload kosong atau terlalu besar."})
            return None
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"error": "Format JSON tidak valid."})
            return None
        if not isinstance(data, dict):
            self._send_json(400, {"error": "Body JSON harus berupa object."})
            return None
        return data

    def _get_cookie_value(self, name: str) -> str | None:
        raw_cookie = self.headers.get("Cookie")
        if not raw_cookie:
            return None
        jar = cookies.SimpleCookie()
        try:
            jar.load(raw_cookie)
        except cookies.CookieError:
            return None
        morsel = jar.get(name)
        return morsel.value if morsel else None

    def _get_session_token(self) -> str | None:
        return self._get_cookie_value(SESSION_COOKIE)

    def _current_user(self) -> dict[str, Any] | None:
        token = self._get_session_token()
        if not token:
            return None
        with get_conn() as conn:
            row = conn.execute(
                """
                SELECT u.id, u.role, u.username, u.nama, u.nim, u.nip,
                       u.assigned_class, u.fakultas, u.prodi, u.avatar_path, s.expires_at
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token = %s
                """,
                (token,),
            ).fetchone()
            if row is None:
                return None
            if utc_now() >= parse_dt(row["expires_at"]):
                conn.execute("DELETE FROM sessions WHERE token = %s", (token,))
                return None
            return {
                "id": row["id"],
                "role": row["role"],
                "username": row["username"],
                "nama": row["nama"],
                "nim": row["nim"],
                "nip": row["nip"],
                "assigned_class": row["assigned_class"],
                "fakultas": row["fakultas"],
                "prodi": row["prodi"],
                "avatar_url": row["avatar_path"],
            }

    def _require_role(self, *allowed_roles: str) -> dict[str, Any] | None:
        user = self._current_user()
        if user is None:
            self._send_json(401, {"error": "Silakan login terlebih dahulu."})
            return None
        if allowed_roles and user["role"] not in allowed_roles:
            self._send_json(403, {"error": "Akses ditolak untuk peran Anda."})
            return None
        return user

    def _require_open_schedule(self) -> bool:
        settings = get_exhibition_settings()
        is_open, msg = check_exhibition_open(settings)
        if not is_open:
            self._send_json(403, {"error": msg})
            return False
        return True

    def _create_session_cookie(self, user_id: int) -> tuple[str, str]:
        token = secrets.token_urlsafe(32)
        now = utc_now()
        expires = now + timedelta(hours=SESSION_TTL_HOURS)
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (%s, %s, %s, %s)",
                (token, user_id, now, expires),
            )
        cookie_val = f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL_HOURS * 3600}"
        return "Set-Cookie", cookie_val

    def _serve_file_from(self, root_dir: Path, rel_path: str) -> None:
        target = (root_dir / rel_path.lstrip("/")).resolve()
        if root_dir.resolve() not in target.parents and target != root_dir.resolve():
            self._send_json(403, {"error": "Forbidden"})
            return
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            self._send_json(404, {"error": "Halaman atau file tidak ditemukan."})
            return

        content_type, _ = mimetypes.guess_type(str(target))
        if not content_type:
            content_type = "application/octet-stream"
        if content_type.startswith("text/") or content_type == "application/javascript":
            content_type = f"{content_type}; charset=utf-8"

        self._send_bytes(200, target.read_bytes(), content_type)

    # ---------------- HTTP Methods ----------------

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path.startswith("/uploads/avatars/"):
            rel = path.removeprefix("/uploads/avatars/")
            self._serve_file_from(AVATAR_DIR, rel)
            return

        if path.startswith("/uploads/groups/"):
            rel = path.removeprefix("/uploads/groups/")
            self._serve_file_from(GROUP_IMAGE_DIR, rel)
            return

        if path == "/api/me":
            user = self._require_role()
            if user:
                self._send_json(200, {"user": user})
            return

        if path == "/api/public/ranking":
            self._handle_public_ranking()
            return

        if path == "/api/public/site-config":
            settings = get_exhibition_settings()
            self._send_json(
                200,
                {
                    "site_config": settings.get("site_config") or DEFAULT_SITE_CONFIG,
                    "defaults": DEFAULT_SITE_CONFIG,
                },
            )
            return

        if path == "/api/public/join-qr":
            base_url = (query.get("base_url", [""])[0] or "").strip()
            self._handle_public_join_qr(base_url)
            return

        if path == "/api/queue/status":
            ticket = (query.get("ticket", [""])[0] or "").strip()
            self._send_json(200, LOGIN_QUEUE.status(ticket))
            return

        if path == "/api/ranking":
            user = self._require_role("visitor", "owner", "pj_kelas", "admin", "dosen")
            if user:
                snapshot = ensure_ranking_snapshot(force=False)
                self._send_json(200, snapshot)
            return

        if path == "/api/visitor/dashboard":
            user = self._require_role("visitor")
            if user:
                self._handle_visitor_dashboard(user)
            return

        if path == "/api/visitor/stand":
            user = self._require_role("visitor")
            if user:
                code = (query.get("code", [""])[0] or "").strip()
                self._handle_visitor_stand_lookup(user, code)
            return

        if path == "/api/visitor/pending-scan":
            user = self._require_role("visitor")
            if user:
                raw_pending = self._get_cookie_value(PENDING_SCAN_COOKIE)
                pending_code = unquote(raw_pending).strip() if raw_pending else None
                clear_pending = (
                    "Set-Cookie",
                    f"{PENDING_SCAN_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0",
                )
                self._send_json(200, {"code": pending_code or None}, extra_headers=[clear_pending])
            return

        if path == "/api/owner/dashboard":
            user = self._require_role("owner")
            if user and self._require_open_schedule():
                self._handle_owner_dashboard(user, query)
            return

        if path == "/api/owner/qr":
            user = self._require_role("owner")
            if user and self._require_open_schedule():
                base_url = (query.get("base_url", [""])[0] or "").strip()
                download = query.get("download", ["0"])[0] == "1"
                self._handle_owner_qr(user, base_url, download)
            return

        if path == "/api/pj/dashboard":
            user = self._require_role("pj_kelas")
            if user:
                self._handle_pj_dashboard(user, query)
            return

        if path == "/api/admin/overview":
            user = self._require_role("admin", "dosen")
            if user:
                self._handle_admin_overview(user, query)
            return

        if path == "/api/admin/stands":
            user = self._require_role("admin", "dosen")
            if user:
                self._handle_admin_stands_page(query)
            return

        if path == "/api/admin/visitors":
            user = self._require_role("admin", "dosen")
            if user:
                self._handle_admin_visitors_page(query)
            return

        if path == "/api/admin/reviews":
            user = self._require_role("admin", "dosen")
            if user:
                self._handle_admin_reviews_page(query)
            return

        if path == "/api/admin/reviews/export":
            user = self._require_role("admin", "dosen")
            if user:
                self._handle_admin_reviews_export(query)
            return

        if path == "/api/admin/live-ranking":
            user = self._require_role("admin", "dosen")
            if user:
                self._send_json(200, compute_live_ranking())
            return

        if path == "/api/admin/excel-template":
            user = self._require_role("admin")
            if user:
                self._handle_admin_excel_template()
            return

        if path == "/api/admin/csv-template":
            user = self._require_role("admin")
            if user:
                self._handle_admin_csv_template()
            return

        if path == "/api/admin/stand-qr":
            user = self._require_role("admin", "dosen")
            if user:
                stand_code = (query.get("code", [""])[0] or "").strip().upper()
                base_url = (query.get("base_url", [""])[0] or "").strip()
                self._handle_stand_qr_svg(stand_code, base_url, download=False)
            return

        if path.startswith("/r/") or path.startswith("/s/"):
            prefix_len = 3
            code_token = unquote(path[prefix_len:]).strip().strip("/")
            self.send_response(302)
            self.send_header("Location", "/visitor.html")
            self.send_header("Cache-Control", "no-store")
            if code_token:
                self.send_header(
                    "Set-Cookie",
                    f"{PENDING_SCAN_COOKIE}={quote(code_token, safe='.-_')}; Path=/; HttpOnly; SameSite=Lax; Max-Age=300",
                )
            self.end_headers()
            return

        if path.startswith("/api/"):
            self._send_json(404, {"error": "Endpoint API tidak ditemukan."})
            return

        route_map = {
            "/visitor/login": "/visitor-login.html",
            "/visitor/login/": "/visitor-login.html",
            "/owner/login": "/owner-login.html",
            "/owner/login/": "/owner-login.html",
            "/pj/login": "/pj-login.html",
            "/pj/login/": "/pj-login.html",
            "/admin/login": "/admin-login.html",
            "/admin/login/": "/admin-login.html",
            "/owner": "/owner.html",
            "/owner/": "/owner.html",
            "/pj": "/pj.html",
            "/pj/": "/pj.html",
            "/admin": "/admin.html",
            "/admin/": "/admin.html",
            "/visitor": "/visitor.html",
            "/visitor/": "/visitor.html",
            "/ranking": "/index.html",
            "/ranking/": "/index.html",
            "/ranking.html": "/index.html",
            "/leaderboard": "/index.html",
            "/leaderboard/": "/index.html",
        }
        mapped = route_map.get(path, path.lstrip("/") or "index.html")
        self._serve_file_from(STATIC_DIR, mapped)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/api/register", "/api/visitor/enter"):
            self._handle_visitor_enter()
            return

        if path == "/api/owner/login":
            self._handle_owner_login()
            return

        if path == "/api/pj/login":
            self._handle_pj_login()
            return

        if path == "/api/admin/login":
            self._handle_admin_login()
            return

        if path == "/api/logout":
            self._handle_logout()
            return

        if path == "/api/visitor/review":
            user = self._require_role("visitor")
            if user and self._require_open_schedule():
                self._handle_visitor_review(user)
            return

        if path == "/api/visitor/share":
            user = self._require_role("visitor")
            if user:
                self._handle_visitor_share(user)
            return

        if path == "/api/owner/groups":
            user = self._require_role("owner", "pj_kelas", "admin")
            if user:
                self._send_json(403, {"error": "Penambahan kelompok hanya dapat dilakukan oleh PJ Kelas atau Admin."})
            return

        if path == "/api/pj/groups":
            user = self._require_role("pj_kelas")
            if user:
                self._handle_pj_create_group(user)
            return

        if path.startswith("/api/pj/groups/") and path.endswith("/link-access"):
            raw_id = path[len("/api/pj/groups/") : -len("/link-access")].strip("/")
            if raw_id.isdigit():
                user = self._require_role("pj_kelas")
                if user:
                    self._handle_pj_toggle_link(user, int(raw_id))
                return

        if path == "/api/pj/class-link-access":
            user = self._require_role("pj_kelas")
            if user:
                self._handle_pj_class_link_access(user)
            return

        if path == "/api/visitor/decode-qr":
            user = self._require_role("visitor")
            if user:
                self._handle_visitor_decode_qr()
            return

        if path == "/api/admin/owners":
            user = self._require_role("admin")
            if user:
                self._handle_admin_create_account()
            return

        if path in ("/api/admin/import-excel", "/api/admin/import-accounts"):
            user = self._require_role("admin")
            if user:
                self._handle_admin_import_excel()
            return

        if path == "/api/admin/settings":
            user = self._require_role("admin")
            if user:
                self._handle_admin_update_settings()
            return

        if path == "/api/admin/site-config":
            user = self._require_role("admin")
            if user:
                self._handle_admin_update_site_config()
            return

        if path == "/api/admin/class-link-access":
            user = self._require_role("admin")
            if user:
                self._handle_admin_class_link_access()
            return

        if path == "/api/admin/ranking/refresh":
            user = self._require_role("admin")
            if user:
                snapshot = ensure_ranking_snapshot(force=True)
                self._send_json(200, {"message": "Snapshot peringkat berhasil diperbarui.", **snapshot})
            return

        self._send_json(404, {"error": "Endpoint API tidak ditemukan."})

    def do_PUT(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path.startswith("/api/owner/groups/"):
            user = self._require_role("owner")
            if not user:
                return
            if not self._require_open_schedule():
                return
            raw_id = path.removeprefix("/api/owner/groups/").strip()
            if not raw_id.isdigit():
                self._send_json(400, {"error": "ID kelompok tidak valid."})
                return
            self._handle_owner_update_group(user, int(raw_id))
            return

        if path.startswith("/api/pj/groups/"):
            user = self._require_role("pj_kelas")
            if not user:
                return
            raw_id = path.removeprefix("/api/pj/groups/").strip()
            if not raw_id.isdigit():
                self._send_json(400, {"error": "ID kelompok tidak valid."})
                return
            self._handle_pj_update_group(user, int(raw_id))
            return

        if path.startswith("/api/admin/groups/"):
            user = self._require_role("admin")
            if not user:
                return
            raw_id = path.removeprefix("/api/admin/groups/").strip()
            if not raw_id.isdigit():
                self._send_json(400, {"error": "ID kelompok tidak valid."})
                return
            self._handle_admin_update_group(int(raw_id))
            return

        if path.startswith("/api/admin/owners/") or path.startswith("/api/admin/accounts/"):
            user = self._require_role("admin")
            if not user:
                return
            prefix = "/api/admin/owners/" if path.startswith("/api/admin/owners/") else "/api/admin/accounts/"
            raw_id = path.removeprefix(prefix).strip()
            if not raw_id.isdigit():
                self._send_json(400, {"error": "ID akun tidak valid."})
                return
            self._handle_admin_update_account(int(raw_id))
            return

        self._send_json(404, {"error": "Endpoint API tidak ditemukan."})

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path.startswith("/api/owner/groups/"):
            user = self._require_role("owner", "pj_kelas", "admin")
            if user:
                self._send_json(403, {"error": "Penghapusan kelompok hanya dapat dilakukan oleh PJ Kelas atau Admin."})
            return

        if path.startswith("/api/pj/groups/"):
            user = self._require_role("pj_kelas")
            if not user:
                return
            raw_id = path.removeprefix("/api/pj/groups/").strip()
            if not raw_id.isdigit():
                self._send_json(400, {"error": "ID kelompok tidak valid."})
                return
            self._handle_pj_delete_group(user, int(raw_id))
            return

        if path.startswith("/api/admin/groups/"):
            user = self._require_role("admin")
            if not user:
                return
            raw_id = path.removeprefix("/api/admin/groups/").strip()
            if not raw_id.isdigit():
                self._send_json(400, {"error": "ID kelompok tidak valid."})
                return
            self._handle_admin_delete_group(int(raw_id))
            return

        if path.startswith("/api/admin/owners/"):
            user = self._require_role("admin")
            if not user:
                return
            raw_id = path.removeprefix("/api/admin/owners/").strip()
            if not raw_id.isdigit():
                self._send_json(400, {"error": "ID akun tidak valid."})
                return
            self._handle_admin_delete_account(int(raw_id))
            return

        self._send_json(404, {"error": "Endpoint API tidak ditemukan."})

    # ---------------- Auth Handlers ----------------

    def _handle_visitor_enter(self) -> None:
        """Visitor entry: Mahasiswa (Nama, NIM, Fakultas, Prodi) or Umum (Nama, Email, Pekerjaan) + Photo + Device Lock."""
        if not self._require_open_schedule():
            return

        data = self._read_json_body()
        if data is None:
            return

        visitor_type = str(data.get("visitor_type") or "mahasiswa").strip().lower()
        if visitor_type not in {"mahasiswa", "umum"}:
            self._send_json(400, {"error": "Tipe pengunjung tidak valid. Pilih Mahasiswa atau Umum."})
            return

        nama = str(data.get("nama", "")).strip()
        device_id = str(data.get("device_id", "")).strip()
        avatar_data = str(data.get("avatar_data", "")).strip()
        queue_ticket = str(data.get("queue_ticket", "")).strip() or None

        if visitor_type == "umum":
            email = str(data.get("email") or data.get("nim") or "").strip().lower()
            pekerjaan = str(data.get("pekerjaan") or data.get("prodi") or "").strip()
            if not all([nama, email, pekerjaan]):
                self._send_json(400, {"error": "Nama Lengkap, Email, dan Pekerjaan wajib diisi."})
                return
            if len(nama) < 2:
                self._send_json(400, {"error": "Nama Lengkap minimal 2 karakter."})
                return
            if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
                self._send_json(400, {"error": "Format email tidak valid. Contoh: nama@email.com"})
                return
            if len(pekerjaan) < 2:
                self._send_json(400, {"error": "Pekerjaan wajib diisi (minimal 2 karakter)."})
                return
            nim = email
            fakultas = "Umum"
            prodi = pekerjaan
            id_label = "Email"
            actor_label = "pengunjung"
        else:
            nim = str(data.get("nim", "")).strip()
            fakultas = str(data.get("fakultas", "")).strip()
            prodi = str(data.get("prodi", "")).strip()
            if not all([nama, nim, fakultas, prodi]):
                self._send_json(400, {"error": "Nama, NIM, Fakultas, dan Prodi wajib diisi."})
                return
            if "@" in nim:
                self._send_json(400, {"error": "Untuk pengunjung non-mahasiswa menggunakan email, silakan pilih tipe 'Umum'."})
                return
            if len(nim) < 4:
                self._send_json(400, {"error": "NIM minimal 4 karakter."})
                return
            id_label = "NIM"
            actor_label = "mahasiswa"

        if not device_id or len(device_id) < 8:
            self._send_json(400, {"error": "Identitas perangkat tidak valid. Aktifkan JavaScript/localStorage."})
            return

        settings = get_exhibition_settings()
        allowed, q_info = LOGIN_QUEUE.acquire_or_enqueue(
            queue_ticket,
            burst_limit=settings["queue_burst_limit"],
            window_seconds=settings["queue_window_seconds"],
        )
        if not allowed:
            self._send_json(202, q_info)
            return

        now = utc_now()
        with get_conn() as conn:
            existing_nim = conn.execute(
                """
                SELECT id, role, username, nama, nim, fakultas, prodi, device_id, avatar_path
                FROM users
                WHERE LOWER(nim) = LOWER(%s) OR LOWER(username) = LOWER(%s)
                LIMIT 1
                """,
                (nim, nim),
            ).fetchone()

            if existing_nim is not None:
                if existing_nim["role"] != "visitor":
                    self._send_json(409, {"error": f"Identitas '{nim}' tidak dapat digunakan."})
                    return

                stored_dev = existing_nim.get("device_id")
                if stored_dev and stored_dev != device_id:
                    self._send_json(
                        403,
                        {
                            "error": (
                                f"{id_label} '{nim}' sudah terdaftar pada perangkat smartphone lain. "
                                f"Satu {actor_label} hanya diizinkan memakai 1 perangkat."
                            )
                        },
                    )
                    return

                if not _names_match_flexibly(existing_nim["nama"], nama):
                    self._send_json(
                        409,
                        {
                            "error": (
                                f"{id_label} '{nim}' sudah terdaftar atas nama lain. "
                                "Gunakan nama lengkap atau singkatannya yang sesuai."
                            )
                        },
                    )
                    return

                avatar_path = existing_nim.get("avatar_path")
                if avatar_data:
                    try:
                        avatar_path = _save_avatar_file(nim, avatar_data)
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                        return

                conn.execute(
                    "UPDATE users SET device_id = COALESCE(device_id, %s), avatar_path = %s WHERE id = %s",
                    (device_id, avatar_path, existing_nim["id"]),
                )
                user_id = int(existing_nim["id"])
                user_obj = {
                    "id": user_id,
                    "role": "visitor",
                    "username": existing_nim["username"],
                    "nama": existing_nim["nama"],
                    "nim": existing_nim["nim"],
                    "fakultas": existing_nim["fakultas"],
                    "prodi": existing_nim["prodi"],
                    "avatar_url": avatar_path,
                }
                status_code = 200
                msg = f"Selamat datang kembali, {existing_nim['nama']}!"
            else:
                # Enforce 1 device = 1 visitor account
                existing_dev = conn.execute(
                    "SELECT nim FROM users WHERE role = 'visitor' AND device_id = %s LIMIT 1",
                    (device_id,),
                ).fetchone()
                if existing_dev is not None:
                    prev_ident = str(existing_dev["nim"] or "")
                    prev_label = "email" if "@" in prev_ident else "NIM"
                    self._send_json(
                        403,
                        {
                            "error": (
                                f"Perangkat ini sudah pernah digunakan oleh {prev_label} {prev_ident}. "
                                "Satu perangkat hanya bisa dipakai untuk satu akun penilai."
                            )
                        },
                    )
                    return

                if not avatar_data:
                    self._send_json(400, {"error": "Foto profil wajib diunggah saat pendaftaran awal."})
                    return
                try:
                    avatar_path = _save_avatar_file(nim, avatar_data)
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return

                try:
                    inserted = conn.execute(
                        """
                        INSERT INTO users (
                            role, username, password_hash, password_salt,
                            nama, nim, fakultas, prodi, device_id, avatar_path, created_at
                        )
                        VALUES ('visitor', %s, NULL, NULL, %s, %s, %s, %s, %s, %s, %s)
                        RETURNING id
                        """,
                        (nim, nama, nim, fakultas, prodi, device_id, avatar_path, now),
                    ).fetchone()
                except UniqueViolation:
                    self._send_json(409, {"error": f"{id_label} atau perangkat sudah terdaftar."})
                    return
                assert inserted is not None
                user_id = int(inserted["id"])
                user_obj = {
                    "id": user_id,
                    "role": "visitor",
                    "username": nim,
                    "nama": nama,
                    "nim": nim,
                    "fakultas": fakultas,
                    "prodi": prodi,
                    "avatar_url": avatar_path,
                }
                status_code = 201
                msg = (
                    "Akun pengunjung umum & foto profil berhasil didaftarkan!"
                    if visitor_type == "umum"
                    else "Akun mahasiswa & foto profil berhasil didaftarkan!"
                )

        cookie_header = self._create_session_cookie(user_id)
        self._send_json(
            status_code,
            {"message": msg, "user": user_obj},
            extra_headers=[cookie_header],
        )

    def _handle_owner_login(self) -> None:
        """Password-protected login for presentation groups (owners) subject to exhibition schedule."""
        if not self._require_open_schedule():
            return

        data = self._read_json_body()
        if data is None:
            return

        username = str(data.get("username", "")).strip()
        password = str(data.get("password", "")).strip()
        if not username or not password:
            self._send_json(400, {"error": "Username dan password wajib diisi."})
            return

        with get_conn() as conn:
            row = conn.execute(
                """
                SELECT id, role, username, password_hash, password_salt, nama, nim, nip, fakultas, prodi
                FROM users
                WHERE LOWER(username) = LOWER(%s) AND role = 'owner'
                LIMIT 1
                """,
                (username,),
            ).fetchone()

        if row is None or not verify_password(password, row["password_hash"], row["password_salt"]):
            self._send_json(401, {"error": "Username atau password kelompok salah."})
            return

        cookie_header = self._create_session_cookie(row["id"])
        self._send_json(
            200,
            {
                "message": "Login kelompok berhasil.",
                "user": {
                    "id": row["id"],
                    "role": row["role"],
                    "username": row["username"],
                    "nama": row["nama"],
                },
            },
            extra_headers=[cookie_header],
        )

    def _handle_pj_login(self) -> None:
        """Password-protected login for PJ Kelas (class coordinators below Admin)."""
        data = self._read_json_body()
        if data is None:
            return

        username = str(data.get("username", "")).strip()
        password = str(data.get("password", "")).strip()
        if not username or not password:
            self._send_json(400, {"error": "Username dan password wajib diisi."})
            return

        with get_conn() as conn:
            row = conn.execute(
                """
                SELECT id, role, username, password_hash, password_salt, nama, assigned_class
                FROM users
                WHERE LOWER(username) = LOWER(%s) AND role = 'pj_kelas'
                LIMIT 1
                """,
                (username,),
            ).fetchone()

        if row is None or not verify_password(password, row["password_hash"], row["password_salt"]):
            self._send_json(401, {"error": "Username atau password PJ Kelas salah."})
            return

        cookie_header = self._create_session_cookie(row["id"])
        self._send_json(
            200,
            {
                "message": "Login PJ Kelas berhasil.",
                "user": {
                    "id": row["id"],
                    "role": row["role"],
                    "username": row["username"],
                    "nama": row["nama"],
                    "assigned_class": row["assigned_class"] or "Kelas A",
                },
            },
            extra_headers=[cookie_header],
        )

    def _handle_admin_login(self) -> None:
        """Password-protected login for Super Admin & Dosen/Pimpinan."""
        data = self._read_json_body()
        if data is None:
            return

        username = str(data.get("username", "")).strip()
        password = str(data.get("password", "")).strip()
        if not username or not password:
            self._send_json(400, {"error": "Username dan password wajib diisi."})
            return

        with get_conn() as conn:
            row = conn.execute(
                """
                SELECT id, role, username, password_hash, password_salt, nama, nip
                FROM users
                WHERE (LOWER(username) = LOWER(%s) OR LOWER(nip) = LOWER(%s))
                  AND role IN ('admin', 'dosen')
                LIMIT 1
                """,
                (username, username),
            ).fetchone()

        if row is None or not verify_password(password, row["password_hash"], row["password_salt"]):
            self._send_json(401, {"error": "Username/NIP atau password salah."})
            return

        cookie_header = self._create_session_cookie(row["id"])
        self._send_json(
            200,
            {
                "message": "Login berhasil.",
                "user": {
                    "id": row["id"],
                    "role": row["role"],
                    "username": row["username"],
                    "nama": row["nama"],
                    "nip": row["nip"],
                },
            },
            extra_headers=[cookie_header],
        )

    def _handle_logout(self) -> None:
        token = self._get_session_token()
        if token:
            with get_conn() as conn:
                conn.execute("DELETE FROM sessions WHERE token = %s", (token,))
        clear_cookie = ("Set-Cookie", f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")
        self._send_json(200, {"message": "Logout berhasil."}, extra_headers=[clear_cookie])

    # ---------------- Public Display Handlers ----------------

    def _handle_public_ranking(self) -> None:
        snapshot = ensure_ranking_snapshot(force=False)
        with get_conn() as conn:
            stats_row = conn.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM products) AS total_stands,
                    (SELECT COUNT(*) FROM users WHERE role = 'visitor') AS total_visitors,
                    (SELECT COUNT(*) FROM reviews) AS total_reviews
                """
            ).fetchone()
            settings = get_exhibition_settings(conn)

        is_open, schedule_msg = check_exhibition_open(settings)
        total_stands = int(stats_row["total_stands"]) if stats_row else 0
        with get_conn() as conn:
            sess_rows = conn.execute(
                "SELECT session_number, COUNT(*) AS cnt FROM products GROUP BY session_number"
            ).fetchall()
        session_totals = {int(r["session_number"] or 1): int(r["cnt"]) for r in sess_rows}
        badge_catalog = _compute_visitor_badges(
            [], total_stands, has_pioneer_stand=False, has_shared=False, session_totals=session_totals
        )

        self._send_json(
            200,
            {
                **snapshot,
                "stats": {
                    "total_stands": total_stands,
                    "total_visitors": int(stats_row["total_visitors"]) if stats_row else 0,
                    "total_reviews": int(stats_row["total_reviews"]) if stats_row else 0,
                },
                "schedule": {
                    **settings,
                    "is_open": is_open,
                    "message": schedule_msg,
                },
                "badge_catalog": badge_catalog,
            },
        )

    def _handle_public_join_qr(self, base_url: str) -> None:
        if base_url and (base_url.startswith("http://") or base_url.startswith("https://")):
            qr_payload = base_url.rstrip("/") + "/visitor/login"
        else:
            host = self.headers.get("Host") or f"localhost:{PORT}"
            qr_payload = f"http://{host}/visitor/login"
        if len(qr_payload.encode("utf-8")) > 104:
            qr_payload = f"http://{self.headers.get('Host') or f'localhost:{PORT}'}/visitor/login"
        svg = generate_qr_svg(qr_payload, module_px=6, quiet_modules=3)
        self._send_bytes(200, svg.encode("utf-8"), "image/svg+xml; charset=utf-8", [("Cache-Control", "no-store")])

    # ---------------- Visitor Handlers ----------------

    def _load_visitor_badges_state(
        self, conn: Any, visitor_id: int
    ) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]], int]:
        stats = conn.execute("SELECT COUNT(*) AS total_stands FROM products").fetchone()
        total_stands = int(stats["total_stands"]) if stats else 0

        user_row = conn.execute("SELECT has_shared FROM users WHERE id = %s", (visitor_id,)).fetchone()
        has_shared = bool(user_row.get("has_shared")) if user_row else False

        sess_rows = conn.execute(
            "SELECT session_number, COUNT(*) AS cnt FROM products GROUP BY session_number"
        ).fetchall()
        session_totals = {int(r["session_number"] or 1): int(r["cnt"]) for r in sess_rows}

        visited_rows = conn.execute(
            """
            SELECT
                p.id AS product_id,
                p.stand_code,
                u.nama AS owner_name,
                p.url_slug,
                p.product_name,
                p.category,
                p.session_number,
                p.badge_icon,
                r.id AS review_id,
                r.rating,
                r.comment,
                r.pos_keywords_json,
                r.neg_keywords_json,
                r.pos_count,
                r.neg_count,
                r.created_at AS reviewed_at,
                (
                    SELECT COUNT(*) FROM reviews r2
                    WHERE r2.product_id = r.product_id AND r2.id <= r.id
                ) <= 5 AS is_pioneer_stand
            FROM reviews r
            JOIN products p ON p.id = r.product_id
            JOIN users u ON u.id = p.owner_id
            WHERE r.visitor_id = %s
            ORDER BY r.created_at DESC
            """,
            (visitor_id,),
        ).fetchall()

        has_pioneer_stand = any(bool(r["is_pioneer_stand"]) for r in visited_rows)
        badges = _compute_visitor_badges(
            visited_rows,
            total_stands,
            has_pioneer_stand=has_pioneer_stand,
            has_shared=has_shared,
            session_totals=session_totals,
        )
        total_points = sum(b["points"] for b in badges if b["unlocked"])
        return visited_rows, total_stands, badges, total_points

    def _handle_visitor_dashboard(self, user: dict[str, Any]) -> None:
        with get_conn() as conn:
            visited_rows, total_stands, badges, total_points = self._load_visitor_badges_state(
                conn, user["id"]
            )
            settings = get_exhibition_settings(conn)
            recommendations = _compute_recommendations(conn, visited_rows, badges, settings)
            docs, _ = load_stand_documents(conn)
            all_groups = conn.execute(
                """
                SELECT
                    p.id AS product_id,
                    p.stand_code,
                    p.url_slug,
                    p.product_name,
                    p.category,
                    p.session_number,
                    p.members,
                    p.members_json,
                    p.description,
                    p.images_json,
                    p.url_unlocked,
                    p.presentation_status,
                    u.nama AS owner_name,
                    COUNT(r.id) AS review_count
                FROM products p
                JOIN users u ON u.id = p.owner_id
                LEFT JOIN reviews r ON r.product_id = p.id
                GROUP BY p.id, u.nama
                ORDER BY p.session_number ASC, p.category ASC, p.route_order ASC, p.id ASC
                """
            ).fetchall()
            member_reviews_map = _fetch_member_reviews_map(
                conn, [int(r["review_id"]) for r in visited_rows if r.get("review_id")]
            )

        visitor_reviews_for_local = [
            {"product_id": r["product_id"], "rating": r["rating"], "comment": r["comment"]}
            for r in visited_rows
        ]
        local_ranking = compute_local_ranking(docs, visitor_reviews_for_local, min_stands=8)
        visited_ids = {int(r["product_id"]) for r in visited_rows}
        members_by_pid = {
            int(g["product_id"]): _parse_members_json(g.get("members_json"))
            for g in all_groups
        }

        locked_classes = settings.get("locked_classes") or {}
        groups_list = []
        for g in all_groups:
            if not (
                _compute_group_completeness(g)[0]
                and (
                    bool(g.get("url_unlocked"))
                    or g.get("presentation_status") == "closed"
                    or bool(locked_classes.get(g["category"], False))
                    or int(g["product_id"]) in visited_ids
                )
            ):
                continue
            g_members = members_by_pid.get(int(g["product_id"]), [])
            groups_list.append(
                {
                    "product_id": int(g["product_id"]),
                    "stand_code": g["stand_code"],
                    "url_slug": g.get("url_slug") or g["stand_code"],
                    "product_name": g["product_name"],
                    "category": g["category"],
                    "session_number": int(g.get("session_number") or 1),
                    "member_count": len(g_members),
                    "members": f"{len(g_members)} Anggota (Identitas Dianonimkan)" if g_members else "",
                    "images": _parse_images_json(g.get("images_json")),
                    "owner_name": g["owner_name"],
                    "url_unlocked": bool(g.get("url_unlocked")) and not bool(locked_classes.get(g["category"], False)),
                    "presentation_status": (
                        "closed"
                        if bool(locked_classes.get(g["category"], False))
                        else (
                            "open"
                            if bool(g.get("url_unlocked"))
                            else ("closed" if g.get("presentation_status") == "closed" else "pending")
                        )
                    ),
                    "review_count": int(g["review_count"]),
                    "already_reviewed": int(g["product_id"]) in visited_ids,
                }
            )

        reviews = [
            {
                "product_id": r["product_id"],
                "stand_code": r["stand_code"],
                "owner_name": r.get("owner_name") or r["stand_code"],
                "url_slug": r.get("url_slug") or r["stand_code"],
                "product_name": r["product_name"],
                "category": r["category"],
                "session_number": int(r.get("session_number") or 1),
                "badge_icon": r["badge_icon"],
                "rating": int(r["rating"]),
                "comment": r["comment"],
                "pos_keywords": json.loads(r.get("pos_keywords_json") or "[]"),
                "neg_keywords": json.loads(r.get("neg_keywords_json") or "[]"),
                "member_reviews": _anonymize_member_reviews_for_visitor(
                    member_reviews_map.get(int(r["review_id"]), []),
                    members_by_pid.get(int(r["product_id"]), []),
                ),
                "reviewed_at": to_iso(r["reviewed_at"]),
            }
            for r in visited_rows
        ]

        self._send_json(
            200,
            {
                "profile": user,
                "visited_count": len(visited_rows),
                "total_stands": total_stands,
                "total_points": total_points,
                "badges": badges,
                "recommendations": recommendations,
                "local_ranking": local_ranking,
                "groups": groups_list,
                "reviews": reviews,
            },
        )

    def _handle_visitor_stand_lookup(self, user: dict[str, Any], raw_code: str) -> None:
        with get_conn() as conn:
            settings = get_exhibition_settings(conn)
            secret = get_qr_secret(conn)
            require_dyn = settings.get("require_dynamic_qr", False)

            lookup_code, qr_valid, qr_err = parse_and_verify_qr_input(raw_code, secret, require_dyn)
            if not lookup_code:
                self._send_json(400, {"error": qr_err or "Tautan atau kode kelompok wajib diisi."})
                return

            product = conn.execute(
                """
                SELECT p.id, p.stand_code, p.url_slug, p.product_name, p.category,
                       p.session_number, p.members, p.members_json, p.description,
                       p.features, p.user_limit, p.target_users, p.zone, p.badge_icon,
                       p.images_json, p.url_unlocked, p.presentation_status, u.nama AS owner_name
                FROM products p
                JOIN users u ON u.id = p.owner_id
                WHERE LOWER(p.url_slug) = LOWER(%s) OR UPPER(p.stand_code) = UPPER(%s)
                LIMIT 1
                """,
                (lookup_code, lookup_code),
            ).fetchone()
            if product is None:
                self._send_json(404, {"error": f"Kelompok dengan tautan/kode '{lookup_code}' tidak ditemukan."})
                return

            is_complete, missing = _compute_group_completeness(product)
            if not is_complete:
                self._send_json(
                    403,
                    {
                        "error": (
                            f"Kelompok {product['owner_name']} belum melengkapi semua keperluan "
                            f"({', '.join(missing)}), sehingga belum siap dinilai."
                        )
                    },
                )
                return

            existing = conn.execute(
                """
                SELECT id, rating, comment, pos_keywords_json, neg_keywords_json, created_at
                FROM reviews WHERE product_id = %s AND visitor_id = %s
                """,
                (product["id"], user["id"]),
            ).fetchone()
            locked_classes = settings.get("locked_classes") or {}
            if existing is None and (
                bool(locked_classes.get(product["category"], False))
                or not bool(product.get("url_unlocked"))
            ):
                if bool(locked_classes.get(product["category"], False)):
                    err_msg = f"Penilaian {product['category']} telah dikunci final oleh Admin."
                elif str(product.get("presentation_status") or "") == "closed":
                    err_msg = f"Penilaian untuk {product['owner_name']} sudah ditutup karena presentasi telah selesai."
                else:
                    err_msg = f"Akses link penilaian untuk {product['owner_name']} belum dibuka oleh PJ Kelas."
                self._send_json(403, {"error": err_msg})
                return
            existing_member_reviews = (
                _fetch_member_reviews_map(conn, [int(existing["id"])]).get(int(existing["id"]), [])
                if existing is not None
                else []
            )

        if not qr_valid:
            self._send_json(403, {"error": qr_err or "Tautan tidak valid atau sudah kedaluwarsa."})
            return

        scan_pass = issue_scan_pass(user["id"], product["stand_code"], secret) if existing is None else None

        stand_payload = dict(product)
        members_list = _parse_members_json(stand_payload.pop("members_json", "[]"))
        _, reviewable_aliases, self_alias = _build_visitor_member_slots(members_list, user.get("nim") or "")

        my_review = None
        if existing is not None:
            my_review = {
                "rating": int(existing["rating"]),
                "comment": existing["comment"],
                "pos_keywords": json.loads(existing.get("pos_keywords_json") or "[]"),
                "neg_keywords": json.loads(existing.get("neg_keywords_json") or "[]"),
                "member_reviews": _anonymize_member_reviews_for_visitor(existing_member_reviews, members_list),
                "created_at": to_iso(existing["created_at"]),
            }

        stand_payload["images"] = _parse_images_json(stand_payload.pop("images_json", "[]"))
        stand_payload["member_count"] = len(members_list)
        stand_payload["members"] = (
            f"{len(members_list)} Anggota (Identitas Dianonimkan)" if members_list else ""
        )
        stand_payload["reviewable_members"] = reviewable_aliases
        stand_payload["is_self_member"] = self_alias is not None
        stand_payload["self_member"] = self_alias

        self._send_json(
            200,
            {
                "stand": stand_payload,
                "already_reviewed": existing is not None,
                "my_review": my_review,
                "scan_pass": scan_pass,
                "require_dynamic_qr": require_dyn,
            },
        )

    def _handle_visitor_review(self, user: dict[str, Any]) -> None:
        data = self._read_json_body()
        if data is None:
            return

        stand_code = str(data.get("stand_code", "")).strip()
        scan_pass = str(data.get("scan_pass", "")).strip()
        qr_token = str(data.get("qr_token", "")).strip()
        comment = str(data.get("comment", "")).strip()
        try:
            rating = int(data.get("rating", 0))
        except (TypeError, ValueError):
            rating = 0

        if not stand_code:
            self._send_json(400, {"error": "Kode kelompok tidak boleh kosong."})
            return
        if rating < 1 or rating > 10:
            self._send_json(400, {"error": "Rating harus antara 1 sampai 10 bintang."})
            return
        if len(comment) < 3:
            self._send_json(400, {"error": "Ulasan (kritik & saran) minimal 3 karakter."})
            return

        sentiment = analyze_sentiment_keywords(comment)

        with get_conn() as conn:
            settings = get_exhibition_settings(conn)
            if settings.get("require_dynamic_qr", False):
                secret = get_qr_secret(conn)
                pass_ok = bool(scan_pass) and verify_scan_pass(scan_pass, user["id"], stand_code, secret)
                if not pass_ok:
                    parsed_code, qr_ok, qr_err = parse_and_verify_qr_input(qr_token, secret, True)
                    if not (qr_ok and parsed_code.upper() == stand_code.upper()):
                        self._send_json(
                            403,
                            {"error": qr_err or "Token sesi kedaluwarsa. Silakan muat ulang tautan kelompok."},
                        )
                        return

            product = conn.execute(
                """
                SELECT id, stand_code, product_name, category, members, members_json, description,
                       images_json, url_unlocked, presentation_status
                FROM products
                WHERE UPPER(stand_code) = UPPER(%s) OR LOWER(url_slug) = LOWER(%s)
                LIMIT 1
                """,
                (stand_code, stand_code),
            ).fetchone()
            if product is None:
                self._send_json(404, {"error": f"Kelompok '{stand_code}' tidak ditemukan."})
                return
            if not _compute_group_completeness(product)[0]:
                self._send_json(
                    403,
                    {"error": "Profil kelompok ini belum dilengkapi oleh kelompoknya sehingga belum siap dinilai."},
                )
                return
            locked_classes = settings.get("locked_classes") or {}
            if bool(locked_classes.get(product["category"], False)):
                self._send_json(
                    403,
                    {"error": f"Penilaian {product['category']} telah dikunci final oleh Admin."},
                )
                return
            if not bool(product.get("url_unlocked")):
                is_closed = str(product.get("presentation_status") or "") == "closed"
                self._send_json(
                    403,
                    {
                        "error": (
                            "Penilaian untuk kelompok ini sudah ditutup karena presentasi telah selesai."
                            if is_closed
                            else "Penilaian belum dapat dikirim karena akses link kelompok ini belum dibuka oleh PJ Kelas."
                        )
                    },
                )
                return

            members_list = _parse_members_json(product.get("members_json"))
            slots_by_key, _, _ = _build_visitor_member_slots(members_list, user.get("nim") or "")
            slot_by_nim = {s["nim_norm"]: s for s in slots_by_key.values() if s["nim_norm"]}
            expected_keys = {k for k, s in slots_by_key.items() if not s["is_self"]}

            raw_member_reviews = data.get("member_reviews")
            if raw_member_reviews is None:
                raw_member_reviews = []
            if not isinstance(raw_member_reviews, list):
                self._send_json(400, {"error": "Format komentar per anggota tidak valid."})
                return

            cleaned_member_reviews: list[dict[str, Any]] = []
            seen_submitted_keys: set[str] = set()

            for entry in raw_member_reviews:
                if not isinstance(entry, dict):
                    self._send_json(400, {"error": "Format komentar anggota tidak valid."})
                    return
                m_key_raw = str(entry.get("member_key") or "").strip().lower()
                target_slot = slots_by_key.get(m_key_raw)
                if target_slot is None:
                    m_nim_raw = re.sub(r"\s+", "", str(entry.get("member_nim") or "").strip()).lower()
                    target_slot = slot_by_nim.get(m_nim_raw)
                if target_slot is None:
                    self._send_json(400, {"error": "Target anggota pada kelompok ini tidak ditemukan."})
                    return
                if target_slot["is_self"]:
                    self._send_json(403, {"error": "Anda tidak dapat menilai atau memberi komentar untuk diri sendiri."})
                    return

                resolved_key = target_slot["member_key"]
                if resolved_key in seen_submitted_keys:
                    self._send_json(400, {"error": f"Komentar untuk {target_slot['alias']} dikirim lebih dari satu kali."})
                    return
                seen_submitted_keys.add(resolved_key)

                m_comment = str(entry.get("comment") or "").strip()
                if len(m_comment) < 3:
                    self._send_json(
                        400,
                        {"error": f"Komentar untuk {target_slot['alias']} minimal 3 karakter."},
                    )
                    return
                m_sent = analyze_sentiment_keywords(m_comment)
                cleaned_member_reviews.append(
                    {
                        "alias": target_slot["alias"],
                        "member_name": target_slot["nama"],
                        "member_nim": target_slot["nim"],
                        "comment": m_comment,
                        "sentiment": m_sent,
                    }
                )

            if len(seen_submitted_keys) != len(expected_keys):
                missing_aliases = [
                    slots_by_key[k]["alias"]
                    for k in sorted(expected_keys, key=lambda item_k: slots_by_key[item_k]["order"])
                    if k not in seen_submitted_keys
                ]
                self._send_json(
                    400,
                    {
                        "error": (
                            "Semua anggota kelompok selain diri sendiri wajib diberi komentar: "
                            + ", ".join(missing_aliases)
                        )
                    },
                )
                return

            _, _, before_badges, _ = self._load_visitor_badges_state(conn, user["id"])
            unlocked_before = {b["id"] for b in before_badges if b["unlocked"]}

            now = utc_now()
            try:
                inserted_review = conn.execute(
                    """
                    INSERT INTO reviews (
                        product_id, visitor_id, rating, comment,
                        pos_keywords_json, neg_keywords_json, pos_count, neg_count, created_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        product["id"],
                        user["id"],
                        rating,
                        comment,
                        json.dumps(sentiment["pos_keywords"], ensure_ascii=False),
                        json.dumps(sentiment["neg_keywords"], ensure_ascii=False),
                        sentiment["pos_count"],
                        sentiment["neg_count"],
                        now,
                    ),
                ).fetchone()
                assert inserted_review is not None
                review_id = int(inserted_review["id"])
                for mr in cleaned_member_reviews:
                    ms = mr["sentiment"]
                    conn.execute(
                        """
                        INSERT INTO member_reviews (
                            review_id, product_id, visitor_id, member_name, member_nim,
                            comment, pos_keywords_json, neg_keywords_json, pos_count, neg_count, created_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            review_id,
                            product["id"],
                            user["id"],
                            mr["member_name"],
                            mr["member_nim"],
                            mr["comment"],
                            json.dumps(ms["pos_keywords"], ensure_ascii=False),
                            json.dumps(ms["neg_keywords"], ensure_ascii=False),
                            ms["pos_count"],
                            ms["neg_count"],
                            now,
                        ),
                    )
            except UniqueViolation:
                self._send_json(409, {"error": "Anda sudah menilai kelompok ini sebelumnya."})
                return

            _, _, after_badges, total_points = self._load_visitor_badges_state(conn, user["id"])
            newly_unlocked = [
                b for b in after_badges if b["unlocked"] and b["id"] not in unlocked_before
            ]

        self._send_json(
            201,
            {
                "message": f"Terima kasih! Penilaian {rating}/10 bintang untuk {product['product_name']} tersimpan.",
                "sentiment": sentiment,
                "member_reviews": [
                    {
                        "member_name": mr["alias"],
                        "member_nim": "",
                        "comment": mr["comment"],
                        "pos_keywords": mr["sentiment"]["pos_keywords"],
                        "neg_keywords": mr["sentiment"]["neg_keywords"],
                    }
                    for mr in cleaned_member_reviews
                ],
                "newly_unlocked": newly_unlocked,
                "badges": after_badges,
                "total_points": total_points,
            },
        )

    def _handle_visitor_share(self, user: dict[str, Any]) -> None:
        with get_conn() as conn:
            visited_rows, _, before_badges, before_points = self._load_visitor_badges_state(conn, user["id"])
            if len(visited_rows) < 3:
                self._send_json(
                    200,
                    {
                        "has_shared": False,
                        "eligible": False,
                        "visited_count": len(visited_rows),
                        "newly_unlocked": [],
                        "badges": before_badges,
                        "total_points": before_points,
                        "message": f"Ulas minimal 3 kelompok ({len(visited_rows)}/3) untuk membuka lencana Duta Streaming.",
                    },
                )
                return

            unlocked_before = {b["id"] for b in before_badges if b["unlocked"]}
            conn.execute("UPDATE users SET has_shared = TRUE WHERE id = %s", (user["id"],))
            _, _, after_badges, total_points = self._load_visitor_badges_state(conn, user["id"])
            newly_unlocked = [
                b for b in after_badges if b["unlocked"] and b["id"] not in unlocked_before
            ]

        self._send_json(
            200,
            {
                "has_shared": True,
                "eligible": True,
                "visited_count": len(visited_rows),
                "newly_unlocked": newly_unlocked,
                "badges": after_badges,
                "total_points": total_points,
                "message": "Pencapaian berhasil dibagikan!",
            },
        )

    def _handle_visitor_decode_qr(self) -> None:
        if not _QR_DECODE_AVAILABLE or Image is None or ImageOps is None or _pyzbar_decode is None:
            self._send_json(
                501,
                {
                    "available": False,
                    "code": None,
                    "error": "Decoder QR server belum tersedia di environment ini.",
                },
            )
            return

        data = self._read_json_body(max_bytes=4_000_000)
        if data is None:
            return
        image_data = str(data.get("image_data", "")).strip()
        m = _AVATAR_DATA_RE.match(image_data)
        if not m:
            self._send_json(400, {"available": True, "code": None, "error": "Format gambar tidak valid."})
            return

        try:
            raw_bytes = base64.b64decode(m.group(2), validate=True)
        except Exception:
            self._send_json(400, {"available": True, "code": None, "error": "Data gambar rusak."})
            return

        if len(raw_bytes) > 3 * 1024 * 1024:
            self._send_json(400, {"available": True, "code": None, "error": "Ukuran gambar terlalu besar."})
            return

        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                gray = ImageOps.exif_transpose(img).convert("L")
                results = _pyzbar_decode(gray)
                if not results:
                    results = _pyzbar_decode(ImageOps.autocontrast(gray))
        except Exception:
            self._send_json(400, {"available": True, "code": None, "error": "Gagal memproses gambar QR."})
            return

        decoded_val = ""
        for item in results or []:
            try:
                text = item.data.decode("utf-8", errors="ignore").strip()
            except Exception:
                text = ""
            if text:
                decoded_val = text
                break

        self._send_json(200, {"available": True, "code": decoded_val or None})

    # ---------------- Owner (Kelompok) & PJ Kelas Handlers ----------------

    def _generate_stand_code(self, conn: Any, category: str) -> str:
        """Generate the next sequential stand code (e.g. KLP-A01) for a class."""
        cls_letter = category.replace("Kelas ", "").strip().upper()[:1] or "A"
        existing_count = conn.execute(
            "SELECT COUNT(*) AS cnt FROM products WHERE category = %s",
            (category,),
        ).fetchone()
        seq = (int(existing_count["cnt"]) if existing_count else 0) + 1
        stand_code = f"KLP-{cls_letter}{seq:02d}"
        while conn.execute(
            "SELECT 1 FROM products WHERE UPPER(stand_code) = %s LIMIT 1", (stand_code,)
        ).fetchone():
            seq += 1
            stand_code = f"KLP-{cls_letter}{seq:02d}"
        return stand_code

    def _resolve_route_order(
        self,
        conn: Any,
        category: str,
        session_number: int,
        raw_order: Any,
        exclude_group_id: int | None = None,
        auto_on_conflict: bool = False,
    ) -> tuple[int | None, str | None]:
        """Validate or auto-assign a unique route_order within (category, session_number)."""
        def _next_available() -> int:
            if exclude_group_id is not None:
                row = conn.execute(
                    "SELECT COALESCE(MAX(route_order), 0) + 1 AS nxt FROM products WHERE category = %s AND session_number = %s AND id <> %s",
                    (category, session_number, exclude_group_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COALESCE(MAX(route_order), 0) + 1 AS nxt FROM products WHERE category = %s AND session_number = %s",
                    (category, session_number),
                ).fetchone()
            return max(1, int(row["nxt"]) if row else 1)

        raw_str = "" if raw_order is None else str(raw_order).strip()
        if not raw_str:
            return _next_available(), None

        try:
            order_val = int(float(raw_str))
        except (TypeError, ValueError):
            return None, "Urutan tampil harus berupa angka minimal 1."
        if order_val < 1:
            return None, "Urutan tampil minimal adalah 1."

        if exclude_group_id is not None:
            conflict = conn.execute(
                """
                SELECT p.id, u.nama AS owner_name, p.product_name
                FROM products p
                JOIN users u ON u.id = p.owner_id
                WHERE p.category = %s AND p.session_number = %s AND p.route_order = %s AND p.id <> %s
                LIMIT 1
                """,
                (category, session_number, order_val, exclude_group_id),
            ).fetchone()
        else:
            conflict = conn.execute(
                """
                SELECT p.id, u.nama AS owner_name, p.product_name
                FROM products p
                JOIN users u ON u.id = p.owner_id
                WHERE p.category = %s AND p.session_number = %s AND p.route_order = %s
                LIMIT 1
                """,
                (category, session_number, order_val),
            ).fetchone()

        if conflict is not None:
            if auto_on_conflict:
                return _next_available(), None
            return (
                None,
                f"Urutan tampil #{order_val} di {category} Sesi {session_number} sudah dipakai oleh {conflict['owner_name']} ({conflict['product_name']}).",
            )
        return order_val, None

    def _query_anonymous_reviews_and_stats(
        self,
        conn: Any,
        valid_ids: list[int],
        selected_group_id: int | None,
        page: int,
        page_size: int,
        q: str,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any], int | None]:
        """Compute rating stats and paginated anonymous reviews (never exposing visitor identity)."""
        if selected_group_id is not None and selected_group_id not in valid_ids:
            selected_group_id = None

        dist = {str(score): 0 for score in range(1, 11)}
        total_reviews_all = 0
        avg_rating = 0.0
        anon_reviews: list[dict[str, Any]] = []
        meta = build_pagination_meta(page, page_size, 0)
        like_q = f"%{q.lower()}%" if q else ""

        if valid_ids:
            target_ids = [selected_group_id] if selected_group_id is not None else valid_ids
            stat_rows = conn.execute(
                """
                SELECT rating, COUNT(*) AS cnt
                FROM reviews
                WHERE product_id = ANY(%s)
                GROUP BY rating
                """,
                (target_ids,),
            ).fetchall()
            total_score = 0
            for sr in stat_rows:
                r_val = int(sr["rating"])
                cnt = int(sr["cnt"])
                dist[str(r_val)] = dist.get(str(r_val), 0) + cnt
                total_reviews_all += cnt
                total_score += r_val * cnt
            avg_rating = round(total_score / total_reviews_all, 2) if total_reviews_all else 0.0

            where_sql = "WHERE r.product_id = ANY(%s)"
            params: list[Any] = [target_ids]
            if like_q:
                where_sql += " AND (LOWER(r.comment) LIKE %s OR LOWER(p.product_name) LIKE %s OR LOWER(p.stand_code) LIKE %s)"
                params.extend([like_q, like_q, like_q])

            count_row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM reviews r JOIN products p ON p.id = r.product_id {where_sql}",
                tuple(params),
            ).fetchone()
            filtered_total = int(count_row["cnt"]) if count_row else 0
            meta = build_pagination_meta(page, page_size, filtered_total)
            offset = (meta["page"] - 1) * meta["page_size"]

            # IMPORTANT: Never expose visitor identity (nama, nim, fakultas, prodi, visitor_id)
            reviews = conn.execute(
                f"""
                SELECT r.id, r.rating, r.comment, r.pos_keywords_json, r.neg_keywords_json,
                       r.created_at, p.stand_code, p.product_name, p.category, p.session_number
                FROM reviews r
                JOIN products p ON p.id = r.product_id
                {where_sql}
                ORDER BY r.created_at DESC
                LIMIT %s OFFSET %s
                """,
                tuple(params) + (meta["page_size"], offset),
            ).fetchall()
            member_reviews_map = _fetch_member_reviews_map(
                conn, [int(r["id"]) for r in reviews]
            )

            anon_reviews = [
                {
                    "id": r["id"],
                    "stand_code": r["stand_code"],
                    "product_name": r["product_name"],
                    "category": r["category"],
                    "session_number": int(r.get("session_number") or 1),
                    "rating": int(r["rating"]),
                    "comment": r["comment"],
                    "pos_keywords": json.loads(r.get("pos_keywords_json") or "[]"),
                    "neg_keywords": json.loads(r.get("neg_keywords_json") or "[]"),
                    "member_reviews": member_reviews_map.get(int(r["id"]), []),
                    "created_at": to_iso(r["created_at"]),
                }
                for r in reviews
            ]

        stats = {
            "avg_rating": avg_rating,
            "review_count": total_reviews_all,
            "distribution": dist,
        }
        return stats, anon_reviews, meta, selected_group_id

    def _handle_owner_dashboard(
        self, user: dict[str, Any], query: dict[str, list[str]] | None = None
    ) -> None:
        page, page_size, q = parse_page_params(query, default_size=10, max_size=30)
        raw_group_id = (query.get("group_id", [""])[0] or "").strip() if query else ""
        selected_group_id = int(raw_group_id) if raw_group_id.isdigit() else None

        with get_conn() as conn:
            groups_rows = conn.execute(
                """
                SELECT
                    p.id, p.stand_code, p.url_slug, p.product_name, p.category,
                    p.session_number, p.members, p.members_json, p.description, p.features,
                    p.target_users, p.route_order, p.images_json, p.url_unlocked,
                    p.presentation_status, p.created_at,
                    COALESCE(ROUND(AVG(r.rating)::numeric, 2), 0.0)::double precision AS avg_rating,
                    COUNT(r.id) AS review_count
                FROM products p
                LEFT JOIN reviews r ON r.product_id = p.id
                WHERE p.owner_id = %s
                GROUP BY p.id
                ORDER BY p.session_number ASC, p.route_order ASC, p.id ASC
                """,
                (user["id"],),
            ).fetchall()

            locked_classes = get_exhibition_settings(conn).get("locked_classes") or {}
            groups_list = []
            for g in groups_rows:
                is_complete, missing_fields = _compute_group_completeness(g)
                is_admin_locked = bool(locked_classes.get(g["category"], False))
                is_unlocked = bool(g.get("url_unlocked")) and is_complete and not is_admin_locked
                slug = g.get("url_slug") or g["stand_code"]
                groups_list.append(
                    {
                        "id": int(g["id"]),
                        "stand_code": g["stand_code"],
                        "product_name": g["product_name"],
                        "category": g["category"],
                        "session_number": int(g.get("session_number") or 1),
                        "members": g.get("members") or "",
                        "members_list": _parse_members_json(g.get("members_json")),
                        "description": g.get("description") or "",
                        "features": g.get("features") or "",
                        "target_users": g.get("target_users") or "",
                        "route_order": int(g.get("route_order") or 1),
                        "images": _parse_images_json(g.get("images_json")),
                        "is_profile_complete": is_complete,
                        "missing_fields": missing_fields,
                        "admin_locked": is_admin_locked,
                        "url_unlocked": is_unlocked,
                        "presentation_status": (
                            "closed"
                            if is_admin_locked
                            else (
                                "open"
                                if is_unlocked
                                else ("closed" if g.get("presentation_status") == "closed" else "pending")
                            )
                        ),
                        "url_slug": slug if is_unlocked else None,
                        "review_url_path": f"/r/{slug}" if is_unlocked else None,
                        "avg_rating": float(g["avg_rating"]),
                        "review_count": int(g["review_count"]),
                        "created_at": to_iso(g.get("created_at")),
                    }
                )

            valid_ids = [g["id"] for g in groups_list]
            stats, anon_reviews, meta, selected_group_id = self._query_anonymous_reviews_and_stats(
                conn, valid_ids, selected_group_id, page, page_size, q
            )

        self._send_json(
            200,
            {
                "owner": {"id": user["id"], "nama": user["nama"], "username": user["username"]},
                "groups": groups_list,
                "selected_group_id": selected_group_id,
                "stats": stats,
                "reviews": anon_reviews,
                "reviews_pagination": meta,
            },
        )

    def _handle_owner_update_group(self, user: dict[str, Any], group_id: int) -> None:
        data = self._read_json_body(max_bytes=12_582_912)
        if data is None:
            return

        product_name = str(data.get("product_name", "")).strip()
        description = str(data.get("description", "")).strip()
        if not product_name:
            self._send_json(400, {"error": "Judul presentasi wajib diisi."})
            return

        members_list, members, members_err = _normalize_members_payload(data.get("members_list"))
        if members_err:
            self._send_json(400, {"error": members_err})
            return
        members_json_str = json.dumps(members_list, ensure_ascii=False)

        if not description:
            self._send_json(400, {"error": "Deskripsi singkat materi wajib diisi."})
            return

        has_images_key = "images" in data

        with get_conn() as conn:
            existing = conn.execute(
                "SELECT id, stand_code, images_json FROM products WHERE id = %s AND owner_id = %s",
                (group_id, user["id"]),
            ).fetchone()
            if existing is None:
                self._send_json(404, {"error": "Kelompok tidak ditemukan atau bukan milik akun Anda."})
                return

            existing_images = _parse_images_json(existing.get("images_json"))
            if has_images_key:
                try:
                    final_images = _process_group_images_payload(
                        existing["stand_code"], existing_images, data.get("images")
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                images_json_str = json.dumps(final_images, ensure_ascii=False)
            else:
                final_images = existing_images
                images_json_str = existing.get("images_json") or "[]"

            if len(final_images) != MAX_GROUP_IMAGES:
                self._send_json(
                    400,
                    {
                        "error": (
                            f"Wajib mengunggah tepat {MAX_GROUP_IMAGES} gambar presentasi "
                            f"(saat ini {len(final_images)}/{MAX_GROUP_IMAGES})."
                        )
                    },
                )
                return

            conn.execute(
                """
                UPDATE products
                SET product_name = %s, members = %s, members_json = %s, description = %s, images_json = %s
                WHERE id = %s AND owner_id = %s
                """,
                (product_name, members, members_json_str, description, images_json_str, group_id, user["id"]),
            )
        self._send_json(
            200,
            {
                "message": f"Profil kelompok '{product_name}' berhasil disimpan dan siap dibagikan oleh PJ Kelas.",
                "images": final_images,
                "members_list": members_list,
                "is_profile_complete": True,
                "missing_fields": [],
            },
        )

    def _handle_pj_dashboard(
        self, user: dict[str, Any], query: dict[str, list[str]] | None = None
    ) -> None:
        assigned_class = _normalize_category(str(user.get("assigned_class") or "Kelas A"))

        with get_conn() as conn:
            groups_rows = conn.execute(
                """
                SELECT
                    p.id, p.owner_id, u.username AS owner_username, u.nama AS owner_name,
                    p.stand_code, p.url_slug, p.product_name, p.category,
                    p.session_number, p.members, p.members_json, p.description, p.features,
                    p.target_users, p.route_order, p.images_json, p.url_unlocked,
                    p.presentation_status, p.created_at
                FROM products p
                JOIN users u ON u.id = p.owner_id
                WHERE p.category = %s
                ORDER BY p.session_number ASC, p.route_order ASC, p.id ASC
                """,
                (assigned_class,),
            ).fetchall()

            class_alerts = compute_class_schedule_alerts(conn)
            schedule_alert = next(
                (a for a in class_alerts if a["category"] == assigned_class),
                None,
            )

            session_counts = {"1": 0, "2": 0, "3": 0}
            groups_list = []
            for g in groups_rows:
                sess_num = int(g.get("session_number") or 1)
                session_counts[str(sess_num)] = session_counts.get(str(sess_num), 0) + 1
                is_complete, missing_fields = _compute_group_completeness(g)
                is_unlocked = bool(g.get("url_unlocked")) and is_complete
                groups_list.append(
                    {
                        "id": int(g["id"]),
                        "owner_id": int(g["owner_id"]),
                        "owner_username": g["owner_username"],
                        "owner_name": g["owner_name"],
                        "stand_code": g["stand_code"],
                        "url_slug": (g.get("url_slug") or g["stand_code"]) if is_complete else None,
                        "review_url_path": f"/r/{g.get('url_slug') or g['stand_code']}" if is_complete else None,
                        "product_name": g["product_name"],
                        "category": g["category"],
                        "session_number": sess_num,
                        "members": g.get("members") or "",
                        "description": g.get("description") or "",
                        "features": g.get("features") or "",
                        "target_users": g.get("target_users") or "",
                        "route_order": int(g.get("route_order") or 1),
                        "images": _parse_images_json(g.get("images_json")),
                        "is_profile_complete": is_complete,
                        "missing_fields": missing_fields,
                        "url_unlocked": is_unlocked,
                        "presentation_status": (
                            "open"
                            if is_unlocked
                            else ("closed" if g.get("presentation_status") == "closed" else "pending")
                        ),
                        "created_at": to_iso(g.get("created_at")),
                    }
                )

        self._send_json(
            200,
            {
                "pj": {
                    "id": user["id"],
                    "nama": user["nama"],
                    "username": user["username"],
                    "assigned_class": assigned_class,
                },
                "groups": groups_list,
                "session_counts": session_counts,
                "schedule_alert": schedule_alert,
                "admin_locked": bool(schedule_alert and schedule_alert.get("admin_locked")),
            },
        )

    def _handle_pj_create_group(self, user: dict[str, Any]) -> None:
        assigned_class = _normalize_category(str(user.get("assigned_class") or "Kelas A"))
        data = self._read_json_body()
        if data is None:
            return

        username = str(data.get("username", "")).strip()
        password = str(data.get("password", "")).strip()
        nama = str(data.get("nama", "")).strip()
        stand_code = str(data.get("stand_code", "")).strip().upper()
        session_number = _normalize_session_number(data.get("session_number", 1))

        if not all([username, password, nama]):
            self._send_json(400, {"error": "Username akun kelompok, password, dan nama kelompok wajib diisi."})
            return
        if len(password) < 4:
            self._send_json(400, {"error": "Password minimal 4 karakter."})
            return

        pw_hash, pw_salt = hash_password(password)
        now = utc_now()

        try:
            with get_conn() as conn:
                dup = conn.execute(
                    "SELECT 1 FROM users WHERE LOWER(username) = LOWER(%s) OR LOWER(nim) = LOWER(%s) LIMIT 1",
                    (username, username),
                ).fetchone()
                if dup is not None:
                    self._send_json(409, {"error": f"Username '{username}' sudah digunakan."})
                    return

                route_order, order_err = self._resolve_route_order(
                    conn, assigned_class, session_number, data.get("route_order")
                )
                if order_err or route_order is None:
                    self._send_json(409, {"error": order_err or "Urutan tampil tidak valid."})
                    return

                if not stand_code:
                    stand_code = self._generate_stand_code(conn, assigned_class)

                inserted_owner = conn.execute(
                    """
                    INSERT INTO users (role, username, password_hash, password_salt, nama, created_at)
                    VALUES ('owner', %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (username, pw_hash, pw_salt, nama, now),
                ).fetchone()
                assert inserted_owner is not None
                owner_id = int(inserted_owner["id"])

                url_slug = generate_unique_url_slug(stand_code)
                inserted_group = conn.execute(
                    """
                    INSERT INTO products (
                        owner_id, stand_code, url_slug, product_name, category, session_number,
                        members, description, features, user_limit, target_users,
                        zone, route_order, badge_name, badge_icon, images_json, created_at
                    )
                    VALUES (%s, %s, %s, '', %s, %s, '', '', '', '', '', %s, %s, %s, '', '[]', %s)
                    RETURNING id
                    """,
                    (
                        owner_id,
                        stand_code,
                        url_slug,
                        assigned_class,
                        session_number,
                        f"Sesi {session_number}",
                        route_order,
                        stand_code,
                        now,
                    ),
                ).fetchone()
        except UniqueViolation as exc:
            msg = str(exc)
            if "idx_products_class_session_order" in msg or "route_order" in msg:
                self._send_json(409, {"error": f"Urutan tampil di {assigned_class} Sesi {session_number} sudah dipakai kelompok lain."})
            elif "stand_code" in msg:
                self._send_json(409, {"error": f"Kode kelompok '{stand_code}' sudah dipakai."})
            else:
                self._send_json(409, {"error": f"Username '{username}' sudah digunakan."})
            return

        assert inserted_group is not None
        self._send_json(
            201,
            {
                "message": f"Akun {nama} (@{username}, {stand_code}) dibuat. Menunggu kelompok melengkapi profil.",
                "group_id": int(inserted_group["id"]),
                "owner_id": owner_id,
                "stand_code": stand_code,
                "url_slug": url_slug,
                "review_url_path": f"/r/{url_slug}",
            },
        )

    def _update_group_and_owner(
        self, group_id: int, data: dict[str, Any], forced_category: str | None = None
    ) -> None:
        """Update presentation group fields and optionally its owner account credentials."""
        is_pj_mode = forced_category is not None
        product_name = str(data.get("product_name", "")).strip()
        if not is_pj_mode and not product_name:
            self._send_json(400, {"error": "Judul presentasi wajib diisi."})
            return

        session_number = _normalize_session_number(data.get("session_number", 1))
        members = str(data.get("members", "")).strip()
        description = str(data.get("description", "")).strip()
        features = str(data.get("features", "")).strip()
        target_users = str(data.get("target_users", "")).strip()
        nama = str(data.get("nama", "")).strip()
        username = str(data.get("username", "")).strip()
        password = str(data.get("password", "")).strip()
        if is_pj_mode and not nama:
            self._send_json(400, {"error": "Nama kelompok wajib diisi."})
            return
        if password and len(password) < 4:
            self._send_json(400, {"error": "Password baru minimal 4 karakter."})
            return

        try:
            with get_conn() as conn:
                if is_pj_mode:
                    existing = conn.execute(
                        "SELECT id, owner_id, category, product_name FROM products WHERE id = %s AND category = %s",
                        (group_id, forced_category),
                    ).fetchone()
                    if existing is None:
                        self._send_json(404, {"error": "Kelompok tidak ditemukan atau bukan di kelas Anda."})
                        return
                    target_category = forced_category
                else:
                    existing = conn.execute(
                        "SELECT id, owner_id, category, product_name FROM products WHERE id = %s",
                        (group_id,),
                    ).fetchone()
                    if existing is None:
                        self._send_json(404, {"error": "Kelompok tidak ditemukan."})
                        return
                    raw_cat = str(data.get("category", "")).strip()
                    target_category = _normalize_category(raw_cat) if raw_cat else existing["category"]

                route_order, order_err = self._resolve_route_order(
                    conn,
                    target_category,
                    session_number,
                    data.get("route_order"),
                    exclude_group_id=group_id,
                )
                if order_err or route_order is None:
                    self._send_json(409, {"error": order_err or "Urutan tampil tidak valid."})
                    return

                owner_id = int(existing["owner_id"])
                if is_pj_mode:
                    # PJ Kelas hanya mengelola jadwal (sesi, urutan) & akun kelompok; data isi profil milik kelompok
                    conn.execute(
                        """
                        UPDATE products
                        SET session_number = %s, zone = %s, route_order = %s
                        WHERE id = %s
                        """,
                        (session_number, f"Sesi {session_number}", route_order, group_id),
                    )
                    label_msg = nama
                else:
                    raw_mlist = data.get("members_list")
                    extra_sql = ""
                    extra_params: tuple[Any, ...] = ()
                    if isinstance(raw_mlist, list):
                        m_list, m_disp, m_err = _normalize_members_payload(raw_mlist)
                        if m_err:
                            self._send_json(400, {"error": m_err})
                            return
                        members = m_disp
                        extra_sql = ", members_json = %s"
                        extra_params = (json.dumps(m_list, ensure_ascii=False),)
                    elif members:
                        parsed_pairs = [
                            {"nama": m.group(1).strip(), "nim": re.sub(r"\s+", "", m.group(2).strip())}
                            for m in re.finditer(r"([^,()]+?)\s*\(([^()]{3,})\)", members)
                        ]
                        if parsed_pairs:
                            m_list, m_disp, m_err = _normalize_members_payload(parsed_pairs)
                            if not m_err:
                                members = m_disp
                                extra_sql = ", members_json = %s"
                                extra_params = (json.dumps(m_list, ensure_ascii=False),)
                    conn.execute(
                        f"""
                        UPDATE products
                        SET product_name = %s, category = %s, session_number = %s,
                            members = %s, description = %s, features = %s,
                            target_users = %s, zone = %s, route_order = %s{extra_sql}
                        WHERE id = %s
                        """,
                        (
                            product_name,
                            target_category,
                            session_number,
                            members,
                            description,
                            features,
                            target_users,
                            f"Sesi {session_number}",
                            route_order,
                        )
                        + extra_params
                        + (group_id,),
                    )
                    label_msg = product_name

                if username:
                    dup = conn.execute(
                        "SELECT 1 FROM users WHERE (LOWER(username) = LOWER(%s) OR LOWER(nim) = LOWER(%s)) AND id <> %s LIMIT 1",
                        (username, username, owner_id),
                    ).fetchone()
                    if dup is not None:
                        self._send_json(409, {"error": f"Username '{username}' sudah digunakan akun lain."})
                        return
                    conn.execute("UPDATE users SET username = %s WHERE id = %s AND role = 'owner'", (username, owner_id))
                if nama:
                    conn.execute("UPDATE users SET nama = %s WHERE id = %s AND role = 'owner'", (nama, owner_id))
                if password:
                    pw_hash, pw_salt = hash_password(password)
                    conn.execute(
                        "UPDATE users SET password_hash = %s, password_salt = %s WHERE id = %s AND role = 'owner'",
                        (pw_hash, pw_salt, owner_id),
                    )
        except UniqueViolation as exc:
            msg = str(exc)
            if "idx_products_class_session_order" in msg or "route_order" in msg:
                self._send_json(409, {"error": "Urutan tampil di kelas dan sesi ini sudah dipakai kelompok lain."})
            else:
                self._send_json(409, {"error": f"Username '{username}' sudah digunakan."})
            return

        self._send_json(200, {"message": f"Data kelompok '{label_msg}' berhasil diperbarui."})

    def _handle_pj_update_group(self, user: dict[str, Any], group_id: int) -> None:
        assigned_class = _normalize_category(str(user.get("assigned_class") or "Kelas A"))
        data = self._read_json_body()
        if data is None:
            return
        self._update_group_and_owner(group_id, data, forced_category=assigned_class)

    def _handle_pj_delete_group(self, user: dict[str, Any], group_id: int) -> None:
        assigned_class = _normalize_category(str(user.get("assigned_class") or "Kelas A"))
        with get_conn() as conn:
            res = conn.execute(
                "DELETE FROM products WHERE id = %s AND category = %s RETURNING id, owner_id, images_json",
                (group_id, assigned_class),
            ).fetchone()
            if res is None:
                self._send_json(404, {"error": "Kelompok tidak ditemukan atau bukan di kelas Anda."})
                return
            _delete_group_image_files(_parse_images_json(res.get("images_json")))
            remaining = conn.execute(
                "SELECT COUNT(*) AS cnt FROM products WHERE owner_id = %s",
                (res["owner_id"],),
            ).fetchone()
            if remaining and int(remaining["cnt"]) == 0:
                conn.execute("DELETE FROM users WHERE id = %s AND role = 'owner'", (res["owner_id"],))
        self._send_json(200, {"message": "Kelompok dan akun kelompoknya berhasil dihapus."})

    def _handle_pj_toggle_link(self, user: dict[str, Any], group_id: int) -> None:
        """Toggle URL access visibility for a group owned by PJ Kelas's assigned class."""
        body = self._read_json_body()
        if body is None:
            return
        if "unlocked" not in body or not isinstance(body["unlocked"], bool):
            self._send_json(400, {"error": "Parameter 'unlocked' (boolean) wajib diisi."})
            return

        unlock = body["unlocked"]
        assigned_class = _normalize_category(user.get("assigned_class") or "Kelas A")

        with get_conn() as conn:
            locked_classes = get_exhibition_settings(conn).get("locked_classes") or {}
            if bool(locked_classes.get(assigned_class, False)):
                self._send_json(
                    403,
                    {
                        "error": (
                            f"Penilaian {assigned_class} telah dikunci final oleh Admin "
                            "dan tidak dapat dibuka atau diubah oleh PJ Kelas."
                        )
                    },
                )
                return

            group_row = conn.execute(
                """
                SELECT id, product_name, members, members_json, description, images_json
                FROM products
                WHERE id = %s AND category = %s
                """,
                (group_id, assigned_class),
            ).fetchone()
            if not group_row:
                self._send_json(404, {"error": "Kelompok tidak ditemukan pada kelas Anda."})
                return

            if unlock:
                is_complete, missing_fields = _compute_group_completeness(group_row)
                if not is_complete:
                    self._send_json(
                        400,
                        {
                            "error": (
                                "Akses link belum dapat dibuka karena profil kelompok belum lengkap: "
                                + ", ".join(missing_fields)
                            )
                        },
                    )
                    return

            conn.execute(
                "UPDATE products SET url_unlocked = %s, presentation_status = %s WHERE id = %s",
                (unlock, "open" if unlock else "closed", group_id),
            )

        msg = (
            "Akses link berhasil dibuka untuk kelompok."
            if unlock
            else "Penilaian untuk kelompok ini berhasil ditutup."
        )
        self._send_json(
            200,
            {
                "id": group_id,
                "url_unlocked": unlock,
                "presentation_status": "open" if unlock else "closed",
                "message": msg,
            },
        )

    def _apply_class_link_action(
        self, target_class: str, action: str, is_admin: bool = False
    ) -> tuple[int, dict[str, Any]]:
        """Open all complete groups, close/lock class, or release Admin final lock."""
        norm_class = _normalize_category(target_class)
        with get_conn() as conn:
            settings = get_exhibition_settings(conn)
            locked_classes = dict(settings.get("locked_classes") or {})
            is_currently_locked = bool(locked_classes.get(norm_class, False))

            if not is_admin and is_currently_locked:
                return 403, {
                    "error": (
                        f"Penilaian {norm_class} telah dikunci final oleh Admin "
                        "dan tidak dapat dibuka oleh PJ Kelas."
                    )
                }

            if action == "unlock_admin":
                if not is_admin:
                    return 403, {"error": "Hanya Admin yang dapat membuka kunci final kelas."}
                locked_classes[norm_class] = False
                conn.execute(
                    "UPDATE exhibition_settings SET locked_classes_json = %s, updated_at = %s WHERE id = 1",
                    (json.dumps(normalize_locked_classes(locked_classes), ensure_ascii=False), utc_now()),
                )
                alerts = compute_class_schedule_alerts(conn)
                return 200, {
                    "message": f"Kunci final Admin untuk {norm_class} telah dilepas. PJ Kelas / Admin kini dapat membuka kelompok bila diperlukan.",
                    "class_alerts": alerts,
                }

            rows = conn.execute(
                """
                SELECT id, product_name, members, members_json, description, images_json,
                       url_unlocked, presentation_status
                FROM products
                WHERE category = %s
                """,
                (norm_class,),
            ).fetchall()

            if action == "open_ready":
                if is_currently_locked:
                    return 400, {
                        "error": f"{norm_class} masih dikunci final oleh Admin. Klik 'Buka Kunci Admin' terlebih dahulu."
                    }
                opened = 0
                skipped_incomplete = 0
                for row in rows:
                    is_complete, _ = _compute_group_completeness(row)
                    if not is_complete:
                        skipped_incomplete += 1
                        continue
                    if not bool(row.get("url_unlocked")) or row.get("presentation_status") != "open":
                        conn.execute(
                            "UPDATE products SET url_unlocked = TRUE, presentation_status = 'open' WHERE id = %s",
                            (row["id"],),
                        )
                        opened += 1
                msg = (
                    f"{opened} kelompok di {norm_class} berhasil dibuka akses penilaiannya."
                    if opened
                    else f"Semua kelompok lengkap di {norm_class} sudah dalam kondisi terbuka."
                )
                if skipped_incomplete:
                    msg += f" ({skipped_incomplete} kelompok dilewati karena profil belum lengkap.)"
                alerts = compute_class_schedule_alerts(conn)
                return 200, {"message": msg, "updated_count": opened, "skipped_incomplete": skipped_incomplete, "class_alerts": alerts}

            if action == "close_all":
                closed = 0
                for row in rows:
                    if bool(row.get("url_unlocked")) or row.get("presentation_status") != "closed":
                        conn.execute(
                            "UPDATE products SET url_unlocked = FALSE, presentation_status = 'closed' WHERE id = %s",
                            (row["id"],),
                        )
                        closed += 1
                if is_admin:
                    locked_classes[norm_class] = True
                    conn.execute(
                        "UPDATE exhibition_settings SET locked_classes_json = %s, updated_at = %s WHERE id = 1",
                        (json.dumps(normalize_locked_classes(locked_classes), ensure_ascii=False), utc_now()),
                    )
                    msg = f"Penilaian {norm_class} ditutup dan dikunci final oleh Admin ({closed} kelompok diperbarui)."
                else:
                    msg = (
                        f"Penilaian {closed} kelompok di {norm_class} berhasil ditutup."
                        if closed
                        else f"Tidak ada kelompok di {norm_class} yang sedang terbuka."
                    )
                alerts = compute_class_schedule_alerts(conn)
                return 200, {"message": msg, "updated_count": closed, "class_alerts": alerts}

        return 400, {"error": "Aksi tidak valid."}

    def _handle_pj_class_link_access(self, user: dict[str, Any]) -> None:
        body = self._read_json_body()
        if body is None:
            return
        action = str(body.get("action") or "").strip().lower()
        assigned_class = _normalize_category(str(user.get("assigned_class") or "Kelas A"))
        status_code, payload = self._apply_class_link_action(assigned_class, action, is_admin=False)
        self._send_json(status_code, payload)

    def _handle_admin_class_link_access(self) -> None:
        body = self._read_json_body()
        if body is None:
            return
        raw_class = str(body.get("category") or "").strip()
        action = str(body.get("action") or "").strip().lower()
        if not raw_class:
            self._send_json(400, {"error": "Kelas target wajib diisi."})
            return
        status_code, payload = self._apply_class_link_action(raw_class, action, is_admin=True)
        self._send_json(status_code, payload)

    def _handle_owner_qr(self, user: dict[str, Any], base_url: str, download: bool) -> None:
        self._send_json(403, {"error": "Tautan dan QR kelompok hanya dapat diakses oleh PJ Kelas."})

    def _handle_stand_qr_svg(self, stand_code: str, base_url: str, download: bool) -> None:
        if not stand_code:
            self._send_json(400, {"error": "Kode stand kosong."})
            return

        with get_conn() as conn:
            settings = get_exhibition_settings(conn)
            require_dyn = settings.get("require_dynamic_qr", True)
            secret = get_qr_secret(conn)

        seconds_remaining = QR_SLOT_SECONDS
        if require_dyn:
            code_param, seconds_remaining = generate_dynamic_qr_token(stand_code, secret)
        else:
            code_param = stand_code

        if base_url:
            qr_payload = f"{base_url.rstrip('/')}/s/{code_param}"
        else:
            host = self.headers.get("Host") or f"localhost:{PORT}"
            qr_payload = f"http://{host}/s/{code_param}"

        if len(qr_payload.encode("utf-8")) > 106:
            qr_payload = code_param

        svg = generate_qr_svg(qr_payload, module_px=8, quiet_modules=4)
        headers: list[tuple[str, str]] = [
            ("Cache-Control", "no-store"),
            ("X-QR-Seconds-Remaining", str(seconds_remaining)),
            ("X-QR-Token", code_param),
        ]
        if download:
            headers.append(("Content-Disposition", f'attachment; filename="qr-{stand_code}.svg"'))
        self._send_bytes(200, svg.encode("utf-8"), "image/svg+xml; charset=utf-8", headers)

    # ---------------- Admin & Dosen Handlers ----------------

    def _query_admin_stands(
        self, conn: Any, page: int, page_size: int, q: str = ""
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        like_q = f"%{q.lower()}%" if q else ""
        where_sql = ""
        params: list[Any] = []
        if like_q:
            where_sql = """
                WHERE LOWER(p.stand_code) LIKE %s
                   OR LOWER(p.product_name) LIKE %s
                   OR LOWER(p.category) LIKE %s
                   OR LOWER(u.nama) LIKE %s
            """
            params = [like_q, like_q, like_q, like_q]

        count_row = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM products p JOIN users u ON u.id = p.owner_id {where_sql}",
            tuple(params),
        ).fetchone()
        total = int(count_row["cnt"]) if count_row else 0
        meta = build_pagination_meta(page, page_size, total)
        offset = (meta["page"] - 1) * meta["page_size"]

        rows = conn.execute(
            f"""
            SELECT
                p.id AS product_id,
                p.owner_id,
                u.username AS owner_username,
                u.nama AS owner_name,
                p.stand_code,
                p.url_slug,
                p.product_name,
                p.category,
                p.session_number,
                p.members,
                p.members_json,
                p.description,
                p.features,
                p.user_limit,
                p.target_users,
                p.zone,
                p.route_order,
                p.badge_icon,
                p.images_json,
                COALESCE(ROUND(AVG(r.rating)::numeric, 2), 0.0)::double precision AS avg_rating,
                COUNT(r.id) AS review_count,
                COALESCE(SUM(r.pos_count), 0) AS pos_count,
                COALESCE(SUM(r.neg_count), 0) AS neg_count,
                p.created_at
            FROM products p
            JOIN users u ON u.id = p.owner_id
            LEFT JOIN reviews r ON r.product_id = p.id
            {where_sql}
            GROUP BY p.id, u.username, u.nama
            ORDER BY p.session_number ASC, p.category ASC, p.route_order ASC, p.stand_code ASC
            LIMIT %s OFFSET %s
            """,
            tuple(params) + (meta["page_size"], offset),
        ).fetchall()
        items = []
        for s in rows:
            is_complete, missing_fields = _compute_group_completeness(s)
            items.append(
                {
                    **s,
                    "url_slug": s.get("url_slug") or s["stand_code"],
                    "review_url_path": f"/r/{s.get('url_slug') or s['stand_code']}",
                    "session_number": int(s.get("session_number") or 1),
                    "members_list": _parse_members_json(s.get("members_json")),
                    "images": _parse_images_json(s.get("images_json")),
                    "is_profile_complete": is_complete,
                    "missing_fields": missing_fields,
                    "created_at": to_iso(s["created_at"]),
                }
            )
        return items, meta

    def _query_admin_visitors(
        self, conn: Any, page: int, page_size: int, q: str = ""
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        like_q = f"%{q.lower()}%" if q else ""
        where_sql = "WHERE u.role = 'visitor'"
        params: list[Any] = []
        if like_q:
            where_sql += " AND (LOWER(u.nama) LIKE %s OR LOWER(u.nim) LIKE %s OR LOWER(u.prodi) LIKE %s OR LOWER(u.fakultas) LIKE %s)"
            params = [like_q, like_q, like_q, like_q]

        count_row = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM users u {where_sql}",
            tuple(params),
        ).fetchone()
        total = int(count_row["cnt"]) if count_row else 0
        meta = build_pagination_meta(page, page_size, total)
        offset = (meta["page"] - 1) * meta["page_size"]

        rows = conn.execute(
            f"""
            SELECT
                u.id,
                u.nama,
                u.nim,
                u.fakultas,
                u.prodi,
                u.avatar_path,
                u.created_at,
                COUNT(r.id) AS visited_count
            FROM users u
            LEFT JOIN reviews r ON r.visitor_id = u.id
            {where_sql}
            GROUP BY u.id
            ORDER BY visited_count DESC, u.created_at DESC
            LIMIT %s OFFSET %s
            """,
            tuple(params) + (meta["page_size"], offset),
        ).fetchall()
        items = [{**v, "created_at": to_iso(v["created_at"])} for v in rows]
        return items, meta

    def _query_admin_reviews(
        self, conn: Any, page: int, page_size: int, q: str = ""
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        like_q = f"%{q.lower()}%" if q else ""
        where_sql = ""
        params: list[Any] = []
        if like_q:
            where_sql = """
                WHERE LOWER(p.stand_code) LIKE %s
                   OR LOWER(p.product_name) LIKE %s
                   OR LOWER(u.nama) LIKE %s
                   OR LOWER(u.nim) LIKE %s
                   OR LOWER(r.comment) LIKE %s
            """
            params = [like_q, like_q, like_q, like_q, like_q]

        count_row = conn.execute(
            f"""
            SELECT COUNT(*) AS cnt
            FROM reviews r
            JOIN products p ON p.id = r.product_id
            JOIN users u ON u.id = r.visitor_id
            {where_sql}
            """,
            tuple(params),
        ).fetchone()
        total = int(count_row["cnt"]) if count_row else 0
        meta = build_pagination_meta(page, page_size, total)
        offset = (meta["page"] - 1) * meta["page_size"]

        rows = conn.execute(
            f"""
            SELECT
                r.id,
                r.rating,
                r.comment,
                r.pos_keywords_json,
                r.neg_keywords_json,
                r.created_at,
                p.stand_code,
                p.product_name,
                p.category,
                u.nama AS visitor_name,
                u.nim AS visitor_nim,
                u.fakultas AS visitor_fakultas,
                u.prodi AS visitor_prodi
            FROM reviews r
            JOIN products p ON p.id = r.product_id
            JOIN users u ON u.id = r.visitor_id
            {where_sql}
            ORDER BY r.created_at DESC
            LIMIT %s OFFSET %s
            """,
            tuple(params) + (meta["page_size"], offset),
        ).fetchall()
        member_reviews_map = _fetch_member_reviews_map(
            conn, [int(r["id"]) for r in rows]
        )
        items = [
            {
                **r,
                "pos_keywords": json.loads(r.get("pos_keywords_json") or "[]"),
                "neg_keywords": json.loads(r.get("neg_keywords_json") or "[]"),
                "member_reviews": member_reviews_map.get(int(r["id"]), []),
                "created_at": to_iso(r["created_at"]),
            }
            for r in rows
        ]
        return items, meta

    def _handle_admin_stands_page(self, query: dict[str, list[str]]) -> None:
        page, page_size, q = parse_page_params(query, default_size=10, max_size=50)
        with get_conn() as conn:
            items, meta = self._query_admin_stands(conn, page, page_size, q)
        self._send_json(200, {"items": items, "pagination": meta})

    def _handle_admin_visitors_page(self, query: dict[str, list[str]]) -> None:
        page, page_size, q = parse_page_params(query, default_size=15, max_size=50)
        with get_conn() as conn:
            items, meta = self._query_admin_visitors(conn, page, page_size, q)
        self._send_json(200, {"items": items, "pagination": meta})

    def _handle_admin_reviews_page(self, query: dict[str, list[str]]) -> None:
        page, page_size, q = parse_page_params(query, default_size=15, max_size=50)
        with get_conn() as conn:
            items, meta = self._query_admin_reviews(conn, page, page_size, q)
        self._send_json(200, {"items": items, "pagination": meta})

    def _handle_admin_reviews_export(self, query: dict[str, list[str]]) -> None:
        """Export all group reviews and per-member comments as XLSX (multi-sheet) or CSV."""
        fmt = (query.get("format", ["xlsx"])[0] or "xlsx").strip().lower()
        if fmt not in ("xlsx", "csv"):
            fmt = "xlsx"

        with get_conn() as conn:
            rows = conn.execute(
                """
                SELECT
                    r.id,
                    r.rating,
                    r.comment,
                    r.pos_keywords_json,
                    r.neg_keywords_json,
                    r.created_at,
                    p.stand_code,
                    p.product_name,
                    p.category,
                    u_own.nama AS owner_name,
                    u_vis.nama AS visitor_name,
                    u_vis.nim AS visitor_nim,
                    u_vis.fakultas AS visitor_fakultas,
                    u_vis.prodi AS visitor_prodi
                FROM reviews r
                JOIN products p ON p.id = r.product_id
                JOIN users u_own ON u_own.id = p.owner_id
                JOIN users u_vis ON u_vis.id = r.visitor_id
                ORDER BY p.category ASC, u_own.nama ASC, r.created_at DESC
                """
            ).fetchall()
            member_reviews_map = _fetch_member_reviews_map(
                conn, [int(r["id"]) for r in rows]
            )

        def _fmt_wib(val: Any) -> str:
            if not val:
                return ""
            try:
                return parse_dt(val).astimezone(WIB).strftime("%Y-%m-%d %H:%M:%S WIB")
            except Exception:
                return str(val)

        group_headers = [
            "No",
            "Kelompok",
            "Judul Presentasi",
            "Kelas",
            "Nama Penilai",
            "NIM / Email Penilai",
            "Fakultas / Tipe",
            "Prodi / Pekerjaan",
            "Rating (1-10)",
            "Ulasan Kelompok",
            "Keyword Positif",
            "Keyword Negatif",
            "Komentar Per Anggota",
            "Waktu",
        ]
        group_rows: list[list[Any]] = []
        member_rows: list[list[Any]] = []

        for idx, r in enumerate(rows, start=1):
            rid = int(r["id"])
            pos_kws = ", ".join(json.loads(r.get("pos_keywords_json") or "[]"))
            neg_kws = ", ".join(json.loads(r.get("neg_keywords_json") or "[]"))
            m_list = member_reviews_map.get(rid, [])
            m_summary = " | ".join(
                f"{m['member_name']} ({m['member_nim']}): {m['comment']}" for m in m_list
            )
            waktu_str = _fmt_wib(r.get("created_at"))
            group_label = r.get("owner_name") or r["stand_code"]
            group_rows.append(
                [
                    idx,
                    group_label,
                    r.get("product_name") or "",
                    r.get("category") or "",
                    r.get("visitor_name") or "",
                    r.get("visitor_nim") or "",
                    r.get("visitor_fakultas") or "",
                    r.get("visitor_prodi") or "",
                    int(r["rating"]),
                    r.get("comment") or "",
                    pos_kws,
                    neg_kws,
                    m_summary,
                    waktu_str,
                ]
            )
            for m in m_list:
                member_rows.append(
                    [
                        len(member_rows) + 1,
                        group_label,
                        r.get("product_name") or "",
                        r.get("category") or "",
                        m["member_name"],
                        m["member_nim"],
                        r.get("visitor_name") or "",
                        r.get("visitor_nim") or "",
                        int(r["rating"]),
                        m["comment"],
                        ", ".join(m.get("pos_keywords") or []),
                        ", ".join(m.get("neg_keywords") or []),
                        waktu_str,
                    ]
                )

        stamp = wib_now().strftime("%Y%m%d-%H%M")
        if fmt == "csv":
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(group_headers)
            for row in group_rows:
                writer.writerow(row)
            csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
            self._send_bytes(
                200,
                csv_bytes,
                "text/csv; charset=utf-8",
                [("Content-Disposition", f'attachment; filename="hasil-semua-review-{stamp}.csv"')],
            )
            return

        wb = Workbook()
        bold_font = Font(bold=True)

        ws_group = wb.active
        ws_group.title = "Review Kelompok"
        ws_group.append(group_headers)
        for cell in ws_group[1]:
            cell.font = bold_font
        for row in group_rows:
            ws_group.append(row)

        ws_member = wb.create_sheet("Komentar Per Anggota")
        member_headers = [
            "No",
            "Kelompok",
            "Judul Presentasi",
            "Kelas",
            "Anggota Dinilai",
            "NIM Anggota",
            "Nama Penilai",
            "NIM Penilai",
            "Rating Kelompok",
            "Komentar Untuk Anggota",
            "Keyword Positif",
            "Keyword Negatif",
            "Waktu",
        ]
        ws_member.append(member_headers)
        for cell in ws_member[1]:
            cell.font = bold_font
        for row in member_rows:
            ws_member.append(row)

        out_buf = io.BytesIO()
        wb.save(out_buf)
        self._send_bytes(
            200,
            out_buf.getvalue(),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            [("Content-Disposition", f'attachment; filename="hasil-semua-review-{stamp}.xlsx"')],
        )

    def _handle_admin_overview(
        self, user: dict[str, Any], query: dict[str, list[str]] | None = None
    ) -> None:
        with get_conn() as conn:
            stands, stands_meta = self._query_admin_stands(conn, 1, 10, "")
            visitors, visitors_meta = self._query_admin_visitors(conn, 1, 15, "")
            reviews, reviews_meta = self._query_admin_reviews(conn, 1, 15, "")

            dosen_accounts = conn.execute(
                """
                SELECT u.id, u.role, u.username, u.nama, u.nip, u.assigned_class, u.created_at,
                       COUNT(p.id) AS group_count
                FROM users u
                LEFT JOIN products p ON (
                    (u.role = 'owner' AND p.owner_id = u.id)
                    OR (u.role = 'pj_kelas' AND p.category = u.assigned_class)
                )
                WHERE u.role IN ('admin', 'dosen', 'pj_kelas', 'owner')
                GROUP BY u.id
                ORDER BY
                    CASE u.role
                        WHEN 'pj_kelas' THEN 1
                        WHEN 'dosen' THEN 2
                        WHEN 'owner' THEN 3
                        ELSE 4
                    END,
                    u.assigned_class ASC NULLS LAST,
                    u.created_at DESC
                """
            ).fetchall()

            summary_row = conn.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM products) AS total_stands,
                    (SELECT COUNT(*) FROM users WHERE role = 'visitor') AS total_visitors,
                    (SELECT COUNT(*) FROM reviews) AS total_reviews,
                    (SELECT COALESCE(ROUND(AVG(rating)::numeric, 2), 0.0)::double precision FROM reviews) AS avg_overall_rating
                """
            ).fetchone()

            settings = get_exhibition_settings(conn)
            class_alerts = compute_class_schedule_alerts(conn, settings.get("class_schedules"))
            order_rows = conn.execute(
                """
                SELECT category, session_number, COALESCE(MAX(route_order), 0) + 1 AS next_order
                FROM products
                GROUP BY category, session_number
                """
            ).fetchall()
            next_orders = {
                f"{r['category']}:{int(r['session_number'] or 1)}": int(r["next_order"])
                for r in order_rows
            }

        is_open, schedule_msg = check_exhibition_open(settings)

        self._send_json(
            200,
            {
                "current_user": user,
                "summary": dict(summary_row) if summary_row else {},
                "settings": {**settings, "is_open": is_open, "message": schedule_msg},
                "class_alerts": class_alerts,
                "next_orders": next_orders,
                "stands": stands,
                "stands_pagination": stands_meta,
                "staff": [{**d, "created_at": to_iso(d["created_at"])} for d in dosen_accounts],
                "visitors": visitors,
                "visitors_pagination": visitors_meta,
                "reviews": reviews,
                "reviews_pagination": reviews_meta,
            },
        )

    def _handle_admin_create_account(self) -> None:
        data = self._read_json_body()
        if data is None:
            return

        role = str(data.get("role", "owner")).strip().lower()
        username = str(data.get("username", "")).strip()
        password = str(data.get("password", "")).strip()
        nama = str(data.get("nama", "")).strip()
        nip = str(data.get("nip", "")).strip() or None

        if not all([username, password, nama]):
            self._send_json(400, {"error": "Username, password, dan nama wajib diisi."})
            return
        if len(password) < 4:
            self._send_json(400, {"error": "Password minimal 4 karakter."})
            return

        pw_hash, pw_salt = hash_password(password)
        now = utc_now()

        if role == "pj_kelas":
            assigned_class = _normalize_category(str(data.get("assigned_class") or data.get("category") or "Kelas A"))
            try:
                with get_conn() as conn:
                    dup = conn.execute(
                        "SELECT 1 FROM users WHERE LOWER(username) = LOWER(%s) OR LOWER(nim) = LOWER(%s) LIMIT 1",
                        (username, username),
                    ).fetchone()
                    if dup is not None:
                        self._send_json(409, {"error": f"Username '{username}' sudah digunakan."})
                        return
                    inserted = conn.execute(
                        """
                        INSERT INTO users (role, username, password_hash, password_salt, nama, assigned_class, created_at)
                        VALUES ('pj_kelas', %s, %s, %s, %s, %s, %s)
                        RETURNING id
                        """,
                        (username, pw_hash, pw_salt, nama, assigned_class, now),
                    ).fetchone()
                    assert inserted is not None
                    pj_id = int(inserted["id"])
            except UniqueViolation:
                self._send_json(409, {"error": f"Username '{username}' sudah digunakan."})
                return
            self._send_json(
                201,
                {"message": f"Akun PJ Kelas '{nama}' ({assigned_class}) berhasil dibuat.", "id": pj_id},
            )
            return

        if role == "dosen":
            try:
                with get_conn() as conn:
                    dup = conn.execute(
                        "SELECT 1 FROM users WHERE LOWER(username) = LOWER(%s) LIMIT 1",
                        (username,),
                    ).fetchone()
                    if dup is not None:
                        self._send_json(409, {"error": f"Username '{username}' sudah digunakan."})
                        return
                    inserted = conn.execute(
                        """
                        INSERT INTO users (role, username, password_hash, password_salt, nama, nip, created_at)
                        VALUES ('dosen', %s, %s, %s, %s, %s, %s)
                        RETURNING id
                        """,
                        (username, pw_hash, pw_salt, nama, nip, now),
                    ).fetchone()
                    assert inserted is not None
                    staff_id = int(inserted["id"])
            except UniqueViolation:
                self._send_json(409, {"error": f"Username '{username}' sudah digunakan."})
                return
            self._send_json(201, {"message": f"Akun Dosen/Pimpinan '{nama}' berhasil dibuat.", "id": staff_id})
            return

        stand_code = str(data.get("stand_code", "")).strip().upper()
        product_name = str(data.get("product_name", "")).strip()
        category = _normalize_category(str(data.get("category", "Kelas A")))
        session_number = _normalize_session_number(data.get("session_number", 1))
        members = str(data.get("members", "")).strip()
        members_json_str = "[]"
        raw_mlist = data.get("members_list")
        if isinstance(raw_mlist, list) and raw_mlist:
            cleaned_m, disp_m, m_err = _normalize_members_payload(raw_mlist)
            if m_err:
                self._send_json(400, {"error": m_err})
                return
            members = disp_m
            members_json_str = json.dumps(cleaned_m, ensure_ascii=False)
        description = str(data.get("description", "")).strip() or "Presentasi pembelajaran online."
        features = str(data.get("features", "")).strip()
        user_limit = str(data.get("user_limit", "")).strip()
        target_users = str(data.get("target_users", "")).strip()
        zone = str(data.get("zone", "")).strip() or f"Sesi {session_number}"
        badge_icon = str(data.get("badge_icon", "")).strip()

        if not all([stand_code, product_name]):
            self._send_json(400, {"error": "Kode kelompok dan judul presentasi wajib diisi untuk akun kelompok."})
            return

        try:
            with get_conn() as conn:
                route_order, order_err = self._resolve_route_order(
                    conn, category, session_number, data.get("route_order")
                )
                if order_err or route_order is None:
                    self._send_json(409, {"error": order_err or "Urutan tampil tidak valid."})
                    return

                existing_user = conn.execute(
                    "SELECT id, role FROM users WHERE LOWER(username) = LOWER(%s) OR LOWER(nim) = LOWER(%s) LIMIT 1",
                    (username, username),
                ).fetchone()
                if existing_user is not None:
                    if existing_user["role"] != "owner":
                        self._send_json(409, {"error": f"Username '{username}' sudah digunakan oleh non-kelompok."})
                        return
                    owner_id = int(existing_user["id"])
                else:
                    inserted = conn.execute(
                        """
                        INSERT INTO users (role, username, password_hash, password_salt, nama, created_at)
                        VALUES ('owner', %s, %s, %s, %s, %s)
                        RETURNING id
                        """,
                        (username, pw_hash, pw_salt, nama, now),
                    ).fetchone()
                    assert inserted is not None
                    owner_id = int(inserted["id"])

                url_slug = generate_unique_url_slug(stand_code)
                conn.execute(
                    """
                    INSERT INTO products (
                        owner_id, stand_code, url_slug, product_name, category, session_number,
                        members, members_json, description, features, user_limit, target_users,
                        zone, route_order, badge_name, badge_icon, created_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        owner_id,
                        stand_code,
                        url_slug,
                        product_name,
                        category,
                        session_number,
                        members,
                        members_json_str,
                        description,
                        features,
                        user_limit,
                        target_users,
                        zone,
                        route_order,
                        stand_code,
                        badge_icon,
                        now,
                    ),
                )
        except UniqueViolation as exc:
            msg = str(exc)
            if "idx_products_class_session_order" in msg or "route_order" in msg:
                self._send_json(409, {"error": f"Urutan tampil di {category} Sesi {session_number} sudah dipakai kelompok lain."})
            elif "stand_code" in msg:
                self._send_json(409, {"error": f"Kode kelompok '{stand_code}' sudah digunakan."})
            else:
                self._send_json(409, {"error": f"Username '{username}' sudah digunakan."})
            return

        self._send_json(
            201,
            {
                "message": f"Akun kelompok '{nama}' (@{username}) & '{stand_code}' ({category}, Sesi {session_number}) berhasil disimpan.",
                "owner_id": owner_id,
                "url_slug": url_slug,
            },
        )

    def _handle_admin_update_group(self, group_id: int) -> None:
        data = self._read_json_body()
        if data is None:
            return
        self._update_group_and_owner(group_id, data, forced_category=None)

    def _handle_admin_update_account(self, user_id: int) -> None:
        data = self._read_json_body()
        if data is None:
            return

        nama = str(data.get("nama", "")).strip()
        username = str(data.get("username", "")).strip()
        password = str(data.get("password", "")).strip()
        nip = str(data.get("nip", "")).strip() or None

        if not all([nama, username]):
            self._send_json(400, {"error": "Nama dan username wajib diisi."})
            return
        if password and len(password) < 4:
            self._send_json(400, {"error": "Password baru minimal 4 karakter."})
            return

        try:
            with get_conn() as conn:
                existing = conn.execute(
                    "SELECT id, role FROM users WHERE id = %s",
                    (user_id,),
                ).fetchone()
                if existing is None or existing["role"] not in ("owner", "dosen", "pj_kelas"):
                    self._send_json(404, {"error": "Akun kelompok/PJ Kelas/dosen tidak ditemukan."})
                    return

                dup = conn.execute(
                    "SELECT 1 FROM users WHERE (LOWER(username) = LOWER(%s) OR LOWER(nim) = LOWER(%s)) AND id <> %s LIMIT 1",
                    (username, username, user_id),
                ).fetchone()
                if dup is not None:
                    self._send_json(409, {"error": f"Username '{username}' sudah digunakan akun lain."})
                    return

                role = existing["role"]
                if role == "pj_kelas":
                    assigned_class = _normalize_category(
                        str(data.get("assigned_class") or data.get("category") or "Kelas A")
                    )
                    conn.execute(
                        "UPDATE users SET nama = %s, username = %s, assigned_class = %s WHERE id = %s",
                        (nama, username, assigned_class, user_id),
                    )
                elif role == "dosen":
                    conn.execute(
                        "UPDATE users SET nama = %s, username = %s, nip = %s WHERE id = %s",
                        (nama, username, nip, user_id),
                    )
                else:
                    conn.execute(
                        "UPDATE users SET nama = %s, username = %s WHERE id = %s",
                        (nama, username, user_id),
                    )

                if password:
                    pw_hash, pw_salt = hash_password(password)
                    conn.execute(
                        "UPDATE users SET password_hash = %s, password_salt = %s WHERE id = %s",
                        (pw_hash, pw_salt, user_id),
                    )
        except UniqueViolation as exc:
            msg = str(exc)
            if "idx_products_class_session_order" in msg or "route_order" in msg:
                self._send_json(409, {"error": "Urutan tampil di kelas dan sesi ini sudah dipakai kelompok lain."})
            else:
                self._send_json(409, {"error": f"Username '{username}' sudah digunakan."})
            return

        self._send_json(200, {"message": f"Akun '{nama}' (@{username}) berhasil diperbarui."})

    def _handle_admin_delete_group(self, group_id: int) -> None:
        with get_conn() as conn:
            res = conn.execute(
                "DELETE FROM products WHERE id = %s RETURNING id, owner_id, images_json",
                (group_id,),
            ).fetchone()
            if res is None:
                self._send_json(404, {"error": "Kelompok tidak ditemukan."})
                return
            _delete_group_image_files(_parse_images_json(res.get("images_json")))
            remaining = conn.execute(
                "SELECT COUNT(*) AS cnt FROM products WHERE owner_id = %s",
                (res["owner_id"],),
            ).fetchone()
            if remaining and int(remaining["cnt"]) == 0:
                conn.execute("DELETE FROM users WHERE id = %s AND role = 'owner'", (res["owner_id"],))
        self._send_json(200, {"message": "Kelompok berhasil dihapus."})

    def _handle_admin_delete_account(self, user_id: int) -> None:
        with get_conn() as conn:
            row = conn.execute("SELECT id, role FROM users WHERE id = %s", (user_id,)).fetchone()
            if row is None or row["role"] not in ("owner", "dosen", "pj_kelas"):
                self._send_json(404, {"error": "Akun kelompok/PJ Kelas/dosen tidak ditemukan."})
                return
            prod_rows = conn.execute("SELECT images_json FROM products WHERE owner_id = %s", (user_id,)).fetchall()
            for pr in prod_rows:
                _delete_group_image_files(_parse_images_json(pr.get("images_json")))
            conn.execute("DELETE FROM users WHERE id = %s", (user_id,))
        self._send_json(200, {"message": "Akun berhasil dihapus."})

    def _handle_admin_excel_template(self) -> None:
        wb = Workbook()
        ws = wb.active
        ws.title = "Import Akun"
        ws.append(_ACCOUNT_IMPORT_HEADERS)
        for sample_row in _ACCOUNT_IMPORT_SAMPLES:
            ws.append(sample_row)
        buf = io.BytesIO()
        wb.save(buf)
        self._send_bytes(
            200,
            buf.getvalue(),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            [("Content-Disposition", 'attachment; filename="template-akun-pameran.xlsx"')],
        )

    def _handle_admin_csv_template(self) -> None:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(_ACCOUNT_IMPORT_HEADERS)
        for sample_row in _ACCOUNT_IMPORT_SAMPLES:
            writer.writerow(sample_row)
        csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
        self._send_bytes(
            200,
            csv_bytes,
            "text/csv; charset=utf-8",
            [("Content-Disposition", 'attachment; filename="template-akun-pameran.csv"')],
        )

    def _handle_admin_import_excel(self) -> None:
        data = self._read_json_body(max_bytes=8_388_608)
        if data is None:
            return
        filename = str(data.get("filename", "import.xlsx")).strip()
        file_b64 = str(data.get("file_base64", "")).strip()
        if "," in file_b64 and file_b64.startswith("data:"):
            file_b64 = file_b64.split(",", 1)[1]
        if not file_b64:
            self._send_json(400, {"error": "File kosong."})
            return

        try:
            raw_bytes = base64.b64decode(file_b64)
            rows = parse_uploaded_account_rows(filename, raw_bytes)
        except Exception as exc:
            self._send_json(400, {"error": f"Gagal membaca file (.xlsx / .csv): {exc}"})
            return

        if not rows:
            self._send_json(400, {"error": "File kosong (tidak ada header/baris)."})
            return

        header_row = rows[0]
        col_idx = {
            str(col or "").strip().lower(): i for i, col in enumerate(header_row) if col is not None
        }
        if "username" not in col_idx or "password" not in col_idx:
            self._send_json(400, {"error": "Kolom wajib 'username' dan 'password' tidak ditemukan di file."})
            return
        if not any(k in col_idx for k in ("nama", "nama_pemilik", "nama_lengkap", "nama_tim")):
            self._send_json(400, {"error": "Kolom wajib 'nama' (atau 'nama_pemilik') tidak ditemukan di file."})
            return

        def cell(row: tuple[Any, ...], *keys: str, default: str = "") -> str:
            for key in keys:
                idx = col_idx.get(key)
                if idx is not None and idx < len(row) and row[idx] is not None:
                    val = str(row[idx]).strip()
                    if val != "":
                        return val
            return default

        created = 0
        updated = 0
        owner_count = 0
        pj_count = 0
        dosen_count = 0
        errors_list: list[str] = []
        now = utc_now()

        with get_conn() as conn:
            for row_num, row in enumerate(rows[1:], start=2):
                if not any(str(c or "").strip() for c in row):
                    continue

                raw_role = cell(row, "jenis_akun", "role", "tipe").lower()
                username = cell(row, "username")
                password = cell(row, "password")
                nama = cell(row, "nama", "nama_pemilik", "nama_lengkap", "nama_tim")
                nip = cell(row, "nip") or None
                stand_code = cell(row, "kode_kelompok", "kode_stand").upper()
                product_name = cell(row, "judul_presentasi", "nama_produk", "nama_kelompok")

                if raw_role in ("dosen", "pimpinan", "staff"):
                    role = "dosen"
                elif raw_role in ("pj_kelas", "pj"):
                    role = "pj_kelas"
                elif raw_role in ("owner", "kelompok", "tenan", "stand", ""):
                    if raw_role == "" and not stand_code and not product_name and nip:
                        role = "dosen"
                    else:
                        role = "owner"
                else:
                    errors_list.append(
                        f"Baris {row_num}: jenis_akun '{raw_role}' tidak dikenali (gunakan 'pj_kelas', 'kelompok', atau 'dosen')."
                    )
                    continue

                if not all([username, password, nama]):
                    errors_list.append(f"Baris {row_num}: username, password, dan nama wajib diisi.")
                    continue
                if len(password) < 4:
                    errors_list.append(f"Baris {row_num}: password minimal 4 karakter.")
                    continue

                pw_hash, pw_salt = hash_password(password)

                if role == "pj_kelas":
                    assigned_class = _normalize_category(cell(row, "kelas", "kategori", default="Kelas A"))
                    try:
                        with conn.transaction():
                            existing = conn.execute(
                                "SELECT id, role FROM users WHERE LOWER(username) = LOWER(%s) LIMIT 1",
                                (username,),
                            ).fetchone()
                            if existing is not None:
                                if existing["role"] != "pj_kelas":
                                    errors_list.append(
                                        f"Baris {row_num}: username '{username}' milik non-PJ Kelas ({existing['role']})."
                                    )
                                    continue
                                conn.execute(
                                    "UPDATE users SET password_hash = %s, password_salt = %s, nama = %s, assigned_class = %s WHERE id = %s",
                                    (pw_hash, pw_salt, nama, assigned_class, existing["id"]),
                                )
                                updated += 1
                            else:
                                conn.execute(
                                    """
                                    INSERT INTO users (role, username, password_hash, password_salt, nama, assigned_class, created_at)
                                    VALUES ('pj_kelas', %s, %s, %s, %s, %s, %s)
                                    """,
                                    (username, pw_hash, pw_salt, nama, assigned_class, now),
                                )
                                created += 1
                            pj_count += 1
                    except UniqueViolation:
                        errors_list.append(f"Baris {row_num}: username '{username}' bentrok.")
                    continue

                if role == "dosen":
                    try:
                        with conn.transaction():
                            existing = conn.execute(
                                "SELECT id, role FROM users WHERE LOWER(username) = LOWER(%s) LIMIT 1",
                                (username,),
                            ).fetchone()
                            if existing is not None:
                                if existing["role"] != "dosen":
                                    errors_list.append(
                                        f"Baris {row_num}: username '{username}' milik non-dosen ({existing['role']})."
                                    )
                                    continue
                                conn.execute(
                                    "UPDATE users SET password_hash = %s, password_salt = %s, nama = %s, nip = %s WHERE id = %s",
                                    (pw_hash, pw_salt, nama, nip, existing["id"]),
                                )
                                updated += 1
                            else:
                                conn.execute(
                                    """
                                    INSERT INTO users (role, username, password_hash, password_salt, nama, nip, created_at)
                                    VALUES ('dosen', %s, %s, %s, %s, %s, %s)
                                    """,
                                    (username, pw_hash, pw_salt, nama, nip, now),
                                )
                                created += 1
                            dosen_count += 1
                    except UniqueViolation:
                        errors_list.append(f"Baris {row_num}: username '{username}' bentrok.")
                    continue

                # role == "owner" (Kelompok)
                if not all([stand_code, product_name]):
                    errors_list.append(
                        f"Baris {row_num}: kode_kelompok dan judul_presentasi wajib diisi untuk akun kelompok."
                    )
                    continue

                category = _normalize_category(cell(row, "kelas", "kategori", default="Kelas A"))
                session_number = _normalize_session_number(cell(row, "sesi", "session", "zona", default="1"))
                members = cell(row, "anggota")
                description = cell(row, "deskripsi") or "Presentasi pembelajaran online."
                features = cell(row, "fitur_aplikasi")
                user_limit = cell(row, "limit_pengguna")
                target_users = cell(row, "pengguna_sasaran")
                zone = f"Sesi {session_number}"
                raw_order = cell(row, "urutan_tampil", "urutan_rute", default="")
                badge_icon = cell(row, "ikon")

                try:
                    with conn.transaction():
                        existing_owner = conn.execute(
                            "SELECT id, role FROM users WHERE LOWER(username) = LOWER(%s) LIMIT 1",
                            (username,),
                        ).fetchone()
                        if existing_owner is not None:
                            if existing_owner["role"] != "owner":
                                errors_list.append(
                                    f"Baris {row_num}: username '{username}' milik non-kelompok ({existing_owner['role']})."
                                )
                                continue
                            owner_id = int(existing_owner["id"])
                            conn.execute(
                                "UPDATE users SET password_hash = %s, password_salt = %s, nama = %s WHERE id = %s",
                                (pw_hash, pw_salt, nama, owner_id),
                            )
                        else:
                            ins = conn.execute(
                                """
                                INSERT INTO users (role, username, password_hash, password_salt, nama, created_at)
                                VALUES ('owner', %s, %s, %s, %s, %s)
                                RETURNING id
                                """,
                                (username, pw_hash, pw_salt, nama, now),
                            ).fetchone()
                            assert ins is not None
                            owner_id = int(ins["id"])

                        existing_group = conn.execute(
                            "SELECT id FROM products WHERE UPPER(stand_code) = UPPER(%s) LIMIT 1",
                            (stand_code,),
                        ).fetchone()
                        exclude_gid = int(existing_group["id"]) if existing_group is not None else None
                        route_order, _ = self._resolve_route_order(
                            conn,
                            category,
                            session_number,
                            raw_order,
                            exclude_group_id=exclude_gid,
                            auto_on_conflict=True,
                        )
                        if route_order is None:
                            route_order = 1

                        if existing_group is not None:
                            conn.execute(
                                """
                                UPDATE products
                                SET owner_id = %s, product_name = %s, category = %s, session_number = %s,
                                    members = %s, description = %s, features = %s, user_limit = %s,
                                    target_users = %s, zone = %s, route_order = %s, badge_icon = %s
                                WHERE id = %s
                                """,
                                (
                                    owner_id,
                                    product_name,
                                    category,
                                    session_number,
                                    members,
                                    description,
                                    features,
                                    user_limit,
                                    target_users,
                                    zone,
                                    route_order,
                                    badge_icon,
                                    existing_group["id"],
                                ),
                            )
                            updated += 1
                        else:
                            url_slug = generate_unique_url_slug(stand_code)
                            conn.execute(
                                """
                                INSERT INTO products (
                                    owner_id, stand_code, url_slug, product_name, category, session_number,
                                    members, description, features, user_limit, target_users,
                                    zone, route_order, badge_name, badge_icon, created_at
                                )
                                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                                """,
                                (
                                    owner_id,
                                    stand_code,
                                    url_slug,
                                    product_name,
                                    category,
                                    session_number,
                                    members,
                                    description,
                                    features,
                                    user_limit,
                                    target_users,
                                    zone,
                                    route_order,
                                    stand_code,
                                    badge_icon,
                                    now,
                                ),
                            )
                            created += 1
                        owner_count += 1
                except UniqueViolation:
                    errors_list.append(
                        f"Baris {row_num}: kode kelompok '{stand_code}' atau username '{username}' sudah terpakai."
                    )

        self._send_json(
            200,
            {
                "message": (
                    f"Import selesai: {created} dibuat, {updated} diperbarui "
                    f"(Kelompok: {owner_count}, PJ Kelas: {pj_count}, Dosen: {dosen_count})."
                ),
                "created": created,
                "updated": updated,
                "owners_count": owner_count,
                "pj_count": pj_count,
                "dosen_count": dosen_count,
                "errors": errors_list,
            },
        )

    def _handle_admin_update_settings(self) -> None:
        data = self._read_json_body()
        if data is None:
            return

        enforce_schedule = bool(data.get("enforce_schedule", False))
        require_dynamic_qr = bool(data.get("require_dynamic_qr", False))
        start_time = str(data.get("start_time", "08:00")).strip()
        end_time = str(data.get("end_time", "17:00")).strip()
        try:
            queue_burst_limit = max(1, min(200, int(data.get("queue_burst_limit", 5))))
            queue_window_seconds = max(2, min(60, int(data.get("queue_window_seconds", 10))))
        except (TypeError, ValueError):
            self._send_json(400, {"error": "Batas antrian harus berupa angka valid."})
            return

        if not _TIME_RE.match(start_time) or not _TIME_RE.match(end_time):
            self._send_json(400, {"error": "Format jam harus HH:MM (contoh: 08:00 dan 17:00)."})
            return

        raw_class_scheds = data.get("class_schedules")
        if raw_class_scheds is not None:
            if not isinstance(raw_class_scheds, dict):
                self._send_json(400, {"error": "Format jadwal per kelas tidak valid."})
                return
            for cls_name, entry in raw_class_scheds.items():
                if not isinstance(entry, dict):
                    self._send_json(400, {"error": f"Jadwal untuk {cls_name} tidak valid."})
                    return
                for key_t in ("present_start", "present_end", "close_reminder"):
                    val_t = str(entry.get(key_t) or "").strip()
                    if val_t and not _TIME_RE.match(val_t):
                        self._send_json(400, {"error": f"Format jam {cls_name} harus HH:MM."})
                        return

        with get_conn() as conn:
            if raw_class_scheds is not None:
                norm_scheds = normalize_class_schedules(raw_class_scheds)
                conn.execute(
                    """
                    UPDATE exhibition_settings
                    SET enforce_schedule = %s, require_dynamic_qr = %s, start_time = %s, end_time = %s,
                        queue_burst_limit = %s, queue_window_seconds = %s, class_schedules_json = %s, updated_at = %s
                    WHERE id = 1
                    """,
                    (
                        enforce_schedule,
                        require_dynamic_qr,
                        start_time,
                        end_time,
                        queue_burst_limit,
                        queue_window_seconds,
                        json.dumps(norm_scheds, ensure_ascii=False),
                        utc_now(),
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE exhibition_settings
                    SET enforce_schedule = %s, require_dynamic_qr = %s, start_time = %s, end_time = %s,
                        queue_burst_limit = %s, queue_window_seconds = %s, updated_at = %s
                    WHERE id = 1
                    """,
                    (
                        enforce_schedule,
                        require_dynamic_qr,
                        start_time,
                        end_time,
                        queue_burst_limit,
                        queue_window_seconds,
                        utc_now(),
                    ),
                )
            updated = get_exhibition_settings(conn)
            class_alerts = compute_class_schedule_alerts(conn, updated.get("class_schedules"))

        is_open, msg = check_exhibition_open(updated)
        self._send_json(
            200,
            {
                "message": "Pengaturan jadwal & antrian pameran berhasil disimpan.",
                "settings": {**updated, "is_open": is_open, "message": msg},
                "class_alerts": class_alerts,
            },
        )

    def _handle_admin_update_site_config(self) -> None:
        data = self._read_json_body()
        if data is None:
            return
        event_subtitle = str(data.get("event_subtitle") or "").strip()
        if not event_subtitle:
            self._send_json(400, {"error": "Nama event wajib diisi."})
            return

        with get_conn() as conn:
            current_cfg = get_exhibition_settings(conn).get("site_config") or DEFAULT_SITE_CONFIG
            merged_payload = {
                **current_cfg,
                **{k: v for k, v in data.items() if v is not None and v != ""},
                "event_subtitle": event_subtitle,
            }
            norm_cfg = normalize_site_config(merged_payload)
            conn.execute(
                """
                UPDATE exhibition_settings
                SET site_config_json = %s, updated_at = %s
                WHERE id = 1
                """,
                (json.dumps(norm_cfg, ensure_ascii=False), utc_now()),
            )
            updated = get_exhibition_settings(conn)

        self._send_json(
            200,
            {
                "message": "Nama event berhasil disimpan.",
                "site_config": updated.get("site_config") or norm_cfg,
            },
        )


def _ranking_scheduler_loop(stop_event: threading.Event) -> None:
    while not stop_event.wait(30.0):
        try:
            ensure_ranking_snapshot(force=False)
        except Exception as exc:
            print(f"[ranking-scheduler] error: {exc}")


def run_server() -> None:
    init_db()
    stop_event = threading.Event()
    scheduler = threading.Thread(
        target=_ranking_scheduler_loop,
        args=(stop_event,),
        daemon=True,
    )
    scheduler.start()

    server = PameranHTTPServer((HOST, PORT), PameranHandler)
    print(f"ExpoQuest Server berjalan di http://localhost:{PORT}")
    print("Database bersih siap dipakai (akun awal: Super Admin; tambah Tenan & Dosen lewat Admin).")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nMenghentikan server...")
    finally:
        stop_event.set()
        server.server_close()
        close_pool()


if __name__ == "__main__":
    run_server()
