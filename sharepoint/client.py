"""Reads the Uploads folder, moves finished files to Processed and saves run reports to Reports."""
from dataclasses import dataclass
from datetime import datetime, timezone

from sharepoint.guard import GraphSession, SharePointRejected, quote_path

MAX_REPORT_BYTES = 4 * 1024 * 1024  # larger files would need an upload session


@dataclass
class RemoteFile:
    item_id: str
    name: str
    size: int
    modified: datetime | None
    etag: str
    web_url: str
    download_url: str
    is_file: bool


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def _remote_file(item: dict) -> RemoteFile:
    return RemoteFile(
        item_id=item.get("id", ""),
        name=item.get("name", ""),
        size=int(item.get("size") or 0),
        modified=_parse_time(item.get("lastModifiedDateTime")),
        etag=item.get("eTag", ""),
        web_url=item.get("webUrl", ""),
        download_url=item.get("@microsoft.graph.downloadUrl", ""),
        is_file="file" in item,
    )


class SharePointClient:
    def __init__(self, settings, session: GraphSession | None = None):
        self.settings = settings
        self.session = session or GraphSession(settings)
        self.site = self.session.site_path
        self._folder_ids: dict[str, str] = {}

    def check(self) -> str:
        """One read request, used by the connection check. Returns a short description."""
        data = self.session.request("GET", f"{self.site}/drive").data
        return f"Connected to the library '{data.get('name', 'Documents')}' on the site."

    def list_files(self, folder: str) -> list[RemoteFile]:
        """Files directly inside a folder of the Documents library. Subfolders are not entered."""
        response = self.session.request("GET", quote_path(f"{self.site}/drive/root:/{folder}:/children"), query={"$top": "200"})
        files = []
        while True:
            files.extend(_remote_file(item) for item in response.data.get("value", []))
            next_link = response.data.get("@odata.nextLink")
            if not next_link:
                return files
            response = self.session.get_next_page(next_link)

    def get_item(self, item_id: str) -> RemoteFile:
        return _remote_file(self.session.request("GET", f"{self.site}/drive/items/{item_id}").data)

    def download(self, remote: RemoteFile) -> bytes:
        url = remote.download_url or self.get_item(remote.item_id).download_url
        if not url:
            raise SharePointRejected(f"Microsoft gave no download link for {remote.name}.", 404)
        return self.session.download(url)

    def folder_id(self, folder: str) -> str:
        if folder not in self._folder_ids:
            data = self.session.request("GET", quote_path(f"{self.site}/drive/root:/{folder}")).data
            if "folder" not in data or not data.get("id"):
                raise SharePointRejected(f"'{folder}' is not a folder in the Documents library.", 404)
            self._folder_ids[folder] = data["id"]
        return self._folder_ids[folder]

    def folder_web_url(self, folder: str) -> str:
        """The browser address of a folder, for links on the dashboard."""
        data = self.session.request("GET", quote_path(f"{self.site}/drive/root:/{folder}")).data
        return data.get("webUrl", "")

    def move(self, item_id: str, destination_folder: str, new_name: str) -> RemoteFile:
        """Move one file into another folder of the same library. The item ID stays the same."""
        body = {"parentReference": {"id": self.folder_id(destination_folder)}, "name": new_name}
        return _remote_file(self.session.request("PATCH", f"{self.site}/drive/items/{item_id}", json_body=body).data)

    def upload_report(self, file_name: str, data: bytes, content_type: str = "text/csv") -> RemoteFile:
        if len(data) > MAX_REPORT_BYTES:
            raise SharePointRejected(f"{file_name} is larger than 4 MB and cannot be saved as a report.", 413)
        reports = self.settings.reports_folder
        path = quote_path(f"{self.site}/drive/root:/{reports}/{file_name}:/content")
        return _remote_file(self.session.request("PUT", path, data=data, content_type=content_type).data)
