"""Write exact published folder names to explicitly mapped Google Sheets rows."""

from __future__ import annotations

import json
import re
import time
import unicodedata
from pathlib import Path
from urllib.parse import quote

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.service_account import Credentials


class SheetError(RuntimeError):
    pass


def sheet_id_from_url(url: str) -> str:
    match = re.fullmatch(r"https://docs\.google\.com/spreadsheets/d/([\w-]+)(?:/.*)?", url)
    if not match:
        raise SheetError("Project has no valid Google Sheet URL")
    return match.group(1)


def quote_tab(tab: str) -> str:
    return "'" + tab.replace("'", "''") + "'"


def column_name(index: int) -> str:
    result = ""
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        result = chr(65 + remainder) + result
    return result


def load_mapping(path: Path, project_id: str) -> dict | None:
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise SheetError("Google Sheet mapping is unavailable") from None
    mapping = config.get(project_id)
    if mapping is None:
        return None
    if (not isinstance(mapping, dict) or not isinstance(mapping.get("spreadsheet_id"), str)
            or not isinstance(mapping.get("title"), str) or not isinstance(mapping.get("models"), dict)):
        raise SheetError("Google Sheet mapping is invalid")
    template = mapping.get("name_template")
    if not isinstance(mapping.get("sync_images", False), bool):
        raise SheetError("Photo link synchronization setting is invalid")
    if not isinstance(mapping.get("require_ids", False), bool):
        raise SheetError("Product ID requirement is invalid")
    if template is not None:
        if (not isinstance(template, str) or "{model}" not in template
                or "{date_ddmm}" not in template or len(template) > 160
                or re.search(r"\{[^{}]+\}", template.replace("{model}", "").replace("{shop}", "")
                             .replace("{city}", "").replace("{date_ddmm}", ""))):
            raise SheetError("Folder name template is invalid")
    owned_rows = set()
    aliases = {}
    for product, rule in mapping["models"].items():
        if (not isinstance(product, str) or not product or not isinstance(rule, dict)
                or not isinstance(rule.get("sheet"), str) or not rule["sheet"]
                or not isinstance(rule.get("ids", []), list)
                or not isinstance(rule.get("rows", []), list)
                or not (rule.get("ids") or rule.get("rows"))
                or (mapping.get("require_ids", False) and (not rule.get("ids") or rule.get("rows")))
                or any(not isinstance(item, str) or not item for item in rule.get("ids", []))
                or any(not isinstance(row, int) or isinstance(row, bool) or row < 3
                       for row in rule.get("rows", []))):
            raise SheetError("Google Sheet product mapping is invalid")
        if not isinstance(rule.get("allow_shared_previous_name", False), bool):
            raise SheetError("Shared old folder setting is invalid")
        if ("expected_model" in rule) != ("expected_color" in rule):
            raise SheetError("Expected model and color must be paired")
        if ("expected_model" in rule and
                (not isinstance(rule["expected_model"], str) or not rule["expected_model"]
                 or not isinstance(rule["expected_color"], str) or not rule["expected_color"])):
            raise SheetError("Expected model and color are invalid")
        for item in rule.get("ids", []):
            key = (rule["sheet"], ("id", item))
            if key in owned_rows:
                raise SheetError("A Google Sheet row is mapped to more than one product")
            owned_rows.add(key)
        for row in rule.get("rows", []):
            key = (rule["sheet"], ("row", row))
            if key in owned_rows:
                raise SheetError("A Google Sheet row is mapped to more than one product")
            owned_rows.add(key)
        candidate_aliases = [product, *rule.get("aliases", [])]
        if (not isinstance(rule.get("aliases", []), list)
                or any(not isinstance(alias, str) or not alias for alias in candidate_aliases)):
            raise SheetError("Product aliases are invalid")
        for alias in candidate_aliases:
            normalized = unicodedata.normalize("NFC", alias).casefold().strip()
            if normalized in aliases and aliases[normalized] != product:
                raise SheetError("Product alias matches more than one folder")
            aliases[normalized] = product
    return mapping


def resolve_target_key(project: dict, version: dict, mapping: dict) -> str:
    template = mapping.get("name_template")
    candidate = version["model"]
    if template:
        pieces = re.split(r"(\{model\}|\{shop\}|\{city\}|\{date_ddmm\})", template)
        pattern = "".join({"{model}": r"(?P<model>.+?)", "{shop}": re.escape(project["shop"]),
                           "{city}": re.escape(project["city"]), "{date_ddmm}": r"\d{4}"}.get(piece, re.escape(piece))
                          for piece in pieces)
        match = re.fullmatch(pattern + r"(?: \(\d+\))?", version["folder_name"])
        if not match:
            raise SheetError("Folder name does not match this project's naming pattern")
        candidate = match.group("model")
    normalized = unicodedata.normalize("NFC", candidate).casefold().strip()
    matches = [key for key, rule in mapping["models"].items()
               if normalized in {unicodedata.normalize("NFC", alias).casefold().strip()
                                 for alias in [key, *rule.get("aliases", [])]}]
    if len(matches) != 1:
        raise SheetError("No unique Sheet row mapping for this prepared folder")
    return matches[0]


class GoogleSheetClient:
    def __init__(self, credentials_file: Path):
        credentials = Credentials.from_service_account_file(
            str(credentials_file), scopes=["https://www.googleapis.com/auth/spreadsheets"])
        self.session = AuthorizedSession(credentials)

    def _request(self, method: str, url: str, **kwargs):
        for attempt in range(7):
            try:
                response = self.session.request(method, url, timeout=30, **kwargs)
                if response.status_code in {429, 500, 502, 503, 504} and attempt < 6:
                    retry_after = response.headers.get("Retry-After")
                    delay = min(60, 2 ** attempt)
                    if retry_after and retry_after.isdigit():
                        delay = min(60, max(delay, int(retry_after)))
                    time.sleep(delay)
                    continue
                if not response.ok:
                    if response.status_code == 403:
                        raise SheetError("Server account cannot edit the Google Sheet")
                    raise SheetError(f"Google Sheets returned HTTP {response.status_code}")
                return response.json()
            except SheetError:
                raise
            except Exception:
                raise SheetError("Google Sheets request failed") from None

    def metadata(self, spreadsheet_id: str):
        return self._request("GET", f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}",
                             params={"fields": "spreadsheetId,properties(title),sheets(properties(title,sheetId,gridProperties(rowCount,columnCount)))"})

    def values(self, spreadsheet_id: str, ranges: list[str]):
        params = [("ranges", item) for item in ranges]
        params.append(("valueRenderOption", "FORMULA"))
        data = self._request("GET", f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values:batchGet",
                             params=params)
        return [item.get("values", []) for item in data.get("valueRanges", [])]

    def write(self, spreadsheet_id: str, updates: list[tuple[str, str]]):
        result = self._request("POST", f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values:batchUpdate",
                               json={"valueInputOption": "RAW", "data": [
                                   {"range": cell, "values": [[name]]} for cell, name in updates
                               ]})
        if result.get("totalUpdatedCells") != len(updates):
            raise SheetError("Google Sheets did not acknowledge every target cell")


def plan_folder_name(client: GoogleSheetClient, project: dict, version: dict, mapping: dict,
                     previous_names: set[str] | None = None) -> tuple[str, list[str], list[tuple[str, str]]]:
    spreadsheet_id = mapping["spreadsheet_id"]
    if sheet_id_from_url(project["sheet_url"]) != spreadsheet_id:
        raise SheetError("Project Sheet URL does not match the permitted test Sheet")
    model_mapping = mapping["models"].get(resolve_target_key(project, version, mapping))
    if not isinstance(model_mapping, dict) or not isinstance(model_mapping.get("sheet"), str):
        raise SheetError("No row mapping for this product")
    expected_ids = model_mapping.get("ids", [])
    explicit_rows = model_mapping.get("rows", [])
    if (not isinstance(expected_ids, list) or not isinstance(explicit_rows, list)
            or not (expected_ids or explicit_rows) or len(set(expected_ids)) != len(expected_ids)):
        raise SheetError("Product row IDs are invalid")
    meta = client.metadata(spreadsheet_id)
    if meta.get("spreadsheetId") != spreadsheet_id or meta.get("properties", {}).get("title") != mapping["title"]:
        raise SheetError("Google Sheet identity changed")
    tab = model_mapping["sheet"]
    sheet = next((s for s in meta.get("sheets", []) if s.get("properties", {}).get("title") == tab), None)
    if not sheet:
        raise SheetError("Mapped Google Sheet tab is missing")
    rows = sheet["properties"]["gridProperties"]["rowCount"]
    headers = client.values(spreadsheet_id, [f"{quote_tab(tab)}!1:1"])[0]
    headers = headers[0] if headers else []
    if headers.count("ID") != 1 or headers.count("Название папки с фото") != 1:
        raise SheetError("Google Sheet headers are missing or ambiguous")
    id_col = column_name(headers.index("ID"))
    name_col = column_name(headers.index("Название папки с фото"))
    id_values = client.values(spreadsheet_id, [f"{quote_tab(tab)}!{id_col}3:{id_col}{rows}"])[0]
    found = {}
    for row_number, values in enumerate(id_values, 3):
        if values and values[0] in expected_ids:
            if values[0] in found:
                raise SheetError("Product ID appears more than once in the Sheet")
            found[values[0]] = row_number
    if set(found) != set(expected_ids):
        raise SheetError("Some mapped product IDs are missing from the Sheet")
    selected_rows = [found[item] for item in expected_ids]
    for row_number in explicit_rows:
        if (not isinstance(row_number, int) or isinstance(row_number, bool)
                or row_number < 3 or row_number > rows or row_number in selected_rows):
            raise SheetError("An explicitly mapped row is invalid")
        if row_number - 3 < len(id_values) and id_values[row_number - 3]:
            raise SheetError("An explicitly mapped row now has an ID")
        selected_rows.append(row_number)
    if "expected_model" in model_mapping:
        if headers.count("Модель") != 1 or headers.count("Цвет") != 1:
            raise SheetError("Google Sheet model or color column is missing or ambiguous")
        model_col = column_name(headers.index("Модель"))
        color_col = column_name(headers.index("Цвет"))
        ranges = [f"{quote_tab(tab)}!{column}{row}" for row in selected_rows
                  for column in (model_col, color_col)]
        values = client.values(spreadsheet_id, ranges)
        if len(values) != len(ranges):
            raise SheetError("Could not inspect every model and color cell")
        for offset in range(0, len(values), 2):
            model_value = values[offset]
            color_value = values[offset + 1]
            if (not model_value or not model_value[0]
                    or not color_value or not color_value[0]
                    or model_value[0][0] != model_mapping["expected_model"]
                    or color_value[0][0] != model_mapping["expected_color"]):
                raise SheetError("A mapped row's model or color changed")
    cells = [f"{quote_tab(tab)}!{name_col}{row}" for row in selected_rows]
    current = client.values(spreadsheet_id, cells)
    if len(current) != len(cells):
        raise SheetError("Could not inspect every target cell")
    if any(value and value[0] and isinstance(value[0][0], str) and value[0][0].startswith("=") for value in current):
        raise SheetError("A target cell contains a formula")
    original_name = model_mapping.get("expected_folder_name")
    if original_name is not None:
        if not isinstance(original_name, str) or not original_name:
            raise SheetError("Expected current folder name is invalid")
        allowed = {original_name, version["folder_name"]} | (previous_names or set())
        if any(not value or not value[0] or value[0][0] not in allowed for value in current):
            raise SheetError("A mapped row now has an unexpected folder name")
        if not model_mapping.get("allow_shared_previous_name", False):
            all_names = client.values(spreadsheet_id, [f"{quote_tab(tab)}!{name_col}3:{name_col}{rows}"])[0]
            related_rows = {row for row, value in enumerate(all_names, 3)
                            if value and value[0] in allowed}
            if related_rows != set(selected_rows):
                raise SheetError("Other rows still refer to the same photo folder")
    pending = [(cell, version["folder_name"]) for cell, value in zip(cells, current)
               if not value or not value[0] or value[0][0] != version["folder_name"]]
    return spreadsheet_id, cells, pending


def sync_folder_name(client: GoogleSheetClient, project: dict, version: dict, mapping: dict,
                     previous_names: set[str] | None = None) -> list[str]:
    spreadsheet_id, cells, pending = plan_folder_name(client, project, version, mapping, previous_names)
    if pending:
        client.write(spreadsheet_id, pending)
    after = client.values(spreadsheet_id, cells)
    if len(after) != len(cells) or any(not value or not value[0] or value[0][0] != version["folder_name"] for value in after):
        raise SheetError("Google Sheet values did not match after writing")
    return cells


def plan_photo_columns(client: GoogleSheetClient, project: dict, version: dict, mapping: dict,
                       image_urls: list[str] | None = None,
                       previous_names: set[str] | None = None) -> tuple[str, list[str], list[tuple[str, str]]]:
    spreadsheet_id, name_cells, pending = plan_folder_name(client, project, version, mapping, previous_names)
    tab = mapping["models"][resolve_target_key(project, version, mapping)]["sheet"]
    headers = client.values(spreadsheet_id, [f"{quote_tab(tab)}!1:1"])[0][0]
    image_headers = [i for i, header in enumerate(headers)
                     if header.strip().startswith("Ссылка(и) на фото")]
    if len(image_headers) != 1:
        raise SheetError("Google Sheet photo link column is missing or ambiguous")
    image_col = column_name(image_headers[0])
    row_numbers = [re.search(r"\d+$", cell).group() for cell in name_cells]
    image_cells = [f"{quote_tab(tab)}!{image_col}{row}" for row in row_numbers]
    current = client.values(spreadsheet_id, image_cells)
    if len(current) != len(image_cells):
        raise SheetError("Could not inspect every photo link cell")
    if any(value and value[0] and isinstance(value[0][0], str) and value[0][0].startswith("=")
           for value in current):
        raise SheetError("A photo link cell contains a formula")
    if image_urls is not None:
        if (not image_urls or len(set(image_urls)) != len(image_urls)
                or any(not isinstance(url, str) or not url.startswith("https://")
                       or "\n" in url or "\r" in url for url in image_urls)):
            raise SheetError("Published photo links are invalid")
        joined = "\n".join(image_urls)
        pending.extend((cell, joined) for cell, value in zip(image_cells, current)
                       if not value or not value[0] or value[0][0] != joined)
    return spreadsheet_id, name_cells + image_cells, pending


def sync_photo_columns(client: GoogleSheetClient, project: dict, version: dict, mapping: dict,
                       image_urls: list[str], previous_names: set[str] | None = None) -> list[str]:
    spreadsheet_id, cells, pending = plan_photo_columns(
        client, project, version, mapping, image_urls, previous_names)
    if pending:
        client.write(spreadsheet_id, pending)
    after = client.values(spreadsheet_id, cells)
    image_start = len(cells) // 2
    expected = [version["folder_name"]] * image_start + ["\n".join(image_urls)] * image_start
    if len(after) != len(cells) or any(not value or not value[0] or value[0][0] != wanted
                                      for value, wanted in zip(after, expected)):
        raise SheetError("Google Sheet photo fields did not match after writing")
    return cells


