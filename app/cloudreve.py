"""Upload reviewed folders to a configured Cloudreve destination."""

from __future__ import annotations

import json
import mimetypes
from pathlib import Path
from urllib.parse import quote, unquote

import httpx


class CloudreveError(RuntimeError):
    pass


def child_uri(parent: str, name: str) -> str:
    root = "cloudreve://my"
    if (not isinstance(parent, str) or not (parent == root or parent.startswith(root + "/"))
            or not name or "/" in name or "\\" in name or name in {".", ".."}):
        raise CloudreveError("Invalid Cloudreve destination")
    segments = unquote(parent[len(root):]).split("/")[1:]
    if any(segment in {"", ".", ".."} or "\\" in segment for segment in segments):
        raise CloudreveError("Invalid Cloudreve destination")
    return parent.rstrip("/") + "/" + quote(name, safe="")


class CloudreveClient:
    def __init__(self, base_url: str, email: str, password: str):
        if not base_url.startswith("https://"):
            raise CloudreveError("Cloudreve requires HTTPS")
        self.base_url = base_url.rstrip("/") + "/api/v4"
        self.email = email
        self.password = password
        self._token = None
        self._http = httpx.Client(timeout=httpx.Timeout(connect=10, read=120, write=120, pool=10),
                                  follow_redirects=False)

    def close(self):
        self._http.close()

    def _call(self, method, path, *, payload=None, content=None, params=None, auth=True, size=None):
        if auth and self._token is None:
            self.login()
        headers = {"Authorization": "Bearer " + self._token} if auth else {}
        if content is not None:
            headers["Content-Type"] = mimetypes.guess_type(path)[0] or "application/octet-stream"
            if size is not None:
                headers["Content-Length"] = str(size)
        try:
            response = self._http.request(method, self.base_url + path, json=payload,
                                          content=content, params=params, headers=headers)
            response.raise_for_status()
            result = response.json()
        except (httpx.HTTPError, ValueError):
            raise CloudreveError("Cloudreve did not complete the request") from None
        if result.get("code") != 0:
            raise CloudreveError("Cloudreve rejected the request: " + str(result.get("msg", "error"))[:160])
        return result.get("data")

    def login(self):
        data = self._call("POST", "/session/token", payload={
            "email": self.email, "password": self.password,
        }, auth=False)
        token = (data or {}).get("token") or {}
        if not token.get("access_token"):
            raise CloudreveError("Cloudreve sign-in did not return an access token")
        self._token = token["access_token"]

    def create_folder(self, uri):
        return self._call("POST", "/file/create", payload={
            "type": "folder", "uri": uri, "err_on_conflict": True,
        })

    def upload_file(self, uri, path: Path):
        size = path.stat().st_size
        with path.open("rb") as source:
            def blocks():
                while chunk := source.read(1024 * 1024):
                    yield chunk
            data = self._call("PUT", "/file/content", params={"uri": uri},
                              content=blocks(), size=size)
        if (data or {}).get("size") != size:
            raise CloudreveError("Cloudreve returned a different file size")
        return data

    def list_folder(self, uri):
        files = []
        next_token = None
        while True:
            params = {"uri": uri, "page": 0, "page_size": 2000}
            if next_token:
                params["next_page_token"] = next_token
            data = self._call("GET", "/file", params=params)
            files.extend((data or {}).get("files") or [])
            next_token = ((data or {}).get("pagination") or {}).get("next_token")
            if not next_token:
                return files

    def direct_links(self, uris: list[str]) -> list[str]:
        if not uris or len(set(uris)) != len(uris):
            raise CloudreveError("Photo files for direct links are invalid")
        result = self._call("PUT", "/file/source", payload={"uris": uris})
        by_uri = {}
        expected_prefix = self.base_url.removesuffix("/api/v4") + "/f/"
        for item in result or []:
            if not isinstance(item, dict) or item.get("file_url") not in uris:
                raise CloudreveError("Cloudreve returned an unexpected photo link")
            link = item.get("link")
            if not isinstance(link, str) or not link.startswith(expected_prefix):
                raise CloudreveError("Cloudreve did not return a public direct link")
            by_uri[item["file_url"]] = link
        if set(by_uri) != set(uris):
            raise CloudreveError("Cloudreve did not link every photo")
        links = [by_uri[uri] for uri in uris]
        for link in links:
            try:
                with self._http.stream("GET", link, headers={"Range": "bytes=0-63"},
                                       follow_redirects=True) as response:
                    response.raise_for_status()
                    if not response.headers.get("Content-Type", "").startswith("image/"):
                        raise CloudreveError("A public photo link is not an image")
                    if not next(response.iter_bytes(), b""):
                        raise CloudreveError("A public photo link is empty")
            except httpx.HTTPError:
                raise CloudreveError("A public photo link cannot be opened") from None
        return links


def load_client(path: Path):
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
        return CloudreveClient(config["base_url"], config["email"], config["password"])
    except (OSError, ValueError, KeyError):
        raise CloudreveError("Cloudreve credentials are not configured") from None
