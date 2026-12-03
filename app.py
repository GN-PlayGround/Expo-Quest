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

from db import (
    UniqueViolation,
    check_exhibition_open,
    close_pool,
    compute_live_ranking,
    ensure_ranking_snapshot,
    get_conn,
    get_exhibition_settings,
    get_qr_secret,
    hash_password,
    init_db,
    load_stand_documents,
    parse_dt,
    to_iso,
    utc_now,
    verify_password,
    wib_now,
)
from qr import generate_qr_svg
from ranking import analyze_sentiment_keywords, compute_local_ranking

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
    """Extract stand_code and validate dynamic rotating QR token if required."""
    cleaned = raw_code.strip()
    if "code=" in cleaned.lower():
        cleaned = parse_qs(urlparse(cleaned).query).get("code", [""])[0].strip()
    elif "/s/" in cleaned.lower():
        parsed_path = urlparse(cleaned).path or cleaned
        idx = parsed_path.lower().find("/s/")
        if idx >= 0:
            cleaned = unquote(parsed_path[idx + 3 :]).strip().strip("/")
    cleaned = cleaned.upper()
    if not cleaned:
        return "", False, "Kode barcode stand wajib diisi."

    parts = cleaned.split(".")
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
            "QR Code sudah kedaluwarsa. Silakan scan ulang QR terbaru dari layar HP tenan.",
        )

    if require_dynamic:
        return (
            cleaned,
            False,
            "Mode QR Dinamis aktif: silakan scan QR Code terbaru langsung dari layar HP tenan (kode manual tidak berlaku).",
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
    if "iot" in val:
        return "IoT"
    if "is" in val or "capstone" in val or "si" in val or "sistem" in val:
        return "IS Capstone"
    return "IS Capstone"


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
    "kode_stand",
    "nama_produk",
    "kategori",
    "anggota",
    "deskripsi",
    "fitur_aplikasi",
    "limit_pengguna",
    "pengguna_sasaran",
    "zona",
    "urutan_rute",
]

_ACCOUNT_IMPORT_SAMPLES = [
    [
        "tenan",
        "tenan_demo",
        "pass1234",
        "Tim Inovasi Contoh",
        "",
        "STAND-05",
        "SmartParking IoT",
        "IoT",
        "Andi, Budi, Citra",
        "Sensor slot parkir pintar berbasis IoT dan dashboard web.",
        "Deteksi slot real-time, Notifikasi penuh, Riwayat parkir",
        "Maks 300 kendaraan/hari",
        "Mahasiswa & Staf Kampus",
        "Zona C - Parkiran",
        5,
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
) -> list[dict[str, Any]]:
    """Compute exactly 10 distinct exhibition badges (1-10 stars + IS Capstone/IoT + 40-stand scale)."""
    visited_count = len(visited_rows)
    categories_visited = {
        str(r.get("category") or "").strip().lower()
        for r in visited_rows
        if str(r.get("category") or "").strip()
    }
    has_is = "is capstone" in categories_visited
    has_iot = "iot" in categories_visited
    cross_count = int(has_is) + int(has_iot)

    distinct_ratings = len({int(r["rating"]) for r in visited_rows})
    has_perfect_ten = any(int(r["rating"]) == 10 for r in visited_rows)
    reviews_50 = sum(1 for r in visited_rows if len(str(r.get("comment") or "").strip()) >= 50)
    deep_sentiment_reviews = sum(
        1
        for r in visited_rows
        if len(str(r.get("comment") or "").strip()) >= 70
        and (int(r.get("pos_count") or 0) + int(r.get("neg_count") or 0)) >= 1
    )
    pioneer_hit = has_pioneer_stand or any(bool(r.get("is_pioneer_stand")) for r in visited_rows)

    target_all = total_stands if total_stands > 0 else 40

    return [
        {
            "id": "first_step",
            "name": "Langkah Pertama",
            "icon": "compass",
            "category": "Eksplorasi",
            "points": 10,
            "desc": "Kunjungi & nilai 1 stand tenan pertama.",
            "how_to": "Scan QR stand terdekat lalu kirim rating bintang (1–10) dan ulasan.",
            "progress": f"{min(visited_count, 1)}/1 stand",
            "unlocked": visited_count >= 1,
        },
        {
            "id": "local_unlocker",
            "name": "Kurator 10 Tenan",
            "icon": "zap",
            "category": "Ranking Lokal",
            "points": 30,
            "desc": "Kunjungi minimal 10 tenan untuk membuka Ranking Lokal personal!",
            "how_to": "Lanjutkan eksplorasi hingga 10 tenan berbeda untuk mengaktifkan Ranking Lokal personal.",
            "progress": f"{min(visited_count, 10)}/10 tenan",
            "unlocked": visited_count >= 10,
        },
        {
            "id": "halfway_hero",
            "name": "Separuh Pameran",
            "icon": "route",
            "category": "Eksplorasi",
            "points": 50,
            "desc": "Menjelajahi minimal 20 stand dari pameran.",
            "how_to": "Ikuti rute rekomendasi Zona A hingga Zona B sampai 20 stand.",
            "progress": f"{min(visited_count, 20)}/20 stand",
            "unlocked": visited_count >= 20,
        },
        {
            "id": "exhibition_champion",
            "name": "Penakluk 40 Stand",
            "icon": "award",
            "category": "Eksplorasi",
            "points": 100,
            "desc": f"Menilai seluruh {target_all} stand tenan pameran!",
            "how_to": "Selesaikan penilaian pada seluruh stand IS Capstone dan IoT.",
            "progress": f"{visited_count}/{target_all} stand",
            "unlocked": total_stands > 0 and visited_count >= total_stands,
        },
        {
            "id": "cross_category",
            "name": "Lintas Kategori IS & IoT",
            "icon": "layers",
            "category": "Keberagaman",
            "points": 25,
            "desc": "Menilai minimal 1 tenan IS Capstone dan 1 tenan IoT.",
            "how_to": "Pastikan Anda mencoba kedua kategori (IS Capstone dan IoT).",
            "progress": f"{cross_count}/2 kategori",
            "unlocked": has_is and has_iot,
        },
        {
            "id": "critical_reviewer",
            "name": "Pengulas Kritis",
            "icon": "edit",
            "category": "Kualitas Ulasan",
            "points": 25,
            "desc": "Tulis kritik/saran mendalam (≥70 karakter) berisi kata kunci positif/negatif.",
            "how_to": "Jelaskan kelebihan atau kekurangan fitur produk minimal 70 karakter.",
            "progress": f"{min(deep_sentiment_reviews, 1)}/1 ulasan kritis",
            "unlocked": deep_sentiment_reviews >= 1,
        },
        {
            "id": "expo_journalist",
            "name": "Jurnalis Pameran",
            "icon": "file",
            "category": "Kualitas Ulasan",
            "points": 40,
            "desc": "Menulis minimal 5 ulasan konstruktif (masing-masing ≥50 karakter).",
            "how_to": "Berikan masukan bermutu di 5 stand berbeda.",
            "progress": f"{min(reviews_50, 5)}/5 ulasan",
            "unlocked": reviews_50 >= 5,
        },
        {
            "id": "perfect_ten",
            "name": "Bintang Sepuluh (10/10)",
            "icon": "star",
            "category": "Apresiasi",
            "points": 20,
            "desc": "Memberikan rating sempurna 10/10 bintang untuk produk favorit!",
            "how_to": "Temukan produk favorit terbaik lalu beri rating 10 bintang.",
            "progress": "1/1 rating 10/10" if has_perfect_ten else "0/1 rating 10/10",
            "unlocked": has_perfect_ten,
        },
        {
            "id": "objective_curator",
            "name": "Penilai Objektif",
            "icon": "sliders",
            "category": "Gaya Penilaian",
            "points": 25,
            "desc": "Memberi penilaian variatif (minimal 3 angka rating berbeda).",
            "how_to": "Nilai setiap stand secara objektif sesuai kualitas produknya.",
            "progress": f"{min(distinct_ratings, 3)}/3 variasi skor",
            "unlocked": distinct_ratings >= 3,
        },
        {
            "id": "hidden_gem_hunter",
            "name": "Pemburu Stand Baru",
            "icon": "sparkles",
            "category": "Spesial",
            "points": 30,
            "desc": "Menjadi salah satu dari 3 penilai pertama pada sebuah stand.",
            "how_to": "Kunjungi stand yang masih sepi pada rute rekomendasi.",
            "progress": "Berhasil mendukung stand awal!" if pioneer_hit else "Jadi 3 penilai pertama di 1 stand",
            "unlocked": pioneer_hit,
        },
    ]


def _compute_recommendations(
    conn: Any,
    visited_rows: list[dict[str, Any]],
    badges: list[dict[str, Any]],
    settings: dict[str, Any],
) -> dict[str, Any]:
    """Recommend next tenant route and badges based on exhibition time & unvisited stands."""
    visited_ids = {int(r["product_id"]) for r in visited_rows}
    categories_visited = {
        str(r.get("category") or "").strip().lower() for r in visited_rows
    }

    unvisited = conn.execute(
        """
        SELECT
            p.id, p.stand_code, p.product_name, p.category, p.zone, p.route_order,
            p.badge_icon, COUNT(r.id) AS review_count
        FROM products p
        LEFT JOIN reviews r ON r.product_id = p.id
        GROUP BY p.id
        ORDER BY p.route_order ASC, review_count ASC, p.stand_code ASC
        """
    ).fetchall()

    candidates = [s for s in unvisited if int(s["id"]) not in visited_ids]

    # Time context in WIB
    now_wib = wib_now()
    end_h, end_m = map(int, settings["end_time"].split(":"))
    end_dt = now_wib.replace(hour=end_h, minute=end_m, second=0, microsecond=0)
    remaining_mins = int((end_dt - now_wib).total_seconds() // 60)

    if settings.get("enforce_schedule"):
        if remaining_mins <= 0:
            time_context = f"Jam pameran berakhir pada {settings['end_time']} WIB."
        elif remaining_mins <= 45:
            time_context = f"Waktu tersisa {remaining_mins} menit — fokus rute terdekat & target lencana cepat!"
        else:
            hrs, mins = divmod(remaining_mins, 60)
            time_context = f"Sisa waktu pameran ~{hrs} jam {mins} menit (tutup {settings['end_time']} WIB)."
    else:
        time_context = f"Rekomendasi rute optimal berdasarkan urutan stand & kategori (jam referensi {settings['start_time']}–{settings['end_time']} WIB)."

    # Prioritize missing category (IS Capstone vs IoT), pioneer opportunities (<3 reviews), and route_order
    need_iot = "iot" not in categories_visited
    need_is = "is capstone" not in categories_visited

    def route_priority(stand: dict[str, Any]) -> tuple[int, int, int]:
        cat = str(stand["category"]).lower()
        cat_boost = 0 if ((need_iot and cat == "iot") or (need_is and cat == "is capstone")) else 1
        pioneer_boost = 0 if int(stand["review_count"]) < 3 else 1
        if settings.get("enforce_schedule") and 0 < remaining_mins <= 45:
            return (int(stand["route_order"]), cat_boost, pioneer_boost)
        return (cat_boost, pioneer_boost, int(stand["route_order"]))

    candidates.sort(key=route_priority)
    recommended_route = []
    for s in candidates[:3]:
        reasons = [f"Urutan rute #{s['route_order']} ({s['zone']})"]
        if (need_iot and s["category"] == "IoT") or (need_is and s["category"] == "IS Capstone"):
            reasons.append(f"Lengkapi lencana Lintas Kategori ({s['category']})")
        if int(s["review_count"]) < 3:
            reasons.append("Peluang lencana Pemburu Stand Baru")
        recommended_route.append(
            {
                "stand_code": s["stand_code"],
                "product_name": s["product_name"],
                "category": s["category"],
                "zone": s["zone"],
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


def _save_avatar_file(nim: str, avatar_data: str) -> str:
    match = _AVATAR_DATA_RE.match(avatar_data.strip())
    if not match:
        raise ValueError("Format foto profil harus PNG, JPG, atau WEBP.")
    ext = match.group(1).lower()
    if ext == "jpeg":
        ext = "jpg"
    raw_b64 = re.sub(r"\s+", "", match.group(2))
    try:
        raw_bytes = base64.b64decode(raw_b64, validate=True)
    except Exception as exc:
        raise ValueError("Data foto profil tidak valid.") from exc
    if len(raw_bytes) > 2 * 1024 * 1024:
        raise ValueError("Ukuran foto profil maksimal 2 MB.")
    if len(raw_bytes) < 32:
        raise ValueError("File foto profil terlalu kecil / rusak.")

    safe_nim = re.sub(r"[^a-zA-Z0-9_-]+", "_", nim)[:24] or "user"
    filename = f"{safe_nim}_{secrets.token_hex(6)}.{ext}"
    (AVATAR_DIR / filename).write_bytes(raw_bytes)
    return f"/uploads/avatars/{filename}"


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
                       u.fakultas, u.prodi, u.avatar_path, s.expires_at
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

        if path == "/api/me":
            user = self._require_role()
            if user:
                self._send_json(200, {"user": user})
            return

        if path == "/api/public/ranking":
            self._handle_public_ranking()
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
            user = self._require_role("visitor", "owner", "admin", "dosen")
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
                code = (query.get("code", [""])[0] or "").strip().upper()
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

        if path.startswith("/s/"):
            code_token = unquote(path[3:]).strip().strip("/")
            self.send_response(302)
            self.send_header("Location", "/visitor.html")
            self.send_header("Cache-Control", "no-store")
            if code_token:
                self.send_header(
                    "Set-Cookie",
                    f"{PENDING_SCAN_COOKIE}={quote(code_token, safe='.')}; Path=/; HttpOnly; SameSite=Lax; Max-Age=180",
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
            "/admin/login": "/admin-login.html",
            "/admin/login/": "/admin-login.html",
            "/owner": "/owner.html",
            "/owner/": "/owner.html",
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

        if path == "/api/admin/ranking/refresh":
            user = self._require_role("admin")
            if user:
                snapshot = ensure_ranking_snapshot(force=True)
                self._send_json(200, {"message": "Snapshot peringkat berhasil diperbarui.", **snapshot})
            return

        self._send_json(404, {"error": "Endpoint API tidak ditemukan."})

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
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
        """Student entry: Nama, NIM, Fakultas, Prodi, Foto Profil + Device Lock + Client Queue."""
        if not self._require_open_schedule():
            return

        data = self._read_json_body()
        if data is None:
            return

        nama = str(data.get("nama", "")).strip()
        nim = str(data.get("nim", "")).strip()
        fakultas = str(data.get("fakultas", "")).strip()
        prodi = str(data.get("prodi", "")).strip()
        device_id = str(data.get("device_id", "")).strip()
        avatar_data = str(data.get("avatar_data", "")).strip()
        queue_ticket = str(data.get("queue_ticket", "")).strip() or None

        if not all([nama, nim, fakultas, prodi]):
            self._send_json(400, {"error": "Nama, NIM, Fakultas, dan Prodi wajib diisi."})
            return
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
                                f"NIM '{nim}' sudah terdaftar pada perangkat smartphone lain. "
                                "Satu mahasiswa hanya diizinkan memakai 1 perangkat."
                            )
                        },
                    )
                    return

                if not _names_match_flexibly(existing_nim["nama"], nama):
                    self._send_json(
                        409,
                        {
                            "error": (
                                f"NIM '{nim}' sudah terdaftar atas nama lain. "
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
                # Enforce 1 device = 1 NIM
                existing_dev = conn.execute(
                    "SELECT nim FROM users WHERE role = 'visitor' AND device_id = %s LIMIT 1",
                    (device_id,),
                ).fetchone()
                if existing_dev is not None:
                    self._send_json(
                        403,
                        {
                            "error": (
                                f"Perangkat ini sudah pernah digunakan oleh NIM {existing_dev['nim']}. "
                                "Satu perangkat hanya bisa dipakai untuk satu akun mahasiswa."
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
                    self._send_json(409, {"error": f"NIM atau perangkat sudah terdaftar."})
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
                msg = "Akun mahasiswa & foto profil berhasil didaftarkan!"

        cookie_header = self._create_session_cookie(user_id)
        self._send_json(
            status_code,
            {"message": msg, "user": user_obj},
            extra_headers=[cookie_header],
        )

    def _handle_owner_login(self) -> None:
        """Password-protected login for tenants (owners) subject to exhibition schedule."""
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
            self._send_json(401, {"error": "Username atau password tenan salah."})
            return

        cookie_header = self._create_session_cookie(row["id"])
        self._send_json(
            200,
            {
                "message": "Login tenan berhasil.",
                "user": {
                    "id": row["id"],
                    "role": row["role"],
                    "username": row["username"],
                    "nama": row["nama"],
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
        badge_catalog = _compute_visitor_badges([], total_stands, has_pioneer_stand=False)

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

        visited_rows = conn.execute(
            """
            SELECT
                p.id AS product_id,
                p.stand_code,
                p.product_name,
                p.category,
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
                ) <= 3 AS is_pioneer_stand
            FROM reviews r
            JOIN products p ON p.id = r.product_id
            WHERE r.visitor_id = %s
            ORDER BY r.created_at DESC
            """,
            (visitor_id,),
        ).fetchall()

        has_pioneer_stand = any(bool(r["is_pioneer_stand"]) for r in visited_rows)
        badges = _compute_visitor_badges(visited_rows, total_stands, has_pioneer_stand=has_pioneer_stand)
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

        visitor_reviews_for_local = [
            {"product_id": r["product_id"], "rating": r["rating"], "comment": r["comment"]}
            for r in visited_rows
        ]
        local_ranking = compute_local_ranking(docs, visitor_reviews_for_local, min_stands=10)

        reviews = [
            {
                "product_id": r["product_id"],
                "stand_code": r["stand_code"],
                "product_name": r["product_name"],
                "category": r["category"],
                "badge_icon": r["badge_icon"],
                "rating": int(r["rating"]),
                "comment": r["comment"],
                "pos_keywords": json.loads(r.get("pos_keywords_json") or "[]"),
                "neg_keywords": json.loads(r.get("neg_keywords_json") or "[]"),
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
                "reviews": reviews,
            },
        )

    def _handle_visitor_stand_lookup(self, user: dict[str, Any], raw_code: str) -> None:
        with get_conn() as conn:
            settings = get_exhibition_settings(conn)
            secret = get_qr_secret(conn)
            require_dyn = settings.get("require_dynamic_qr", True)

            stand_code, qr_valid, qr_err = parse_and_verify_qr_input(raw_code, secret, require_dyn)
            if not stand_code:
                self._send_json(400, {"error": qr_err or "Kode barcode stand wajib diisi."})
                return

            product = conn.execute(
                """
                SELECT p.id, p.stand_code, p.product_name, p.category, p.members, p.description,
                       p.features, p.user_limit, p.target_users, p.zone, p.badge_icon,
                       u.nama AS owner_name
                FROM products p
                JOIN users u ON u.id = p.owner_id
                WHERE UPPER(p.stand_code) = %s
                """,
                (stand_code,),
            ).fetchone()
            if product is None:
                self._send_json(404, {"error": f"Stand dengan kode '{stand_code}' tidak ditemukan."})
                return

            existing = conn.execute(
                """
                SELECT rating, comment, pos_keywords_json, neg_keywords_json, created_at
                FROM reviews WHERE product_id = %s AND visitor_id = %s
                """,
                (product["id"], user["id"]),
            ).fetchone()

        if not qr_valid:
            self._send_json(403, {"error": qr_err or "QR Code tidak valid atau sudah kedaluwarsa."})
            return

        scan_pass = issue_scan_pass(user["id"], product["stand_code"], secret) if existing is None else None

        my_review = None
        if existing is not None:
            my_review = {
                "rating": int(existing["rating"]),
                "comment": existing["comment"],
                "pos_keywords": json.loads(existing.get("pos_keywords_json") or "[]"),
                "neg_keywords": json.loads(existing.get("neg_keywords_json") or "[]"),
                "created_at": to_iso(existing["created_at"]),
            }

        self._send_json(
            200,
            {
                "stand": dict(product),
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

        stand_code = str(data.get("stand_code", "")).strip().upper()
        scan_pass = str(data.get("scan_pass", "")).strip()
        qr_token = str(data.get("qr_token", "")).strip()
        comment = str(data.get("comment", "")).strip()
        try:
            rating = int(data.get("rating", 0))
        except (TypeError, ValueError):
            rating = 0

        if not stand_code:
            self._send_json(400, {"error": "Kode stand tidak boleh kosong."})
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
            if settings.get("require_dynamic_qr", True):
                secret = get_qr_secret(conn)
                pass_ok = bool(scan_pass) and verify_scan_pass(scan_pass, user["id"], stand_code, secret)
                if not pass_ok:
                    parsed_code, qr_ok, qr_err = parse_and_verify_qr_input(qr_token, secret, True)
                    if not (qr_ok and parsed_code == stand_code):
                        self._send_json(
                            403,
                            {"error": qr_err or "Sesi scan QR kedaluwarsa. Silakan scan ulang QR terbaru di layar HP tenan."},
                        )
                        return

            product = conn.execute(
                "SELECT id, stand_code, product_name FROM products WHERE UPPER(stand_code) = %s",
                (stand_code,),
            ).fetchone()
            if product is None:
                self._send_json(404, {"error": f"Stand '{stand_code}' tidak ditemukan."})
                return

            _, _, before_badges, _ = self._load_visitor_badges_state(conn, user["id"])
            unlocked_before = {b["id"] for b in before_badges if b["unlocked"]}

            now = utc_now()
            try:
                conn.execute(
                    """
                    INSERT INTO reviews (
                        product_id, visitor_id, rating, comment,
                        pos_keywords_json, neg_keywords_json, pos_count, neg_count, created_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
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
                )
            except UniqueViolation:
                self._send_json(409, {"error": "Anda sudah menilai stand ini sebelumnya."})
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
                "newly_unlocked": newly_unlocked,
                "total_points": total_points,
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

    # ---------------- Owner (Tenant) Handlers ----------------

    def _handle_owner_dashboard(
        self, user: dict[str, Any], query: dict[str, list[str]] | None = None
    ) -> None:
        page, page_size, q = parse_page_params(query, default_size=8, max_size=30)
        like_q = f"%{q.lower()}%" if q else ""

        with get_conn() as conn:
            product = conn.execute(
                """
                SELECT id, stand_code, product_name, category, members, description,
                       features, user_limit, target_users, zone, route_order, badge_icon, created_at
                FROM products
                WHERE owner_id = %s
                LIMIT 1
                """,
                (user["id"],),
            ).fetchone()
            if product is None:
                self._send_json(404, {"error": "Stand produk untuk akun tenan ini belum terdaftar."})
                return

            settings = get_exhibition_settings(conn)

            # Aggregate rating stats in SQL so paging stays lightweight
            dist = {str(score): 0 for score in range(1, 11)}
            stat_rows = conn.execute(
                """
                SELECT rating, COUNT(*) AS cnt
                FROM reviews
                WHERE product_id = %s
                GROUP BY rating
                """,
                (product["id"],),
            ).fetchall()
            total_reviews_all = 0
            total_score = 0
            for sr in stat_rows:
                r_val = int(sr["rating"])
                cnt = int(sr["cnt"])
                dist[str(r_val)] = dist.get(str(r_val), 0) + cnt
                total_reviews_all += cnt
                total_score += r_val * cnt
            avg_rating = round(total_score / total_reviews_all, 2) if total_reviews_all else 0.0

            where_sql = "WHERE product_id = %s"
            params: list[Any] = [product["id"]]
            if like_q:
                where_sql += " AND LOWER(comment) LIKE %s"
                params.append(like_q)

            count_row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM reviews {where_sql}", tuple(params)
            ).fetchone()
            filtered_total = int(count_row["cnt"]) if count_row else 0
            meta = build_pagination_meta(page, page_size, filtered_total)
            offset = (meta["page"] - 1) * meta["page_size"]

            # IMPORTANT: Never expose visitor identity (nama, nim, fakultas, prodi, visitor_id)
            reviews = conn.execute(
                f"""
                SELECT id, rating, comment, pos_keywords_json, neg_keywords_json, created_at
                FROM reviews
                {where_sql}
                ORDER BY created_at DESC
                LIMIT %s OFFSET %s
                """,
                tuple(params) + (meta["page_size"], offset),
            ).fetchall()

        anon_reviews = [
            {
                "id": r["id"],
                "rating": int(r["rating"]),
                "comment": r["comment"],
                "pos_keywords": json.loads(r.get("pos_keywords_json") or "[]"),
                "neg_keywords": json.loads(r.get("neg_keywords_json") or "[]"),
                "created_at": to_iso(r["created_at"]),
            }
            for r in reviews
        ]

        product_dict = dict(product)
        product_dict["created_at"] = to_iso(product_dict.get("created_at"))

        now_ts = int(time.time())
        seconds_remaining = QR_SLOT_SECONDS - (now_ts % QR_SLOT_SECONDS)

        self._send_json(
            200,
            {
                "owner": {"id": user["id"], "nama": user["nama"], "username": user["username"]},
                "product": product_dict,
                "qr_mode": {
                    "require_dynamic_qr": settings.get("require_dynamic_qr", True),
                    "slot_seconds": QR_SLOT_SECONDS,
                    "seconds_remaining": seconds_remaining,
                },
                "stats": {
                    "avg_rating": avg_rating,
                    "review_count": total_reviews_all,
                    "distribution": dist,
                },
                "reviews": anon_reviews,
                "reviews_pagination": meta,
            },
        )

    def _handle_owner_qr(self, user: dict[str, Any], base_url: str, download: bool) -> None:
        with get_conn() as conn:
            product = conn.execute(
                "SELECT stand_code FROM products WHERE owner_id = %s LIMIT 1",
                (user["id"],),
            ).fetchone()

        if product is None:
            self._send_json(404, {"error": "Stand tidak ditemukan."})
            return

        self._handle_stand_qr_svg(product["stand_code"], base_url, download)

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
                p.product_name,
                p.category,
                p.members,
                p.description,
                p.features,
                p.user_limit,
                p.target_users,
                p.zone,
                p.route_order,
                p.badge_icon,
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
            ORDER BY p.route_order ASC, p.stand_code ASC
            LIMIT %s OFFSET %s
            """,
            tuple(params) + (meta["page_size"], offset),
        ).fetchall()
        items = [{**s, "created_at": to_iso(s["created_at"])} for s in rows]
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
        items = [
            {
                **r,
                "pos_keywords": json.loads(r.get("pos_keywords_json") or "[]"),
                "neg_keywords": json.loads(r.get("neg_keywords_json") or "[]"),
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

    def _handle_admin_overview(
        self, user: dict[str, Any], query: dict[str, list[str]] | None = None
    ) -> None:
        with get_conn() as conn:
            stands, stands_meta = self._query_admin_stands(conn, 1, 10, "")
            visitors, visitors_meta = self._query_admin_visitors(conn, 1, 15, "")
            reviews, reviews_meta = self._query_admin_reviews(conn, 1, 15, "")

            dosen_accounts = conn.execute(
                """
                SELECT id, role, username, nama, nip, created_at
                FROM users
                WHERE role IN ('admin', 'dosen')
                ORDER BY role ASC, created_at DESC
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

        is_open, schedule_msg = check_exhibition_open(settings)

        self._send_json(
            200,
            {
                "current_user": user,
                "summary": dict(summary_row) if summary_row else {},
                "settings": {**settings, "is_open": is_open, "message": schedule_msg},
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
        category = _normalize_category(str(data.get("category", "IS Capstone")))
        members = str(data.get("members", "")).strip()
        description = str(data.get("description", "")).strip() or "Produk inovasi mahasiswa."
        features = str(data.get("features", "")).strip()
        user_limit = str(data.get("user_limit", "")).strip()
        target_users = str(data.get("target_users", "")).strip()
        zone = str(data.get("zone", "")).strip() or "Zona A"
        try:
            route_order = max(1, int(data.get("route_order", 1)))
        except (TypeError, ValueError):
            route_order = 1
        badge_icon = str(data.get("badge_icon", "")).strip()

        if not all([stand_code, product_name]):
            self._send_json(400, {"error": "Kode stand dan nama produk wajib diisi untuk akun tenan."})
            return

        try:
            with get_conn() as conn:
                dup_user = conn.execute(
                    "SELECT 1 FROM users WHERE LOWER(username) = LOWER(%s) OR LOWER(nim) = LOWER(%s) LIMIT 1",
                    (username, username),
                ).fetchone()
                if dup_user is not None:
                    self._send_json(409, {"error": f"Username '{username}' sudah digunakan."})
                    return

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
        except UniqueViolation as exc:
            msg = str(exc)
            if "stand_code" in msg:
                self._send_json(409, {"error": f"Kode stand '{stand_code}' sudah digunakan."})
            else:
                self._send_json(409, {"error": f"Username '{username}' sudah digunakan."})
            return

        self._send_json(
            201,
            {
                "message": f"Akun tenan '{nama}' & stand '{stand_code}' ({category}) berhasil dibuat.",
                "owner_id": owner_id,
            },
        )

    def _handle_admin_delete_account(self, user_id: int) -> None:
        with get_conn() as conn:
            row = conn.execute("SELECT id, role FROM users WHERE id = %s", (user_id,)).fetchone()
            if row is None or row["role"] not in ("owner", "dosen"):
                self._send_json(404, {"error": "Akun tenan/dosen tidak ditemukan."})
                return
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
                stand_code = cell(row, "kode_stand").upper()
                product_name = cell(row, "nama_produk")

                if raw_role in ("dosen", "pimpinan", "staff"):
                    role = "dosen"
                elif raw_role in ("owner", "tenan", "stand", ""):
                    if raw_role == "" and not stand_code and not product_name and nip:
                        role = "dosen"
                    else:
                        role = "owner"
                else:
                    errors_list.append(
                        f"Baris {row_num}: jenis_akun '{raw_role}' tidak dikenali (gunakan 'tenan' atau 'dosen')."
                    )
                    continue

                if not all([username, password, nama]):
                    errors_list.append(f"Baris {row_num}: username, password, dan nama wajib diisi.")
                    continue
                if len(password) < 4:
                    errors_list.append(f"Baris {row_num}: password minimal 4 karakter.")
                    continue

                pw_hash, pw_salt = hash_password(password)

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

                # role == "owner" (tenan)
                if not all([stand_code, product_name]):
                    errors_list.append(
                        f"Baris {row_num}: kode_stand dan nama_produk wajib diisi untuk akun tenan."
                    )
                    continue

                category = _normalize_category(cell(row, "kategori", default="IS Capstone"))
                members = cell(row, "anggota")
                description = cell(row, "deskripsi") or "Produk inovasi mahasiswa."
                features = cell(row, "fitur_aplikasi")
                user_limit = cell(row, "limit_pengguna")
                target_users = cell(row, "pengguna_sasaran")
                zone = cell(row, "zona") or "Zona A"
                raw_order = cell(row, "urutan_rute", default=str(row_num - 1))
                try:
                    route_order = max(1, int(float(raw_order)))
                except ValueError:
                    route_order = row_num - 1
                badge_icon = cell(row, "ikon")

                try:
                    with conn.transaction():
                        existing = conn.execute(
                            "SELECT id, role FROM users WHERE LOWER(username) = LOWER(%s) LIMIT 1",
                            (username,),
                        ).fetchone()
                        if existing is not None:
                            if existing["role"] != "owner":
                                errors_list.append(
                                    f"Baris {row_num}: username '{username}' milik non-tenan ({existing['role']})."
                                )
                                continue
                            owner_id = int(existing["id"])
                            conn.execute(
                                "UPDATE users SET password_hash = %s, password_salt = %s, nama = %s WHERE id = %s",
                                (pw_hash, pw_salt, nama, owner_id),
                            )
                            conn.execute(
                                """
                                UPDATE products
                                SET product_name = %s, category = %s, members = %s, description = %s,
                                    features = %s, user_limit = %s, target_users = %s,
                                    zone = %s, route_order = %s, badge_icon = %s
                                WHERE owner_id = %s
                                """,
                                (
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
                                    owner_id,
                                ),
                            )
                            updated += 1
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
                            created += 1
                        owner_count += 1
                except UniqueViolation:
                    errors_list.append(
                        f"Baris {row_num}: kode stand '{stand_code}' atau username '{username}' sudah terpakai."
                    )

        self._send_json(
            200,
            {
                "message": (
                    f"Import akun selesai: {created} akun baru, {updated} diperbarui "
                    f"(Tenan: {owner_count}, Dosen: {dosen_count})."
                ),
                "created": created,
                "updated": updated,
                "owners_count": owner_count,
                "dosen_count": dosen_count,
                "errors": errors_list,
            },
        )

    def _handle_admin_update_settings(self) -> None:
        data = self._read_json_body()
        if data is None:
            return

        enforce_schedule = bool(data.get("enforce_schedule", False))
        require_dynamic_qr = bool(data.get("require_dynamic_qr", True))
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

        with get_conn() as conn:
            conn.execute(
                """
                UPDATE exhibition_settings
                SET enforce_schedule = %s, require_dynamic_qr = %s, start_time = %s, end_time = %s,
                    queue_burst_limit = %s, queue_window_seconds = %s, updated_at = %s
                WHERE id = 1
                """,
                (enforce_schedule, require_dynamic_qr, start_time, end_time, queue_burst_limit, queue_window_seconds, utc_now()),
            )
            updated = get_exhibition_settings(conn)

        is_open, msg = check_exhibition_open(updated)
        self._send_json(
            200,
            {
                "message": "Pengaturan jadwal & antrian pameran berhasil disimpan.",
                "settings": {**updated, "is_open": is_open, "message": msg},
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
