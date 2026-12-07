"""JSON and ZIP API for the confirmed server workflow."""

from __future__ import annotations

import json
import mimetypes
import os
from pathlib import Path, PurePosixPath

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask
from pydantic import BaseModel

from .core import InputError, Store, component
from .cloudreve import CloudreveError, child_uri, load_client


store = Store(Path(os.environ.get("AVITO_DATA_DIR", "./data")))
app = FastAPI(title="Avito folder preparation API", docs_url=None,
              redoc_url=None, openapi_url=None)


@app.middleware("http")
async def no_cache_ui(request: Request, call_next):
    response = await call_next(request)
    if request.url.path in {"/", "/assets/app.css", "/assets/app.js"}:
        response.headers["Cache-Control"] = "no-store"
    return response


class ProjectIn(BaseModel):
    city: str
    shop: str
    sheet_url: str


class BuildIn(BaseModel):
    names: dict[str, str]


class RevisionIn(BaseModel):
    folder_name: str


class RenameIn(BaseModel):
    new_name: str


def fail(exc):
    if isinstance(exc, KeyError):
        raise HTTPException(404, str(exc)) from exc
    if isinstance(exc, InputError):
        raise HTTPException(400, str(exc)) from exc
    raise exc


@app.post("/projects", status_code=201)
def create_project(body: ProjectIn):
    try:
        return store.create_project(body.city, body.shop, body.sheet_url)
    except Exception as exc:
        fail(exc)


@app.get("/projects")
def get_projects():
    return store.list_projects()


@app.get("/projects/{project_id}")
def get_project(project_id: str):
    try:
        return store.project(project_id)
    except Exception as exc:
        fail(exc)


def cloud_destinations():
    raw = os.environ.get("AVITO_CLOUD_PROJECTS_JSON", "{}")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        raise RuntimeError("Invalid cloud project configuration") from None
    if not isinstance(value, dict):
        raise RuntimeError("Invalid cloud project configuration")
    return value


@app.get("/projects/{project_id}/storage")
def project_storage(project_id: str):
    try:
        store.project(project_id)
        configured = project_id in cloud_destinations() and bool(os.environ.get("AVITO_CLOUD_CREDENTIALS_FILE"))
        return {"enabled": configured, "mode": os.environ.get("AVITO_CLOUD_MODE", "test") if configured else None}
    except Exception as exc:
        fail(exc)


@app.get("/projects/{project_id}/batches")
def get_batches(project_id: str):
    try:
        return store.list_batches(project_id)
    except Exception as exc:
        fail(exc)


@app.post("/projects/{project_id}/batches", status_code=201)
async def upload_batch(project_id: str, sources: UploadFile = File(...),
                       universal: UploadFile = File(...), universal_order: str = Form(...)):
    try:
        order = json.loads(universal_order)
        return store.create_batch(project_id, await sources.read(), await universal.read(), order)
    except json.JSONDecodeError as exc:
        raise HTTPException(400, "universal_order must be a JSON array") from exc
    except Exception as exc:
        fail(exc)


@app.post("/projects/{project_id}/batches/files", status_code=201)
async def upload_batch_files(project_id: str, sources: list[UploadFile] = File(...),
                             source_paths: str = Form(...), universal: list[UploadFile] = File(...),
                             universal_order: str = Form(...)):
    try:
        paths = json.loads(source_paths)
        order = json.loads(universal_order)
        if not isinstance(paths, list) or len(paths) != len(sources):
            raise InputError("source_paths must match the uploaded source files")
        if not isinstance(order, list) or len(order) != len(universal):
            raise InputError("universal_order must match the uploaded photos")
        prepared_sources = []
        for path, photo in zip(paths, sources):
            if not isinstance(path, str) or path != "/".join(PurePosixPath(path).parts):
                raise InputError("Invalid source path")
            parts = PurePosixPath(path).parts
            if len(parts) != 2 or parts[1] != photo.filename:
                raise InputError("Each source path must be model/photo-name")
            prepared_sources.append((parts[0], parts[1], photo.file))
        by_name = {}
        for photo in universal:
            if photo.filename in by_name:
                raise InputError("Universal photo names must be distinct")
            by_name[photo.filename] = photo.file
        if len(set(order)) != len(order) or set(order) != set(by_name):
            raise InputError("universal_order does not match uploaded photos")
        return store.create_batch_from_files(project_id, prepared_sources,
                                             [(name, by_name[name]) for name in order])
    except json.JSONDecodeError as exc:
        raise HTTPException(400, "File paths and order must be JSON arrays") from exc
    except Exception as exc:
        fail(exc)


@app.get("/batches/{batch_id}")
def get_batch(batch_id: str):
    try:
        return store.batch(batch_id)
    except Exception as exc:
        fail(exc)


web_dir = Path(__file__).resolve().parent.parent / "web"
if web_dir.exists():
    app.mount("/assets", StaticFiles(directory=web_dir / "assets"), name="assets")

    @app.get("/", include_in_schema=False)
    def website():
        return FileResponse(web_dir / "index.html")


@app.post("/batches/{batch_id}/versions", status_code=201)
def build(batch_id: str, body: BuildIn):
    try:
        return store.build(batch_id, body.names)
    except Exception as exc:
        fail(exc)


@app.get("/projects/{project_id}/versions")
def list_versions(project_id: str):
    try:
        return store.list_versions(project_id)
    except Exception as exc:
        fail(exc)


@app.get("/versions/{version_id}")
def get_version(version_id: str):
    try:
        return store.version(version_id)
    except Exception as exc:
        fail(exc)


@app.post("/versions/{version_id}/publish")
def publish_version(version_id: str):
    try:
        version = store.version(version_id)
        destination = cloud_destinations().get(version["project_id"])
        credentials_file = os.environ.get("AVITO_CLOUD_CREDENTIALS_FILE")
        if not destination or not credentials_file:
            raise InputError("Cloud storage is not configured for this project")
        uri = child_uri(destination, version["folder_name"])
        if not store.claim_publication(version_id, uri):
            return store.publication(version_id)
        version = store.version(version_id)
        client = None
        try:
            client = load_client(Path(credentials_file))
            client.create_folder(uri)
            expected = {}
            for name in version["files"]:
                path = store.version_path(version) / name
                expected[name] = path.stat().st_size
                client.upload_file(child_uri(uri, name), path)
            actual = {item["name"]: item["size"] for item in client.list_folder(uri)}
            if actual != expected:
                raise CloudreveError("Uploaded folder contents differ from the source")
            return store.finish_publication(version_id)
        except Exception as exc:
            store.fail_publication(version_id)
            if isinstance(exc, CloudreveError):
                raise HTTPException(502, str(exc)) from None
            raise
        finally:
            if client:
                client.close()
    except Exception as exc:
        fail(exc)


@app.post("/versions/{version_id}/revisions", status_code=201)
def revise(version_id: str, body: RevisionIn):
    try:
        return store.revise(version_id, body.folder_name)
    except Exception as exc:
        fail(exc)


@app.get("/versions/{version_id}/files/{filename}")
def get_file(version_id: str, filename: str):
    try:
        version = store.version(version_id)
        component(filename)
        if filename not in version["files"]:
            raise KeyError("File not found")
        media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        if not media_type.startswith("image/"):
            media_type = "application/octet-stream"
        return FileResponse(store.version_path(version) / filename, media_type=media_type,
                            headers={"X-Content-Type-Options": "nosniff"})
    except Exception as exc:
        fail(exc)


@app.put("/versions/{version_id}/files/{filename}")
async def replace_file(version_id: str, filename: str, photo: UploadFile = File(...)):
    try:
        return store.replace_file(version_id, filename, photo.file)
    except Exception as exc:
        fail(exc)


@app.post("/versions/{version_id}/files/{filename}/rename")
def rename_file(version_id: str, filename: str, body: RenameIn):
    try:
        return store.rename_file(version_id, filename, body.new_name)
    except Exception as exc:
        fail(exc)


@app.get("/versions/{version_id}/download")
def download(version_id: str):
    try:
        path = store.download_path(version_id)
        return FileResponse(path, media_type="application/zip", filename="folder.zip",
                            background=BackgroundTask(path.unlink, missing_ok=True))
    except Exception as exc:
        fail(exc)
