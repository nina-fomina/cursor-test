#!/usr/bin/env python3
"""Import CSV exports into METEOR/OpenProject work packages.

This CLI is tailored for the "Поддержка" project and supports:
- problem imports
- configuration item imports
- dry-run / validation mode
- sample mode (e.g. one row per category)
- creation mode with an explicit confirmation flag
"""

from __future__ import annotations

import argparse
import base64
import csv
import json
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib import error, parse, request


DEFAULT_API_URL = "https://avg.u-meteor.ru/op/api/v3"
DEFAULT_PROJECT_ID = 325
DEFAULT_REPORT_ROOT = Path("import/output")
DEFAULT_INPUT_CANDIDATES = [
    Path("/home/ubuntu/.cursor/projects/workspace/uploads"),
    Path("/root/.cursor/projects/workspace/uploads"),
    Path("import/input"),
]

TYPE_PROBLEM = 113
TYPE_CI = 114

CATEGORY_PROBLEMS = "problems"
CATEGORY_CHARGING = "charging"
CATEGORY_ROBOTS = "robots"
CATEGORY_PRINTERS = "printers"
CATEGORY_PERIPHERALS = "peripherals"

CATEGORY_ORDER = [
    CATEGORY_PROBLEMS,
    CATEGORY_CHARGING,
    CATEGORY_ROBOTS,
    CATEGORY_PRINTERS,
    CATEGORY_PERIPHERALS,
]

CATEGORY_LABELS = {
    CATEGORY_PROBLEMS: "Проблема",
    CATEGORY_CHARGING: "Зарядная станция",
    CATEGORY_ROBOTS: "Робот-погрузчик",
    CATEGORY_PRINTERS: "Принтер",
    CATEGORY_PERIPHERALS: "Периферийное устройство",
}

CI_TYPE_BY_CATEGORY = {
    CATEGORY_CHARGING: "Зарядная станция",
    CATEGORY_ROBOTS: "Робот-погрузчик",
    CATEGORY_PRINTERS: "Принтер",
    CATEGORY_PERIPHERALS: "Периферийное устройство",
}

PROBLEM_PRIORITY_MAP = {
    "Низкий": "Низкий",
    "Средний": "Обычный",
    "Высокий": "Высокий",
    "Критический": "Срочный",
}

PROBLEM_STATUS_MAP = {
    "Новая": "Новая",
    "Назначена": "Анализ инцидента",
    "Решена": "Решено",
    "Закрыта": "Закрыто",
}

PROBLEM_PRODUCT_MAP = {
    "Аккумулятор": "Аккумулятор",
    "ВМС": "ВМС",
    "Груз": "Груз",
    "ЗУ": "Зарядная станция",
    "Зарядка": "Зарядная станция",
    "Инвентаризатор": "Инвентаризатор",
    "Карта": "Карта",
    "Паллетайзер": "Паллетайзер",
    "Полотеры": "Робот-полотёр",
    "Приложение": "Приложение",
    "Робот": "Робот",
    "Робот, ЗУ": None,
    "Робот-полотёр": "Робот-полотёр",
    "Трафик-контроль": "Трафик-контроль",
}

ROBOT_MODEL_MAP = {
    "AK1416": "АК1416",
    "AK1416-2": "АK1416-2",
    "AK2000-2": "АК2000-2",
    "C1": "С1",
    "АК2000": "АК2000",
    "АК2000.2": "AK2000.2",
}

CI_STATUS_DEFAULT = "В эксплуатации"
CI_STATUS_MAP = {
    "Исправен": "В эксплуатации",
    "Эксплуатация": "В эксплуатации",
}

DATE_FORMATS = [
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d",
    "%d.%m.%Y %H:%M:%S",
    "%d.%m.%Y",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d",
]

TITLE_ROW_PREFIXES = {"Tаблица 1", "Таблица 1"}
LOOKUP_WARNING_PREFIX = "lookup-warning"


class ApiError(RuntimeError):
    """API request failed."""


@dataclass
class CsvRow:
    source_path: Path
    category: str
    row_number: int
    headers: Sequence[str]
    values: Sequence[str]
    _index: Dict[str, List[int]] = field(init=False)

    def __post_init__(self) -> None:
        index: Dict[str, List[int]] = defaultdict(list)
        for idx, header in enumerate(self.headers):
            index[header].append(idx)
        self._index = dict(index)

    def get(self, header: str) -> str:
        for idx in self._index.get(header, []):
            if idx < len(self.values):
                value = self.values[idx].strip()
                if value:
                    return value
        return ""


@dataclass
class ImportRecord:
    source_path: str
    category: str
    row_number: int
    subject: str = ""
    status: str = "pending"
    warnings: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    validation_errors: Dict[str, str] = field(default_factory=dict)
    created_id: Optional[int] = None
    payload: Optional[Dict[str, Any]] = None

    def to_json(self) -> Dict[str, Any]:
        return {
            "source_path": self.source_path,
            "category": self.category,
            "row_number": self.row_number,
            "subject": self.subject,
            "status": self.status,
            "warnings": self.warnings,
            "errors": self.errors,
            "validation_errors": self.validation_errors,
            "created_id": self.created_id,
            "payload": self.payload,
        }


class OpenProjectClient:
    """Tiny OpenProject API client using the standard library."""

    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        token = base64.b64encode(f"apikey:{api_key}".encode("utf-8")).decode("ascii")
        self._auth_header = f"Basic {token}"

    def _request(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        accept: str = "application/hal+json",
    ) -> Dict[str, Any]:
        url = f"{self.base_url}/{path.lstrip('/')}"
        data = None
        headers = {
            "Authorization": self._auth_header,
            "Accept": accept,
        }
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = request.Request(url, data=data, method=method.upper(), headers=headers)
        try:
            with request.urlopen(req, timeout=30) as resp:
                body = resp.read().decode("utf-8")
                if not body:
                    return {}
                return json.loads(body)
        except error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            message = raw
            try:
                parsed = json.loads(raw)
                message = parsed.get("message", raw)
            except json.JSONDecodeError:
                pass
            raise ApiError(f"{method} {url} failed: {exc.code} {message}") from exc
        except error.URLError as exc:
            raise ApiError(f"{method} {url} failed: {exc.reason}") from exc

    def get_create_form(self, project_id: int, type_id: int) -> Dict[str, Any]:
        payload = {
            "_links": {
                "type": {"href": f"/op/api/v3/types/{type_id}"},
                "project": {"href": f"/op/api/v3/projects/{project_id}"},
            }
        }
        return self._request(
            "POST",
            f"projects/{project_id}/work_packages/form",
            payload=payload,
        )

    def validate_payload(self, project_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request(
            "POST",
            f"projects/{project_id}/work_packages/form",
            payload=payload,
        )

    def create_work_package(
        self,
        project_id: int,
        payload: Dict[str, Any],
        notify: bool = False,
    ) -> Dict[str, Any]:
        query = parse.urlencode({"notify": "true" if notify else "false"})
        return self._request(
            "POST",
            f"projects/{project_id}/work_packages?{query}",
            payload=payload,
        )

    def get_available_assignees(self, project_id: int) -> Dict[str, Any]:
        return self._request("GET", f"projects/{project_id}/available_assignees")


@dataclass
class Lookups:
    problem_statuses: Dict[str, str]
    problem_priorities: Dict[str, str]
    problem_products: Dict[str, str]
    ci_statuses: Dict[str, str]
    ci_organizations: Dict[str, str]
    ci_types: Dict[str, str]
    ci_models: Dict[str, str]
    ci_brands: Dict[str, str]
    assignees: Dict[str, str]


def extract_lookup_map(form: Dict[str, Any], field_name: str) -> Dict[str, str]:
    schema = form["_embedded"]["schema"]
    field = schema[field_name]
    allowed = field.get("_embedded", {}).get("allowedValues", [])
    result: Dict[str, str] = {}
    for item in allowed:
        label = (
            item.get("value")
            or item.get("name")
            or item.get("_links", {}).get("self", {}).get("title")
        )
        href = item.get("_links", {}).get("self", {}).get("href")
        if label and href:
            result[label] = href
    return result


def build_lookups(client: OpenProjectClient, project_id: int) -> Lookups:
    problem_form = client.get_create_form(project_id, TYPE_PROBLEM)
    ci_form = client.get_create_form(project_id, TYPE_CI)
    assignees_raw = client.get_available_assignees(project_id)
    assignees: Dict[str, str] = {}
    for user in assignees_raw.get("_embedded", {}).get("elements", []):
        name = user.get("name")
        href = user.get("_links", {}).get("self", {}).get("href")
        if name and href:
            assignees[name] = href

    return Lookups(
        problem_statuses=extract_lookup_map(problem_form, "status"),
        problem_priorities=extract_lookup_map(problem_form, "priority"),
        problem_products=extract_lookup_map(problem_form, "customField186"),
        ci_statuses=extract_lookup_map(ci_form, "status"),
        ci_organizations=extract_lookup_map(ci_form, "customField180"),
        ci_types=extract_lookup_map(ci_form, "customField186"),
        ci_models=extract_lookup_map(ci_form, "customField209"),
        ci_brands=extract_lookup_map(ci_form, "customField210"),
        assignees=assignees,
    )


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--api-url",
        default=DEFAULT_API_URL,
        help=f"OpenProject API base URL (default: {DEFAULT_API_URL})",
    )
    parser.add_argument(
        "--api-key-env",
        default="AVG_API_KEY",
        help="Environment variable with the API key (default: AVG_API_KEY)",
    )
    parser.add_argument(
        "--project-id",
        type=int,
        default=DEFAULT_PROJECT_ID,
        help=f"OpenProject project ID (default: {DEFAULT_PROJECT_ID})",
    )
    parser.add_argument(
        "--input-dir",
        type=Path,
        help="Directory with CSV files. If omitted, the script will auto-discover uploads.",
    )
    parser.add_argument(
        "--csv",
        action="append",
        type=Path,
        help="Explicit CSV file path. Can be passed multiple times.",
    )
    parser.add_argument(
        "--sample-per-category",
        type=int,
        default=0,
        help="Limit import to the first N rows in each detected category.",
    )
    parser.add_argument(
        "--skip-category",
        action="append",
        default=[],
        metavar="CATEGORY=N",
        help=(
            "Skip the first N rows for a category before sampling/importing. "
            "Can be passed multiple times, e.g. --skip-category problems=5."
        ),
    )
    parser.add_argument(
        "--no-validate",
        action="store_true",
        help="Skip POST /form validation requests.",
    )
    parser.add_argument(
        "--create",
        action="store_true",
        help="Actually create work packages instead of dry-run only.",
    )
    parser.add_argument(
        "--confirm-create",
        action="store_true",
        help="Required together with --create to avoid accidental imports.",
    )
    parser.add_argument(
        "--notify",
        action="store_true",
        help="Send notifications when creating work packages.",
    )
    parser.add_argument(
        "--report-root",
        type=Path,
        default=DEFAULT_REPORT_ROOT,
        help=f"Directory for JSONL reports (default: {DEFAULT_REPORT_ROOT})",
    )
    return parser.parse_args(argv)


def ensure_create_is_confirmed(args: argparse.Namespace) -> None:
    if args.create and not args.confirm_create:
        raise SystemExit("--create requires --confirm-create")


def parse_skip_category_args(raw_items: Sequence[str]) -> Dict[str, int]:
    result: Dict[str, int] = {}
    for raw in raw_items:
        if "=" not in raw:
            raise SystemExit(
                f"Invalid --skip-category value {raw!r}. Expected format CATEGORY=N."
            )
        category, count_str = raw.split("=", 1)
        category = category.strip()
        if category not in CATEGORY_LABELS:
            allowed = ", ".join(sorted(CATEGORY_LABELS))
            raise SystemExit(
                f"Unknown category {category!r} in --skip-category. Allowed: {allowed}"
            )
        try:
            count = int(count_str)
        except ValueError as exc:
            raise SystemExit(
                f"Invalid skip count {count_str!r} in --skip-category {raw!r}"
            ) from exc
        if count < 0:
            raise SystemExit(f"Skip count must be >= 0 in --skip-category {raw!r}")
        result[category] = count
    return result


def discover_csv_files(args: argparse.Namespace) -> List[Path]:
    if args.csv:
        files = [path.resolve() for path in args.csv]
    elif args.input_dir:
        files = sorted(args.input_dir.resolve().glob("*.csv"))
    else:
        files = []
        for candidate in DEFAULT_INPUT_CANDIDATES:
            if candidate.exists():
                matches = sorted(candidate.glob("*.csv"))
                if matches:
                    files = [path.resolve() for path in matches]
                    break
    if not files:
        raise SystemExit("No CSV files found. Use --input-dir or --csv.")
    return files


def read_csv_rows(path: Path) -> Tuple[List[str], List[List[str]]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle))
    if rows and len(rows[0]) == 1 and rows[0][0] in TITLE_ROW_PREFIXES:
        rows = rows[1:]
    if not rows:
        raise ValueError(f"{path} is empty")
    return rows[0], rows[1:]


def detect_category(headers: Sequence[str]) -> str:
    header_set = set(headers)
    if "Статус обработки" in header_set:
        return CATEGORY_PROBLEMS
    if "Serialnumber" in header_set:
        return CATEGORY_ROBOTS
    if "Модель->Тип устройства" in header_set:
        return CATEGORY_PERIPHERALS
    if "Номер актива" in header_set:
        return CATEGORY_PRINTERS
    if "Неисправность" in header_set and "IP-адрес" in header_set:
        return CATEGORY_CHARGING
    raise ValueError(f"Unable to detect CSV category from headers: {headers}")


def load_rows(paths: Iterable[Path]) -> Dict[str, List[CsvRow]]:
    grouped: Dict[str, List[CsvRow]] = defaultdict(list)
    for path in paths:
        headers, rows = read_csv_rows(path)
        category = detect_category(headers)
        for idx, row in enumerate(rows, start=2):
            grouped[category].append(
                CsvRow(
                    source_path=path,
                    category=category,
                    row_number=idx,
                    headers=headers,
                    values=row,
                )
            )
    return grouped


def sample_rows(grouped_rows: Dict[str, List[CsvRow]], sample_per_category: int) -> Dict[str, List[CsvRow]]:
    if sample_per_category <= 0:
        return grouped_rows
    sampled: Dict[str, List[CsvRow]] = {}
    for category, rows in grouped_rows.items():
        sampled[category] = rows[:sample_per_category]
    return sampled


def skip_rows(
    grouped_rows: Dict[str, List[CsvRow]],
    skip_counts: Dict[str, int],
) -> Dict[str, List[CsvRow]]:
    if not skip_counts:
        return grouped_rows
    skipped: Dict[str, List[CsvRow]] = {}
    for category, rows in grouped_rows.items():
        skip = skip_counts.get(category, 0)
        skipped[category] = rows[skip:]
    return skipped


def parse_date(value: str) -> Optional[str]:
    raw = value.strip()
    if not raw:
        return None
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def set_date_field(
    payload: Dict[str, Any],
    row: CsvRow,
    record: ImportRecord,
    target_field: str,
    *source_columns: str,
) -> None:
    for source_column in source_columns:
        raw = row.get(source_column)
        if not raw:
            continue
        parsed = parse_date(raw)
        if parsed:
            payload[target_field] = parsed
            return
        record.warnings.append(
            f"date-warning: could not parse '{raw}' from '{source_column}' for '{target_field}'"
        )
        return


def parse_model_and_serial(value: str) -> Tuple[str, Optional[str]]:
    raw = value.strip()
    if not raw:
        return "", None
    match = re.match(r"^(?P<model>.+?)\s*\((?P<serial>.+)\)\s*$", raw)
    if not match:
        return raw, None
    return match.group("model").strip(), match.group("serial").strip()


def split_problem_text(raw: str) -> Tuple[str, str]:
    text = raw.strip()
    if not text:
        return "", ""
    match = re.search(r"(Обходное решение\s*:|Решение\s*:)", text, flags=re.IGNORECASE)
    if not match:
        return text, ""
    checklist = text[: match.start()].strip()
    resolution = text[match.start() :].strip()
    return checklist, resolution


def markdown_field(value: str) -> Dict[str, str]:
    return {"format": "markdown", "raw": value}


def join_description(description: str, comment: str) -> str:
    parts = []
    if description.strip():
        parts.append(description.strip())
    if comment.strip():
        parts.append(f"Комментарий:\n{comment.strip()}")
    return "\n\n".join(parts)


def format_ci_subject(subject: str, organization: str) -> str:
    base_subject = subject.strip().replace("_VSHK", "")
    org = organization.strip()
    if not base_subject or not org:
        return base_subject
    prefix = f"[{org}] "
    if base_subject.startswith(prefix):
        return base_subject
    return f"{prefix}{base_subject}"


def format_problem_subject(subject: str, source_number: str) -> str:
    base_subject = subject.strip()
    number = source_number.strip()
    if not base_subject or not number:
        return base_subject
    suffix = f" [{number}]"
    if base_subject.endswith(suffix):
        return base_subject
    return f"{base_subject}{suffix}"


def set_link(
    links: Dict[str, Any],
    field_name: str,
    lookup: Dict[str, str],
    label: str,
    record: ImportRecord,
    *,
    required: bool,
    source_label: Optional[str] = None,
) -> None:
    href = lookup.get(label)
    if href:
        links[field_name] = {"href": href}
        return
    source = source_label or label
    message = f"{LOOKUP_WARNING_PREFIX}: '{source}' not found for {field_name}"
    if required:
        record.errors.append(message)
    else:
        record.warnings.append(message)


def ci_status_name(row: CsvRow) -> str:
    if row.get("Устаревший") == "Да" or row.get("Дата устаревания"):
        return "Не эксплуатируется"
    source_status = row.get("Статус")
    return CI_STATUS_MAP.get(source_status, CI_STATUS_DEFAULT)


def build_problem_payload(row: CsvRow, lookups: Lookups, project_id: int) -> ImportRecord:
    record = ImportRecord(
        source_path=str(row.source_path),
        category=row.category,
        row_number=row.row_number,
    )
    subject = format_problem_subject(row.get("Название"), row.get("Номер"))
    record.subject = subject
    if not subject:
        record.errors.append("missing subject")
        return record

    payload: Dict[str, Any] = {
        "subject": subject,
        "_links": {
            "project": {"href": f"/op/api/v3/projects/{project_id}"},
            "type": {"href": f"/op/api/v3/types/{TYPE_PROBLEM}"},
        },
    }
    links = payload["_links"]

    source_priority = row.get("Приоритет")
    target_priority = PROBLEM_PRIORITY_MAP.get(source_priority)
    if not target_priority:
        record.errors.append(f"unmapped problem priority: {source_priority!r}")
    else:
        set_link(links, "priority", lookups.problem_priorities, target_priority, record, required=True)

    source_status = row.get("Статус")
    target_status = PROBLEM_STATUS_MAP.get(source_status)
    if not target_status:
        record.errors.append(f"unmapped problem status: {source_status!r}")
    else:
        set_link(links, "status", lookups.problem_statuses, target_status, record, required=True)

    source_product = row.get("Продукт")
    if source_product:
        target_product = PROBLEM_PRODUCT_MAP.get(source_product, source_product)
        if target_product is None:
            record.warnings.append(
                "lookup-warning: multi-value product 'Робот, ЗУ' cannot be represented in a single METEOR field"
            )
        else:
            set_link(
                links,
                "customField186",
                lookups.problem_products,
                target_product,
                record,
                required=False,
                source_label=source_product,
            )

    assignee_name = row.get("Агент->Полное название")
    if assignee_name:
        href = lookups.assignees.get(assignee_name)
        if href:
            links["assignee"] = {"href": href}
        else:
            record.warnings.append(
                f"{LOOKUP_WARNING_PREFIX}: assignee '{assignee_name}' is not available in project {project_id}"
            )

    checklist, resolution = split_problem_text(row.get("Описание"))
    if checklist:
        payload["customField187"] = markdown_field(checklist)
    if resolution:
        payload["customField222"] = markdown_field(resolution)

    record.payload = payload
    return record


def build_ci_payload(row: CsvRow, lookups: Lookups, project_id: int) -> ImportRecord:
    record = ImportRecord(
        source_path=str(row.source_path),
        category=row.category,
        row_number=row.row_number,
    )
    organization = row.get("Организация->Название")
    subject = format_ci_subject(row.get("Название"), organization)
    record.subject = subject
    if not subject:
        record.errors.append("missing subject")
        return record

    payload: Dict[str, Any] = {
        "subject": subject,
        "_links": {
            "project": {"href": f"/op/api/v3/projects/{project_id}"},
            "type": {"href": f"/op/api/v3/types/{TYPE_CI}"},
        },
    }
    links = payload["_links"]

    ci_type = CI_TYPE_BY_CATEGORY[row.category]
    set_link(links, "customField186", lookups.ci_types, ci_type, record, required=True)

    if organization:
        set_link(
            links,
            "customField180",
            lookups.ci_organizations,
            organization,
            record,
            required=True,
        )

    status_name = ci_status_name(row)
    set_link(links, "status", lookups.ci_statuses, status_name, record, required=True)

    if row.category == CATEGORY_CHARGING:
        model_raw = row.get("Модель")
        model_name, serial_name = parse_model_and_serial(model_raw)
        if model_name:
            set_link(
                links,
                "customField209",
                lookups.ci_models,
                model_name,
                record,
                required=True,
                source_label=model_raw,
            )
        if serial_name:
            payload["customField207"] = serial_name
        if row.get("IP-адрес"):
            payload["customField223"] = row.get("IP-адрес")
        description = join_description(row.get("Описание"), row.get("Комментарий"))
        if description:
            payload["description"] = markdown_field(description)
        set_date_field(payload, row, record, "customField211", "Дата поставки заказчику")
        set_date_field(payload, row, record, "customField212", "Дата ввода в эксплуатацию")
        set_date_field(payload, row, record, "customField213", "Окончание гарантии")
        set_date_field(payload, row, record, "customField214", "Дата устаревания")
    elif row.category == CATEGORY_ROBOTS:
        model_raw = row.get("Модель")
        model_name = ROBOT_MODEL_MAP.get(model_raw, model_raw)
        if model_name:
            set_link(
                links,
                "customField209",
                lookups.ci_models,
                model_name,
                record,
                required=True,
                source_label=model_raw,
            )
        brand_name = row.get("Бренд")
        if brand_name:
            set_link(
                links,
                "customField210",
                lookups.ci_brands,
                brand_name,
                record,
                required=True,
            )
        if row.get("Serialnumber"):
            payload["customField207"] = row.get("Serialnumber")
        if row.get("IP-адрес"):
            payload["customField223"] = row.get("IP-адрес")
        description = join_description(row.get("Описание"), row.get("Комментарий"))
        if description:
            payload["description"] = markdown_field(description)
        set_date_field(
            payload,
            row,
            record,
            "customField211",
            "Дата поставки Заказчику",
            "Дата поставки заказчику",
        )
        set_date_field(payload, row, record, "customField212", "Дата ввода в эксплуатацию")
        set_date_field(payload, row, record, "customField213", "Окончание гарантии")
    elif row.category == CATEGORY_PRINTERS:
        brand_name = row.get("Бренд->Название")
        if brand_name:
            set_link(links, "customField210", lookups.ci_brands, brand_name, record, required=True)
        model_name = row.get("Модель->Название")
        if model_name:
            set_link(links, "customField209", lookups.ci_models, model_name, record, required=True)
        if row.get("Серийный номер"):
            payload["customField207"] = row.get("Серийный номер")
        if row.get("Расположение->Название"):
            payload["customField208"] = row.get("Расположение->Название")
        if row.get("Описание"):
            payload["description"] = markdown_field(row.get("Описание"))
        set_date_field(payload, row, record, "customField211", "Дата приобретения")
        set_date_field(payload, row, record, "customField212", "Дата ввода в эксплуатацию")
        set_date_field(payload, row, record, "customField213", "Окончание гарантии")
        set_date_field(payload, row, record, "customField214", "Дата устаревания")
    elif row.category == CATEGORY_PERIPHERALS:
        brand_name = row.get("Бренд->Название")
        if brand_name:
            set_link(links, "customField210", lookups.ci_brands, brand_name, record, required=True)
        model_name = row.get("Модель->Название")
        if model_name:
            set_link(links, "customField209", lookups.ci_models, model_name, record, required=True)
        if row.get("Серийный номер"):
            payload["customField207"] = row.get("Серийный номер")
        if row.get("Расположение->Название"):
            payload["customField208"] = row.get("Расположение->Название")
        if row.get("Описание"):
            payload["description"] = markdown_field(row.get("Описание"))
        set_date_field(payload, row, record, "customField211", "Дата приобретения")
        set_date_field(payload, row, record, "customField212", "Дата ввода в эксплуатацию")
        set_date_field(payload, row, record, "customField213", "Окончание гарантии")
        set_date_field(payload, row, record, "customField214", "Дата устаревания")
    else:
        record.errors.append(f"unsupported CI category: {row.category}")

    record.payload = payload
    return record


def build_payload(row: CsvRow, lookups: Lookups, project_id: int) -> ImportRecord:
    if row.category == CATEGORY_PROBLEMS:
        return build_problem_payload(row, lookups, project_id)
    return build_ci_payload(row, lookups, project_id)


def flatten_validation_errors(response: Dict[str, Any]) -> Dict[str, str]:
    raw_errors = response.get("_embedded", {}).get("validationErrors", {})
    flattened: Dict[str, str] = {}
    for key, value in raw_errors.items():
        if isinstance(value, dict):
            flattened[key] = value.get("message", json.dumps(value, ensure_ascii=False))
        else:
            flattened[key] = str(value)
    return flattened


def process_records(
    grouped_rows: Dict[str, List[CsvRow]],
    client: OpenProjectClient,
    lookups: Lookups,
    args: argparse.Namespace,
) -> List[ImportRecord]:
    records: List[ImportRecord] = []
    for category in CATEGORY_ORDER:
        for row in grouped_rows.get(category, []):
            record = build_payload(row, lookups, args.project_id)
            if not record.payload:
                record.status = "skipped-build-error"
                records.append(record)
                continue

            if record.errors:
                record.status = "skipped-build-error"
                records.append(record)
                continue

            if not args.no_validate:
                try:
                    validation_response = client.validate_payload(args.project_id, record.payload)
                    validation_errors = flatten_validation_errors(validation_response)
                    if validation_errors:
                        record.validation_errors = validation_errors
                        record.status = "validation-error"
                        records.append(record)
                        continue
                except ApiError as exc:
                    record.errors.append(str(exc))
                    record.status = "validation-request-failed"
                    records.append(record)
                    continue

            if args.create:
                try:
                    created = client.create_work_package(
                        args.project_id,
                        record.payload,
                        notify=args.notify,
                    )
                    record.created_id = created.get("id")
                    record.status = "created"
                except ApiError as exc:
                    record.errors.append(str(exc))
                    record.status = "create-failed"
            else:
                record.status = "validated-dry-run" if not args.no_validate else "payload-built"

            records.append(record)
    return records


def write_report(records: Sequence[ImportRecord], args: argparse.Namespace) -> Path:
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    mode = "create" if args.create else "dry-run"
    out_dir = args.report_root / f"{timestamp}-{mode}"
    out_dir.mkdir(parents=True, exist_ok=True)

    summary = {
        "generated_at_utc": timestamp,
        "mode": mode,
        "sample_per_category": args.sample_per_category,
        "skip_category": parse_skip_category_args(args.skip_category),
        "validate": not args.no_validate,
        "create": args.create,
        "counts_by_status": {},
        "counts_by_category": {},
        "records_total": len(records),
    }

    counts_by_status: Dict[str, int] = defaultdict(int)
    counts_by_category: Dict[str, int] = defaultdict(int)
    for record in records:
        counts_by_status[record.status] += 1
        counts_by_category[record.category] += 1
    summary["counts_by_status"] = dict(sorted(counts_by_status.items()))
    summary["counts_by_category"] = dict(sorted(counts_by_category.items()))

    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    with (out_dir / "records.jsonl").open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record.to_json(), ensure_ascii=False) + "\n")

    return out_dir


def print_summary(records: Sequence[ImportRecord], report_dir: Path) -> None:
    counts: Dict[str, int] = defaultdict(int)
    for record in records:
        counts[record.status] += 1

    print("Import summary:")
    for status, count in sorted(counts.items()):
        print(f"  {status}: {count}")
    print(f"  report_dir: {report_dir}")

    warning_count = sum(len(record.warnings) for record in records)
    error_count = sum(len(record.errors) for record in records)
    validation_error_count = sum(len(record.validation_errors) for record in records)
    print(f"  warnings: {warning_count}")
    print(f"  build/create errors: {error_count}")
    print(f"  validation errors: {validation_error_count}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    ensure_create_is_confirmed(args)

    api_key = os.getenv(args.api_key_env)
    if not api_key:
        raise SystemExit(f"Environment variable {args.api_key_env} is not set")

    skip_counts = parse_skip_category_args(args.skip_category)
    csv_paths = discover_csv_files(args)
    grouped_rows = load_rows(csv_paths)
    grouped_rows = skip_rows(grouped_rows, skip_counts)
    grouped_rows = sample_rows(grouped_rows, args.sample_per_category)

    client = OpenProjectClient(args.api_url, api_key)
    lookups = build_lookups(client, args.project_id)
    records = process_records(grouped_rows, client, lookups, args)
    report_dir = write_report(records, args)
    print_summary(records, report_dir)

    has_failures = any(
        record.status in {
            "skipped-build-error",
            "validation-error",
            "validation-request-failed",
            "create-failed",
        }
        for record in records
    )
    return 1 if has_failures else 0


if __name__ == "__main__":
    sys.exit(main())
