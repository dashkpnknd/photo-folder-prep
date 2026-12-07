"""JSON and ZIP API for the confirmed server workflow."""

from __future__ import annotations

import json
import mimetypes
import os
import threading
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask
from pydantic import BaseModel

from .core import InputError, Store, component
from .cloudreve import CloudreveError, child_uri, load_client
from .sheets import (GoogleSheetClient, SheetError, load_mapping, plan_folder_name,
                     plan_photo_columns, resolve_target_key, sync_folder_name, sync_photo_columns)


store = Store(Path(os.environ.get("AVITO_DATA_DIR", "./data")))
app = FastAPI(title="Avito folder preparation API", docs_url=None,
              redoc_url=None, openapi_url=None)
sheet_write_lock = threading.Lock()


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


def cloud_mode(project_id: str) -> str:
    raw = os.environ.get("AVITO_CLOUD_PROJECT_MODES_JSON", "{}")
    try:
        modes = json.loads(raw)
    except json.JSONDecodeError:
        raise InputError("Cloud project modes are invalid") from None
    if not isinstance(modes, dict):
        raise InputError("Cloud project modes are invalid")
    mode = modes.get(project_id, os.environ.get("AVITO_CLOUD_MODE", "test"))
    if mode not in {"test", "production"}:
        raise InputError("Cloud storage mode is invalid")
    return mode


def checked_cloud_destination(project_id: str) -> str | None:
    destination = cloud_destinations().get(project_id)
    if destination is None:
        return None
    mode = cloud_mode(project_id)
    if mode == "test":
        test_root = os.environ.get("AVITO_CLOUD_TEST_ROOT", "cloudreve://my/Codex QA Avito 2026-12-07")
        if not (unquote(destination).startswith(unquote(test_root).rstrip("/") + "/")):
            raise InputError("Test project destination must stay inside the test cloud area")
    child_uri(destination, "probe")
    return destination


def sheet_settings(project_id):
    config_file = os.environ.get("AVITO_SHEETS_CONFIG_FILE")
    credentials_file = os.environ.get("AVITO_GOOGLE_CREDENTIALS_FILE")
    if not config_file:
        return None
    mapping = load_mapping(Path(config_file), project_id)
    if not mapping:
        return None
    if not credentials_file:
        raise SheetError("Google Sheets credentials are unavailable")
    return mapping, Path(credentials_file)


def sync_published_sheet(version_id):
    version = store.version(version_id)
    publication = version["publication"]
    if not publication or publication["status"] != "complete":
        raise InputError("Upload the folder before writing its name to the Sheet")
    settings = sheet_settings(version["project_id"])
    if not settings:
        raise InputError("Google Sheet mapping is not configured for this project")
    with sheet_write_lock:
        mapping, credentials_file = settings
        try:
            project = store.project(version["project_id"])
            target = resolve_target_key(project, version, mapping)
            versions = store.list_versions(version["project_id"])
            current_index = next(i for i, item in enumerate(versions) if item["id"] == version_id)
            related = [(i, item) for i, item in enumerate(versions) if item["sheet_sync"]
                       and resolve_target_key(project, item, mapping) == target]
            if any(i > current_index for i, _ in related):
                raise InputError("A newer version already updated this product in the Sheet")
            previous_names = {item["folder_name"] for _, item in related}
            client = GoogleSheetClient(credentials_file)
            if mapping.get("sync_images"):
                cloud_credentials = os.environ.get("AVITO_CLOUD_CREDENTIALS_FILE")
                if not cloud_credentials:
                    raise CloudreveError("Cloud credentials are unavailable for photo links")
                cloud = load_client(Path(cloud_credentials))
                try:
                    uris = [child_uri(publication["uri"], name) for name in version["files"]]
                    image_urls = cloud.direct_links(uris)
                finally:
                    cloud.close()
                cells = sync_photo_columns(client, project, version, mapping, image_urls, previous_names)
            else:
                cells = sync_folder_name(client, project, version, mapping, previous_names)
        except SheetError:
            raise
        except CloudreveError:
            raise
        except InputError:
            raise
        except Exception:
            raise SheetError("Could not update the Google Sheet") from None
        return store.mark_sheet_synced(version_id, cells)


def preflight_sheet(version: dict) -> None:
    settings = sheet_settings(version["project_id"])
    if not settings:
        return
    mapping, credentials_file = settings
    project = store.project(version["project_id"])
    target = resolve_target_key(project, version, mapping)
    previous_names = {item["folder_name"] for item in store.list_versions(version["project_id"])
                      if item["sheet_sync"] and resolve_target_key(project, item, mapping) == target}
    client = GoogleSheetClient(credentials_file)
    if mapping.get("sync_images"):
        plan_photo_columns(client, project, version, mapping, previous_names=previous_names)
    else:
        plan_folder_name(client, project, version, mapping, previous_names)


@app.get("/projects/{project_id}/storage")
def project_storage(project_id: str):
    try:
        store.project(project_id)
        configured = bool(checked_cloud_destination(project_id)) and bool(os.environ.get("AVITO_CLOUD_CREDENTIALS_FILE"))
        settings = sheet_settings(project_id)
        result = {"enabled": configured, "mode": cloud_mode(project_id) if configured else None,
                  "sheet_enabled": bool(settings)}
        if settings and settings[0].get("name_template"):
            result["name_template"] = settings[0]["name_template"]
            result["folder_targets"] = [
                {"key": key, "aliases": rule.get("aliases", [])}
                for key, rule in settings[0]["models"].items()]
        return result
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
        batch = store.batch(batch_id)
        settings = sheet_settings(batch["project_id"])
        if settings:
            project = store.project(batch["project_id"])
            targets = [resolve_target_key(project, {"model": model, "folder_name": name}, settings[0])
                       for model, name in body.names.items()]
            if len(set(targets)) != len(targets):
                raise InputError("Two input folders point to the same prepared photo folder")
        return store.build(batch_id, body.names)
    except Exception as exc:
        if isinstance(exc, SheetError):
            raise HTTPException(400, str(exc)) from None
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
        destination = checked_cloud_destination(version["project_id"])
        credentials_file = os.environ.get("AVITO_CLOUD_CREDENTIALS_FILE")
        if not destination or not credentials_file:
            raise InputError("Cloud storage is not configured for this project")
        if not version["publication"]:
            preflight_sheet(version)
        uri = child_uri(destination, version["folder_name"])
        if store.claim_publication(version_id, uri):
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
                store.finish_publication(version_id)
            except Exception as exc:
                store.fail_publication(version_id)
                if isinstance(exc, CloudreveError):
                    raise HTTPException(502, str(exc)) from None
                raise
            finally:
                if client:
                    client.close()
        if sheet_settings(version["project_id"]) and not store.sheet_sync(version_id):
            sync_published_sheet(version_id)
        return store.publication(version_id)
    except Exception as exc:
        if isinstance(exc, SheetError):
            raise HTTPException(400, str(exc)) from None
        if isinstance(exc, CloudreveError):
            raise HTTPException(502, str(exc)) from None
        fail(exc)


@app.post("/versions/{version_id}/sync-sheet")
def sync_sheet(version_id: str):
    try:
        return sync_published_sheet(version_id)
    except Exception as exc:
        if isinstance(exc, SheetError):
            raise HTTPException(502, str(exc)) from None
        if isinstance(exc, CloudreveError):
            raise HTTPException(502, str(exc)) from None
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
