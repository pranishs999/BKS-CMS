"""Supabase Storage backend for Django media files."""

import os
from urllib.parse import urljoin

import requests
from django.conf import settings
from django.core.files.storage import Storage
from django.utils.deconstruct import deconstructible


@deconstructible
class SupabaseStorage(Storage):
    """
    Django storage backend for Supabase Storage.

    Requires environment variables:
    - SUPABASE_URL: e.g., https://<project-ref>.supabase.co
    - SUPABASE_SERVICE_ROLE_KEY: Service role key with storage admin permissions
    - SUPABASE_STORAGE_BUCKET: Bucket name (default: "cms-media")

    The bucket must exist and be public (or use signed URLs for private access).
    """

    def __init__(
        self,
        supabase_url: str | None = None,
        service_role_key: str | None = None,
        bucket: str | None = None,
    ):
        self.supabase_url = (supabase_url or getattr(settings, "SUPABASE_URL", "")).rstrip("/")
        self.service_role_key = service_role_key or getattr(settings, "SUPABASE_SERVICE_ROLE_KEY", "")
        self.bucket = bucket or getattr(settings, "SUPABASE_STORAGE_BUCKET", "cms-media")
        self._headers = {
            "Authorization": f"Bearer {self.service_role_key}",
            "apikey": self.service_role_key,
        }
        self._base_upload_url = f"{self.supabase_url}/storage/v1/object/{self.bucket}/"
        self._base_public_url = f"{self.supabase_url}/storage/v1/object/public/{self.bucket}/"

    def _get_object_path(self, name: str) -> str:
        """Normalize the object path."""
        return name.lstrip("/")

    def _request(self, method: str, path: str, **kwargs) -> requests.Response:
        """Make authenticated request to Supabase Storage API."""
        url = urljoin(self._base_upload_url, path)
        response = requests.request(method, url, headers=self._headers, timeout=30, **kwargs)
        response.raise_for_status()
        return response

    def _save(self, name: str, content) -> str:
        """Save file to Supabase Storage."""
        path = self._get_object_path(name)

        # Read content
        content.open()
        try:
            file_data = content.read()
        finally:
            content.close()

        # Determine content type
        content_type = getattr(content, "content_type", None)
        if not content_type:
            import mimetypes

            content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"

        headers = {**self._headers, "Content-Type": content_type, "x-upsert": "true"}

        # Upload via Supabase Storage API
        url = urljoin(self._base_upload_url, path)
        response = requests.post(url, headers=headers, data=file_data, timeout=60)
        response.raise_for_status()

        return name

    def _open(self, name: str, mode: str = "rb"):
        """Open file from Supabase Storage (downloads to memory)."""
        path = self._get_object_path(name)
        url = urljoin(self._base_upload_url, path)

        response = requests.get(url, headers=self._headers, timeout=30, stream=True)
        if response.status_code == 404:
            raise FileNotFoundError(f"File not found in Supabase Storage: {name}")
        response.raise_for_status()

        from io import BytesIO

        return BytesIO(response.content)

    def delete(self, name: str) -> None:
        """Delete file from Supabase Storage."""
        path = self._get_object_path(name)
        url = urljoin(self._base_upload_url, path)
        response = requests.delete(url, headers=self._headers, timeout=30)
        # Supabase returns 200 even if file doesn't exist; 404 is not an error for delete
        if response.status_code not in (200, 404):
            response.raise_for_status()

    def exists(self, name: str) -> bool:
        """Check if file exists in Supabase Storage."""
        path = self._get_object_path(name)
        url = urljoin(self._base_upload_url, path)
        try:
            response = requests.head(url, headers=self._headers, timeout=10)
            return response.status_code == 200
        except requests.RequestException:
            return False

    def size(self, name: str) -> int:
        """Return file size in bytes."""
        path = self._get_object_path(name)
        url = urljoin(self._base_upload_url, path)
        response = requests.head(url, headers=self._headers, timeout=10)
        response.raise_for_status()
        return int(response.headers.get("Content-Length", 0))

    def url(self, name: str) -> str:
        """Return public URL for the file."""
        path = self._get_object_path(name)
        return urljoin(self._base_public_url, path)

    def get_available_name(self, name: str, max_length: int | None = None) -> str:
        """Return a filename that's free on the target storage system."""
        # Supabase Storage supports upsert, so we can use the same name
        return name

    def listdir(self, path: str) -> tuple[list[str], list[str]]:
        """List directory contents (files and subdirectories)."""
        # Supabase Storage uses flat namespace with prefixes
        prefix = path.rstrip("/") + "/" if path else ""
        url = f"{self.supabase_url}/storage/v1/object/list/{self.bucket}"
        payload = {"prefix": prefix}
        response = requests.post(url, headers=self._headers, json=payload, timeout=30)
        response.raise_for_status()

        files = []
        dirs = set()
        for item in response.json():
            name = item.get("name", "")
            if name.startswith(prefix):
                relative = name[len(prefix) :]
                if "/" in relative:
                    dirs.add(relative.split("/")[0])
                else:
                    files.append(relative)
        return sorted(dirs), sorted(files)