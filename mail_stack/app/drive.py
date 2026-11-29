"""Read-only Google Drive access, limited to one work folder.

Uses a Google service account. Share ONLY the work folder with the service
account's email (as Viewer); it cannot see anything else in the Drive. As a
second check, every file is verified to sit inside the configured folder
before it can be attached.
"""

from __future__ import annotations

from dataclasses import dataclass

FOLDER_MIME = "application/vnd.google-apps.folder"
EXPORTS = {
    "application/vnd.google-apps.document": ("application/pdf", ".pdf"),
    "application/vnd.google-apps.spreadsheet": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xlsx",
    ),
    "application/vnd.google-apps.presentation": ("application/pdf", ".pdf"),
    "application/vnd.google-apps.drawing": ("application/pdf", ".pdf"),
}
_FIELDS = "id, name, mimeType, size, parents, modifiedTime, trashed"


@dataclass
class DriveFile:
    id: str
    name: str
    mime_type: str
    data: bytes


class Drive:
    def __init__(self, service, root_folder_id: str):
        self.svc = service
        self.root = root_folder_id

    @classmethod
    def from_service_account(cls, key_file: str, root_folder_id: str) -> Drive:
        from google.oauth2 import service_account
        from googleapiclient.discovery import build

        creds = service_account.Credentials.from_service_account_file(
            key_file, scopes=["https://www.googleapis.com/auth/drive.readonly"]
        )
        return cls(build("drive", "v3", credentials=creds, cache_discovery=False), root_folder_id)

    def _get(self, file_id: str) -> dict:
        return self.svc.files().get(
            fileId=file_id, fields=_FIELDS, supportsAllDrives=True
        ).execute()

    def is_inside_root(self, meta: dict, max_depth: int = 20) -> bool:
        parents = list(meta.get("parents") or [])
        seen: set[str] = set()
        for _ in range(max_depth):
            if not parents:
                return False
            if self.root in parents:
                return True
            nxt: list[str] = []
            for pid in parents:
                if pid in seen:
                    continue
                seen.add(pid)
                try:
                    nxt += self._get(pid).get("parents") or []
                except Exception:
                    continue
            parents = nxt
        return False

    def list_files(self, name_contains: str | None = None, limit: int = 100) -> list[dict]:
        """Breadth-first listing of the work folder and its subfolders."""
        out: list[dict] = []
        queue = [(self.root, "")]
        while queue and len(out) < limit:
            folder_id, path = queue.pop(0)
            token = None
            while True:
                resp = self.svc.files().list(
                    q=f"'{folder_id}' in parents and trashed = false",
                    fields=f"nextPageToken, files({_FIELDS})",
                    pageSize=200,
                    pageToken=token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                ).execute()
                for f in resp.get("files", []):
                    full = f"{path}/{f['name']}" if path else f["name"]
                    if f["mimeType"] == FOLDER_MIME:
                        queue.append((f["id"], full))
                        continue
                    if name_contains and name_contains.lower() not in f["name"].lower():
                        continue
                    out.append(
                        {
                            "id": f["id"],
                            "path": full,
                            "mime_type": f["mimeType"],
                            "size_kb": round(int(f.get("size", 0)) / 1024, 1) if f.get("size") else None,
                            "modified": f.get("modifiedTime"),
                        }
                    )
                token = resp.get("nextPageToken")
                if not token:
                    break
        return out[:limit]

    def download(self, file_id: str) -> DriveFile:
        meta = self._get(file_id)
        if meta.get("trashed"):
            raise PermissionError(f"{meta.get('name')} is in the Drive bin")
        if meta["mimeType"] == FOLDER_MIME:
            raise ValueError(f"{meta.get('name')} is a folder, not a file")
        if not self.is_inside_root(meta):
            raise PermissionError(f"{meta.get('name')} is not inside the work folder")
        name, mime = meta["name"], meta["mimeType"]
        if mime in EXPORTS:
            export_mime, ext = EXPORTS[mime]
            data = self.svc.files().export(fileId=file_id, mimeType=export_mime).execute()
            if not name.lower().endswith(ext):
                name += ext
            mime = export_mime
        elif mime.startswith("application/vnd.google-apps"):
            raise ValueError(f"{name}: this Google file type can't be attached")
        else:
            data = self.svc.files().get_media(fileId=file_id, supportsAllDrives=True).execute()
        return DriveFile(id=file_id, name=name, mime_type=mime, data=data)
