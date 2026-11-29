"""
PressPanel: backup_providers.py - Kiến trúc Destination Provider mở rộng
Hiện hỗ trợ đầy đủ: Google Drive (OAuth2 Refresh Token & Service Account JSON, Resumable Upload/Download/Delete/Test).
Sẵn sàng mở rộng: S3 / Cloudflare R2, FTP, SFTP.
"""

import os
import json
import time
import base64
import logging
import tempfile
import subprocess
import urllib.request
import urllib.parse
import urllib.error
from typing import Dict, Any, Optional, Tuple

logger = logging.getLogger(__name__)


class BackupProviderError(Exception):
    pass


class BaseBackupProvider:
    """Base interface cho mọi Backup Destination."""
    provider_type: str = "base"

    def __init__(self, config: Dict[str, Any]):
        self.config = config or {}

    def test_connection(self) -> Dict[str, Any]:
        raise NotImplementedError

    def upload_file(self, local_path: str, remote_name: str, subfolder: str = "") -> Dict[str, Any]:
        raise NotImplementedError

    def download_file(self, remote_file_id: str, local_path: str) -> bool:
        raise NotImplementedError

    def delete_file(self, remote_file_id: str) -> bool:
        raise NotImplementedError


class GoogleDriveProvider(BaseBackupProvider):
    """
    Google Drive REST API v3 Provider (không cần thư viện Google SDK ngoài).
    Hỗ trợ 2 chế độ xác thực:
      1. auth_mode = 'oauth2': client_id, client_secret, refresh_token
      2. auth_mode = 'service_account': service_account_json (JSON string hoặc dict)
    """
    provider_type = "gdrive"
    TOKEN_URL = "https://oauth2.googleapis.com/token"
    DRIVE_API = "https://www.googleapis.com/drive/v3"
    UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"
    CHUNK_SIZE = 8 * 1024 * 1024  # 8 MB chunk cho resumable upload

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
        return self._find_or_create_folder("PressPanel_Backups")

    def test_connection(self) -> Dict[str, Any]:
        _, about, _ = self._http_json(
            f"{self.DRIVE_API}/about?fields=user(displayName,emailAddress),storageQuota(limit,usage)",
            headers=self._auth_headers(),
        )
        root_id = self._resolve_root_folder()
        user_info = about.get("user") or {}
        quota = about.get("storageQuota") or {}
        limit_b = int(quota.get("limit") or 0)
        usage_b = int(quota.get("usage") or 0)
        return {
            "status": "ok",
            "account_email": user_info.get("emailAddress") or "",
            "account_name": user_info.get("displayName") or "",
            "folder_id": root_id,
            "quota_used_gb": round(usage_b / (1024 ** 3), 2) if usage_b else 0,
            "quota_limit_gb": round(limit_b / (1024 ** 3), 2) if limit_b else 0,
            "message": f"Kết nối Google Drive thành công ({user_info.get('emailAddress') or 'Service Account'})!",
        }

    def upload_file(self, local_path: str, remote_name: str, subfolder: str = "") -> Dict[str, Any]:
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
        with open(local_path, "rb") as f:
            offset = 0
            while offset < file_size:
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

        return {
            "file_id": result_data.get("id", ""),
            "name": result_data.get("name", remote_name),
            "size": file_size,
        }

    def download_file(self, remote_file_id: str, local_path: str) -> bool:
        if not remote_file_id:
            raise BackupProviderError("Thiếu Google Drive file_id để tải về!")
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        url = f"{self.DRIVE_API}/files/{urllib.parse.quote(remote_file_id)}?alt=media&supportsAllDrives=true"
        req = urllib.request.Request(url, method="GET")
        for k, v in self._auth_headers().items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=600) as resp, open(local_path, "wb") as out:
                while True:
                    buf = resp.read(1024 * 1024)
                    if not buf:
                        break
                    out.write(buf)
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


def get_provider(storage_type: str, config: Dict[str, Any]) -> BaseBackupProvider:
    st = (storage_type or "").lower().strip()
    if st == "gdrive":
        return GoogleDriveProvider(config)
    raise BackupProviderError(f"Destination '{st}' chưa được hỗ trợ trong phiên bản hiện tại (hiện hỗ trợ: Google Drive).")
