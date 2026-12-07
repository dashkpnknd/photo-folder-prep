import json
from pathlib import Path

from fastapi.testclient import TestClient

from app import api
from app.core import Store


FIXTURES = Path(__file__).parent / "fixtures"


class FakeCloud:
    def __init__(self):
        self.folders = {}

    def create_folder(self, uri):
        assert uri not in self.folders
        self.folders[uri] = {}

    def upload_file(self, uri, path):
        parent, name = uri.rsplit("/", 1)
        self.folders[parent][name] = path.stat().st_size

    def list_folder(self, uri):
        return [{"name": name, "size": size} for name, size in self.folders[uri].items()]

    def close(self):
        pass


def test_publish_is_explicit_idempotent_and_freezes_uploaded_version(tmp_path, monkeypatch):
    store = Store(tmp_path)
    project = store.create_project("Тест", "Магазин", "https://example.com/sheet")
    with (FIXTURES / "main-a.jpg").open("rb") as main, (FIXTURES / "extra-a.jpg").open("rb") as extra:
        batch = store.create_batch_from_files(project["id"], [("Товар", "main.jpg", main)],
                                              [("2.jpg", extra)])
    original = store.build(batch["id"], {"Товар": "Товар — Тест — 07.12.2026"})[0]
    revision = store.revise(original["id"], "Товар — Тест — 07.12.2026 — v2")
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setenv("AVITO_CLOUD_PROJECTS_JSON", json.dumps({
        project["id"]: "cloudreve://my/Codex%20QA%20Avito%202026-12-07/Test",
    }))
    monkeypatch.setenv("AVITO_CLOUD_CREDENTIALS_FILE", str(tmp_path / "credentials.json"))
    monkeypatch.setenv("AVITO_CLOUD_MODE", "test")
    cloud = FakeCloud()
    monkeypatch.setattr(api, "load_client", lambda _: cloud)
    client = TestClient(api.app)

    assert client.get(f"/projects/{project['id']}/storage").json() == {"enabled": True, "mode": "test"}
    assert store.version(revision["id"])["publication"] is None
    result = client.post(f"/versions/{revision['id']}/publish")
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "complete"
    assert len(cloud.folders) == 1
    assert client.post(f"/versions/{revision['id']}/publish").json() == result.json()
    assert len(cloud.folders) == 1
    assert client.put(f"/versions/{revision['id']}/files/1.jpg",
                      files={"photo": ("new.jpg", (FIXTURES / "main-a.jpg").read_bytes())}).status_code == 400
    assert store.revise(revision["id"], "Товар — Тест — 07.12.2026 — v3")["publication"] is None
