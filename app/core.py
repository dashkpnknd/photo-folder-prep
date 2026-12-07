"""Prepare versioned Avito photo folders and track external handoff state."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import uuid
import warnings
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from PIL import Image, UnidentifiedImageError


class InputError(ValueError):
    pass


IMAGE_FORMATS = {
    ".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP",
    ".gif": "GIF", ".bmp": "BMP", ".tif": "TIFF", ".tiff": "TIFF",
}


def component(value: str) -> str:
    if not isinstance(value, str) or not value or value in {".", ".."}:
        raise InputError("A nonempty file or folder name is required")
    if value != value.strip() or any(c in value for c in "/\\\x00\r\n"):
        raise InputError("Invalid file or folder name")
    if any(ord(c) < 32 for c in value):
        raise InputError("Control characters are not allowed in names")
    return value


def suffix(name: str) -> str:
    value = PurePosixPath(name).suffix
    if not value or not re.fullmatch(r"\.[A-Za-z0-9]{1,12}", value):
        raise InputError(f"File must have a simple extension: {name}")
    return value.lower()


def validate_image(path: Path, filename: str) -> None:
    extension = suffix(filename)
    expected = IMAGE_FORMATS.get(extension)
    if expected is None:
        raise InputError(f"Unsupported image format: {filename}")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as image:
                if image.format != expected:
                    raise InputError(f"Image content does not match its extension: {filename}")
                image.verify()
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError,
            Image.DecompressionBombWarning, Image.DecompressionBombError) as exc:
        raise InputError(f"Invalid image: {filename}") from exc


def photo_sort_key(name: str):
    stem = name.rsplit(".", 1)[0]
    match = re.match(r"^(\d+)(?:$|[-_])", stem)
    return (int(match.group(1)) if match else 10**9, name)


def archive_files(data: bytes, expected_depth: int) -> dict[str, bytes]:
    """Read only regular files, with bounded decompressed size and safe paths."""
    result: dict[str, bytes] = {}
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        with archive:
            infos = [item for item in archive.infolist() if not item.is_dir()]
            if not infos:
                raise InputError("Archive contains no files")
            if len(infos) > 5000 or sum(item.file_size for item in infos) > 2_000_000_000:
                raise InputError("Archive exceeds the technical processing limit")
            for item in infos:
                parts = PurePosixPath(item.filename).parts
                if (len(parts) != expected_depth or item.filename != "/".join(parts)
                        or any(p in {"", ".", ".."} for p in parts)):
                    raise InputError(f"Unexpected archive path: {item.filename}")
                for part in parts:
                    component(part)
                # ZIP Unix file mode: symlinks are not accepted.
                if (item.external_attr >> 16) & 0o170000 == 0o120000:
                    raise InputError("Symbolic links are not accepted")
                if item.filename in result:
                    raise InputError("Duplicate archive path")
                suffix(parts[-1])
                result[item.filename] = archive.read(item)
    except (zipfile.BadZipFile, RuntimeError) as exc:
        raise InputError("Invalid ZIP archive") from exc
    return result


def copy_bounded(source, target, remaining: int) -> int:
    copied = 0
    while True:
        chunk = source.read(min(1024 * 1024, remaining - copied + 1))
        if not chunk:
            return copied
        copied += len(chunk)
        if copied > remaining:
            raise InputError("Batch exceeds the technical processing limit")
        target.write(chunk)


class Store:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "metadata.sqlite3"
        self.lock = threading.RLock()
        with self._db() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                PRAGMA foreign_keys=ON;
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY, city TEXT NOT NULL, shop TEXT NOT NULL,
                    sheet_url TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS batches (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
                    models_json TEXT NOT NULL, universal_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS versions (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
                    batch_id TEXT REFERENCES batches(id), model TEXT NOT NULL,
                    folder_name TEXT NOT NULL, parent_id TEXT REFERENCES versions(id),
                    created_at TEXT NOT NULL, file_order_json TEXT,
                    UNIQUE(project_id, folder_name)
                );
                CREATE TABLE IF NOT EXISTS bot_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id TEXT NOT NULL REFERENCES projects(id),
                    batch_id TEXT NOT NULL REFERENCES batches(id),
                    version_ids_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    sent_at TEXT
                );
                CREATE TABLE IF NOT EXISTS bot_state (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS publications (
                    version_id TEXT PRIMARY KEY REFERENCES versions(id),
                    uri TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    published_at TEXT
                );
                CREATE TABLE IF NOT EXISTS sheet_syncs (
                    version_id TEXT PRIMARY KEY REFERENCES versions(id),
                    cells_json TEXT NOT NULL,
                    synced_at TEXT NOT NULL
                );
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(versions)")}
            if "file_order_json" not in columns:
                db.execute("ALTER TABLE versions ADD COLUMN file_order_json TEXT")
            old_versions = db.execute(
                "SELECT id, project_id FROM versions WHERE file_order_json IS NULL"
            ).fetchall()
            for row in old_versions:
                folder = self.root / "projects" / row["project_id"] / "versions" / row["id"]
                filenames = sorted(
                    (path.name for path in folder.iterdir() if path.is_file()),
                    key=photo_sort_key,
                )
                db.execute("UPDATE versions SET file_order_json=? WHERE id=?",
                           (json.dumps(filenames, ensure_ascii=False), row["id"]))

    def _db(self):
        db = sqlite3.connect(self.db_path)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @staticmethod
    def now():
        return datetime.now(timezone.utc).isoformat()

    def project(self, project_id):
        with self._db() as db:
            row = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        if not row:
            raise KeyError("Project not found")
        return dict(row)

    def list_projects(self):
        with self._db() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM projects ORDER BY created_at DESC, rowid DESC")]

    def create_project(self, city, shop, sheet_url):
        city, shop = component(city), component(shop)
        if not isinstance(sheet_url, str) or not sheet_url.startswith("https://"):
            raise InputError("An HTTPS Google Sheet URL is required")
        project_id = uuid.uuid4().hex
        with self._db() as db:
            db.execute("INSERT INTO projects VALUES (?,?,?,?,?)",
                       (project_id, city, shop, sheet_url, self.now()))
        (self.root / "projects" / project_id / "batches").mkdir(parents=True)
        (self.root / "projects" / project_id / "versions").mkdir()
        return self.project(project_id)

    def batch(self, batch_id):
        with self._db() as db:
            row = db.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
        if not row:
            raise KeyError("Batch not found")
        value = dict(row)
        value["models"] = json.loads(value.pop("models_json"))
        value["universal_order"] = json.loads(value.pop("universal_json"))
        return value

    def list_batches(self, project_id):
        self.project(project_id)
        with self._db() as db:
            ids = [row[0] for row in db.execute(
                "SELECT id FROM batches WHERE project_id=? ORDER BY created_at DESC, rowid DESC", (project_id,))]
        return [self.batch(item) for item in ids]

    def create_batch_from_files(self, project_id, source_files, universal_files):
        """Store browser-uploaded files without loading the complete batch into RAM.

        source_files: iterable of (model, filename, binary stream)
        universal_files: ordered iterable of (filename, binary stream)
        """
        self.project(project_id)
        source_files = list(source_files)
        universal_files = list(universal_files)
        if not source_files or not universal_files:
            raise InputError("Main and universal photos are required")
        if len(source_files) + len(universal_files) > 5000:
            raise InputError("Batch exceeds the technical processing limit")
        models = {}
        for model, filename, _ in source_files:
            component(model)
            component(filename)
            suffix(filename)
            if model in models:
                raise InputError(f"Model {model} must contain exactly one main photo")
            models[model] = filename
        order = []
        for filename, _ in universal_files:
            component(filename)
            suffix(filename)
            if filename in order:
                raise InputError("Universal photo names must be distinct")
            order.append(filename)
        batch_id = uuid.uuid4().hex
        target = self.root / "projects" / project_id / "batches" / batch_id
        total_bytes = 0
        with self.lock:
            try:
                (target / "sources").mkdir(parents=True)
                (target / "universal").mkdir()
                for model, filename, stream in source_files:
                    folder = target / "sources" / model
                    folder.mkdir(exist_ok=True)
                    with (folder / filename).open("wb") as output:
                        total_bytes += copy_bounded(stream, output, 2_000_000_000 - total_bytes)
                    validate_image(folder / filename, filename)
                for filename, stream in universal_files:
                    with (target / "universal" / filename).open("wb") as output:
                        total_bytes += copy_bounded(stream, output, 2_000_000_000 - total_bytes)
                    validate_image(target / "universal" / filename, filename)
                with self._db() as db:
                    db.execute("INSERT INTO batches VALUES (?,?,?,?,?)",
                               (batch_id, project_id, json.dumps(models, ensure_ascii=False),
                                json.dumps(order, ensure_ascii=False), self.now()))
            except Exception:
                shutil.rmtree(target, ignore_errors=True)
                raise
        return self.batch(batch_id)

    def create_batch(self, project_id: str, sources_zip: bytes,
                     universal_zip: bytes, universal_order: list[str]):
        self.project(project_id)
        sources = archive_files(sources_zip, 2)
        universals = archive_files(universal_zip, 1)
        models: dict[str, str] = {}
        for path in sources:
            model, filename = path.split("/")
            if model in models:
                raise InputError(f"Model {model} must contain exactly one main photo")
            models[model] = filename
        if not isinstance(universal_order, list) or len(universal_order) != len(universals):
            raise InputError("universal_order must list every universal photo exactly once")
        if len(set(universal_order)) != len(universal_order) or set(universal_order) != set(universals):
            raise InputError("universal_order does not match universal ZIP files")
        batch_id = uuid.uuid4().hex
        target = self.root / "projects" / project_id / "batches" / batch_id
        with self.lock:
            try:
                (target / "sources").mkdir(parents=True)
                (target / "universal").mkdir()
                for path, content in sources.items():
                    model, filename = path.split("/")
                    folder = target / "sources" / model
                    folder.mkdir(exist_ok=True)
                    (folder / filename).write_bytes(content)
                    validate_image(folder / filename, filename)
                for filename, content in universals.items():
                    (target / "universal" / filename).write_bytes(content)
                    validate_image(target / "universal" / filename, filename)
                with self._db() as db:
                    db.execute("INSERT INTO batches VALUES (?,?,?,?,?)",
                               (batch_id, project_id, json.dumps(models, ensure_ascii=False),
                                json.dumps(universal_order, ensure_ascii=False), self.now()))
            except Exception:
                shutil.rmtree(target, ignore_errors=True)
                raise
        return self.batch(batch_id)

    def version(self, version_id):
        with self._db() as db:
            row = db.execute("SELECT * FROM versions WHERE id=?", (version_id,)).fetchone()
        if not row:
            raise KeyError("Version not found")
        result = dict(row)
        result["files"] = json.loads(result.pop("file_order_json"))
        result["publication"] = self.publication(version_id)
        result["sheet_sync"] = self.sheet_sync(version_id)
        return result

    def publication(self, version_id):
        with self._db() as db:
            row = db.execute("SELECT * FROM publications WHERE version_id=?", (version_id,)).fetchone()
        return dict(row) if row else None

    def claim_publication(self, version_id, uri):
        self.version(version_id)
        with self.lock, self._db() as db:
            existing = db.execute("SELECT * FROM publications WHERE version_id=?", (version_id,)).fetchone()
            if existing:
                if existing["status"] == "complete":
                    return False
                raise InputError("Previous upload needs review before retrying")
            db.execute("INSERT INTO publications VALUES (?,?,?,?,?)",
                       (version_id, uri, "uploading", self.now(), None))
        return True

    def finish_publication(self, version_id):
        with self._db() as db:
            db.execute("UPDATE publications SET status='complete', published_at=? WHERE version_id=?",
                       (self.now(), version_id))
        return self.publication(version_id)

    def fail_publication(self, version_id):
        with self._db() as db:
            db.execute("UPDATE publications SET status='failed' WHERE version_id=? AND status='uploading'",
                       (version_id,))

    def sheet_sync(self, version_id):
        with self._db() as db:
            row = db.execute("SELECT * FROM sheet_syncs WHERE version_id=?", (version_id,)).fetchone()
        if not row:
            return None
        result = dict(row)
        result["cells"] = json.loads(result.pop("cells_json"))
        return result

    def mark_sheet_synced(self, version_id, cells):
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO sheet_syncs VALUES (?,?,?)",
                       (version_id, json.dumps(cells, ensure_ascii=False), self.now()))
        return self.sheet_sync(version_id)

    def newer_synced_version(self, version_id):
        version = self.version(version_id)
        with self._db() as db:
            row = db.execute("""SELECT 1 FROM versions AS newer
                JOIN sheet_syncs AS synced ON synced.version_id = newer.id
                WHERE newer.project_id=? AND newer.model=? AND newer.created_at>?
                LIMIT 1""", (version["project_id"], version["model"], version["created_at"])).fetchone()
        return bool(row)

    def version_path(self, version):
        return self.root / "projects" / version["project_id"] / "versions" / version["id"]

    def list_versions(self, project_id):
        self.project(project_id)
        with self._db() as db:
            ids = [row[0] for row in db.execute(
                "SELECT id FROM versions WHERE project_id=? ORDER BY created_at, rowid", (project_id,))]
        return [self.version(item) for item in ids]

    def _create_version(self, project_id, batch_id, model, folder_name, parent_id, files):
        component(folder_name)
        version_id = uuid.uuid4().hex
        target = self.root / "projects" / project_id / "versions" / version_id
        with self.lock:
            with self._db() as db:
                if db.execute("SELECT 1 FROM versions WHERE project_id=? AND folder_name=?",
                              (project_id, folder_name)).fetchone():
                    raise InputError("Folder name already exists in this project; provide a new version name")
                try:
                    target.mkdir()
                    for name, content in files.items():
                        component(name)
                        if isinstance(content, Path):
                            shutil.copyfile(content, target / name)
                        else:
                            (target / name).write_bytes(content)
                    db.execute("""INSERT INTO versions
                        (id, project_id, batch_id, model, folder_name, parent_id,
                         created_at, file_order_json) VALUES (?,?,?,?,?,?,?,?)""",
                               (version_id, project_id, batch_id, model, folder_name, parent_id,
                                self.now(), json.dumps(list(files), ensure_ascii=False)))
                except Exception:
                    shutil.rmtree(target, ignore_errors=True)
                    raise
        return self.version(version_id)

    def build(self, batch_id: str, names: dict[str, str]):
        batch = self.batch(batch_id)
        if not isinstance(names, dict) or not names or not set(names).issubset(set(batch["models"])):
            raise InputError("names must map one or more models from this batch to exact folder names")
        if len(set(names.values())) != len(names):
            raise InputError("Folder names must be distinct")
        for name in names.values():
            component(name)
        base = self.root / "projects" / batch["project_id"] / "batches" / batch_id
        results = []
        with self.lock:
            try:
                for model, name in names.items():
                    files = {}
                    main = batch["models"][model]
                    files["1" + suffix(main)] = base / "sources" / model / main
                    for index, original in enumerate(batch["universal_order"], 2):
                        files[str(index) + suffix(original)] = base / "universal" / original
                    results.append(self._create_version(batch["project_id"], batch_id, model, name, None, files))
                with self._db() as db:
                    db.execute("""INSERT INTO bot_events
                        (project_id, batch_id, version_ids_json, created_at)
                        VALUES (?,?,?,?)""", (batch["project_id"], batch_id,
                        json.dumps([item["id"] for item in results]), self.now()))
            except Exception:
                with self._db() as db:
                    for result in results:
                        db.execute("DELETE FROM versions WHERE id=?", (result["id"],))
                        shutil.rmtree(self.version_path(result), ignore_errors=True)
                raise
        return results

    def pending_bot_events(self):
        with self._db() as db:
            rows = db.execute("""SELECT * FROM bot_events WHERE sent_at IS NULL
                ORDER BY id LIMIT 20""").fetchall()
        return [dict(row) for row in rows]

    def mark_bot_event_sent(self, event_id):
        with self._db() as db:
            db.execute("UPDATE bot_events SET sent_at=? WHERE id=? AND sent_at IS NULL",
                       (self.now(), event_id))

    def bot_state(self, key):
        with self._db() as db:
            row = db.execute("SELECT value FROM bot_state WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_bot_state(self, key, value):
        with self._db() as db:
            db.execute("INSERT INTO bot_state (key,value) VALUES (?,?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))

    def revise(self, version_id: str, new_folder_name: str):
        old = self.version(version_id)
        files = {name: self.version_path(old) / name for name in old["files"]}
        return self._create_version(old["project_id"], old["batch_id"], old["model"],
                                    new_folder_name, version_id, files)

    def replace_file(self, version_id: str, filename: str, content):
        version = self.version(version_id)
        component(filename)
        suffix(filename)
        if filename not in version["files"]:
            raise KeyError("File not found")
        target = self.version_path(version) / filename
        with self.lock:
            self._check_editable(version)
            fd, temp_name = tempfile.mkstemp(dir=target.parent)
            try:
                with os.fdopen(fd, "wb") as output:
                    if isinstance(content, bytes):
                        if len(content) > 2_000_000_000:
                            raise InputError("Photo exceeds the technical processing limit")
                        output.write(content)
                    else:
                        copy_bounded(content, output, 2_000_000_000)
                validate_image(Path(temp_name), filename)
                os.replace(temp_name, target)
            finally:
                if os.path.exists(temp_name):
                    os.unlink(temp_name)
        return self.version(version_id)

    def rename_file(self, version_id: str, old_name: str, new_name: str):
        version = self.version(version_id)
        component(old_name)
        component(new_name)
        suffix(new_name)
        if old_name not in version["files"]:
            raise KeyError("File not found")
        if new_name in version["files"]:
            raise InputError("Target file name already exists")
        if IMAGE_FORMATS.get(suffix(old_name)) != IMAGE_FORMATS.get(suffix(new_name)):
            raise InputError("The new name must keep the image format")
        with self.lock:
            self._check_editable(version)
            old_path = self.version_path(version) / old_name
            new_path = self.version_path(version) / new_name
            order = [new_name if name == old_name else name for name in version["files"]]
            old_path.rename(new_path)
            try:
                with self._db() as db:
                    db.execute("UPDATE versions SET file_order_json=? WHERE id=?",
                               (json.dumps(order, ensure_ascii=False), version_id))
            except Exception:
                new_path.rename(old_path)
                raise
        return self.version(version_id)

    def _check_editable(self, version):
        if self.publication(version["id"]):
            raise InputError("Create a new revision before editing an uploaded folder")
        if not version["parent_id"]:
            raise InputError("Create a new named revision before editing files")
        with self._db() as db:
            if db.execute("SELECT 1 FROM versions WHERE parent_id=?", (version["id"],)).fetchone():
                raise InputError("This version has a newer revision and cannot be edited")

    def download(self, version_id: str):
        version = self.version(version_id)
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
            for filename in version["files"]:
                archive.write(self.version_path(version) / filename,
                              arcname=version["folder_name"] + "/" + filename)
        return stream.getvalue()

    def download_path(self, version_id: str):
        version = self.version(version_id)
        fd, temp_name = tempfile.mkstemp(suffix=".zip")
        os.close(fd)
        try:
            with zipfile.ZipFile(temp_name, "w", zipfile.ZIP_DEFLATED) as archive:
                for filename in version["files"]:
                    archive.write(self.version_path(version) / filename,
                                  arcname=version["folder_name"] + "/" + filename)
        except Exception:
            os.unlink(temp_name)
            raise
        return Path(temp_name)
