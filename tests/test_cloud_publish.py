import json
from pathlib import Path

from fastapi.testclient import TestClient

from app import api
from app.cloudreve import child_uri
from app.sheets import SheetError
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

    def direct_links(self, uris):
        return ["https://disk.adtaoload.com/f/test/" + uri.rsplit("/", 1)[-1] for uri in uris]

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

    assert client.get(f"/projects/{project['id']}/storage").json() == {
        "enabled": True, "mode": "test", "sheet_enabled": False,
    }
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


def test_root_destination_is_available_only_in_production_mode(monkeypatch):
    assert child_uri("cloudreve://my", "Product 1") == "cloudreve://my/Product%201"
    monkeypatch.setenv("AVITO_CLOUD_PROJECTS_JSON", json.dumps({"project": "cloudreve://my"}))
    monkeypatch.setenv("AVITO_CLOUD_MODE", "test")
    try:
        api.checked_cloud_destination("project")
        assert False, "expected test mode to reject the real root"
    except api.InputError:
        pass
    monkeypatch.setenv("AVITO_CLOUD_MODE", "production")
    assert api.checked_cloud_destination("project") == "cloudreve://my"
    monkeypatch.setenv("AVITO_CLOUD_MODE", "test")
    monkeypatch.setenv("AVITO_CLOUD_PROJECT_MODES_JSON", json.dumps({"project": "production"}))
    assert api.checked_cloud_destination("project") == "cloudreve://my"


def test_sheet_preflight_stops_cloud_upload_before_creating_folder(tmp_path, monkeypatch):
    store = Store(tmp_path)
    project = store.create_project("Тест", "Магазин", "https://example.com/sheet")
    with (FIXTURES / "main-a.jpg").open("rb") as main, (FIXTURES / "extra-a.jpg").open("rb") as extra:
        batch = store.create_batch_from_files(project["id"], [("Любое входное имя", "main.jpg", main)],
                                              [("2.jpg", extra)])
    version = store.build(batch["id"], {"Любое входное имя": "Готовая папка"})[0]
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setenv("AVITO_CLOUD_PROJECTS_JSON", json.dumps({
        project["id"]: "cloudreve://my/Codex%20QA%20Avito%202026-12-07/Test",
    }))
    monkeypatch.setenv("AVITO_CLOUD_CREDENTIALS_FILE", str(tmp_path / "credentials.json"))
    cloud = FakeCloud()
    monkeypatch.setattr(api, "load_client", lambda _: cloud)
    def reject(_version):
        raise SheetError("The prepared folder does not match the Sheet")
    monkeypatch.setattr(api, "preflight_sheet", reject)
    response = TestClient(api.app).post(f"/versions/{version['id']}/publish")
    assert response.status_code == 400
    assert cloud.folders == {}
    assert store.version(version["id"])["publication"] is None


def test_publish_writes_folder_name_and_photo_links_to_mapped_rows(tmp_path, monkeypatch):
    tab = 'Avito - Мобильные телефоны'
    sheet_id = 'test-copy-id'

    class FakeGoogle:
        def __init__(self):
            self.cells = {f"'{tab}'!B3": 'OLD', f"'{tab}'!C3": 'https://old.example/1.jpg'}
            self.writes = []

        def metadata(self, _):
            return {'spreadsheetId': sheet_id, 'properties': {'title': 'ТЕСТ — копия'},
                    'sheets': [{'properties': {'title': tab, 'gridProperties': {'rowCount': 5}}}]}

        def values(self, _, ranges):
            if ranges == [f"'{tab}'!1:1"]:
                return [[['ID', 'Название папки с фото', 'Ссылка(и) на фото Images']]]
            if ranges == [f"'{tab}'!A3:A5"]:
                return [[['TEST-1'], [], []]]
            if ranges == [f"'{tab}'!B3:B5"]:
                return [[[self.cells[f"'{tab}'!B3"]], [], []]]
            return [[[self.cells[cell]]] if self.cells.get(cell) else [] for cell in ranges]

        def write(self, _, updates):
            self.writes.append(updates)
            self.cells.update(updates)

    store = Store(tmp_path)
    project = store.create_project('Нижневартовск', 'KingStore',
                                   f'https://docs.google.com/spreadsheets/d/{sheet_id}/edit')
    with (FIXTURES / 'main-a.jpg').open('rb') as main, (FIXTURES / 'extra-a.jpg').open('rb') as extra:
        batch = store.create_batch_from_files(project['id'], [('iPhone 14 фиолетовый', 'main.jpg', main)],
                                              [('extra.jpg', extra)])
    version = store.build(batch['id'], {
        'iPhone 14 фиолетовый': 'iPhone 14 фиолетовый - KingStore_Нижневартовск_0712'})[0]
    rule = {'spreadsheet_id': sheet_id, 'title': 'ТЕСТ — копия',
            'name_template': '{model} - {shop}_{city}_{date_ddmm}', 'sync_images': True,
            'models': {'iPhone 14 фиолетовый': {'sheet': tab, 'ids': ['TEST-1'],
                       'expected_folder_name': 'OLD', 'allow_shared_previous_name': True}}}
    config = tmp_path / 'mapping.json'
    config.write_text(json.dumps({project['id']: rule}), encoding='utf-8')
    monkeypatch.setattr(api, 'store', store)
    monkeypatch.setenv('AVITO_SHEETS_CONFIG_FILE', str(config))
    monkeypatch.setenv('AVITO_GOOGLE_CREDENTIALS_FILE', str(tmp_path / 'google.json'))
    monkeypatch.setenv('AVITO_CLOUD_CREDENTIALS_FILE', str(tmp_path / 'cloud.json'))
    monkeypatch.setenv('AVITO_CLOUD_PROJECTS_JSON', json.dumps({
        project['id']: 'cloudreve://my/Codex%20QA%20Avito%202026-12-07/Test'}))
    cloud = FakeCloud()
    google = FakeGoogle()
    monkeypatch.setattr(api, 'load_client', lambda _: cloud)
    monkeypatch.setattr(api, 'GoogleSheetClient', lambda _: google)
    result = TestClient(api.app).post(f"/versions/{version['id']}/publish")
    assert result.status_code == 200, result.text
    assert store.sheet_sync(version['id'])['cells'] == [f"'{tab}'!B3", f"'{tab}'!C3"]
    assert google.cells[f"'{tab}'!B3"] == version['folder_name']
    assert google.cells[f"'{tab}'!C3"].splitlines() == [
        'https://disk.adtaoload.com/f/test/1.jpg',
        'https://disk.adtaoload.com/f/test/2.jpg',
    ]
