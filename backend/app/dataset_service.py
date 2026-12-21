import codecs
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import uuid
from io import BytesIO
from functools import lru_cache
from itertools import islice
from threading import Lock

import pandas as pd
from sqlalchemy import text

from backend.app.database import engine


UPLOAD_CHUNK_ROWS = 5_000
PROFILE_DISTINCT_LIMIT = 31
PROFILE_DUPLICATE_LIMIT = 100_000
SUPPORTED_EXTENSIONS = {".csv", ".xlsx", ".xls", ".json", ".tsv", ".parquet", ".db", ".sqlite"}

_registry_lock = Lock()
_registry_ready = False


def _ensure_registry():
    global _registry_ready
    if _registry_ready:
        return
    with _registry_lock:
        if _registry_ready:
            return
        with engine.begin() as connection:
            connection.execute(text("SELECT pg_advisory_xact_lock(8675309, 2)"))
            connection.execute(text("CREATE SCHEMA IF NOT EXISTS app"))
            connection.execute(text("""
                CREATE TABLE IF NOT EXISTS app.datasets (
                    id UUID PRIMARY KEY,
                    name TEXT NOT NULL,
                    original_filename TEXT NOT NULL,
                    file_format TEXT NOT NULL,
                    schema_name TEXT NOT NULL UNIQUE,
                    table_name TEXT NOT NULL DEFAULT 'data',
                    table_names JSONB NOT NULL DEFAULT '["data"]'::jsonb,
                    row_count BIGINT NOT NULL,
                    column_count INTEGER NOT NULL,
                    profile JSONB NOT NULL,
                    owner_id UUID,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """))
            connection.execute(text("ALTER TABLE app.datasets ADD COLUMN IF NOT EXISTS table_names JSONB NOT NULL DEFAULT '[\"data\"]'::jsonb"))
            connection.execute(text("ALTER TABLE app.datasets ADD COLUMN IF NOT EXISTS owner_id UUID"))
        _registry_ready = True


def _column_name(value, index, used):
    name = re.sub(r"[^a-zA-Z0-9_]+", "_", str(value).strip().lower())
    name = re.sub(r"_+", "_", name).strip("_") or f"column_{index + 1}"
    if name[0].isdigit():
        name = f"column_{name}"
    base = name[:55]
    name = base
    suffix = 2
    while name in used:
        name = f"{base[:55 - len(str(suffix))]}_{suffix}"
        suffix += 1
    used.add(name)
    return name


def _column_type(series):
    if pd.api.types.is_bool_dtype(series):
        return "boolean"
    if pd.api.types.is_integer_dtype(series):
        return "integer"
    if pd.api.types.is_float_dtype(series):
        return "number"
    if pd.api.types.is_datetime64_any_dtype(series):
        return "date"
    return "string"


def _clean_frame(frame, columns=None, date_columns=None, column_types=None):
    if len(frame.columns) == 0:
        raise ValueError("The uploaded file has no columns.")
    if len(frame.columns) > 200:
        raise ValueError("Datasets are limited to 200 columns per table.")
    if columns is None:
        used = set()
        columns = [_column_name(col, i, used) for i, col in enumerate(frame.columns)]
    if len(columns) != len(frame.columns):
        raise ValueError("The file changes its column layout between data batches.")
    frame.columns = columns

    if date_columns is None:
        date_columns = []
        for column in frame.select_dtypes(include=["object", "string"]).columns:
            sample = frame[column].dropna().astype(str).head(100)
            if sample.empty or not sample.str.contains(r"[-/]", regex=True).any():
                continue
            parsed = pd.to_datetime(frame[column], errors="coerce", format="mixed", utc=True)
            if parsed.notna().sum() / max(1, frame[column].notna().sum()) >= 0.85:
                date_columns.append(column)
    for column in date_columns:
        frame[column] = pd.to_datetime(frame[column], errors="coerce", format="mixed", utc=True)

    if column_types is None:
        column_types = {column: _column_type(frame[column]) for column in columns}
    try:
        for column, column_type in column_types.items():
            if column_type == "integer":
                frame[column] = pd.to_numeric(frame[column], errors="raise").astype("Int64")
            elif column_type == "number":
                frame[column] = pd.to_numeric(frame[column], errors="raise").astype("Float64")
            elif column_type == "boolean":
                frame[column] = frame[column].astype("boolean")
            elif column_type == "date":
                frame[column] = pd.to_datetime(frame[column], errors="coerce", format="mixed", utc=True)
            else:
                frame[column] = frame[column].map(
                    lambda value: json.dumps(value, ensure_ascii=False, default=str)
                    if isinstance(value, (dict, list)) else value
                ).astype("string")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"A column contains values with inconsistent types: {exc}") from exc
    return frame, columns, date_columns, column_types


def _json_array_values(source):
    decoder = json.JSONDecoder()
    utf8 = codecs.getincrementaldecoder("utf-8")()
    buffer = ""
    position = 0
    started = False
    ended = False
    while not ended:
        chunk = source.read(64 * 1024)
        is_eof = not chunk
        buffer += utf8.decode(chunk or b"", final=is_eof)
        while True:
            while position < len(buffer) and (buffer[position].isspace() or buffer[position] == ","):
                position += 1
            if not started:
                if position == 0 and buffer.startswith("\ufeff"):
                    position = 1
                if position >= len(buffer):
                    break
                if buffer[position] != "[":
                    raise ValueError("JSON uploads must contain an array of records or newline-delimited records.")
                started = True
                position += 1
                continue
            while position < len(buffer) and buffer[position].isspace():
                position += 1
            if position >= len(buffer):
                break
            if buffer[position] == "]":
                ended = True
                position += 1
                break
            try:
                value, next_position = decoder.raw_decode(buffer, position)
            except json.JSONDecodeError:
                break
            yield value
            position = next_position
        if position > 64 * 1024:
            buffer = buffer[position:]
            position = 0
        if is_eof and not ended:
            raise ValueError("The JSON file is incomplete or malformed.")


def _batches(values):
    iterator = iter(values)
    while True:
        batch = list(islice(iterator, UPLOAD_CHUNK_ROWS))
        if not batch:
            return
        yield pd.DataFrame.from_records(batch)


def _xlsx_batches(source):
    from openpyxl import load_workbook

    workbook = load_workbook(source, read_only=True, data_only=True)
    try:
        rows = iter(workbook.active.iter_rows(values_only=True))
        headers = next(rows, None)
        if not headers:
            return
        headers = [str(value) if value is not None else f"column_{index + 1}" for index, value in enumerate(headers)]
        while True:
            batch = list(islice(rows, UPLOAD_CHUNK_ROWS))
            if not batch:
                return
            yield pd.DataFrame.from_records(batch, columns=headers)
    finally:
        workbook.close()


def _xls_batches(source):
    import xlrd

    # XLS is an older, bounded worksheet format. xlrd reads its workbook into
    # memory, but rows are still converted and inserted in bounded batches.
    workbook = xlrd.open_workbook(file_contents=source.read(), on_demand=True)
    try:
        sheet = workbook.sheet_by_index(0)
        if sheet.nrows == 0:
            return
        headers = [str(value) if value is not None else f"column_{index + 1}" for index, value in enumerate(sheet.row_values(0))]
        for start in range(1, sheet.nrows, UPLOAD_CHUNK_ROWS):
            batch = [sheet.row_values(index) for index in range(start, min(start + UPLOAD_CHUNK_ROWS, sheet.nrows))]
            yield pd.DataFrame.from_records(batch, columns=headers)
    finally:
        workbook.release_resources()


def _data_batches(filename, source):
    extension = os.path.splitext(filename)[1].lower()
    if extension == ".csv":
        yield from pd.read_csv(source, chunksize=UPLOAD_CHUNK_ROWS, low_memory=False)
    elif extension == ".tsv":
        yield from pd.read_csv(source, sep="\t", chunksize=UPLOAD_CHUNK_ROWS, low_memory=False)
    elif extension == ".xlsx":
        yield from _xlsx_batches(source)
    elif extension == ".xls":
        yield from _xls_batches(source)
    elif extension == ".json":
        first = source.read(4096)
        source.seek(0)
        if first.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"["):
            yield from _batches(_json_array_values(source))
        else:
            yield from pd.read_json(source, orient="records", lines=True, chunksize=UPLOAD_CHUNK_ROWS)
    elif extension == ".parquet":
        import pyarrow.parquet as parquet

        source.seek(0)
        parquet_file = parquet.ParquetFile(source)
        for batch in parquet_file.iter_batches(batch_size=UPLOAD_CHUNK_ROWS):
            yield batch.to_pandas()
    else:
        raise ValueError("Unsupported dataset format.")


class _ProfileAccumulator:
    def __init__(self):
        self.columns = None
        self.column_types = None
        self.missing = None
        self.distinct = None
        self.overflow = None
        self.rows = 0
        self.duplicate_rows = 0
        self.duplicate_hashes = set()
        self.duplicates_known = True

    def add(self, frame, column_types):
        if self.columns is None:
            self.columns = list(frame.columns)
            self.column_types = column_types
            self.missing = {column: 0 for column in self.columns}
            self.distinct = {column: set() for column in self.columns}
            self.overflow = {column: False for column in self.columns}
        self.rows += len(frame)
        for column in self.columns:
            series = frame[column]
            self.missing[column] += int(series.isna().sum())
            if not self.overflow[column]:
                for value in series.dropna().unique():
                    key = hashlib.blake2b(str(value).encode("utf-8"), digest_size=8).digest()
                    self.distinct[column].add(key)
                    if len(self.distinct[column]) >= PROFILE_DISTINCT_LIMIT:
                        self.overflow[column] = True
                        self.distinct[column].clear()
                        break
        if self.duplicates_known:
            if self.rows > PROFILE_DUPLICATE_LIMIT:
                self.duplicates_known = False
                self.duplicate_hashes.clear()
                self.duplicate_rows = None
            else:
                hashes = pd.util.hash_pandas_object(frame, index=False).tolist()
                for value in hashes:
                    if value in self.duplicate_hashes:
                        self.duplicate_rows += 1
                    else:
                        self.duplicate_hashes.add(value)

    def finish(self):
        if not self.rows:
            raise ValueError("The uploaded file has no data rows.")
        columns = []
        for name in self.columns:
            distinct_count = PROFILE_DISTINCT_LIMIT if self.overflow[name] else len(self.distinct[name])
            columns.append({
                "name": str(name),
                "type": self.column_types[name],
                "kind": "number" if self.column_types[name] in {"integer", "number"} else (
                    "date" if self.column_types[name] == "date" else "category"
                ),
                "missing_count": self.missing[name],
                "distinct_count": distinct_count,
                "possible_primary_key": bool(
                    self.missing[name] == 0
                    and not self.overflow[name]
                    and len(self.distinct[name]) == self.rows
                ),
            })
        return {
            "columns": columns,
            "duplicate_rows": self.duplicate_rows,
            "missing_cells": sum(self.missing.values()),
        }


def create_dataset(name, filename, content, owner_id):
    name = (name or "").strip()
    if not name:
        raise ValueError("Enter a name for this dataset.")
    if len(name) > 120:
        raise ValueError("Dataset names must be 120 characters or fewer.")
    extension = os.path.splitext(filename)[1].lower()
    if extension not in SUPPORTED_EXTENSIONS:
        raise ValueError("Supported files are CSV, XLSX, XLS, JSON, TSV, Parquet, DB, and SQLite.")
    if isinstance(content, (bytes, bytearray)):
        content = BytesIO(content)
    content.seek(0)

    dataset_id = uuid.uuid4()
    schema_name = f"ds_{dataset_id.hex}"
    file_format = "sqlite" if extension in {".db", ".sqlite"} else extension[1:]
    table_map = {}
    sqlite_db = None
    sqlite_path = None
    table_profiles = {}
    table_names = []
    row_count = 0
    _ensure_registry()
    try:
        with engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema_name}"'))

        if extension in {".db", ".sqlite"}:
            content.seek(0)
            with tempfile.NamedTemporaryFile(prefix="t2sql-upload-", suffix=extension, delete=False) as temp_file:
                sqlite_path = temp_file.name
                while True:
                    chunk = content.read(1024 * 1024)
                    if not chunk:
                        break
                    temp_file.write(chunk)
            sqlite_db = sqlite3.connect(sqlite_path)
            sqlite_db.execute("PRAGMA query_only=ON")
            source_names = [row[0] for row in sqlite_db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()]
            if not source_names or len(source_names) > 50:
                raise ValueError("SQLite files must contain between 1 and 50 tables.")
            used_tables = set()
            table_map = {name: _column_name(name, index, used_tables) for index, name in enumerate(source_names)}
            table_sources = []
            for name in source_names:
                escaped = name.replace('"', '""')
                table_sources.append((table_map[name], pd.read_sql_query(
                    f'SELECT * FROM "{escaped}"', sqlite_db, chunksize=UPLOAD_CHUNK_ROWS
                )))
        else:
            table_sources = [("data", _data_batches(filename, content))]

        for table_name, batches in table_sources:
            accumulator = _ProfileAccumulator()
            columns = None
            date_columns = None
            column_types = None
            table_created = False
            for raw_frame in batches:
                frame, columns, date_columns, column_types = _clean_frame(
                    raw_frame, columns, date_columns, column_types
                )
                accumulator.add(frame, column_types)
                insert_batch_size = max(1, min(1000, 60_000 // len(frame.columns)))
                with engine.begin() as connection:
                    frame.to_sql(
                        table_name,
                        connection,
                        schema=schema_name,
                        if_exists="append" if table_created else "fail",
                        index=False,
                        chunksize=insert_batch_size,
                    )
                table_created = True
            table_profiles[table_name] = accumulator.finish()
            table_names.append(table_name)
            row_count += accumulator.rows
            with engine.begin() as connection:
                connection.execute(text(f'ANALYZE "{schema_name}"."{table_name}"'))

        first_profile = next(iter(table_profiles.values()))
        profile = {
            **first_profile,
            "tables": table_profiles,
            "relationships": _sqlite_relationships(sqlite_db, table_map) if sqlite_db else [],
        }
        total_columns = sum(len(item["columns"]) for item in table_profiles.values())
        with engine.begin() as connection:
            connection.execute(text("""
                INSERT INTO app.datasets
                    (id, name, original_filename, file_format, schema_name,
                     table_names, row_count, column_count, profile, owner_id)
                VALUES
                    (:id, :name, :filename, :format, :schema,
                     CAST(:tables AS JSONB), :rows, :columns,
                     CAST(:profile AS JSONB), :owner_id)
            """), {
                "id": str(dataset_id),
                "name": name,
                "filename": filename[:255],
                "format": file_format,
                "schema": schema_name,
                "tables": json.dumps(table_names),
                "rows": row_count,
                "columns": total_columns,
                "profile": json.dumps(profile),
                "owner_id": owner_id,
            })
    except Exception:
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
        raise
    finally:
        if sqlite_db:
            sqlite_db.close()
        if sqlite_path and os.path.exists(sqlite_path):
            os.remove(sqlite_path)

    return get_dataset(str(dataset_id), owner_id=owner_id)


def _sqlite_relationships(db, table_map):
    relationships = []
    for table in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
        table_name = table[0]
        escaped = table_name.replace('"', '""')
        for row in db.execute(f'PRAGMA foreign_key_list("{escaped}")').fetchall():
            relationships.append({
                "table": table_map.get(table_name, table_name),
                "column": row[3],
                "references_table": table_map.get(row[2], row[2]),
                "references_column": row[4],
            })
    return relationships


def _public_dataset(row):
    item = dict(row)
    item["id"] = str(item["id"])
    item["created_at"] = item["created_at"].isoformat()
    return item


def list_datasets(owner_id):
    _ensure_registry()
    with engine.connect() as connection:
        rows = connection.execute(text("""
            SELECT id, name, original_filename, file_format, schema_name,
                   table_name, table_names, row_count, column_count, profile, created_at
            FROM app.datasets WHERE owner_id = :owner_id ORDER BY created_at DESC
        """), {"owner_id": owner_id}).mappings().all()
    return [_public_dataset(row) for row in rows]


def get_dataset(dataset_id, owner_id):
    try:
        dataset_id = str(uuid.UUID(str(dataset_id)))
    except (TypeError, ValueError, AttributeError):
        return None
    _ensure_registry()
    with engine.connect() as connection:
        row = connection.execute(text("""
            SELECT id, name, original_filename, file_format, schema_name,
                   table_name, table_names, row_count, column_count, profile, created_at
            FROM app.datasets WHERE id = :id AND owner_id = :owner_id
        """), {"id": dataset_id, "owner_id": owner_id}).mappings().first()
    return _public_dataset(row) if row else None


@lru_cache(maxsize=256)
def _dataset_schema_columns(schema_name):
    with engine.connect() as connection:
        rows = connection.execute(text("""
            SELECT table_name, column_name, data_type, is_nullable
            FROM information_schema.columns
            WHERE table_schema = :schema
            ORDER BY table_name, ordinal_position
        """), {"schema": schema_name}).mappings().all()
    return tuple(dict(row) for row in rows)


def dataset_schema(dataset):
    schema_name = dataset["schema_name"]
    rows = _dataset_schema_columns(schema_name)
    profile_tables = dataset["profile"].get("tables", {})
    output = {}
    for table_name in dataset["table_names"]:
        table_profile = profile_tables.get(table_name, {})
        profile_by_name = {item["name"]: item for item in table_profile.get("columns", [])}
        table_rows = [row for row in rows if row["table_name"] == table_name]
        output[table_name] = {
            "columns": [{
                "name": row["column_name"],
                "type": row["data_type"],
                "nullable": row["is_nullable"] == "YES",
                "profile": profile_by_name.get(row["column_name"], {}),
            } for row in table_rows],
            "relationships": [],
        }
    for relationship in dataset["profile"].get("relationships", []):
        if relationship["table"] in output:
            output[relationship["table"]]["relationships"].append({
                "column": relationship["column"],
                "references_schema": schema_name,
                "references_table": relationship["references_table"],
                "references_column": relationship["references_column"],
            })
    return {
        schema_name: output
    }


def dashboard_configuration(dataset_id, owner_id):
    dataset = get_dataset(dataset_id, owner_id=owner_id)
    if not dataset:
        return None
    table_name = dataset["table_names"][0]
    profile = dataset["profile"].get("tables", {}).get(table_name, dataset["profile"])
    schema_name = dataset["schema_name"]
    table = f'"{schema_name}"."{table_name}"'
    metrics = [
        {"label": "Records", "value": dataset["row_count"]},
        {"label": "Columns", "value": dataset["column_count"]},
        {"label": "Missing Cells", "value": profile.get("missing_cells", 0)},
        {"label": "Duplicate Rows", "value": profile.get("duplicate_rows", 0)},
    ]
    charts = []
    numeric_columns = [col["name"] for col in profile["columns"] if col["kind"] == "number"]
    category_columns = [
        col["name"] for col in profile["columns"]
        if col["kind"] == "category" and 1 < col["distinct_count"] <= 30
    ]
    date_columns = [col["name"] for col in profile["columns"] if col["kind"] == "date"]

    with engine.connect() as connection:
        for column in numeric_columns[:4]:
            result = connection.execute(text(
                f'SELECT SUM("{column}") AS total, AVG("{column}") AS average FROM {table}'
            )).mappings().one()
            metrics.extend([
                {"label": f"Total {column.replace('_', ' ').title()}", "value": result["total"]},
                {"label": f"Average {column.replace('_', ' ').title()}", "value": result["average"]},
            ])

        if category_columns:
            column = category_columns[0]
            rows = connection.execute(text(
                f'SELECT "{column}" AS label, COUNT(*) AS value FROM {table} '
                f'WHERE "{column}" IS NOT NULL GROUP BY "{column}" '
                'ORDER BY value DESC LIMIT 10'
            )).mappings().all()
            charts.append({"title": f"Records by {column.replace('_', ' ').title()}", "type": "bar", "data": [dict(row) for row in rows]})

        if date_columns:
            column = date_columns[0]
            rows = connection.execute(text(
                f'SELECT date_trunc(\'month\', "{column}") AS label, COUNT(*) AS value '
                f'FROM {table} WHERE "{column}" IS NOT NULL '
                f'GROUP BY 1 ORDER BY 1 LIMIT 36'
            )).mappings().all()
            charts.append({"title": f"Records over time", "type": "line", "data": [dict(row) for row in rows]})

    return {"dataset": dataset, "metrics": metrics, "charts": charts}


def delete_dataset(dataset_id, owner_id):
    dataset = get_dataset(dataset_id, owner_id=owner_id)
    if not dataset:
        return False
    schema_name = dataset["schema_name"]
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM app.query_history WHERE domain = :id"), {"id": dataset_id})
        connection.execute(text("DELETE FROM app.datasets WHERE id = :id"), {"id": dataset_id})
        connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
    return True
