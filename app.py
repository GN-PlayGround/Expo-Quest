"""Pure-Python HTTP server & REST API for Pameran Karya Mahasiswa Web Game."""

from __future__ import annotations

import json
import mimetypes
import os
import secrets
import sqlite3
import threading
import time
from datetime import timedelta
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from db import (
    ensure_ranking_snapshot,
    get_conn,
    hash_password,
    init_db,
    iso_now,
    parse_iso,
    utc_now,
    verify_password,
)
from qr import generate_qr_svg

STATIC_DIR = Path(__file__).resolve().parent / "static"
SESSION_COOKIE = "pameran_session"
SESSION_TTL_HOURS = 24 * 7  # 7 days so visitors stay logged in without password
HOST = os.environ.get("PAMERAN_HOST", "0.0.0.0")
PORT = int(os.environ.get("PAMERAN_PORT", "8080"))


def _compute_milestone_badges(visited_count: int, total_stands: int) -> list[dict[str, Any]]:
    milestones = [
        {
            "id": "first_step",
            "name": "Langkah Pertama",
            "icon": "🧭",
            "desc": "Mengunjungi & menilai 1 stand karya.",
            "target": 1,
        },
        {
            "id": "active_explorer",
            "name": "Penjelajah Aktif",
            "icon": "⚡",
            "desc": "Mengunjungi & menilai minimal 3 stand karya.",
            "target": 3,
        },
        {
            "id": "collector",
            "name": "Kolektor Lencana",
            "icon": "🏅",
            "desc": "Mengunjungi & menilai minimal 5 stand karya.",
            "target": 5,
        },
    ]
    if total_stands > 0:
        milestones.append(
            {
                "id": "exhibition_champion",
                "name": "Juara Pameran",
                "icon": "👑",
                "desc": f"Menilai seluruh {total_stands} stand karya pameran!",
                "target": total_stands,
            }
        )

    for m in milestones:
        m["unlocked"] = visited_count >= m["target"]
    return milestones


class PameranHandler(BaseHTTPRequestHandler):
    server_version = "PameranKaryaHTTP/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        # Concise request logging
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

    def _read_json_body(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "Header Content-Length tidak valid."})
            return None
        if length <= 0 or length > 1_048_576:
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

    def _get_session_token(self) -> str | None:
        raw_cookie = self.headers.get("Cookie")
        if not raw_cookie:
            return None
        jar = cookies.SimpleCookie()
        try:
            jar.load(raw_cookie)
        except cookies.CookieError:
            return None
        morsel = jar.get(SESSION_COOKIE)
        return morsel.value if morsel else None

    def _current_user(self) -> dict[str, Any] | None:
        token = self._get_session_token()
        if not token:
            return None
        conn = get_conn()
        try:
            row = conn.execute(
                """
                SELECT u.id, u.role, u.username, u.nama, u.nim, u.fakultas, u.prodi, s.expires_at
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token = ?
                """,
                (token,),
            ).fetchone()
            if row is None:
                return None
            if utc_now() >= parse_iso(row["expires_at"]):
                conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
                conn.commit()
                return None
            return {
                "id": row["id"],
                "role": row["role"],
                "username": row["username"],
                "nama": row["nama"],
                "nim": row["nim"],
                "fakultas": row["fakultas"],
                "prodi": row["prodi"],
            }
        finally:
            conn.close()

    def _require_role(self, *allowed_roles: str) -> dict[str, Any] | None:
        user = self._current_user()
        if user is None:
            self._send_json(401, {"error": "Silakan login terlebih dahulu."})
            return None
        if allowed_roles and user["role"] not in allowed_roles:
            self._send_json(403, {"error": "Akses ditolak untuk peran Anda."})
            return None
        return user

    def _create_session_cookie(self, user_id: int) -> tuple[str, str]:
        token = secrets.token_urlsafe(32)
        now = utc_now()
        expires = now + timedelta(hours=SESSION_TTL_HOURS)
        conn = get_conn()
        try:
            conn.execute(
                "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (token, user_id, now.isoformat(), expires.isoformat()),
            )
            conn.commit()
        finally:
            conn.close()
        cookie_val = f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL_HOURS * 3600}"
        return "Set-Cookie", cookie_val

    def _serve_static(self, req_path: str) -> None:
        clean_path = req_path.lstrip("/") or "index.html"
        target = (STATIC_DIR / clean_path).resolve()
        if STATIC_DIR.resolve() not in target.parents and target != STATIC_DIR.resolve():
            self._send_json(403, {"error": "Forbidden"})
            return
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            self._send_json(404, {"error": "Halaman tidak ditemukan."})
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

        if path == "/api/me":
            user = self._require_role()
            if user:
                self._send_json(200, {"user": user})
            return

        if path == "/api/ranking":
            user = self._require_role("visitor", "owner", "admin")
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

        if path == "/api/owner/dashboard":
            user = self._require_role("owner")
            if user:
                self._handle_owner_dashboard(user)
            return

        if path == "/api/owner/qr":
            user = self._require_role("owner")
            if user:
                base_url = (query.get("base_url", [""])[0] or "").strip()
                download = query.get("download", ["0"])[0] == "1"
                self._handle_owner_qr(user, base_url, download)
            return

        if path == "/api/admin/overview":
            user = self._require_role("admin")
            if user:
                self._handle_admin_overview()
            return

        if path == "/api/admin/stand-qr":
            user = self._require_role("admin")
            if user:
                stand_code = (query.get("code", [""])[0] or "").strip().upper()
                base_url = (query.get("base_url", [""])[0] or "").strip()
                self._handle_stand_qr_svg(stand_code, base_url, download=False)
            return

        if path.startswith("/api/"):
            self._send_json(404, {"error": "Endpoint API tidak ditemukan."})
            return

        self._serve_static(path)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/api/register", "/api/visitor/enter"):
            self._handle_visitor_enter()
            return

        if path == "/api/login":
            self._handle_login()
            return

        if path == "/api/logout":
            self._handle_logout()
            return

        if path == "/api/visitor/review":
            user = self._require_role("visitor")
            if user:
                self._handle_visitor_review(user)
            return

        if path == "/api/admin/owners":
            user = self._require_role("admin")
            if user:
                self._handle_admin_create_owner()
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
                self._send_json(400, {"error": "ID pemilik tidak valid."})
                return
            self._handle_admin_delete_owner(int(raw_id))
            return

        self._send_json(404, {"error": "Endpoint API tidak ditemukan."})

    # ---------------- Auth Handlers ----------------

    def _handle_visitor_enter(self) -> None:
        """Single-step passwordless registration or re-entry for visitors."""
        data = self._read_json_body()
        if data is None:
            return

        nama = str(data.get("nama", "")).strip()
        nim = str(data.get("nim", "")).strip()
        fakultas = str(data.get("fakultas", "")).strip()
        prodi = str(data.get("prodi", "")).strip()

        if not all([nama, nim, fakultas, prodi]):
            self._send_json(
                400,
                {"error": "Semua kolom (Nama, NIM, Fakultas, Prodi) wajib diisi."},
            )
            return

        now = iso_now()
        conn = get_conn()
        try:
            existing = conn.execute(
                """
                SELECT id, role, username, nama, nim, fakultas, prodi
                FROM users
                WHERE nim = ? OR username = ?
                LIMIT 1
                """,
                (nim, nim),
            ).fetchone()

            if existing is not None:
                if existing["role"] != "visitor":
                    self._send_json(409, {"error": f"Identitas '{nim}' tidak dapat digunakan."})
                    return
                if existing["nama"].strip().lower() != nama.strip().lower():
                    self._send_json(
                        409,
                        {
                            "error": (
                                f"NIM '{nim}' sudah terdaftar atas nama lain. "
                                "Gunakan Nama Lengkap yang sama saat pendaftaran awal untuk masuk kembali."
                            )
                        },
                    )
                    return

                user_id = int(existing["id"])
                user_obj = {
                    "id": user_id,
                    "role": "visitor",
                    "username": existing["username"],
                    "nama": existing["nama"],
                    "nim": existing["nim"],
                    "fakultas": existing["fakultas"],
                    "prodi": existing["prodi"],
                }
                status_code = 200
                msg = f"Selamat datang kembali, {existing['nama']}!"
            else:
                cur = conn.execute(
                    """
                    INSERT INTO users (
                        role, username, password_hash, password_salt,
                        nama, nim, fakultas, prodi, created_at
                    )
                    VALUES ('visitor', ?, NULL, NULL, ?, ?, ?, ?, ?)
                    """,
                    (nim, nama, nim, fakultas, prodi, now),
                )
                conn.commit()
                user_id = int(cur.lastrowid)
                user_obj = {
                    "id": user_id,
                    "role": "visitor",
                    "username": nim,
                    "nama": nama,
                    "nim": nim,
                    "fakultas": fakultas,
                    "prodi": prodi,
                }
                status_code = 201
                msg = "Akun pengunjung berhasil dibuat tanpa password!"
        finally:
            conn.close()

        cookie_header = self._create_session_cookie(user_id)
        self._send_json(
            status_code,
            {"message": msg, "user": user_obj},
            extra_headers=[cookie_header],
        )

    def _handle_login(self) -> None:
        data = self._read_json_body()
        if data is None:
            return

        username = str(data.get("username", "")).strip()
        password = str(data.get("password", "")).strip()
        if not username:
            self._send_json(400, {"error": "Username wajib diisi."})
            return

        conn = get_conn()
        try:
            row = conn.execute(
                """
                SELECT id, role, username, password_hash, password_salt, nama, nim, fakultas, prodi
                FROM users
                WHERE username = ? OR nim = ?
                LIMIT 1
                """,
                (username, username),
            ).fetchone()
        finally:
            conn.close()

        if row is not None and row["role"] == "visitor" and not row["password_hash"]:
            self._send_json(
                400,
                {
                    "error": (
                        "Akun pengunjung tidak memakai password. "
                        "Gunakan tab 'Masuk Pengunjung (Tanpa Password)' dengan mengisi Nama, NIM, Fakultas & Prodi."
                    )
                },
            )
            return

        if not password or row is None or not verify_password(password, row["password_hash"], row["password_salt"]):
            self._send_json(401, {"error": "Username atau password salah."})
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
                    "nim": row["nim"],
                    "fakultas": row["fakultas"],
                    "prodi": row["prodi"],
                },
            },
            extra_headers=[cookie_header],
        )

    def _handle_logout(self) -> None:
        token = self._get_session_token()
        if token:
            conn = get_conn()
            try:
                conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
                conn.commit()
            finally:
                conn.close()
        clear_cookie = ("Set-Cookie", f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")
        self._send_json(200, {"message": "Logout berhasil."}, extra_headers=[clear_cookie])

    # ---------------- Visitor Handlers ----------------

    def _handle_visitor_dashboard(self, user: dict[str, Any]) -> None:
        conn = get_conn()
        try:
            total_stands = conn.execute("SELECT COUNT(*) AS c FROM products").fetchone()["c"]
            visited_rows = conn.execute(
                """
                SELECT
                    p.id AS product_id,
                    p.stand_code,
                    p.product_name,
                    p.category,
                    p.badge_name,
                    p.badge_icon,
                    r.rating,
                    r.comment,
                    r.created_at AS reviewed_at
                FROM reviews r
                JOIN products p ON p.id = r.product_id
                WHERE r.visitor_id = ?
                ORDER BY r.created_at DESC
                """,
                (user["id"],),
            ).fetchall()

            all_stands = conn.execute(
                """
                SELECT id, stand_code, product_name, category, badge_name, badge_icon
                FROM products
                ORDER BY stand_code ASC
                """
            ).fetchall()
        finally:
            conn.close()

        visited_map = {r["product_id"]: dict(r) for r in visited_rows}
        stand_badges = []
        for s in all_stands:
            v = visited_map.get(s["id"])
            stand_badges.append(
                {
                    "stand_code": s["stand_code"],
                    "product_name": s["product_name"],
                    "category": s["category"],
                    "badge_name": s["badge_name"],
                    "badge_icon": s["badge_icon"],
                    "unlocked": v is not None,
                    "reviewed_at": v["reviewed_at"] if v else None,
                }
            )

        visited_count = len(visited_rows)
        milestone_badges = _compute_milestone_badges(visited_count, total_stands)
        reviews = [dict(r) for r in visited_rows]

        self._send_json(
            200,
            {
                "profile": user,
                "visited_count": visited_count,
                "total_stands": total_stands,
                "stand_badges": stand_badges,
                "milestone_badges": milestone_badges,
                "reviews": reviews,
            },
        )

    def _handle_visitor_stand_lookup(self, user: dict[str, Any], code: str) -> None:
        # Support either raw stand_code or full URL containing ?code=STAND-XX
        if "code=" in code.lower():
            parsed_code = parse_qs(urlparse(code).query).get("code", [""])[0]
            code = parsed_code.strip().upper()
        if not code:
            self._send_json(400, {"error": "Kode barcode stand wajib diisi."})
            return

        conn = get_conn()
        try:
            product = conn.execute(
                """
                SELECT p.id, p.stand_code, p.product_name, p.category, p.description,
                       p.badge_name, p.badge_icon, u.nama AS owner_name
                FROM products p
                JOIN users u ON u.id = p.owner_id
                WHERE UPPER(p.stand_code) = ?
                """,
                (code,),
            ).fetchone()
            if product is None:
                self._send_json(404, {"error": f"Stand dengan kode '{code}' tidak ditemukan."})
                return

            existing = conn.execute(
                "SELECT rating, comment, created_at FROM reviews WHERE product_id = ? AND visitor_id = ?",
                (product["id"], user["id"]),
            ).fetchone()
        finally:
            conn.close()

        self._send_json(
            200,
            {
                "stand": dict(product),
                "already_reviewed": existing is not None,
                "my_review": dict(existing) if existing else None,
            },
        )

    def _handle_visitor_review(self, user: dict[str, Any]) -> None:
        data = self._read_json_body()
        if data is None:
            return

        stand_code = str(data.get("stand_code", "")).strip().upper()
        comment = str(data.get("comment", "")).strip()
        try:
            rating = int(data.get("rating", 0))
        except (TypeError, ValueError):
            rating = 0

        if not stand_code:
            self._send_json(400, {"error": "Kode stand tidak boleh kosong."})
            return
        if rating < 1 or rating > 5:
            self._send_json(400, {"error": "Rating harus antara 1 sampai 5 bintang."})
            return
        if len(comment) < 3:
            self._send_json(400, {"error": "Ulasan (kritik & saran) minimal 3 karakter."})
            return

        conn = get_conn()
        try:
            product = conn.execute(
                "SELECT id, stand_code, product_name, badge_name, badge_icon FROM products WHERE UPPER(stand_code) = ?",
                (stand_code,),
            ).fetchone()
            if product is None:
                self._send_json(404, {"error": f"Stand '{stand_code}' tidak ditemukan."})
                return

            now = iso_now()
            try:
                conn.execute(
                    """
                    INSERT INTO reviews (product_id, visitor_id, rating, comment, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (product["id"], user["id"], rating, comment, now),
                )
                conn.commit()
            except sqlite3.IntegrityError:
                self._send_json(409, {"error": "Anda sudah menilai stand ini sebelumnya."})
                return
        finally:
            conn.close()

        self._send_json(
            201,
            {
                "message": f"Terima kasih! Penilaian untuk {product['product_name']} tersimpan & lencana diperoleh!",
                "earned_badge": {
                    "stand_code": product["stand_code"],
                    "product_name": product["product_name"],
                    "badge_name": product["badge_name"],
                    "badge_icon": product["badge_icon"],
                },
            },
        )

    # ---------------- Owner Handlers ----------------

    def _handle_owner_dashboard(self, user: dict[str, Any]) -> None:
        conn = get_conn()
        try:
            product = conn.execute(
                """
                SELECT id, stand_code, product_name, category, description, badge_name, badge_icon, created_at
                FROM products
                WHERE owner_id = ?
                LIMIT 1
                """,
                (user["id"],),
            ).fetchone()
            if product is None:
                self._send_json(404, {"error": "Stand produk untuk akun ini belum terdaftar."})
                return

            # IMPORTANT: Never select or expose visitor identity (nama, nim, fakultas, prodi, visitor_id)
            reviews = conn.execute(
                """
                SELECT id, rating, comment, created_at
                FROM reviews
                WHERE product_id = ?
                ORDER BY created_at DESC
                """,
                (product["id"],),
            ).fetchall()
        finally:
            conn.close()

        dist = {str(star): 0 for star in range(1, 6)}
        total_score = 0
        anon_reviews = []
        for r in reviews:
            rating = int(r["rating"])
            dist[str(rating)] += 1
            total_score += rating
            anon_reviews.append(
                {
                    "id": r["id"],
                    "rating": rating,
                    "comment": r["comment"],
                    "created_at": r["created_at"],
                }
            )

        count = len(anon_reviews)
        avg_rating = round(total_score / count, 2) if count else 0.0

        self._send_json(
            200,
            {
                "owner": {"id": user["id"], "nama": user["nama"], "username": user["username"]},
                "product": dict(product),
                "stats": {
                    "avg_rating": avg_rating,
                    "review_count": count,
                    "distribution": dist,
                },
                "reviews": anon_reviews,
            },
        )

    def _handle_owner_qr(self, user: dict[str, Any], base_url: str, download: bool) -> None:
        conn = get_conn()
        try:
            product = conn.execute(
                "SELECT stand_code FROM products WHERE owner_id = ? LIMIT 1",
                (user["id"],),
            ).fetchone()
        finally:
            conn.close()

        if product is None:
            self._send_json(404, {"error": "Stand tidak ditemukan."})
            return

        self._handle_stand_qr_svg(product["stand_code"], base_url, download)

    def _handle_stand_qr_svg(self, stand_code: str, base_url: str, download: bool) -> None:
        if not stand_code:
            self._send_json(400, {"error": "Kode stand kosong."})
            return
        if base_url:
            qr_payload = f"{base_url.rstrip('/')}/visitor.html?code={stand_code}"
        else:
            host = self.headers.get("Host") or f"localhost:{PORT}"
            qr_payload = f"http://{host}/visitor.html?code={stand_code}"

        # Keep payload concise so QR stays clean and easy to scan
        if len(qr_payload.encode("utf-8")) > 104:
            qr_payload = stand_code

        svg = generate_qr_svg(qr_payload, module_px=8, quiet_modules=4)
        headers: list[tuple[str, str]] = [("Cache-Control", "no-store")]
        if download:
            headers.append(
                ("Content-Disposition", f'attachment; filename="qr-{stand_code}.svg"')
            )
        self._send_bytes(200, svg.encode("utf-8"), "image/svg+xml; charset=utf-8", headers)

    # ---------------- Admin Handlers ----------------

    def _handle_admin_overview(self) -> None:
        conn = get_conn()
        try:
            stands = conn.execute(
                """
                SELECT
                    p.id AS product_id,
                    p.owner_id,
                    u.username AS owner_username,
                    u.nama AS owner_name,
                    p.stand_code,
                    p.product_name,
                    p.category,
                    p.description,
                    p.badge_name,
                    p.badge_icon,
                    COALESCE(ROUND(AVG(r.rating), 2), 0.0) AS avg_rating,
                    COUNT(r.id) AS review_count,
                    p.created_at
                FROM products p
                JOIN users u ON u.id = p.owner_id
                LEFT JOIN reviews r ON r.product_id = p.id
                GROUP BY p.id
                ORDER BY p.stand_code ASC
                """
            ).fetchall()

            visitors = conn.execute(
                """
                SELECT
                    u.id,
                    u.nama,
                    u.nim,
                    u.fakultas,
                    u.prodi,
                    u.created_at,
                    COUNT(r.id) AS badge_count
                FROM users u
                LEFT JOIN reviews r ON r.visitor_id = u.id
                WHERE u.role = 'visitor'
                GROUP BY u.id
                ORDER BY badge_count DESC, u.created_at DESC
                """
            ).fetchall()

            reviews = conn.execute(
                """
                SELECT
                    r.id,
                    r.rating,
                    r.comment,
                    r.created_at,
                    p.stand_code,
                    p.product_name,
                    u.nama AS visitor_name,
                    u.nim AS visitor_nim,
                    u.fakultas AS visitor_fakultas,
                    u.prodi AS visitor_prodi
                FROM reviews r
                JOIN products p ON p.id = r.product_id
                JOIN users u ON u.id = r.visitor_id
                ORDER BY r.created_at DESC
                LIMIT 100
                """
            ).fetchall()

            summary_row = conn.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM products) AS total_stands,
                    (SELECT COUNT(*) FROM users WHERE role = 'visitor') AS total_visitors,
                    (SELECT COUNT(*) FROM reviews) AS total_reviews,
                    (SELECT COALESCE(ROUND(AVG(rating), 2), 0.0) FROM reviews) AS avg_overall_rating
                """
            ).fetchone()
        finally:
            conn.close()

        self._send_json(
            200,
            {
                "summary": dict(summary_row),
                "stands": [dict(s) for s in stands],
                "visitors": [dict(v) for v in visitors],
                "reviews": [dict(r) for r in reviews],
            },
        )

    def _handle_admin_create_owner(self) -> None:
        data = self._read_json_body()
        if data is None:
            return

        username = str(data.get("username", "")).strip()
        password = str(data.get("password", "")).strip()
        nama = str(data.get("nama", "")).strip()
        stand_code = str(data.get("stand_code", "")).strip().upper()
        product_name = str(data.get("product_name", "")).strip()
        category = str(data.get("category", "")).strip() or "Karya Mahasiswa"
        description = str(data.get("description", "")).strip() or "Produk inovasi mahasiswa."
        badge_name = str(data.get("badge_name", "")).strip() or f"Lencana {stand_code}"
        badge_icon = str(data.get("badge_icon", "")).strip() or "🏆"

        if not all([username, password, nama, stand_code, product_name]):
            self._send_json(
                400,
                {"error": "Username, password, nama tim/pemilik, kode stand, dan nama produk wajib diisi."},
            )
            return
        if len(password) < 4:
            self._send_json(400, {"error": "Password minimal 4 karakter."})
            return

        pw_hash, pw_salt = hash_password(password)
        now = iso_now()
        conn = get_conn()
        try:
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
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            msg = str(exc)
            if "stand_code" in msg:
                self._send_json(409, {"error": f"Kode stand '{stand_code}' sudah digunakan."})
            else:
                self._send_json(409, {"error": f"Username '{username}' sudah digunakan."})
            return
        finally:
            conn.close()

        self._send_json(
            201,
            {
                "message": f"Akun pemilik produk '{nama}' & stand '{stand_code}' berhasil dibuat.",
                "owner_id": owner_id,
            },
        )

    def _handle_admin_delete_owner(self, owner_id: int) -> None:
        conn = get_conn()
        try:
            row = conn.execute(
                "SELECT id, role FROM users WHERE id = ?",
                (owner_id,),
            ).fetchone()
            if row is None or row["role"] != "owner":
                self._send_json(404, {"error": "Akun pemilik produk tidak ditemukan."})
                return
            conn.execute("DELETE FROM users WHERE id = ?", (owner_id,))
            conn.commit()
        finally:
            conn.close()
        self._send_json(200, {"message": "Akun pemilik produk dan standnya berhasil dihapus."})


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

    server = ThreadingHTTPServer((HOST, PORT), PameranHandler)
    print(f"ExpoQuest Pameran Server berjalan di http://localhost:{PORT}")
    print("Akun default Super Admin: username=admin, password=admin123")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nMenghentikan server...")
    finally:
        stop_event.set()
        server.server_close()


if __name__ == "__main__":
    run_server()
