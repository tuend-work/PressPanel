"""
PressPanel: backup_providers.py - Kiến trúc Destination Provider mở rộng
Hiện hỗ trợ đầy đủ: Google Drive (OAuth2 Refresh Token & Service Account JSON, Resumable Upload/Download/Delete/Test).
Sẵn sàng mở rộng: S3 / Cloudflare R2, FTP, SFTP.
"""

import os
import re
import json
import time
import shlex
import shutil
import socket
import base64
import logging
import tempfile
import subprocess
import urllib.request
import urllib.parse
import urllib.error
from typing import Dict, Any, Optional, Tuple, List

from app.services.backup_settings import build_cgroup_cmd

logger = logging.getLogger(__name__)


class BackupProviderError(Exception):
    pass


def _normalize_bwlimit(val: Any) -> str:
    s = str(val or "").strip()
    if not s or s in ("0", "0M", "0m", "0K", "0k"):
        return ""
    if s.isdigit():
        return f"{s}M"
    return s


def _parse_bwlimit_bytes_per_sec(val: Any) -> float:
    s = _normalize_bwlimit(val).upper()
    if not s:
        return 0.0
    try:
        if s.endswith("G"):
            return float(s[:-1]) * 1024 * 1024 * 1024
        if s.endswith("M"):
            return float(s[:-1]) * 1024 * 1024
        if s.endswith("K"):
            return float(s[:-1]) * 1024
        return float(s)
    except Exception:
        return 0.0


class BaseBackupProvider:
    """Base interface cho mọi Backup Destination."""
    provider_type: str = "base"

    def __init__(self, config: Dict[str, Any]):
        self.config = config or {}

    def test_connection(self) -> Dict[str, Any]:
        raise NotImplementedError

    def upload_file(self, local_path: str, remote_name: str, subfolder: str = "", **kwargs) -> Dict[str, Any]:
        raise NotImplementedError

    def download_file(self, remote_file_id: str, local_path: str, **kwargs) -> bool:
        raise NotImplementedError

    def delete_file(self, remote_file_id: str) -> bool:
        raise NotImplementedError

    def list_meta_files(self, prefix: str = "") -> List[Dict[str, Any]]:
        return []

    def read_remote_text(self, remote_ref: str) -> str:
        return ""

    def upload_directory(self, local_dir: str, remote_rel_dir: str, exclude_patterns: Optional[List[str]] = None, **kwargs) -> Dict[str, Any]:
        raise BackupProviderError(f"Provider '{self.provider_type}' chưa hỗ trợ chế độ Không nén (đẩy thư mục trực tiếp). Hãy dùng chế độ Rclone hoặc chọn thuật toán nén!")

    def download_directory(self, remote_rel_dir: str, local_dir: str, selected_paths: Optional[List[str]] = None, **kwargs) -> bool:
        raise BackupProviderError(f"Provider '{self.provider_type}' chưa hỗ trợ tải thư mục không nén!")

    def list_directory(self, remote_rel_dir: str, subpath: str = "") -> List[Dict[str, Any]]:
        return []

    def delete_directory(self, remote_rel_dir: str) -> bool:
        return False

    def get_storage_quota(self) -> Dict[str, Any]:
        """Lấy dung lượng đã dùng / tổng dung lượng / còn trống (GB) của Destination."""
        return {
            "quota_used_gb": 0.0,
            "quota_limit_gb": 0.0,
            "quota_free_gb": 0.0,
            "quota_supported": False,
        }

    def measure_latency_ms(self) -> float:
        """Đo độ trễ mạng thực tế (TCP connect RTT) tới máy chủ đích (ms)."""
        st = (self.provider_type or "").lower().strip()
        if st == "local":
            return 0.1
        c = self.config or {}
        host = ""
        port = 443
        if st == "gdrive":
            host, port = "www.googleapis.com", 443
        elif st == "onedrive":
            host, port = "graph.microsoft.com", 443
        elif st == "dropbox":
            host, port = "api.dropboxapi.com", 443
        elif st in ("sftp", "ssh", "rsync_ssh"):
            host = (c.get("host") or c.get("sftp_host") or "").strip()
            port = int(c.get("port") or c.get("sftp_port") or 22)
        elif st in ("ftp", "ftps"):
            host = (c.get("host") or c.get("sftp_host") or "").strip()
            port = int(c.get("port") or c.get("sftp_port") or 21)
        else:
            ep = (c.get("endpoint") or c.get("url") or "").strip()
            if ep:
                if "://" not in ep:
                    ep = "https://" + ep
                parsed = urllib.parse.urlparse(ep)
                host = parsed.hostname or ""
                port = parsed.port or (80 if parsed.scheme == "http" else 443)
            elif st == "b2":
                host, port = "api.backblazeb2.com", 443
            else:
                host, port = "s3.amazonaws.com", 443
        if not host:
            return 0.0
        best: Optional[float] = None
        for _ in range(2):
            try:
                t0 = time.monotonic()
                with socket.create_connection((host, port), timeout=5):
                    dt = (time.monotonic() - t0) * 1000.0
                    if best is None or dt < best:
                        best = dt
            except Exception:
                pass
        return round(best, 1) if best is not None else 0.0

    def benchmark_speed(self, sample_bytes: int = 100 * 1024 * 1024, progress_cb: Optional[Any] = None) -> Dict[str, Any]:
        """Đo tốc độ Upload / Download thực tế (MB/s) bằng tệp ngẫu nhiên (mặc định 100 MB) và tự dọn sạch."""
        def _emit(pct: int, stage: str):
            if callable(progress_cb):
                try:
                    progress_cb(max(0, min(100, int(pct))), stage)
                except Exception:
                    pass

        sample_bytes = max(1024 * 1024, int(sample_bytes or 100 * 1024 * 1024))
        tmp_dir = tempfile.mkdtemp(prefix="pp_bench_")
        up_path = os.path.join(tmp_dir, "probe_up.bin")
        dl_path = os.path.join(tmp_dir, "probe_dl.bin")
        probe_name = f".pp_speedtest_{int(time.time())}_{os.getpid()}.bin"
        remote_id = ""
        try:
            chunk_sz = 4 * 1024 * 1024
            rem = sample_bytes
            written_gen = 0
            _emit(18, "Đang tạo tệp mẫu 100 MB...")
            with open(up_path, "wb") as f:
                while rem > 0:
                    w_sz = min(chunk_sz, rem)
                    f.write(os.urandom(w_sz))
                    rem -= w_sz
                    written_gen += w_sz
                    _emit(18 + int((written_gen / sample_bytes) * 8), "Đang tạo tệp mẫu 100 MB...")
            mb = sample_bytes / (1024 * 1024)

            self._last_upload_sec = None
            self._last_download_sec = None
            self._last_rate_limited = False
            self._last_raw_upload_mbps = 0.0
            self._last_raw_download_mbps = 0.0
            self._last_shared_client_id = False

            _emit(26, "Đang kiểm tra tốc độ Upload 100 MB (0%)...")
            t0 = time.monotonic()
            up_res = self.upload_file(
                up_path,
                probe_name,
                subfolder="",
                benchmark=True,
                progress_cb=lambda frac: _emit(
                    26 + int(max(0.0, min(1.0, float(frac or 0.0))) * 36),
                    f"Đang kiểm tra tốc độ Upload 100 MB ({int(max(0.0, min(1.0, float(frac or 0.0))) * 100)}%)...",
                ),
            )
            wall_up = max(0.001, time.monotonic() - t0)
            up_sec = self._last_upload_sec if getattr(self, "_last_upload_sec", None) else wall_up
            remote_id = str((up_res or {}).get("file_id") or "")
            _emit(62, "Đang kiểm tra tốc độ Download 100 MB (0%)...")

            t1 = time.monotonic()
            ok_dl = self.download_file(
                remote_id,
                dl_path,
                benchmark=True,
                expected_size=sample_bytes,
                progress_cb=lambda frac: _emit(
                    62 + int(max(0.0, min(1.0, float(frac or 0.0))) * 30),
                    f"Đang kiểm tra tốc độ Download 100 MB ({int(max(0.0, min(1.0, float(frac or 0.0))) * 100)}%)...",
                ),
            )
            wall_dl = max(0.001, time.monotonic() - t1)
            dl_sec = self._last_download_sec if getattr(self, "_last_download_sec", None) else wall_dl
            if not ok_dl or not os.path.exists(dl_path) or os.path.getsize(dl_path) <= 0:
                raise BackupProviderError("Kiểm tra tải xuống (download probe) thất bại!")

            _emit(92, "Đang đo độ trễ & dọn tệp tạm...")
            latency_ms = self.measure_latency_ms()
            rate_limited = bool(getattr(self, "_last_rate_limited", False))
            using_shared = bool(getattr(self, "_last_shared_client_id", False))
            raw_up = round(float(getattr(self, "_last_raw_upload_mbps", 0.0) or 0.0), 2)
            raw_dl = round(float(getattr(self, "_last_raw_download_mbps", 0.0) or 0.0), 2)
            warning = ""
            if rate_limited:
                if raw_up > 0:
                    warning = f"Bị Google Drive giới hạn 403 (Shared Client ID của Rclone); tốc độ mạng thực ~{raw_up} MB/s — hãy nhập Client ID & Client Secret riêng để tối đa băng thông!"
                else:
                    warning = "Bị Google Drive giới hạn 403 (rateLimitExceeded) do dùng Client ID mặc định của Rclone — hãy nhập Client ID & Client Secret riêng!"
            elif using_shared:
                warning = "Đang dùng Client ID mặc định của Rclone (có thể bị Google giới hạn 403); khuyến nghị nhập Client ID riêng."

            return {
                "upload_mbps": round(mb / up_sec, 2),
                "download_mbps": round(mb / dl_sec, 2),
                "latency_ms": latency_ms,
                "sample_mb": round(mb, 2),
                "rate_limited": rate_limited,
                "using_shared_client_id": using_shared,
                "raw_upload_mbps": raw_up,
                "raw_download_mbps": raw_dl,
                "warning": warning,
            }
        finally:
            if remote_id:
                try:
                    self.delete_file(remote_id)
                except Exception:
                    pass
            shutil.rmtree(tmp_dir, ignore_errors=True)


class GoogleDriveProvider(BaseBackupProvider):
    """
    Google Drive REST API v3 Provider (không cần thư viện Google SDK ngoài).
    Hỗ trợ 2 chế độ xác thực:
      1. auth_mode = 'oauth2': client_id, client_secret, refresh_token
      2. auth_mode = 'service_account': service_account_json (JSON string hoặc dict)
    """
    provider_type = "gdrive"
    TOKEN_URL = "https://oauth2.googleapis.com/token"
    OAUTH_BROKER_REFRESH_URL = "https://presspanel.org/api/oauth/google/refresh.php"
    DRIVE_API = "https://www.googleapis.com/drive/v3"
    UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"
    CHUNK_SIZE = 16 * 1024 * 1024  # 16 MB chunk cho resumable upload tốc độ cao

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        self._access_token: Optional[str] = None
        self._token_expires_at: float = 0.0

    def _http_json(
        self,
        url: str,
        method: str = "GET",
        headers: Optional[Dict[str, str]] = None,
        data: Optional[bytes] = None,
        timeout: int = 45,
    ) -> Tuple[int, Dict[str, Any], Dict[str, str]]:
        req = urllib.request.Request(url, data=data, method=method)
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                body = json.loads(raw.decode("utf-8")) if raw else {}
                return resp.status, body, resp_headers
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="ignore")
            except Exception:
                pass
            try:
                err_json = json.loads(err_body)
                msg = err_json.get("error_description") or (
                    err_json.get("error", {}).get("message") if isinstance(err_json.get("error"), dict) else err_json.get("error")
                ) or err_body
            except Exception:
                msg = err_body or str(e)
            raise BackupProviderError(f"Google Drive HTTP {e.code}: {msg}")
        except Exception as e:
            raise BackupProviderError(f"Lỗi kết nối Google Drive: {e}")

    def _sign_rs256_jwt(self, header: dict, payload: dict, private_key_pem: str) -> str:
        """Ký JWT RS256 bằng PyJWT/cryptography hoặc fallback openssl CLI."""
        def _b64url(b: bytes) -> str:
            return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")

        h_b64 = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
        p_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        signing_input = f"{h_b64}.{p_b64}".encode("ascii")

        # Thử dùng openssl CLI (luôn có trên Linux)
        tmp_key = None
        try:
            with tempfile.NamedTemporaryFile("w", delete=False, suffix=".pem") as kf:
                kf.write(private_key_pem)
                tmp_key = kf.name
            os.chmod(tmp_key, 0o600)
            proc = subprocess.run(
                ["openssl", "dgst", "-sha256", "-sign", tmp_key],
                input=signing_input,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15,
            )
            if proc.returncode != 0:
                raise BackupProviderError(f"Không thể ký JWT bằng openssl: {proc.stderr.decode(errors='ignore')}")
            sig_b64 = _b64url(proc.stdout)
            return f"{h_b64}.{p_b64}.{sig_b64}"
        finally:
            if tmp_key and os.path.exists(tmp_key):
                try:
                    os.remove(tmp_key)
                except Exception:
                    pass

    def get_access_token(self) -> str:
        now = time.time()
        if self._access_token and now < self._token_expires_at - 60:
            return self._access_token

        auth_mode = (self.config.get("auth_mode") or "oauth2").strip().lower()
        if auth_mode == "service_account":
            sa_raw = self.config.get("service_account_json") or ""
            sa = json.loads(sa_raw) if isinstance(sa_raw, str) else sa_raw
            client_email = sa.get("client_email")
            private_key = sa.get("private_key")
            token_uri = sa.get("token_uri") or self.TOKEN_URL
            if not client_email or not private_key:
                raise BackupProviderError("Service Account JSON thiếu client_email hoặc private_key!")
            iat = int(now)
            jwt_token = self._sign_rs256_jwt(
                {"alg": "RS256", "typ": "JWT"},
                {
                    "iss": client_email,
                    "scope": "https://www.googleapis.com/auth/drive",
                    "aud": token_uri,
                    "exp": iat + 3600,
                    "iat": iat,
                },
                private_key,
            )
            form = urllib.parse.urlencode({
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": jwt_token,
            }).encode("utf-8")
            _, body, _ = self._http_json(
                token_uri,
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data=form,
            )
        else:
            client_id = (self.config.get("client_id") or "").strip()
            client_secret = (self.config.get("client_secret") or "").strip()
            refresh_token = (self.config.get("refresh_token") or "").strip()
            if auth_mode == "presspanel_oauth" or (refresh_token and not client_id and not client_secret):
                if not refresh_token:
                    raise BackupProviderError("Thiếu Refresh Token của Google Drive (1-Click OAuth)!")
                broker_url = (self.config.get("oauth_broker_url") or self.OAUTH_BROKER_REFRESH_URL).strip()
                payload = json.dumps({"refresh_token": refresh_token}).encode("utf-8")
                _, body, _ = self._http_json(
                    broker_url,
                    method="POST",
                    headers={
                        "Content-Type": "application/json",
                        "User-Agent": "PressPanel/2.10",
                    },
                    data=payload,
                    timeout=30,
                )
                if not body.get("access_token"):
                    raise BackupProviderError(f"OAuth Broker không trả về access_token: {body.get('error') or body}")
            else:
                if not client_id or not client_secret or not refresh_token:
                    raise BackupProviderError("Thiếu Client ID, Client Secret hoặc Refresh Token của Google Drive!")
                form = urllib.parse.urlencode({
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                }).encode("utf-8")
                _, body, _ = self._http_json(
                    self.TOKEN_URL,
                    method="POST",
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    data=form,
                )

        token = body.get("access_token")
        if not token:
            raise BackupProviderError("Google OAuth2 không trả về access_token!")
        self._access_token = token
        self._token_expires_at = now + int(body.get("expires_in", 3500))
        return token

    def _auth_headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        h = {"Authorization": f"Bearer {self.get_access_token()}"}
        if extra:
            h.update(extra)
        return h

    def _find_or_create_folder(self, name: str, parent_id: Optional[str] = None) -> str:
        safe_name = name.replace("'", "\\'")
        q = f"mimeType='application/vnd.google-apps.folder' and name='{safe_name}' and trashed=false"
        if parent_id:
            q += f" and '{parent_id}' in parents"
        params = urllib.parse.urlencode({
            "q": q,
            "fields": "files(id,name)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        })
        _, body, _ = self._http_json(f"{self.DRIVE_API}/files?{params}", headers=self._auth_headers())
        files = body.get("files") or []
        if files:
            return files[0]["id"]

        meta: Dict[str, Any] = {
            "name": name,
            "mimeType": "application/vnd.google-apps.folder",
        }
        if parent_id:
            meta["parents"] = [parent_id]
        _, created, _ = self._http_json(
            f"{self.DRIVE_API}/files?supportsAllDrives=true&fields=id,name",
            method="POST",
            headers=self._auth_headers({"Content-Type": "application/json; charset=UTF-8"}),
            data=json.dumps(meta).encode("utf-8"),
        )
        return created["id"]

    def _resolve_root_folder(self) -> str:
        folder_id = (self.config.get("folder_id") or "").strip()
        if folder_id:
            # Verify folder exists
            self._http_json(
                f"{self.DRIVE_API}/files/{urllib.parse.quote(folder_id)}?fields=id,name,mimeType&supportsAllDrives=true",
                headers=self._auth_headers(),
            )
            return folder_id
        return "root"

    def get_storage_quota(self) -> Dict[str, Any]:
        _, about, _ = self._http_json(
            f"{self.DRIVE_API}/about?fields=user(displayName,emailAddress),storageQuota(limit,usage)",
            headers=self._auth_headers(),
        )
        user_info = about.get("user") or {}
        quota = about.get("storageQuota") or {}
        limit_b = int(quota.get("limit") or 0)
        usage_b = int(quota.get("usage") or 0)
        free_b = max(0, limit_b - usage_b) if limit_b > 0 else 0
        return {
            "account_email": user_info.get("emailAddress") or "",
            "account_name": user_info.get("displayName") or "",
            "quota_used_gb": round(usage_b / (1024 ** 3), 2) if usage_b else 0.0,
            "quota_limit_gb": round(limit_b / (1024 ** 3), 2) if limit_b else 0.0,
            "quota_free_gb": round(free_b / (1024 ** 3), 2) if limit_b > 0 else 0.0,
            "quota_supported": True,
        }

    def test_connection(self) -> Dict[str, Any]:
        q = self.get_storage_quota()
        root_id = self._resolve_root_folder()
        return {
            "status": "ok",
            "account_email": q.get("account_email", ""),
            "account_name": q.get("account_name", ""),
            "folder_id": root_id,
            "quota_used_gb": q.get("quota_used_gb", 0.0),
            "quota_limit_gb": q.get("quota_limit_gb", 0.0),
            "quota_free_gb": q.get("quota_free_gb", 0.0),
            "message": f"Kết nối Google Drive thành công ({q.get('account_email') or 'Service Account'})!",
        }

    def upload_file(self, local_path: str, remote_name: str, subfolder: str = "", **kwargs) -> Dict[str, Any]:
        if not os.path.exists(local_path):
            raise BackupProviderError(f"Không tìm thấy tệp cục bộ: {local_path}")
        file_size = os.path.getsize(local_path)
        parent_id = self._resolve_root_folder()
        if subfolder:
            for part in [p.strip() for p in subfolder.strip("/").split("/") if p.strip()]:
                parent_id = self._find_or_create_folder(part, parent_id=parent_id)

        meta = {"name": remote_name, "parents": [parent_id]}
        init_headers = self._auth_headers({
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": "application/gzip",
            "X-Upload-Content-Length": str(file_size),
        })
        _, _, resp_headers = self._http_json(
            f"{self.UPLOAD_API}/files?uploadType=resumable&supportsAllDrives=true",
            method="POST",
            headers=init_headers,
            data=json.dumps(meta).encode("utf-8"),
            timeout=60,
        )
        upload_url = resp_headers.get("location")
        if not upload_url:
            raise BackupProviderError("Google Drive không trả về URL resumable upload!")

        if file_size == 0:
            req = urllib.request.Request(upload_url, data=b"", method="PUT")
            req.add_header("Content-Length", "0")
            with urllib.request.urlopen(req, timeout=60) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                return {"file_id": result.get("id", ""), "name": remote_name, "size": 0}

        result_data: Dict[str, Any] = {}
        cb = kwargs.get("progress_cb")
        bw_bps = _parse_bwlimit_bytes_per_sec((kwargs.get("cgroup_cfg") or {}).get("rclone_bwlimit") or kwargs.get("bwlimit") or self.config.get("bwlimit") or "")
        t_stream = time.monotonic()
        with open(local_path, "rb") as f:
            offset = 0
            while offset < file_size:
                t_chunk = time.monotonic()
                chunk = f.read(self.CHUNK_SIZE)
                if not chunk:
                    break
                end_byte = offset + len(chunk) - 1
                req = urllib.request.Request(upload_url, data=chunk, method="PUT")
                req.add_header("Content-Length", str(len(chunk)))
                req.add_header("Content-Range", f"bytes {offset}-{end_byte}/{file_size}")
                req.add_header("Content-Type", "application/gzip")
                try:
                    with urllib.request.urlopen(req, timeout=300) as resp:
                        raw = resp.read()
                        if raw:
                            result_data = json.loads(raw.decode("utf-8"))
                except urllib.error.HTTPError as e:
                    if e.code == 308:
                        # Resume Incomplete — tiếp tục chunk tiếp theo
                        pass
                    else:
                        err_txt = e.read().decode("utf-8", errors="ignore")
                        raise BackupProviderError(f"Lỗi upload chunk ({e.code}): {err_txt}")
                offset += len(chunk)
                if callable(cb) and file_size > 0:
                    try:
                        cb(min(1.0, offset / file_size))
                    except Exception:
                        pass
                if bw_bps > 0:
                    expected_dt = len(chunk) / bw_bps
                    elapsed = time.monotonic() - t_chunk
                    if expected_dt > elapsed:
                        time.sleep(min(30.0, expected_dt - elapsed))

        self._last_upload_sec = max(0.001, time.monotonic() - t_stream)
        return {
            "file_id": result_data.get("id", ""),
            "name": result_data.get("name", remote_name),
            "size": file_size,
        }

    def download_file(self, remote_file_id: str, local_path: str, **kwargs) -> bool:
        if not remote_file_id:
            raise BackupProviderError("Thiếu Google Drive file_id để tải về!")
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        url = f"{self.DRIVE_API}/files/{urllib.parse.quote(remote_file_id)}?alt=media&supportsAllDrives=true"
        req = urllib.request.Request(url, method="GET")
        for k, v in self._auth_headers().items():
            req.add_header(k, v)
        cb = kwargs.get("progress_cb")
        try:
            with urllib.request.urlopen(req, timeout=600) as resp, open(local_path, "wb") as out:
                total_sz = int(resp.headers.get("Content-Length") or kwargs.get("expected_size") or 0)
                written = 0
                next_report = 4 * 1024 * 1024
                t_stream = time.monotonic()
                while True:
                    buf = resp.read(1024 * 1024)
                    if not buf:
                        break
                    out.write(buf)
                    written += len(buf)
                    if callable(cb) and total_sz > 0 and written >= next_report:
                        try:
                            cb(min(1.0, written / total_sz))
                        except Exception:
                            pass
                        next_report += 4 * 1024 * 1024
                if callable(cb) and total_sz > 0:
                    try:
                        cb(1.0)
                    except Exception:
                        pass
                self._last_download_sec = max(0.001, time.monotonic() - t_stream)
            return True
        except Exception as e:
            raise BackupProviderError(f"Không thể tải bản sao lưu từ Google Drive: {e}")

    def delete_file(self, remote_file_id: str) -> bool:
        if not remote_file_id:
            return True
        url = f"{self.DRIVE_API}/files/{urllib.parse.quote(remote_file_id)}?supportsAllDrives=true"
        req = urllib.request.Request(url, method="DELETE")
        for k, v in self._auth_headers().items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=30):
                return True
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return True
            logger.warning(f"Xóa file Google Drive {remote_file_id} thất bại: {e.code}")
            return False
        except Exception as e:
            logger.warning(f"Xóa file Google Drive {remote_file_id} lỗi: {e}")
            return False

    def list_meta_files(self, prefix: str = "") -> List[Dict[str, Any]]:
        """Tìm tất cả các tệp .meta.json trên Google Drive để Reindex."""
        results: List[Dict[str, Any]] = []
        page_token = None
        q = "name contains '.meta.json' and trashed=false and mimeType!='application/vnd.google-apps.folder'"
        while True:
            qs = {
                "q": q,
                "fields": "nextPageToken,files(id,name,size,parents)",
                "pageSize": "100",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                qs["pageToken"] = page_token
            _, body, _ = self._http_json(
                f"{self.DRIVE_API}/files?{urllib.parse.urlencode(qs)}",
                headers=self._auth_headers(),
            )
            for f in body.get("files") or []:
                if str(f.get("name", "")).endswith(".meta.json"):
                    results.append({
                        "file_id": f.get("id", ""),
                        "name": f.get("name", ""),
                        "size": int(f.get("size") or 0),
                    })
            page_token = body.get("nextPageToken")
            if not page_token:
                break
        return results

    def read_remote_text(self, remote_ref: str) -> str:
        url = f"{self.DRIVE_API}/files/{urllib.parse.quote(remote_ref)}?alt=media&supportsAllDrives=true"
        req = urllib.request.Request(url, method="GET")
        for k, v in self._auth_headers().items():
            req.add_header(k, v)
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read().decode("utf-8", errors="ignore")


class LocalProvider(BaseBackupProvider):
    """Lưu trữ bản sao lưu tại thư mục cục bộ tùy chỉnh (VD: /backup hoặc /home/{user}/backups)."""
    provider_type = "local"

    def _base_dir(self) -> str:
        p = (self.config.get("local_path") or self.config.get("base_path") or "/backup").strip()
        return p or "/backup"

    @staticmethod
    def _home_owner(path: str) -> Optional[str]:
        m = re.match(r"^/home/([^/]+)/backups(?:/|$)", os.path.abspath(path or ""))
        return m.group(1) if m else None

    def _ensure_dir(self, path: str):
        owner = self._home_owner(path)
        try:
            os.makedirs(path, exist_ok=True)
        except PermissionError:
            subprocess.run(["sudo", "mkdir", "-p", path], check=False)
        if owner:
            subprocess.run(["sudo", "chown", f"{owner}:{owner}", path], check=False)
            subprocess.run(["sudo", "chmod", "755", path], check=False)
        else:
            try:
                if not os.access(path, os.W_OK):
                    subprocess.run(["sudo", "chown", "-R", "presspanel:presspanel", path], check=False)
            except Exception:
                pass

    def get_storage_quota(self) -> Dict[str, Any]:
        bdir = self._base_dir()
        check_path = bdir
        while check_path and not os.path.exists(check_path):
            parent = os.path.dirname(check_path)
            if parent == check_path:
                break
            check_path = parent
        du = shutil.disk_usage(check_path or "/")
        return {
            "quota_used_gb": round(du.used / (1024 ** 3), 2),
            "quota_limit_gb": round(du.total / (1024 ** 3), 2),
            "quota_free_gb": round(du.free / (1024 ** 3), 2),
            "quota_supported": True,
        }

    def test_connection(self) -> Dict[str, Any]:
        bdir = self._base_dir()
        self._ensure_dir(bdir)
        probe = os.path.join(bdir, f".pp_probe_{int(time.time())}")
        try:
            with open(probe, "w") as f:
                f.write("ok")
            os.remove(probe)
        except PermissionError:
            p1 = subprocess.run(["sudo", "touch", probe], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if p1.returncode != 0:
                raise BackupProviderError(f"Không có quyền ghi vào thư mục {bdir}: {p1.stderr.strip()}")
            subprocess.run(["sudo", "rm", "-f", probe], check=False)
        except Exception as e:
            raise BackupProviderError(f"Không có quyền ghi vào thư mục {bdir}: {e}")
        du = shutil.disk_usage(bdir)
        used_gb = round(du.used / (1024 ** 3), 2)
        total_gb = round(du.total / (1024 ** 3), 2)
        free_gb = round(du.free / (1024 ** 3), 2)
        return {
            "status": "ok",
            "local_path": bdir,
            "free_gb": free_gb,
            "total_gb": total_gb,
            "quota_used_gb": used_gb,
            "quota_limit_gb": total_gb,
            "quota_free_gb": free_gb,
            "message": f"Thư mục cục bộ '{bdir}' sẵn sàng (Còn trống {free_gb} / {total_gb} GB).",
        }

    def upload_file(self, local_path: str, remote_name: str, subfolder: str = "", **kwargs) -> Dict[str, Any]:
        if not os.path.exists(local_path):
            raise BackupProviderError(f"Không tìm thấy tệp cục bộ: {local_path}")
        dest_dir = self._base_dir()
        if subfolder:
            dest_dir = os.path.join(dest_dir, subfolder.strip("/"))
        self._ensure_dir(dest_dir)
        dest_file = os.path.join(dest_dir, remote_name)
        cb = kwargs.get("progress_cb")
        if os.path.abspath(local_path) != os.path.abspath(dest_file):
            try:
                if callable(cb):
                    total_sz = max(1, os.path.getsize(local_path))
                    copied = 0
                    with open(local_path, "rb") as src_f, open(dest_file, "wb") as dst_f:
                        while True:
                            buf = src_f.read(4 * 1024 * 1024)
                            if not buf:
                                break
                            dst_f.write(buf)
                            copied += len(buf)
                            try:
                                cb(min(1.0, copied / total_sz))
                            except Exception:
                                pass
                    shutil.copystat(local_path, dest_file)
                else:
                    shutil.copy2(local_path, dest_file)
            except PermissionError:
                subprocess.run(["sudo", "cp", "-f", local_path, dest_file], check=True)
                if callable(cb):
                    try:
                        cb(1.0)
                    except Exception:
                        pass
        owner = self._home_owner(dest_file)
        if owner:
            subprocess.run(["sudo", "chown", f"{owner}:{owner}", dest_file], check=False)
            subprocess.run(["sudo", "chmod", "644", dest_file], check=False)
        try:
            sz = os.path.getsize(dest_file)
        except Exception:
            sz = os.path.getsize(local_path)
        return {"file_id": dest_file, "name": remote_name, "size": sz}

    def download_file(self, remote_file_id: str, local_path: str, **kwargs) -> bool:
        if not remote_file_id or not os.path.exists(remote_file_id):
            raise BackupProviderError(f"Không tìm thấy tệp sao lưu tại: {remote_file_id}")
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        cb = kwargs.get("progress_cb")
        if os.path.abspath(remote_file_id) != os.path.abspath(local_path):
            try:
                if callable(cb):
                    total_sz = max(1, os.path.getsize(remote_file_id))
                    copied = 0
                    with open(remote_file_id, "rb") as src_f, open(local_path, "wb") as dst_f:
                        while True:
                            buf = src_f.read(4 * 1024 * 1024)
                            if not buf:
                                break
                            dst_f.write(buf)
                            copied += len(buf)
                            try:
                                cb(min(1.0, copied / total_sz))
                            except Exception:
                                pass
                    shutil.copystat(remote_file_id, local_path)
                else:
                    shutil.copy2(remote_file_id, local_path)
            except PermissionError:
                subprocess.run(["sudo", "cp", "-f", remote_file_id, local_path], check=True)
                subprocess.run(["sudo", "chmod", "644", local_path], check=False)
                if callable(cb):
                    try:
                        cb(1.0)
                    except Exception:
                        pass
        return True

    def delete_file(self, remote_file_id: str) -> bool:
        if remote_file_id and os.path.exists(remote_file_id):
            try:
                os.remove(remote_file_id)
                meta_f = remote_file_id + ".meta.json"
                if os.path.exists(meta_f):
                    os.remove(meta_f)
                return True
            except PermissionError:
                subprocess.run(["sudo", "rm", "-f", remote_file_id, remote_file_id + ".meta.json"], check=False)
                return not os.path.exists(remote_file_id)
            except Exception:
                return False
        return True

    def list_meta_files(self, prefix: str = "") -> List[Dict[str, Any]]:
        bdir = self._base_dir()
        if not os.path.exists(bdir):
            return []
        found: List[Dict[str, Any]] = []
        for root, _, files in os.walk(bdir):
            for fn in files:
                if fn.endswith(".meta.json"):
                    fp = os.path.join(root, fn)
                    try:
                        sz = os.path.getsize(fp)
                    except Exception:
                        sz = 0
                    found.append({"file_id": fp, "name": fn, "size": sz})
        return found

    def read_remote_text(self, remote_ref: str) -> str:
        try:
            with open(remote_ref, "r", encoding="utf-8", errors="ignore") as f:
                return f.read()
        except PermissionError:
            proc = subprocess.run(["sudo", "cat", remote_ref], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            return proc.stdout if proc.returncode == 0 else ""

    def upload_directory(self, local_dir: str, remote_rel_dir: str, exclude_patterns: Optional[List[str]] = None, **kwargs) -> Dict[str, Any]:
        if not os.path.isdir(local_dir):
            raise BackupProviderError(f"Không tìm thấy thư mục cục bộ: {local_dir}")
        bdir = self._base_dir()
        dest_dir = os.path.join(bdir, remote_rel_dir.strip("/")) if remote_rel_dir else bdir
        self._ensure_dir(dest_dir)
        cgroup_cfg = kwargs.get("cgroup_cfg")
        bwlimit = _normalize_bwlimit((cgroup_cfg or {}).get("rclone_bwlimit") or kwargs.get("bwlimit") or self.config.get("bwlimit") or "")

        cmd = ["sudo", "rsync", "-a"]
        if bwlimit:
            cmd.append(f"--bwlimit={bwlimit}")
        for pat in (exclude_patterns or []):
            p_clean = str(pat).strip()
            if p_clean:
                cmd.append(f"--exclude={p_clean}")
        cmd.extend([local_dir.rstrip("/") + "/", dest_dir.rstrip("/") + "/"])
        if cgroup_cfg:
            cmd = build_cgroup_cmd(cmd, cgroup_cfg)
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=7200)
        if r.returncode not in (0, 23, 24):
            raise BackupProviderError(f"Rsync thư mục thất bại: {(r.stderr or r.stdout).strip()}")

        owner = self._home_owner(dest_dir)
        if owner:
            subprocess.run(["sudo", "chown", "-R", f"{owner}:{owner}", dest_dir], check=False)

        total_sz = 0
        try:
            p_du = subprocess.run(["sudo", "du", "-sb", dest_dir], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=60)
            if p_du.returncode == 0 and p_du.stdout.strip():
                total_sz = int(p_du.stdout.strip().split()[0])
        except Exception:
            pass
        return {"file_id": dest_dir, "size": total_sz}

    def download_directory(self, remote_rel_dir: str, local_dir: str, selected_paths: Optional[List[str]] = None, **kwargs) -> bool:
        src_dir = remote_rel_dir if os.path.isabs(remote_rel_dir) else os.path.join(self._base_dir(), remote_rel_dir.strip("/"))
        if not os.path.exists(src_dir):
            raise BackupProviderError(f"Không tìm thấy thư mục sao lưu tại: {src_dir}")
        os.makedirs(local_dir, exist_ok=True)
        if selected_paths:
            for sp in selected_paths:
                sp_clean = str(sp).strip().lstrip("/").lstrip("./")
                if not sp_clean or ".." in sp_clean:
                    continue
                src_sub = os.path.join(src_dir, sp_clean)
                dst_sub = os.path.join(local_dir, sp_clean)
                if not os.path.exists(src_sub):
                    continue
                os.makedirs(os.path.dirname(dst_sub), exist_ok=True)
                subprocess.run(["sudo", "cp", "-af", src_sub, dst_sub], check=False)
        else:
            subprocess.run(["sudo", "rsync", "-a", src_dir.rstrip("/") + "/", local_dir.rstrip("/") + "/"], check=True)
        return True

    def list_directory(self, remote_rel_dir: str, subpath: str = "") -> List[Dict[str, Any]]:
        base = remote_rel_dir if os.path.isabs(remote_rel_dir) else os.path.join(self._base_dir(), remote_rel_dir.strip("/"))
        clean_sub = (subpath or "").strip().lstrip("/").lstrip("./")
        if ".." in clean_sub:
            return []
        target = os.path.join(base, clean_sub) if clean_sub else base
        if not os.path.isdir(target):
            return []
        entries: List[Dict[str, Any]] = []
        try:
            with os.scandir(target) as it:
                for e in it:
                    rel_p = f"{clean_sub}/{e.name}" if clean_sub else e.name
                    entries.append({
                        "name": e.name,
                        "path": rel_p,
                        "is_dir": e.is_dir(follow_symlinks=False),
                        "size_bytes": 0 if e.is_dir(follow_symlinks=False) else (e.stat().st_size if e.is_file() else 0),
                    })
        except PermissionError:
            p_ls = subprocess.run(["sudo", "ls", "-1ap", target], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=15)
            if p_ls.returncode == 0:
                for raw_n in p_ls.stdout.splitlines():
                    if raw_n in ("./", "../", ".", ".."):
                        continue
                    is_d = raw_n.endswith("/")
                    nm = raw_n.rstrip("/")
                    rel_p = f"{clean_sub}/{nm}" if clean_sub else nm
                    entries.append({"name": nm, "path": rel_p, "is_dir": is_d, "size_bytes": 0})
        entries.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
        return entries

    def delete_directory(self, remote_rel_dir: str) -> bool:
        target = remote_rel_dir if os.path.isabs(remote_rel_dir) else os.path.join(self._base_dir(), remote_rel_dir.strip("/"))
        if target and os.path.exists(target):
            try:
                shutil.rmtree(target)
                return True
            except PermissionError:
                subprocess.run(["sudo", "rm", "-rf", target], check=False)
                return not os.path.exists(target)
            except Exception:
                return False
        return True


def _find_rclone_bin() -> Optional[str]:
    return shutil.which("rclone") or (
        "/usr/bin/rclone" if os.path.exists("/usr/bin/rclone") else (
            "/usr/local/bin/rclone" if os.path.exists("/usr/local/bin/rclone") else None
        )
    )


class RcloneProvider(BaseBackupProvider):
    """
    Provider thống nhất qua Rclone CLI: hỗ trợ S3, Cloudflare R2, Wasabi, MinIO, Backblaze B2,
    FTP, FTPS, SFTP/SSH, Google Drive, OneDrive, Dropbox, WebDAV.
    """

    def __init__(self, storage_type: str, config: Dict[str, Any]):
        super().__init__(config)
        self.storage_type = (storage_type or "").lower().strip()
        self.provider_type = self.storage_type
        self.rclone_bin = _find_rclone_bin()
        if not self.rclone_bin:
            raise BackupProviderError(
                "Chưa cài đặt Rclone trên máy chủ. Vui lòng bấm 'Cài đặt Rclone' hoặc vào Kho Ứng Dụng để cài đặt."
            )

    def _obscure(self, secret: str) -> str:
        if not secret:
            return ""
        r = subprocess.run(
            [self.rclone_bin, "obscure", secret],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10
        )
        if r.returncode == 0:
            return r.stdout.strip()
        raise BackupProviderError(f"Lỗi mã hóa mật khẩu rclone: {r.stderr.strip()}")

    def _build_remote_spec(self, tmp_dir: str) -> Tuple[str, str]:
        """Tạo section [ppdest] trong rclone.conf tạm và trả về (conf_path, remote_base_target)."""
        st = self.storage_type
        c = self.config
        lines = ["[ppdest]"]
        base_path = (c.get("base_path") or c.get("sftp_path") or c.get("remote_path") or "PressPanel").strip("/")

        if st in ("s3", "r2", "wasabi", "minio"):
            lines.append("type = s3")
            prov_map = {"r2": "Cloudflare", "wasabi": "Wasabi", "minio": "Minio"}
            s3_provider = (c.get("s3_provider") or prov_map.get(st) or ("Other" if c.get("endpoint") else "AWS")).strip()
            lines.append(f"provider = {s3_provider}")
            lines.append(f"access_key_id = {(c.get('access_key') or '').strip()}")
            lines.append(f"secret_access_key = {(c.get('secret_key') or '').strip()}")
            if c.get("region"):
                lines.append(f"region = {str(c['region']).strip()}")
            if c.get("endpoint"):
                lines.append(f"endpoint = {str(c['endpoint']).strip()}")
            if st in ("r2", "minio") or c.get("force_path_style"):
                lines.append("force_path_style = true")
            bucket = (c.get("bucket") or "").strip("/")
            if not bucket:
                raise BackupProviderError("Thiếu tên Bucket S3/R2!")
            target = f"ppdest:{bucket}/{base_path}" if base_path else f"ppdest:{bucket}"

        elif st in ("ftp", "ftps"):
            lines.append("type = ftp")
            host = (c.get("host") or c.get("sftp_host") or "").strip()
            if not host:
                raise BackupProviderError("Thiếu Host/IP máy chủ FTP!")
            lines.append(f"host = {host}")
            lines.append(f"port = {int(c.get('port') or c.get('sftp_port') or 21)}")
            lines.append(f"user = {(c.get('user') or c.get('sftp_user') or 'anonymous').strip()}")
            pw = c.get("password") or c.get("sftp_pass") or ""
            if pw:
                lines.append(f"pass = {self._obscure(pw)}")
            if st == "ftps" or c.get("explicit_tls"):
                lines.append("explicit_tls = true")
            target = f"ppdest:/{base_path}" if base_path else "ppdest:/"

        elif st in ("sftp", "ssh"):
            lines.append("type = sftp")
            host = (c.get("host") or c.get("sftp_host") or "").strip()
            if not host:
                raise BackupProviderError("Thiếu Host/IP máy chủ SFTP/SSH!")
            lines.append(f"host = {host}")
            lines.append(f"port = {int(c.get('port') or c.get('sftp_port') or 22)}")
            lines.append(f"user = {(c.get('user') or c.get('sftp_user') or 'root').strip()}")
            pkey = (c.get("private_key") or "").strip()
            pw = c.get("password") or c.get("sftp_pass") or ""
            if pkey:
                key_path = os.path.join(tmp_dir, "id_key.pem")
                with open(key_path, "w", encoding="utf-8") as kf:
                    kf.write(pkey + ("\n" if not pkey.endswith("\n") else ""))
                os.chmod(key_path, 0o600)
                lines.append(f"key_file = {key_path}")
                if pw:
                    lines.append(f"key_file_pass = {self._obscure(pw)}")
            elif pw:
                lines.append(f"pass = {self._obscure(pw)}")
            target = f"ppdest:/{base_path}" if base_path else "ppdest:/"

        elif st == "gdrive":
            lines.append("type = drive")
            lines.append("scope = drive")
            if (c.get("auth_mode") or "oauth2").strip().lower() == "service_account" and c.get("service_account_json"):
                sa_path = os.path.join(tmp_dir, "sa.json")
                sa_raw = c["service_account_json"]
                with open(sa_path, "w", encoding="utf-8") as sf:
                    sf.write(sa_raw if isinstance(sa_raw, str) else json.dumps(sa_raw))
                os.chmod(sa_path, 0o600)
                lines.append(f"service_account_file = {sa_path}")
            else:
                cid = str(c.get("client_id") or "").strip()
                csec = str(c.get("client_secret") or "").strip()
                if cid:
                    lines.append(f"client_id = {cid}")
                    if csec:
                        lines.append(f"client_secret = {csec}")
                tok_json = c.get("rclone_token_json") or ""
                if not tok_json and c.get("refresh_token"):
                    tok_json = json.dumps({
                        "access_token": "",
                        "token_type": "Bearer",
                        "refresh_token": str(c["refresh_token"]).strip(),
                        "expiry": "2000-01-01T00:00:00Z",
                    })
                if tok_json:
                    lines.append(f"token = {tok_json if isinstance(tok_json, str) else json.dumps(tok_json)}")
            if c.get("folder_id"):
                lines.append(f"root_folder_id = {str(c['folder_id']).strip()}")
            if c.get("drive_id"):
                lines.append(f"team_drive = {str(c['drive_id']).strip()}")
            target = f"ppdest:{base_path}" if base_path else "ppdest:"

        elif st == "b2":
            lines.append("type = b2")
            lines.append(f"account = {(c.get('access_key') or c.get('account_id') or '').strip()}")
            lines.append(f"key = {(c.get('secret_key') or c.get('application_key') or '').strip()}")
            bucket = (c.get("bucket") or "").strip("/")
            target = f"ppdest:{bucket}/{base_path}" if base_path else f"ppdest:{bucket}"

        elif st == "webdav":
            lines.append("type = webdav")
            lines.append(f"url = {(c.get('endpoint') or c.get('url') or '').strip()}")
            lines.append(f"vendor = {(c.get('vendor') or 'other').strip()}")
            if c.get("user"):
                lines.append(f"user = {str(c['user']).strip()}")
            if c.get("password"):
                lines.append(f"pass = {self._obscure(str(c['password']))}")
            target = f"ppdest:{base_path}" if base_path else "ppdest:"

        elif st in ("onedrive", "dropbox"):
            lines.append(f"type = {st}")
            if c.get("rclone_token_json"):
                tok = c["rclone_token_json"]
                lines.append(f"token = {tok if isinstance(tok, str) else json.dumps(tok)}")
            if c.get("drive_id") and st == "onedrive":
                lines.append(f"drive_id = {str(c['drive_id']).strip()}")
                lines.append(f"drive_type = {str(c.get('drive_type') or 'personal').strip()}")
            target = f"ppdest:{base_path}" if base_path else "ppdest:"

        else:
            raise BackupProviderError(f"Rclone không hỗ trợ loại destination '{st}'.")

        extra = (c.get("rclone_extra_config") or "").strip()
        if extra:
            for ln in extra.splitlines():
                if "=" in ln and not ln.strip().startswith("["):
                    lines.append(ln.strip())

        conf_path = os.path.join(tmp_dir, "rclone.conf")
        with open(conf_path, "w", encoding="utf-8") as cf:
            cf.write("\n".join(lines) + "\n")
        os.chmod(conf_path, 0o600)
        return conf_path, target.rstrip("/")

    def _run_rclone(self, args: List[str], timeout: int = 3600, cgroup_cfg: Optional[Dict[str, Any]] = None) -> subprocess.CompletedProcess:
        tmp_dir = tempfile.mkdtemp(prefix="pp_rc_")
        try:
            conf_path, _ = self._build_remote_spec(tmp_dir)
            cmd = [self.rclone_bin, "--config", conf_path] + args
            if cgroup_cfg:
                cmd = build_cgroup_cmd(cmd, cgroup_cfg)
            rc_env = {**os.environ, "RCLONE_ASK_PASSWORD": "false"}
            return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=rc_env, timeout=timeout)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def get_storage_quota(self) -> Dict[str, Any]:
        tmp_dir = tempfile.mkdtemp(prefix="pp_rcq_")
        try:
            conf_path, target = self._build_remote_spec(tmp_dir)
            fast_flags = [
                "--retries", "1",
                "--low-level-retries", "1",
                "--retries-sleep", "1s",
                "--contimeout", "10s",
                "--timeout", "15s",
            ]
            rc_env = {**os.environ, "RCLONE_ASK_PASSWORD": "false"}
            remote_root = target.split(":", 1)[0] + ":" if ":" in target else target
            r = subprocess.run(
                [self.rclone_bin, "--config", conf_path, "about", remote_root, "--json", *fast_flags],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=rc_env, timeout=20
            )
            if r.returncode == 0 and r.stdout.strip():
                try:
                    info = json.loads(r.stdout)
                    total_b = int(info.get("total") or 0)
                    used_b = int(info.get("used") or 0)
                    if "free" in info and info.get("free") is not None:
                        free_b = max(0, int(info.get("free") or 0))
                    elif total_b > 0:
                        free_b = max(0, total_b - used_b)
                    else:
                        free_b = 0
                    if total_b > 0 or used_b > 0 or free_b > 0:
                        return {
                            "quota_used_gb": round(used_b / (1024 ** 3), 2),
                            "quota_limit_gb": round(total_b / (1024 ** 3), 2),
                            "quota_free_gb": round(free_b / (1024 ** 3), 2),
                            "quota_supported": True,
                        }
                except Exception:
                    pass

            r2 = subprocess.run(
                [self.rclone_bin, "--config", conf_path, "size", target, "--json", *fast_flags],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=rc_env, timeout=20
            )
            if r2.returncode == 0 and r2.stdout.strip():
                try:
                    sz = json.loads(r2.stdout)
                    used_b = int(sz.get("bytes") or 0)
                    return {
                        "quota_used_gb": round(used_b / (1024 ** 3), 2),
                        "quota_limit_gb": 0.0,
                        "quota_free_gb": 0.0,
                        "quota_supported": True,
                    }
                except Exception:
                    pass
            return {"quota_used_gb": 0.0, "quota_limit_gb": 0.0, "quota_free_gb": 0.0, "quota_supported": False}
        except Exception:
            return {"quota_used_gb": 0.0, "quota_limit_gb": 0.0, "quota_free_gb": 0.0, "quota_supported": False}
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_connection(self) -> Dict[str, Any]:
        tmp_dir = tempfile.mkdtemp(prefix="pp_rctest_")
        target = self.storage_type.upper()
        try:
            conf_path, target = self._build_remote_spec(tmp_dir)
            fast_flags = [
                "--retries", "1",
                "--low-level-retries", "1",
                "--retries-sleep", "1s",
                "--contimeout", "10s",
                "--timeout", "15s",
            ]
            rc_env = {**os.environ, "RCLONE_ASK_PASSWORD": "false"}
            r = subprocess.run(
                [self.rclone_bin, "--config", conf_path, "lsd", target, "--max-depth", "1", *fast_flags],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=rc_env, timeout=30
            )
            if r.returncode != 0:
                # Fallback: thử mkdir nếu thư mục gốc chưa tồn tại
                r2 = subprocess.run(
                    [self.rclone_bin, "--config", conf_path, "mkdir", target, *fast_flags],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=rc_env, timeout=30
                )
                if r2.returncode != 0:
                    err_msg = (r2.stderr or r.stderr or "Không rõ lỗi").strip()[:500]
                    if "unauthorized_client" in err_msg.lower():
                        err_msg += ' — Gợi ý: Rclone Token JSON phải được tạo bằng đúng cặp Client ID & Client Secret đã nhập (rclone authorize "drive" "<client_id>" "<client_secret>")!'
                    raise BackupProviderError(f"Kết nối {self.storage_type.upper()} thất bại: {err_msg}")
            quota_info = {"quota_used_gb": 0.0, "quota_limit_gb": 0.0, "quota_free_gb": 0.0}
            try:
                q_res = self.get_storage_quota()
                if q_res.get("quota_supported"):
                    quota_info = {
                        "quota_used_gb": q_res.get("quota_used_gb", 0.0),
                        "quota_limit_gb": q_res.get("quota_limit_gb", 0.0),
                        "quota_free_gb": q_res.get("quota_free_gb", 0.0),
                    }
            except Exception:
                pass
            return {
                "status": "ok",
                "target": target,
                "using_shared_client_id": bool(self.storage_type == "gdrive" and not str(self.config.get("client_id") or "").strip()),
                **quota_info,
                "message": f"Kết nối {self.storage_type.upper()} qua Rclone thành công ({target})!",
            }
        except subprocess.TimeoutExpired as te:
            stderr_hint = ""
            if getattr(te, "stderr", None):
                raw_e = te.stderr.decode(errors="ignore") if isinstance(te.stderr, bytes) else str(te.stderr)
                stderr_hint = f" ({raw_e.strip()[:250]})" if raw_e.strip() else ""
            raise BackupProviderError(
                f"Quá thời gian kết nối tới {self.storage_type.upper()} ({target}) — kiểm tra lại Host/URL, Port, Firewall hoặc Token/Mật khẩu!{stderr_hint}"
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _parse_rclone_bench_stderr(self, stderr: str) -> Dict[str, Any]:
        low = (stderr or "").lower()
        rate_limited = (
            "ratelimitexceeded" in low
            or "quota exceeded" in low
            or "pacer: rate limited" in low
        )
        shared_client = (
            "shared google drive client_id" in low
            or (self.storage_type == "gdrive" and not str(self.config.get("client_id") or "").strip())
        )
        transfer_mbps = 0.0
        matches = re.findall(
            r"Transferred:\s+[^,\n]+,\s+\d+%,\s+([\d.]+)\s*([KMG]?i?B)/s",
            stderr or "",
            flags=re.IGNORECASE,
        )
        if matches:
            try:
                val_str, unit = matches[-1]
                val = float(val_str)
                u = unit.lower()
                if u == "b":
                    transfer_mbps = val / (1024 * 1024)
                elif u in ("kb", "kib"):
                    transfer_mbps = val / 1024.0
                elif u in ("mb", "mib"):
                    transfer_mbps = val
                elif u in ("gb", "gib"):
                    transfer_mbps = val * 1024.0
            except Exception:
                transfer_mbps = 0.0
        return {
            "rate_limited": rate_limited,
            "shared_client": shared_client,
            "transfer_mbps": transfer_mbps,
        }

    def _run_rclone_bench_cmd(self, cmd: List[str], rc_env: Dict[str, str], progress_cb: Optional[Any] = None, timeout: int = 7200) -> Tuple[int, str, str]:
        if not callable(progress_cb):
            r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=rc_env, timeout=timeout)
            return r.returncode, r.stdout or "", r.stderr or ""
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=rc_env,
            bufsize=1,
        )
        stderr_lines: List[str] = []
        assert proc.stderr is not None
        for line in proc.stderr:
            stderr_lines.append(line)
            m = re.search(r"Transferred:\s+[^,\n]+,\s+(\d+)%", line)
            if m:
                try:
                    progress_cb(min(1.0, int(m.group(1)) / 100.0))
                except Exception:
                    pass
        stdout_txt = ""
        if proc.stdout is not None:
            stdout_txt = proc.stdout.read() or ""
        rc = proc.wait(timeout=timeout)
        return rc, stdout_txt, "".join(stderr_lines)

    def upload_file(self, local_path: str, remote_name: str, subfolder: str = "", **kwargs) -> Dict[str, Any]:
        if not os.path.exists(local_path):
            raise BackupProviderError(f"Không tìm thấy tệp cục bộ: {local_path}")
        file_size = os.path.getsize(local_path)
        cgroup_cfg = kwargs.get("cgroup_cfg")
        bwlimit = _normalize_bwlimit(kwargs.get("bwlimit") or self.config.get("bwlimit") or (cgroup_cfg or {}).get("rclone_bwlimit") or "")
        retries = int(kwargs.get("retries") or (cgroup_cfg or {}).get("rclone_retries") or 3)
        is_bench = bool(kwargs.get("benchmark"))
        cb = kwargs.get("progress_cb")

        tmp_dir = tempfile.mkdtemp(prefix="pp_rcup_")
        try:
            conf_path, base_target = self._build_remote_spec(tmp_dir)
            rel_path = f"{subfolder.strip('/')}/{remote_name}" if subfolder else remote_name
            remote_full = f"{base_target}/{rel_path}".replace("//", "/").replace("ppdest:/", "ppdest:/")
            if ":" in base_target and not base_target.endswith(":"):
                remote_full = f"{base_target}/{rel_path}"
            else:
                remote_full = f"{base_target}{rel_path}"

            cmd = [self.rclone_bin, "--config", conf_path, "copyto", local_path, remote_full, f"--retries={retries}"]
            if self.storage_type == "gdrive":
                cmd.extend(["--drive-chunk-size", "128M"])
            if is_bench:
                cmd.extend(["-vv", "--stats", "1s" if callable(cb) else "100h"])
            if bwlimit:
                cmd.append(f"--bwlimit={bwlimit}")
            if cgroup_cfg:
                cmd = build_cgroup_cmd(cmd, cgroup_cfg)
            rc_env = {**os.environ, "RCLONE_ASK_PASSWORD": "false"}
            rc, out_txt, err_txt = self._run_rclone_bench_cmd(cmd, rc_env, progress_cb=cb if is_bench else None)
            if rc != 0:
                raise BackupProviderError(f"Rclone upload thất bại: {(err_txt or out_txt).strip()}")
            if is_bench:
                info = self._parse_rclone_bench_stderr(err_txt)
                self._last_rate_limited = bool(getattr(self, "_last_rate_limited", False) or info["rate_limited"])
                self._last_shared_client_id = bool(getattr(self, "_last_shared_client_id", False) or info["shared_client"])
                if info["transfer_mbps"] > 0:
                    self._last_raw_upload_mbps = round(info["transfer_mbps"], 2)
                    if not info["rate_limited"] and file_size > 0:
                        self._last_upload_sec = max(0.01, (file_size / (1024 * 1024)) / info["transfer_mbps"])
            return {"file_id": rel_path, "name": remote_name, "size": file_size}
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def download_file(self, remote_file_id: str, local_path: str, **kwargs) -> bool:
        if not remote_file_id:
            raise BackupProviderError("Thiếu đường dẫn tệp từ xa để tải về!")
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        cgroup_cfg = kwargs.get("cgroup_cfg")
        bwlimit = _normalize_bwlimit(kwargs.get("bwlimit") or self.config.get("bwlimit") or (cgroup_cfg or {}).get("rclone_bwlimit") or "")
        is_bench = bool(kwargs.get("benchmark"))
        cb = kwargs.get("progress_cb")
        tmp_dir = tempfile.mkdtemp(prefix="pp_rcdl_")
        try:
            conf_path, base_target = self._build_remote_spec(tmp_dir)
            rel = remote_file_id.lstrip("/")
            remote_full = f"{base_target}/{rel}" if not base_target.endswith(":") else f"{base_target}{rel}"
            cmd = [self.rclone_bin, "--config", conf_path, "copyto", remote_full, local_path]
            if is_bench:
                cmd.extend(["-vv", "--stats", "1s" if callable(cb) else "100h"])
            if bwlimit:
                cmd.append(f"--bwlimit={bwlimit}")
            if cgroup_cfg:
                cmd = build_cgroup_cmd(cmd, cgroup_cfg)
            rc_env = {**os.environ, "RCLONE_ASK_PASSWORD": "false"}
            rc, out_txt, err_txt = self._run_rclone_bench_cmd(cmd, rc_env, progress_cb=cb if is_bench else None)
            if rc != 0:
                raise BackupProviderError(f"Rclone download thất bại: {(err_txt or out_txt).strip()}")
            if is_bench:
                info = self._parse_rclone_bench_stderr(err_txt)
                self._last_rate_limited = bool(getattr(self, "_last_rate_limited", False) or info["rate_limited"])
                self._last_shared_client_id = bool(getattr(self, "_last_shared_client_id", False) or info["shared_client"])
                if info["transfer_mbps"] > 0:
                    self._last_raw_download_mbps = round(info["transfer_mbps"], 2)
                    if not info["rate_limited"] and os.path.exists(local_path) and os.path.getsize(local_path) > 0:
                        self._last_download_sec = max(0.01, (os.path.getsize(local_path) / (1024 * 1024)) / info["transfer_mbps"])
            return True
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def delete_file(self, remote_file_id: str) -> bool:
        if not remote_file_id:
            return True
        tmp_dir = tempfile.mkdtemp(prefix="pp_rcdel_")
        try:
            conf_path, base_target = self._build_remote_spec(tmp_dir)
            rel = remote_file_id.lstrip("/")
            remote_full = f"{base_target}/{rel}" if not base_target.endswith(":") else f"{base_target}{rel}"
            r = subprocess.run(
                [self.rclone_bin, "--config", conf_path, "deletefile", remote_full],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60
            )
            # Xóa kèm .meta.json nếu có
            subprocess.run(
                [self.rclone_bin, "--config", conf_path, "deletefile", remote_full + ".meta.json"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30
            )
            return r.returncode == 0
        except Exception:
            return False
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def list_meta_files(self, prefix: str = "") -> List[Dict[str, Any]]:
        tmp_dir = tempfile.mkdtemp(prefix="pp_rcls_")
        try:
            conf_path, base_target = self._build_remote_spec(tmp_dir)
            r = subprocess.run(
                [self.rclone_bin, "--config", conf_path, "lsf", "-R", "--files-only", "--include", "*.meta.json", base_target],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=180
            )
            if r.returncode != 0:
                raise BackupProviderError(f"Không thể quét tệp trên remote: {(r.stderr or r.stdout).strip()}")
            out: List[Dict[str, Any]] = []
            for line in (r.stdout or "").splitlines():
                rel = line.strip()
                if rel and rel.endswith(".meta.json"):
                    out.append({"file_id": rel, "name": os.path.basename(rel), "size": 0})
            return out
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _remote_join(self, base_target: str, rel: str) -> str:
        clean_rel = (rel or "").strip("/")
        if not clean_rel:
            return base_target
        return f"{base_target}/{clean_rel}" if not base_target.endswith(":") else f"{base_target}{clean_rel}"

    def upload_directory(self, local_dir: str, remote_rel_dir: str, exclude_patterns: Optional[List[str]] = None, **kwargs) -> Dict[str, Any]:
        if not os.path.isdir(local_dir):
            raise BackupProviderError(f"Không tìm thấy thư mục cục bộ: {local_dir}")
        cgroup_cfg = kwargs.get("cgroup_cfg")
        bwlimit = _normalize_bwlimit(kwargs.get("bwlimit") or self.config.get("bwlimit") or (cgroup_cfg or {}).get("rclone_bwlimit") or "")
        retries = int(kwargs.get("retries") or (cgroup_cfg or {}).get("rclone_retries") or 3)
        tmp_dir = tempfile.mkdtemp(prefix="pp_rcupdir_")
        try:
            conf_path, base_target = self._build_remote_spec(tmp_dir)
            remote_full = self._remote_join(base_target, remote_rel_dir)
            cmd = [self.rclone_bin, "--config", conf_path, "copy", local_dir, remote_full, "--transfers=8", f"--retries={retries}"]
            if self.storage_type == "gdrive":
                cmd.extend(["--drive-chunk-size", "32M"])
            if bwlimit:
                cmd.append(f"--bwlimit={bwlimit}")
            if exclude_patterns:
                excl_file = os.path.join(tmp_dir, "exclude.txt")
                lines = [str(p).strip() for p in exclude_patterns if str(p).strip()]
                if lines:
                    with open(excl_file, "w", encoding="utf-8") as ef:
                        ef.write("\n".join(lines) + "\n")
                    cmd.extend(["--exclude-from", excl_file])
            if cgroup_cfg:
                cmd = build_cgroup_cmd(cmd, cgroup_cfg)
            r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=7200)
            if r.returncode != 0:
                raise BackupProviderError(f"Rclone upload thư mục thất bại: {(r.stderr or r.stdout).strip()}")
            return {"file_id": remote_rel_dir.strip("/"), "size": 0}
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def download_directory(self, remote_rel_dir: str, local_dir: str, selected_paths: Optional[List[str]] = None, **kwargs) -> bool:
        os.makedirs(local_dir, exist_ok=True)
        cgroup_cfg = kwargs.get("cgroup_cfg")
        bwlimit = _normalize_bwlimit(kwargs.get("bwlimit") or self.config.get("bwlimit") or (cgroup_cfg or {}).get("rclone_bwlimit") or "")
        tmp_dir = tempfile.mkdtemp(prefix="pp_rcdldir_")
        try:
            conf_path, base_target = self._build_remote_spec(tmp_dir)
            if selected_paths:
                for sp in selected_paths:
                    sp_clean = str(sp).strip().lstrip("/").lstrip("./")
                    if not sp_clean or ".." in sp_clean:
                        continue
                    rem_item = self._remote_join(base_target, f"{remote_rel_dir.strip('/')}/{sp_clean}")
                    loc_item = os.path.join(local_dir, sp_clean)
                    os.makedirs(os.path.dirname(loc_item), exist_ok=True)
                    cmd = [self.rclone_bin, "--config", conf_path, "copy", rem_item, loc_item, "--transfers=8"]
                    if bwlimit:
                        cmd.append(f"--bwlimit={bwlimit}")
                    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=7200)
                    if r.returncode != 0:
                        subprocess.run([self.rclone_bin, "--config", conf_path, "copyto", rem_item, loc_item], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=3600)
            else:
                remote_full = self._remote_join(base_target, remote_rel_dir)
                cmd = [self.rclone_bin, "--config", conf_path, "copy", remote_full, local_dir, "--transfers=8"]
                if bwlimit:
                    cmd.append(f"--bwlimit={bwlimit}")
                if cgroup_cfg:
                    cmd = build_cgroup_cmd(cmd, cgroup_cfg)
                r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=7200)
                if r.returncode != 0:
                    raise BackupProviderError(f"Rclone tải thư mục thất bại: {(r.stderr or r.stdout).strip()}")
            return True
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def list_directory(self, remote_rel_dir: str, subpath: str = "") -> List[Dict[str, Any]]:
        clean_sub = (subpath or "").strip().lstrip("/").lstrip("./")
        if ".." in clean_sub:
            return []
        rel_target = f"{remote_rel_dir.strip('/')}/{clean_sub}" if clean_sub else remote_rel_dir.strip("/")
        tmp_dir = tempfile.mkdtemp(prefix="pp_rclsdir_")
        try:
            conf_path, base_target = self._build_remote_spec(tmp_dir)
            remote_full = self._remote_join(base_target, rel_target)
            r = subprocess.run(
                [self.rclone_bin, "--config", conf_path, "lsjson", remote_full],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60
            )
            if r.returncode != 0:
                return []
            raw_items = json.loads(r.stdout or "[]")
            entries: List[Dict[str, Any]] = []
            for it in raw_items:
                nm = it.get("Name") or ""
                if not nm:
                    continue
                is_d = bool(it.get("IsDir"))
                rel_p = f"{clean_sub}/{nm}" if clean_sub else nm
                entries.append({
                    "name": nm,
                    "path": rel_p,
                    "is_dir": is_d,
                    "size_bytes": 0 if is_d else int(it.get("Size") or 0),
                })
            entries.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
            return entries
        except Exception:
            return []
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def delete_directory(self, remote_rel_dir: str) -> bool:
        if not remote_rel_dir:
            return True
        tmp_dir = tempfile.mkdtemp(prefix="pp_rcpurge_")
        try:
            conf_path, base_target = self._build_remote_spec(tmp_dir)
            remote_full = self._remote_join(base_target, remote_rel_dir)
            r = subprocess.run(
                [self.rclone_bin, "--config", conf_path, "purge", remote_full],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120
            )
            return r.returncode == 0
        except Exception:
            return False
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def read_remote_text(self, remote_ref: str) -> str:
        tmp_dir = tempfile.mkdtemp(prefix="pp_rccat_")
        try:
            conf_path, base_target = self._build_remote_spec(tmp_dir)
            rel = remote_ref.lstrip("/")
            remote_full = f"{base_target}/{rel}" if not base_target.endswith(":") else f"{base_target}{rel}"
            r = subprocess.run(
                [self.rclone_bin, "--config", conf_path, "cat", remote_full],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60
            )
            if r.returncode != 0:
                raise BackupProviderError(f"Không đọc được {remote_ref}: {r.stderr.strip()}")
            return r.stdout
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


class RsyncSSHProvider(BaseBackupProvider):
    """
    Rsync over SSH Provider: phục vụ transfer dữ liệu trực tiếp giữa 2 server.
    Hỗ trợ xác thực bằng SSH Private Key hoặc Password (qua SSH_ASKPASS_REQUIRE=force),
    tự động kiểm tra và cài đặt `rsync` trên server đích qua SSH nếu chưa có.
    """
    provider_type = "rsync_ssh"

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        self._remote_rsync_verified = False
        self._remote_rsync_info: Dict[str, Any] = {}

    def _conn_params(self) -> Tuple[str, int, str, str, str]:
        c = self.config
        host = (c.get("host") or c.get("sftp_host") or "").strip()
        if not host:
            raise BackupProviderError("Thiếu Host/IP máy chủ Rsync/SSH!")
        port = int(c.get("port") or c.get("sftp_port") or 22)
        user = (c.get("user") or c.get("sftp_user") or "root").strip()
        password = c.get("password") or c.get("sftp_pass") or ""
        private_key = (c.get("private_key") or "").strip()
        return host, port, user, password, private_key

    def _remote_root(self) -> str:
        c = self.config
        bp = (c.get("base_path") or c.get("sftp_path") or "/backup/presspanel").strip()
        if not bp:
            return "/backup/presspanel"
        if bp == "/":
            return "/"
        return bp.rstrip("/")

    def _join_remote(self, *parts: str) -> str:
        root = self._remote_root()
        cleaned = [str(p).strip("/") for p in parts if p and str(p).strip("/")]
        if not cleaned:
            return root
        if root == "/":
            return "/" + "/".join(cleaned)
        return root + "/" + "/".join(cleaned)

    def _prepare_ssh_env(self) -> Tuple[str, List[str], List[str]]:
        _, port, _, password, private_key = self._conn_params()
        tmp_dir = tempfile.mkdtemp(prefix="pp_rsync_ssh_")
        os.chmod(tmp_dir, 0o700)
        ssh_opts = [
            "ssh",
            "-p", str(port),
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "ConnectTimeout=15",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3",
            "-o", "NumberOfPasswordPrompts=1",
        ]
        env_prefix: List[str] = []
        if private_key:
            key_path = os.path.join(tmp_dir, "id_key")
            with open(key_path, "w", encoding="utf-8") as kf:
                kf.write(private_key.replace("\r\n", "\n").rstrip("\n") + "\n")
            os.chmod(key_path, 0o600)
            ssh_opts.extend(["-i", key_path, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes"])
        elif password:
            pw_path = os.path.join(tmp_dir, "pw")
            with open(pw_path, "w", encoding="utf-8") as pf:
                pf.write(password)
            os.chmod(pw_path, 0o600)
            askpass_path = os.path.join(tmp_dir, "askpass.sh")
            with open(askpass_path, "w", encoding="utf-8") as af:
                af.write(f"#!/bin/sh\ncat {shlex.quote(pw_path)}\n")
            os.chmod(askpass_path, 0o700)
            ssh_opts.extend([
                "-o", "PubkeyAuthentication=no",
                "-o", "PreferredAuthentications=password,keyboard-interactive",
            ])
            env_prefix = ["env", f"SSH_ASKPASS={askpass_path}", "SSH_ASKPASS_REQUIRE=force", "DISPLAY=:0"]
        else:
            ssh_opts.extend(["-o", "BatchMode=yes"])
        return tmp_dir, ssh_opts, env_prefix

    def _run_ssh(self, remote_cmd: str, timeout: int = 120) -> subprocess.CompletedProcess:
        host, _, user, _, _ = self._conn_params()
        tmp_dir, ssh_opts, env_prefix = self._prepare_ssh_env()
        try:
            cmd = env_prefix + ssh_opts + [f"{user}@{host}", remote_cmd]
            return subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
                timeout=timeout,
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _ensure_local_rsync(self) -> None:
        if shutil.which("rsync"):
            return
        if shutil.which("apt-get"):
            subprocess.run(
                ["sudo", "sh", "-c", "apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq rsync"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180, check=False,
            )
        elif shutil.which("dnf"):
            subprocess.run(["sudo", "dnf", "install", "-y", "-q", "rsync"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180, check=False)
        elif shutil.which("yum"):
            subprocess.run(["sudo", "yum", "install", "-y", "-q", "rsync"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180, check=False)
        if not shutil.which("rsync"):
            raise BackupProviderError("Chưa cài đặt rsync trên máy chủ nguồn!")

    def ensure_remote_rsync(self, force: bool = False) -> Dict[str, Any]:
        if self._remote_rsync_verified and not force:
            return self._remote_rsync_info
        host, _, _, _, _ = self._conn_params()
        script = (
            "if command -v rsync >/dev/null 2>&1; then "
            "echo \"RSYNC_OK:$(rsync --version 2>/dev/null | head -n 1)\"; "
            "else "
            "SUDO=\"\"; "
            "if [ \"$(id -u)\" -ne 0 ] && command -v sudo >/dev/null 2>&1; then SUDO=\"sudo\"; fi; "
            "if command -v apt-get >/dev/null 2>&1; then "
            "$SUDO apt-get update -qq && $SUDO DEBIAN_FRONTEND=noninteractive apt-get install -y -qq rsync; "
            "elif command -v dnf >/dev/null 2>&1; then "
            "$SUDO dnf install -y -q rsync; "
            "elif command -v yum >/dev/null 2>&1; then "
            "$SUDO yum install -y -q rsync; "
            "elif command -v apk >/dev/null 2>&1; then "
            "$SUDO apk add --no-cache rsync; "
            "elif command -v pacman >/dev/null 2>&1; then "
            "$SUDO pacman -Sy --noconfirm rsync; "
            "else echo 'RSYNC_NO_PKG_MGR' >&2; exit 127; fi; "
            "if command -v rsync >/dev/null 2>&1; then "
            "echo \"RSYNC_INSTALLED:$(rsync --version 2>/dev/null | head -n 1)\"; "
            "else echo 'RSYNC_INSTALL_FAILED' >&2; exit 1; fi; "
            "fi"
        )
        r = self._run_ssh(script, timeout=240)
        if r.returncode != 0:
            err = (r.stderr or r.stdout or "").strip()[:400]
            raise BackupProviderError(f"Không thể kết nối SSH hoặc tự cài đặt rsync trên {host}: {err}")
        out = (r.stdout or "").strip()
        installed_now = "RSYNC_INSTALLED:" in out
        ver = ""
        for line in out.splitlines():
            if line.startswith("RSYNC_INSTALLED:"):
                ver = line.split("RSYNC_INSTALLED:", 1)[1].strip()
                break
            if line.startswith("RSYNC_OK:"):
                ver = line.split("RSYNC_OK:", 1)[1].strip()
                break
        self._remote_rsync_verified = True
        self._remote_rsync_info = {"installed_now": installed_now, "version": ver, "host": host}
        return self._remote_rsync_info

    def _run_rsync(
        self,
        src: str,
        dst: str,
        extra_args: Optional[List[str]] = None,
        cgroup_cfg: Optional[Dict[str, Any]] = None,
        bwlimit_override: str = "",
        timeout: int = 7200,
    ) -> subprocess.CompletedProcess:
        tmp_dir, ssh_opts, env_prefix = self._prepare_ssh_env()
        try:
            bwlimit = _normalize_bwlimit((cgroup_cfg or {}).get("rclone_bwlimit") or bwlimit_override or "")
            rsync_cmd = ["rsync", "-a", "-s", "--partial", "-e", shlex.join(ssh_opts)]
            if bwlimit:
                rsync_cmd.append(f"--bwlimit={bwlimit}")
            if extra_args:
                rsync_cmd.extend(extra_args)
            rsync_cmd.extend([src, dst])
            cmd = ["sudo"] + env_prefix + rsync_cmd
            if cgroup_cfg:
                cmd = build_cgroup_cmd(cmd, cgroup_cfg)
            return subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
                timeout=timeout,
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def get_storage_quota(self) -> Dict[str, Any]:
        root = self._remote_root()
        r = self._run_ssh(f"df -PB1 {shlex.quote(root)} | tail -n 1", timeout=20)
        if r.returncode == 0 and r.stdout.strip():
            parts = r.stdout.strip().split()
            if len(parts) >= 4 and parts[1].isdigit() and parts[2].isdigit() and parts[3].isdigit():
                total_b = int(parts[1])
                used_b = int(parts[2])
                avail_b = int(parts[3])
                return {
                    "quota_used_gb": round(used_b / (1024 ** 3), 2),
                    "quota_limit_gb": round(total_b / (1024 ** 3), 2),
                    "quota_free_gb": round(avail_b / (1024 ** 3), 2),
                    "quota_supported": True,
                }
        return {"quota_used_gb": 0.0, "quota_limit_gb": 0.0, "quota_free_gb": 0.0, "quota_supported": False}

    def test_connection(self) -> Dict[str, Any]:
        self._ensure_local_rsync()
        rs_info = self.ensure_remote_rsync(force=True)
        root = self._remote_root()
        r = self._run_ssh(f"mkdir -p {shlex.quote(root)} && test -w {shlex.quote(root)}", timeout=30)
        if r.returncode != 0:
            err = (r.stderr or r.stdout or "Không có quyền ghi thư mục đích").strip()[:300]
            raise BackupProviderError(f"Thư mục đích {root} không thể ghi: {err}")
        quota_info = {"quota_used_gb": 0.0, "quota_limit_gb": 0.0, "quota_free_gb": 0.0}
        try:
            q_res = self.get_storage_quota()
            if q_res.get("quota_supported"):
                quota_info = {
                    "quota_used_gb": q_res.get("quota_used_gb", 0.0),
                    "quota_limit_gb": q_res.get("quota_limit_gb", 0.0),
                    "quota_free_gb": q_res.get("quota_free_gb", 0.0),
                }
        except Exception:
            pass
        host, port, user, _, _ = self._conn_params()
        status_note = "đã tự động cài đặt rsync" if rs_info.get("installed_now") else "đã có sẵn rsync"
        return {
            "status": "ok",
            **quota_info,
            "message": f"Kết nối Rsync/SSH thành công ({user}@{host}:{port}:{root}) — {status_note}!",
            "rsync_info": rs_info,
        }

    def upload_file(self, local_path: str, remote_name: str, subfolder: str = "", **kwargs) -> Dict[str, Any]:
        if not os.path.exists(local_path):
            raise BackupProviderError(f"Không tìm thấy tệp cục bộ: {local_path}")
        self._ensure_local_rsync()
        self.ensure_remote_rsync()
        host, _, user, _, _ = self._conn_params()
        remote_dir = self._join_remote(subfolder)
        remote_full = self._join_remote(subfolder, remote_name)
        mk = self._run_ssh(f"mkdir -p {shlex.quote(remote_dir)}", timeout=30)
        if mk.returncode != 0:
            raise BackupProviderError(f"Không tạo được thư mục đích {remote_dir}: {(mk.stderr or mk.stdout).strip()[:300]}")
        cb = kwargs.get("progress_cb")
        if callable(cb):
            try:
                cb(0.1)
            except Exception:
                pass
        r = self._run_rsync(
            local_path,
            f"{user}@{host}:{remote_full}",
            cgroup_cfg=kwargs.get("cgroup_cfg"),
            bwlimit_override=kwargs.get("bwlimit") or "",
        )
        if r.returncode != 0:
            raise BackupProviderError(f"Rsync/SSH upload thất bại: {(r.stderr or r.stdout).strip()[:400]}")
        if callable(cb):
            try:
                cb(1.0)
            except Exception:
                pass
        rel_id = f"{subfolder.strip('/')}/{remote_name}" if subfolder and subfolder.strip("/") else remote_name
        return {
            "file_id": rel_id,
            "name": remote_name,
            "size": os.path.getsize(local_path),
        }

    def upload_directory(self, local_dir: str, remote_rel_dir: str, exclude_patterns: Optional[List[str]] = None, **kwargs) -> Dict[str, Any]:
        if not os.path.isdir(local_dir):
            raise BackupProviderError(f"Không tìm thấy thư mục cục bộ: {local_dir}")
        self._ensure_local_rsync()
        self.ensure_remote_rsync()
        host, _, user, _, _ = self._conn_params()
        remote_dir = self._join_remote(remote_rel_dir)
        mk = self._run_ssh(f"mkdir -p {shlex.quote(remote_dir)}", timeout=30)
        if mk.returncode != 0:
            raise BackupProviderError(f"Không tạo được thư mục đích {remote_dir}: {(mk.stderr or mk.stdout).strip()[:300]}")
        extra_args = ["--stats"]
        for pat in (exclude_patterns or []):
            p_clean = str(pat).strip()
            if p_clean:
                extra_args.append(f"--exclude={p_clean}")
        r = self._run_rsync(
            local_dir.rstrip("/") + "/",
            f"{user}@{host}:{remote_dir.rstrip('/')}/",
            extra_args=extra_args,
            cgroup_cfg=kwargs.get("cgroup_cfg"),
            bwlimit_override=kwargs.get("bwlimit") or "",
        )
        if r.returncode not in (0, 23, 24):
            raise BackupProviderError(f"Rsync/SSH đồng bộ thư mục thất bại: {(r.stderr or r.stdout).strip()[:400]}")
        total_bytes = 0
        m = re.search(r"Total file size:\s*([\d,]+)\s*bytes", r.stdout or "")
        if m:
            try:
                total_bytes = int(m.group(1).replace(",", ""))
            except Exception:
                total_bytes = 0
        return {
            "file_id": remote_rel_dir.strip("/"),
            "bytes_transferred": total_bytes,
        }

    def download_file(self, remote_file_id: str, local_path: str, **kwargs) -> bool:
        self._ensure_local_rsync()
        self.ensure_remote_rsync()
        host, _, user, _, _ = self._conn_params()
        os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
        remote_full = self._join_remote(remote_file_id)
        cb = kwargs.get("progress_cb")
        if callable(cb):
            try:
                cb(0.1)
            except Exception:
                pass
        r = self._run_rsync(
            f"{user}@{host}:{remote_full}",
            local_path,
            cgroup_cfg=kwargs.get("cgroup_cfg"),
            bwlimit_override=kwargs.get("bwlimit") or "",
        )
        if r.returncode != 0:
            raise BackupProviderError(f"Rsync/SSH tải tệp thất bại: {(r.stderr or r.stdout).strip()[:400]}")
        if callable(cb):
            try:
                cb(1.0)
            except Exception:
                pass
        return os.path.exists(local_path)

    def download_directory(self, remote_rel_dir: str, local_dir: str, selected_paths: Optional[List[str]] = None, **kwargs) -> bool:
        self._ensure_local_rsync()
        self.ensure_remote_rsync()
        host, _, user, _, _ = self._conn_params()
        os.makedirs(local_dir, exist_ok=True)
        remote_dir = self._join_remote(remote_rel_dir)
        r = self._run_rsync(
            f"{user}@{host}:{remote_dir.rstrip('/')}/",
            local_dir.rstrip("/") + "/",
            cgroup_cfg=kwargs.get("cgroup_cfg"),
            bwlimit_override=kwargs.get("bwlimit") or "",
        )
        if r.returncode not in (0, 23, 24):
            raise BackupProviderError(f"Rsync/SSH tải thư mục thất bại: {(r.stderr or r.stdout).strip()[:400]}")
        return True

    def list_directory(self, remote_rel_dir: str, subpath: str = "") -> List[Dict[str, Any]]:
        target = self._join_remote(remote_rel_dir, subpath) if subpath else self._join_remote(remote_rel_dir)
        r = self._run_ssh(
            f"if [ -d {shlex.quote(target)} ]; then find {shlex.quote(target)} -mindepth 1 -maxdepth 1 -printf '%y\\t%s\\t%f\\n' 2>/dev/null; fi",
            timeout=30,
        )
        if r.returncode != 0:
            return []
        items: List[Dict[str, Any]] = []
        for line in (r.stdout or "").splitlines():
            parts = line.split("\t", 2)
            if len(parts) != 3:
                continue
            ftype, sz, name = parts
            if not name or name in (".", ".."):
                continue
            items.append({
                "name": name,
                "is_dir": (ftype == "d"),
                "size_bytes": int(sz) if sz.isdigit() else 0,
            })
        return items

    def delete_file(self, remote_file_id: str) -> bool:
        rel = str(remote_file_id or "").strip("/")
        if not rel:
            return False
        full_p = self._join_remote(rel)
        r = self._run_ssh(f"rm -f {shlex.quote(full_p)} {shlex.quote(full_p + '.meta.json')}", timeout=30)
        return r.returncode == 0

    def delete_directory(self, remote_rel_dir: str) -> bool:
        rel = str(remote_rel_dir or "").strip("/")
        if not rel:
            return False
        full_p = self._join_remote(rel)
        root = self._remote_root()
        if not full_p or full_p == "/" or full_p == root:
            return False
        r = self._run_ssh(f"rm -rf {shlex.quote(full_p)}", timeout=60)
        return r.returncode == 0

    def list_meta_files(self, prefix: str = "") -> List[Dict[str, Any]]:
        base = self._join_remote(prefix) if prefix else self._remote_root()
        r = self._run_ssh(
            f"if [ -d {shlex.quote(base)} ]; then find {shlex.quote(base)} -type f -name '*.meta.json' -printf '%s\\t%P\\n' 2>/dev/null; fi",
            timeout=60,
        )
        if r.returncode != 0:
            return []
        res: List[Dict[str, Any]] = []
        pfx = prefix.strip("/")
        for line in (r.stdout or "").splitlines():
            parts = line.split("\t", 1)
            if len(parts) != 2:
                continue
            sz, rel = parts
            rel = rel.strip("/")
            if not rel:
                continue
            full_rel = f"{pfx}/{rel}" if pfx else rel
            res.append({
                "path": full_rel,
                "name": os.path.basename(full_rel),
                "size": int(sz) if sz.isdigit() else 0,
            })
        return res

    def read_remote_text(self, remote_ref: str) -> str:
        full_p = self._join_remote(remote_ref)
        r = self._run_ssh(f"cat {shlex.quote(full_p)}", timeout=30)
        if r.returncode != 0:
            raise BackupProviderError(f"Không đọc được {remote_ref}: {(r.stderr or r.stdout).strip()[:300]}")
        return r.stdout


RCLONE_SUPPORTED_TYPES = {
    "s3", "r2", "wasabi", "minio", "b2",
    "ftp", "ftps", "sftp", "ssh",
    "onedrive", "dropbox", "webdav",
}


def get_provider(storage_type: str, config: Dict[str, Any]) -> BaseBackupProvider:
    st = (storage_type or "").lower().strip()
    if st == "local":
        return LocalProvider(config)
    if st in ("rsync_ssh", "rsync"):
        return RsyncSSHProvider(config)
    if st == "gdrive":
        # Tương thích ngược 100%: dùng GoogleDriveProvider sẵn có (không cần rclone),
        # chuyển sang RcloneProvider nếu auth_mode == 'rclone' hoặc chỉ có rclone_token_json
        if (config.get("auth_mode") or "").strip().lower() == "rclone" or (
            config.get("rclone_token_json") and not config.get("refresh_token")
        ):
            return RcloneProvider("gdrive", config)
        return GoogleDriveProvider(config)
    if st in RCLONE_SUPPORTED_TYPES:
        return RcloneProvider(st, config)
    raise BackupProviderError(f"Destination '{st}' chưa được hỗ trợ.")


def encrypt_destinations_json(data: Dict[str, Any], passphrase: str = "") -> Dict[str, Any]:
    """Xuất danh sách Destination sang JSON; nếu có passphrase sẽ mã hóa AES-256-CBC (PBKDF2) bằng openssl."""
    if not passphrase:
        return {"format": "presspanel_destinations_v1", "encrypted": False, "data": data}
    plain = json.dumps(data, ensure_ascii=False).encode("utf-8")
    pw_file = None
    try:
        with tempfile.NamedTemporaryFile("w", delete=False, suffix=".pw", encoding="utf-8") as pf:
            pf.write(passphrase)
            pw_file = pf.name
        os.chmod(pw_file, 0o600)
        proc = subprocess.run(
            ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "100000", "-salt", "-base64", "-pass", f"file:{pw_file}"],
            input=plain, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15
        )
        if proc.returncode != 0:
            raise BackupProviderError(f"Không thể mã hóa JSON: {proc.stderr.decode(errors='ignore')}")
        return {
            "format": "presspanel_destinations_v1",
            "encrypted": True,
            "cipher": "aes-256-cbc-pbkdf2",
            "payload": proc.stdout.decode("utf-8").strip(),
        }
    finally:
        if pw_file and os.path.exists(pw_file):
            try:
                os.remove(pw_file)
            except Exception:
                pass


def decrypt_destinations_json(payload: Dict[str, Any], passphrase: str = "") -> Dict[str, Any]:
    """Giải mã file JSON Destination đã xuất từ PressPanel (hỗ trợ cả plain JSON và AES-256-CBC)."""
    if not isinstance(payload, dict):
        raise BackupProviderError("Định dạng file JSON không hợp lệ!")
    if not payload.get("encrypted"):
        if "data" in payload and isinstance(payload["data"], dict):
            return payload["data"]
        if "destinations" in payload:
            return payload
        raise BackupProviderError("File JSON không chứa dữ liệu destinations hợp lệ!")

    if not passphrase:
        raise BackupProviderError("File JSON này đã được mã hóa. Vui lòng nhập mật khẩu để giải mã!")
    cipher_b64 = str(payload.get("payload") or "").strip()
    if not cipher_b64:
        raise BackupProviderError("Payload mã hóa trống!")
    pw_file = None
    try:
        with tempfile.NamedTemporaryFile("w", delete=False, suffix=".pw", encoding="utf-8") as pf:
            pf.write(passphrase)
            pw_file = pf.name
        os.chmod(pw_file, 0o600)
        proc = subprocess.run(
            ["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "100000", "-base64", "-pass", f"file:{pw_file}"],
            input=(cipher_b64 + "\n").encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15
        )
        if proc.returncode != 0:
            raise BackupProviderError("Sai mật khẩu giải mã hoặc dữ liệu bị hỏng!")
        return json.loads(proc.stdout.decode("utf-8"))
    except BackupProviderError:
        raise
    except Exception as e:
        raise BackupProviderError(f"Lỗi giải mã JSON: {e}")
    finally:
        if pw_file and os.path.exists(pw_file):
            try:
                os.remove(pw_file)
            except Exception:
                pass

