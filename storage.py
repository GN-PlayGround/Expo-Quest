"""Avatar storage backend supporting MinIO (S3-compatible) with local disk fallback."""

from __future__ import annotations

import hashlib
import hmac
import io
import mimetypes
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

_BUCKET_LOCK = threading.Lock()
_VERIFIED_BUCKETS: set[tuple[str, str]] = set()


def get_minio_config() -> dict[str, Any]:
    """Read MinIO / S3 connection settings from environment variables."""
    raw_endpoint = (os.environ.get("MINIO_ENDPOINT") or "").strip().rstrip("/")
    access_key = (
        os.environ.get("MINIO_ACCESS_KEY") or os.environ.get("MINIO_ROOT_USER") or ""
    ).strip()
    secret_key = (
        os.environ.get("MINIO_SECRET_KEY") or os.environ.get("MINIO_ROOT_PASSWORD") or ""
    ).strip()

    raw_bucket = (os.environ.get("MINIO_BUCKET") or "expoquest-avatars").strip().strip("/")
    raw_prefix = (
        os.environ.get("MINIO_PREFIX") or os.environ.get("MINIO_FOLDER") or ""
    ).strip().strip("/")

    if "/" in raw_bucket:
        bucket, embedded_prefix = raw_bucket.split("/", 1)
        embedded_prefix = embedded_prefix.strip("/")
    else:
        bucket, embedded_prefix = raw_bucket or "expoquest-avatars", ""

    prefix_parts = [p for p in (embedded_prefix, raw_prefix) if p]
    prefix = "/".join(prefix_parts) if prefix_parts else "avatars"

    region = (os.environ.get("MINIO_REGION") or "us-east-1").strip() or "us-east-1"

    secure_env = (os.environ.get("MINIO_SECURE") or "").strip().lower()
    if raw_endpoint.startswith("https://"):
        secure = True
        endpoint = raw_endpoint.removeprefix("https://").split("/", 1)[0]
    elif raw_endpoint.startswith("http://"):
        secure = False
        endpoint = raw_endpoint.removeprefix("http://").split("/", 1)[0]
    else:
        endpoint = raw_endpoint.split("/", 1)[0]
        secure = secure_env in ("1", "true", "yes", "on")

    return {
        "enabled": bool(endpoint and access_key and secret_key),
        "endpoint": endpoint,
        "access_key": access_key,
        "secret_key": secret_key,
        "bucket": bucket,
        "prefix": prefix,
        "secure": secure,
        "region": region,
    }


def build_object_key(cfg: dict[str, Any], filename: str) -> str:
    prefix = str(cfg.get("prefix") or "").strip("/")
    safe_name = Path(filename).name
    return f"{prefix}/{safe_name}" if prefix else safe_name


def is_minio_enabled() -> bool:
    return bool(get_minio_config()["enabled"])


def _sign_hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def build_sigv4_headers(
    method: str,
    host: str,
    canonical_uri: str,
    payload: bytes,
    access_key: str,
    secret_key: str,
    region: str = "us-east-1",
    content_type: str | None = None,
    now_dt: datetime | None = None,
) -> dict[str, str]:
    """Build AWS Signature Version 4 headers compatible with MinIO REST API."""
    dt = now_dt or datetime.now(timezone.utc)
    amz_date = dt.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = dt.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(payload).hexdigest()

    header_map: dict[str, str] = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if content_type:
        header_map["content-type"] = content_type

    sorted_keys = sorted(header_map.keys())
    canonical_headers = "".join(f"{k}:{header_map[k]}\n" for k in sorted_keys)
    signed_headers = ";".join(sorted_keys)

    canonical_request = "\n".join(
        [
            method.upper(),
            canonical_uri,
            "",
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )

    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )

    k_date = _sign_hmac(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _sign_hmac(k_date, region)
    k_service = _sign_hmac(k_region, "s3")
    k_signing = _sign_hmac(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    headers: dict[str, str] = {
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
    }
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def _sigv4_request(
    cfg: dict[str, Any],
    method: str,
    path_parts: list[str],
    payload: bytes = b"",
    content_type: str | None = None,
) -> tuple[int, bytes, dict[str, str]]:
    scheme = "https" if cfg["secure"] else "http"
    quoted = "/".join(urllib.parse.quote(p, safe="-_.~") for p in path_parts)
    canonical_uri = f"/{quoted}"
    url = f"{scheme}://{cfg['endpoint']}{canonical_uri}"
    headers = build_sigv4_headers(
        method=method,
        host=cfg["endpoint"],
        canonical_uri=canonical_uri,
        payload=payload,
        access_key=cfg["access_key"],
        secret_key=cfg["secret_key"],
        region=cfg["region"],
        content_type=content_type,
    )
    req = urllib.request.Request(
        url,
        data=payload if method.upper() in ("PUT", "POST") else None,
        headers=headers,
        method=method.upper(),
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        body = exc.read()
        return exc.code, body, dict(exc.headers)


def _get_minio_sdk_client(cfg: dict[str, Any]) -> Any | None:
    try:
        from minio import Minio  # type: ignore[import-not-found]
    except ImportError:
        return None
    return Minio(
        cfg["endpoint"],
        access_key=cfg["access_key"],
        secret_key=cfg["secret_key"],
        secure=cfg["secure"],
        region=cfg["region"],
    )


def ensure_minio_bucket(cfg: dict[str, Any] | None = None) -> None:
    cfg = cfg or get_minio_config()
    if not cfg["enabled"]:
        return
    cache_key = (cfg["endpoint"], cfg["bucket"])
    if cache_key in _VERIFIED_BUCKETS:
        return

    with _BUCKET_LOCK:
        if cache_key in _VERIFIED_BUCKETS:
            return
        client = _get_minio_sdk_client(cfg)
        if client is not None:
            try:
                if not client.bucket_exists(cfg["bucket"]):
                    client.make_bucket(cfg["bucket"])
            except Exception as exc:
                if "AccessDenied" not in str(exc) and "403" not in str(exc):
                    raise
        else:
            status, body, _ = _sigv4_request(cfg, "HEAD", [cfg["bucket"]])
            if status == 404:
                mk_status, mk_body, _ = _sigv4_request(cfg, "PUT", [cfg["bucket"]])
                if mk_status not in (200, 201, 409):
                    raise RuntimeError(
                        f"Gagal membuat bucket MinIO '{cfg['bucket']}' ({mk_status}): {mk_body.decode('utf-8', 'ignore')}"
                    )
            elif status not in (200, 204, 403):
                raise RuntimeError(
                    f"Gagal memeriksa bucket MinIO '{cfg['bucket']}' ({status}): {body.decode('utf-8', 'ignore')}"
                )
        _VERIFIED_BUCKETS.add(cache_key)


def save_avatar_bytes(
    filename: str, raw_bytes: bytes, content_type: str, local_dir: Path
) -> str:
    """Persist avatar bytes to MinIO when configured, otherwise to local disk."""
    safe_name = Path(filename).name
    cfg = get_minio_config()
    if cfg["enabled"]:
        ensure_minio_bucket(cfg)
        object_key = build_object_key(cfg, safe_name)
        client = _get_minio_sdk_client(cfg)
        if client is not None:
            client.put_object(
                cfg["bucket"],
                object_key,
                io.BytesIO(raw_bytes),
                length=len(raw_bytes),
                content_type=content_type,
            )
        else:
            status, body, _ = _sigv4_request(
                cfg,
                "PUT",
                [cfg["bucket"], *object_key.split("/")],
                payload=raw_bytes,
                content_type=content_type,
            )
            if status not in (200, 201):
                raise RuntimeError(
                    f"Gagal upload foto ke MinIO ({status}): {body.decode('utf-8', 'ignore')}"
                )
        return f"/uploads/avatars/{safe_name}"

    local_dir.mkdir(parents=True, exist_ok=True)
    (local_dir / safe_name).write_bytes(raw_bytes)
    return f"/uploads/avatars/{safe_name}"


def read_avatar_bytes(filename: str, local_dir: Path) -> tuple[bytes, str] | None:
    """Load avatar image bytes from MinIO (if enabled) or fallback local directory."""
    clean = filename.strip().lstrip("/")
    if not clean or "/" in clean or "\\" in clean or ".." in clean:
        return None
    safe_name = Path(clean).name
    guessed_type, _ = mimetypes.guess_type(safe_name)
    default_ctype = guessed_type or "application/octet-stream"

    cfg = get_minio_config()
    if cfg["enabled"]:
        object_key = build_object_key(cfg, safe_name)
        client = _get_minio_sdk_client(cfg)
        if client is not None:
            try:
                resp = client.get_object(cfg["bucket"], object_key)
                try:
                    data = resp.read()
                    ctype = resp.headers.get("Content-Type") or default_ctype
                    return data, ctype
                finally:
                    resp.close()
                    resp.release_conn()
            except Exception:
                pass
        else:
            try:
                status, data, headers = _sigv4_request(
                    cfg, "GET", [cfg["bucket"], *object_key.split("/")]
                )
                if status == 200:
                    ctype = headers.get("Content-Type") or headers.get("content-type") or default_ctype
                    return data, ctype
            except Exception:
                pass

    local_file = (local_dir / safe_name).resolve()
    if local_dir.resolve() in local_file.parents and local_file.is_file():
        return local_file.read_bytes(), default_ctype
    return None
