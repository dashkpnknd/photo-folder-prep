import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import api
from app.core import Store
from app.sheets import (GoogleSheetClient, SheetError, load_mapping, plan_folder_name, plan_photo_columns,
                        resolve_target_key, sync_folder_name, sync_photo_columns)


FIXTURES = Path(__file__).parent / "fixtures"
SHEET_ID = "test-copy-id"
TAB = "Avito - Мобильные телефоны"


class FakeGoogle:
    def __init__(self):
        self.cells = {f"'{TAB}'!B3": "OLD", f"'{TAB}'!B4": ""}
        self.writes = []

    def metadata(self, spreadsheet_id):
        assert spreadsheet_id == SHEET_ID
        return {"spreadsheetId": SHEET_ID, "properties": {"title": "ТЕСТ — копия"},
                "sheets": [{"properties": {"title": TAB, "gridProperties": {"rowCount": 20}}}]}

    def values(self, spreadsheet_id, ranges):
        assert spreadsheet_id == SHEET_ID
        if ranges == [f"'{TAB}'!1:1"]:
            return [[['ID', 'Название папки с фото']]]
        if ranges == [f"'{TAB}'!A3:A20"]:
            return [[['TEST-1'], ['TEST-2'], [], ['TEST-4']]]
        if ranges == [f"'{TAB}'!B3:B20"]:
            return [[[self.cells.get(f"'{TAB}'!B{row}", "")] if self.cells.get(f"'{TAB}'!B{row}") else []
                     for row in range(3, 21)]]
        return [[[self.cells[item]]] if self.cells[item] else [] for item in ranges]

    def write(self, spreadsheet_id, updates):
        assert spreadsheet_id == SHEET_ID
        self.writes.append(updates)
        for cell, value in updates:
            self.cells[cell] = value


def mapping():
    return {"spreadsheet_id": SHEET_ID, "title": "ТЕСТ — копия", "models": {
        "iPhone 13 белый": {"sheet": TAB, "ids": ["TEST-1", "TEST-2"]},
    }}


def test_exact_name_goes_to_all_mapped_rows_and_retry_is_idempotent():
    google = FakeGoogle()
    project = {"sheet_url": f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit"}
    version = {"model": "iPhone 13 белый", "folder_name": "iPhone 13 белый — тест город — v2"}
    expected_cells = [f"'{TAB}'!B3", f"'{TAB}'!B4"]
    assert sync_folder_name(google, project, version, mapping()) == expected_cells
    assert google.writes == [[(cell, version["folder_name"]) for cell in expected_cells]]
    assert sync_folder_name(google, project, version, mapping()) == expected_cells
    assert len(google.writes) == 1


def test_wrong_sheet_and_formula_are_rejected_before_writing():
    google = FakeGoogle()
    version = {"model": "iPhone 13 белый", "folder_name": "New"}
    project = {"sheet_url": "https://docs.google.com/spreadsheets/d/production/edit"}
    try:
        sync_folder_name(google, project, version, mapping())
        assert False, "expected wrong Sheet to be rejected"
    except SheetError:
        pass
    project["sheet_url"] = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit"
    google.cells[f"'{TAB}'!B3"] = "=FORMULA()"
    try:
        sync_folder_name(google, project, version, mapping())
        assert False, "expected formula to be preserved"
    except SheetError:
        pass
    assert google.writes == []


def test_realistic_shared_folder_rejects_reassigned_or_changed_rows():
    google = FakeGoogle()
    google.cells[f"'{TAB}'!B3"] = "13-белый-KingStore_3010_Нижневартовск"
    google.cells[f"'{TAB}'!B4"] = "13-белый-KingStore_3010_Нижневартовск"
    rule = mapping()
    rule["models"]["iPhone 13 белый"]["expected_folder_name"] = google.cells[f"'{TAB}'!B3"]
    project = {"sheet_url": f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit"}
    version = {"model": "iPhone 13 белый", "folder_name": "13-белый - KingStore_Нижневартовск_0712"}
    sync_folder_name(google, project, version, rule)
    assert google.cells[f"'{TAB}'!B4"] == version["folder_name"]

    newer = {**version, "folder_name": "13-белый - KingStore_Нижневартовск_0712 (2)"}
    sync_folder_name(google, project, newer, rule, {version["folder_name"]})
    google.cells[f"'{TAB}'!B4"] = "14-белый - KingStore_Нижневартовск_0712"
    try:
        sync_folder_name(google, project, {**newer, "folder_name": "another-version"}, rule,
                         {version["folder_name"], newer["folder_name"]})
        assert False, "expected changed row to be rejected"
    except SheetError:
        pass
    assert len(google.writes) == 2


def test_missing_id_row_can_be_explicitly_mapped_with_old_name_check():
    google = FakeGoogle()
    old_name = "16-белый-KingStore_2810_Нижневартовск"
    for row in (3, 4, 5):
        google.cells[f"'{TAB}'!B{row}"] = old_name
    rule = mapping()
    rule["models"]["iPhone 13 белый"].update({"rows": [5], "expected_folder_name": old_name})
    project = {"sheet_url": f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit"}
    version = {"model": "iPhone 13 белый", "folder_name": "16-белый - KingStore_Нижневартовск_0712"}
    assert sync_folder_name(google, project, version, rule) == [
        f"'{TAB}'!B3", f"'{TAB}'!B4", f"'{TAB}'!B5"]


def test_realistic_mapping_rejects_omitted_shared_row():
    google = FakeGoogle()
    old_name = "13-белый-KingStore_3010_Нижневартовск"
    for row in (3, 4, 5):
        google.cells[f"'{TAB}'!B{row}"] = old_name
    rule = mapping()
    rule["models"]["iPhone 13 белый"]["expected_folder_name"] = old_name
    project = {"sheet_url": f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit"}
    try:
        sync_folder_name(google, project,
                         {"model": "iPhone 13 белый", "folder_name": "new"}, rule)
        assert False, "expected an unmapped shared row to be rejected"
    except SheetError:
        pass
    assert google.writes == []


def test_distinct_models_can_split_a_previously_shared_folder():
    google = FakeGoogle()
    old_name = "14-фиолетовый-KingStore_3010_Нижневартовск"
    google.cells[f"'{TAB}'!B3"] = old_name
    google.cells[f"'{TAB}'!B4"] = old_name
    rule = mapping()
    rule["name_template"] = "{model} - {shop}_{city}_{date_ddmm}"
    rule["models"] = {
        "iPhone 14 фиолетовый": {
            "sheet": TAB, "ids": ["TEST-1"], "expected_folder_name": old_name,
            "allow_shared_previous_name": True,
        },
        "iPhone 14 Plus фиолетовый": {
            "sheet": TAB, "ids": ["TEST-2"], "expected_folder_name": old_name,
            "allow_shared_previous_name": True,
        },
    }
    project = {"sheet_url": f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit",
               "city": "Нижневартовск", "shop": "KingStore"}
    first = {"model": "входная папка 1",
             "folder_name": "iPhone 14 фиолетовый - KingStore_Нижневартовск_0712"}
    second = {"model": "входная папка 2",
              "folder_name": "iPhone 14 Plus фиолетовый - KingStore_Нижневартовск_0712"}
    assert sync_folder_name(google, project, first, rule) == [f"'{TAB}'!B3"]
    assert google.cells[f"'{TAB}'!B4"] == old_name
    assert sync_folder_name(google, project, second, rule) == [f"'{TAB}'!B4"]
    assert google.cells[f"'{TAB}'!B3"] == first["folder_name"]


def test_photo_links_and_folder_name_update_only_selected_rows():
    class FakeGooglePhotos(FakeGoogle):
        def values(self, spreadsheet_id, ranges):
            if ranges == [f"'{TAB}'!1:1"]:
                return [[['ID', 'Название папки с фото', 'Ссылка(и) на фото Images']]]
            return super().values(spreadsheet_id, ranges)

    google = FakeGooglePhotos()
    google.cells[f"'{TAB}'!B3"] = "OLD"
    google.cells[f"'{TAB}'!B4"] = "OLD"
    google.cells[f"'{TAB}'!C3"] = "https://old.example/first.jpg"
    google.cells[f"'{TAB}'!C4"] = "https://old.example/second.jpg"
    rule = mapping()
    rule['name_template'] = '{model} - {shop}_{city}_{date_ddmm}'
    rule['sync_images'] = True
    rule['models'] = {
        'iPhone 14 фиолетовый': {'sheet': TAB, 'ids': ['TEST-1'],
                               'expected_folder_name': 'OLD', 'allow_shared_previous_name': True},
        'iPhone 14 Plus фиолетовый': {'sheet': TAB, 'ids': ['TEST-2'],
                                    'expected_folder_name': 'OLD', 'allow_shared_previous_name': True},
    }
    project = {'sheet_url': f'https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit',
               'city': 'Нижневартовск', 'shop': 'KingStore'}
    version = {'model': 'любая входная папка',
               'folder_name': 'iPhone 14 фиолетовый - KingStore_Нижневартовск_0712'}
    links = ['https://disk.adtaoload.com/f/main/1.jpg',
             'https://disk.adtaoload.com/f/extra/2.jpg']
    sid, cells, pending = plan_photo_columns(google, project, version, rule)
    assert sid == SHEET_ID and len(cells) == 2 and len(pending) == 1
    assert sync_photo_columns(google, project, version, rule, links) == [
        f"'{TAB}'!B3", f"'{TAB}'!C3"]
    assert google.cells[f"'{TAB}'!B3"] == version['folder_name']
    assert google.cells[f"'{TAB}'!C3"] == '\n'.join(links)
    assert google.cells[f"'{TAB}'!B4"] == 'OLD'
    assert google.cells[f"'{TAB}'!C4"] == 'https://old.example/second.jpg'


def test_model_or_color_changed_in_sheet_is_rejected():
    class FakeGoogleIdentity(FakeGoogle):
        def values(self, spreadsheet_id, ranges):
            if ranges == [f"'{TAB}'!1:1"]:
                return [[['ID', 'Название папки с фото', 'Модель', 'Цвет']]]
            if ranges == [f"'{TAB}'!C3", f"'{TAB}'!D3", f"'{TAB}'!C4", f"'{TAB}'!D4"]:
                return [[['iPhone 14']], [['фиолетовый']], [['iPhone 14 Plus']], [['фиолетовый']]]
            return super().values(spreadsheet_id, ranges)

    rule = mapping()
    rule['models']['iPhone 13 белый']['expected_model'] = 'iPhone 14'
    rule['models']['iPhone 13 белый']['expected_color'] = 'фиолетовый'
    google = FakeGoogleIdentity()
    project = {'sheet_url': f'https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit'}
    version = {'model': 'iPhone 13 белый', 'folder_name': 'new'}
    try:
        plan_folder_name(google, project, version, rule)
        assert False, 'expected a changed model to be rejected'
    except SheetError as exc:
        assert 'model or color changed' in str(exc)
    assert google.writes == []


def test_google_rate_limit_is_retried(monkeypatch):
    class Response:
        def __init__(self, status):
            self.status_code = status
            self.headers = {}
            self.ok = status == 200

        def json(self):
            return {'ok': True}

    class Session:
        def __init__(self):
            self.calls = 0

        def request(self, *_args, **_kwargs):
            self.calls += 1
            return Response(429 if self.calls == 1 else 200)

    client = object.__new__(GoogleSheetClient)
    client.session = Session()
    delays = []
    monkeypatch.setattr('app.sheets.time.sleep', delays.append)
    assert client._request('GET', 'https://sheets.googleapis.com/test') == {'ok': True}
    assert client.session.calls == 2 and delays == [1]


def test_mapping_rejects_one_row_assigned_to_two_products(tmp_path):
    conflicting = mapping()
    conflicting["models"]["Other product"] = {"sheet": TAB, "ids": ["TEST-2"]}
    path = tmp_path / "mapping.json"
    path.write_text(json.dumps({"project": conflicting}), encoding="utf-8")
    try:
        load_mapping(path, "project")
        assert False, "expected overlapping row ownership to be rejected"
    except SheetError:
        pass


def test_mapping_can_require_ids_for_every_target(tmp_path):
    rule = mapping()
    rule["require_ids"] = True
    rule["models"]["iPhone 13 белый"]["rows"] = [307]
    path = tmp_path / "mapping.json"
    path.write_text(json.dumps({"project": rule}), encoding="utf-8")
    with pytest.raises(SheetError, match="mapping is invalid"):
        load_mapping(path, "project")
    rule["models"]["iPhone 13 белый"].pop("rows")
    path.write_text(json.dumps({"project": rule}), encoding="utf-8")
    assert load_mapping(path, "project")["require_ids"] is True


def test_project_specific_name_template_is_exposed_without_enabling_real_sheet(tmp_path, monkeypatch):
    store = Store(tmp_path)
    project = store.create_project("Нижневартовск", "KingStore",
                                   f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit")
    rule = mapping()
    rule["name_template"] = "{model} - {shop}_{city}_{date_ddmm}"
    config = tmp_path / "sheets.json"
    config.write_text(json.dumps({project["id"]: rule}), encoding="utf-8")
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setenv("AVITO_SHEETS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AVITO_GOOGLE_CREDENTIALS_FILE", str(tmp_path / "key.json"))
    response = TestClient(api.app).get(f"/projects/{project['id']}/storage")
    assert response.status_code == 200
    assert response.json()["name_template"] == rule["name_template"]


def test_output_name_selects_rows_independently_of_input_folder_name():
    rule = mapping()
    old = rule["models"].pop("iPhone 13 белый")
    old["aliases"] = ["iPhone 13 белый"]
    rule["models"]["13-белый"] = old
    rule["name_template"] = "{model} - {shop}_{city}_{date_ddmm}"
    project = {"sheet_url": f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit",
               "city": "Нижневартовск", "shop": "KingStore"}
    version = {"model": "любое имя исходной папки",
               "folder_name": "13-белый - KingStore_Нижневартовск_0712"}
    assert resolve_target_key(project, version, rule) == "13-белый"
    google = FakeGoogle()
    sid, cells, pending = plan_folder_name(google, project, version, rule)
    assert sid == SHEET_ID and len(cells) == 2 and len(pending) == 2
    assert google.writes == []
    bad = {**version, "folder_name": "другая папка - KingStore_Нижневартовск_0712"}
    try:
        resolve_target_key(project, bad, rule)
        assert False, "expected unknown output folder to be rejected"
    except SheetError:
        pass


def test_published_folder_can_sync_sheet_and_older_version_cannot_overwrite(tmp_path, monkeypatch):
    store = Store(tmp_path)
    project = store.create_project("Тест", "Магазин", f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit")
    with (FIXTURES / "main-a.jpg").open("rb") as main, (FIXTURES / "extra-a.jpg").open("rb") as extra:
        batch = store.create_batch_from_files(project["id"], [("iPhone 13 белый", "main.jpg", main)],
                                              [("2.jpg", extra)])
    first = store.build(batch["id"], {"iPhone 13 белый": "iPhone 13 белый — v1"})[0]
    second = store.revise(first["id"], "iPhone 13 белый — v2")
    for version in (first, second):
        store.claim_publication(version["id"], "cloudreve://my/Test/" + version["id"])
        store.finish_publication(version["id"])
    config = tmp_path / "sheets.json"
    config.write_text(json.dumps({project["id"]: mapping()}), encoding="utf-8")
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setenv("AVITO_SHEETS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AVITO_GOOGLE_CREDENTIALS_FILE", str(tmp_path / "key.json"))
    google = FakeGoogle()
    monkeypatch.setattr(api, "GoogleSheetClient", lambda _: google)
    client = TestClient(api.app)

    result = client.post(f"/versions/{second['id']}/sync-sheet")
    assert result.status_code == 200, result.text
    assert result.json()["cells"] == [f"'{TAB}'!B3", f"'{TAB}'!B4"]
    assert client.post(f"/versions/{first['id']}/sync-sheet").status_code == 400
    assert google.cells[f"'{TAB}'!B3"] == second["folder_name"]
