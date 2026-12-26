"""Localized name table storage and hash-based lookup."""
from __future__ import annotations

import csv
import os
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import Mapping

from .config import (
    NAME_TABLE_PATH,
    SPECIES_REFERENCE_PATH,
    UNKNOWN_SPECIES_LOG_PATH,
)

_BUNDLED_NAME_TABLE_PATH = Path(__file__).with_name("species_hash_names.tsv")
REFERENCE_NAME_TABLE_PATH = (
    Path(SPECIES_REFERENCE_PATH)
    if Path(SPECIES_REFERENCE_PATH).is_file()
    else _BUNDLED_NAME_TABLE_PATH
)
NAME_TABLE_COLUMNS = ("hash", "english", "chinese")
_REQUIRED_COLUMNS = {"hash", "english", "chinese"}


class NameTableError(RuntimeError):
    """The localized name table is missing or malformed."""


@dataclass(frozen=True)
class NameRecord:
    key: str
    english: str
    chinese: str
    hunt_class: int | None = None


@dataclass(frozen=True)
class NameTable:
    records: dict[int, NameRecord]
    game_version: str = ""
    archives_version: str = ""
    source: str = ""
    generated_at: str = ""

    def lookup(self, name_hash: int) -> NameRecord | None:
        return self.records.get(name_hash)


_active_table: NameTable | None = None
_active_lock = threading.Lock()
_unknown_lock = threading.Lock()
_logged_unknown_hashes: set[int] = set()


def activate_name_table(table: NameTable) -> None:
    global _active_table
    with _active_lock:
        _active_table = table


def active_name_table() -> NameTable | None:
    return _active_table


def lookup_name_hash(name_hash: int) -> NameRecord | None:
    table = _active_table
    if table is None:
        return None
    return table.lookup(name_hash)


def log_unknown_species_hash(name_hash: int, raw_path: str, fallback_key: str = "") -> None:
    """Append one diagnostic line per unknown hash for this process."""
    with _unknown_lock:
        if name_hash in _logged_unknown_hashes:
            return
        _logged_unknown_hashes.add(name_hash)
    clean_path = raw_path.split("\x00", 1)[0].replace("\r", " ").replace("\n", " ")[:300]
    line = (
        f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
        f"name_hash=0x{name_hash:08x} fallback_key={fallback_key or '-'} path={clean_path}\n"
    )
    try:
        with open(UNKNOWN_SPECIES_LOG_PATH, "a", encoding="utf-8") as stream:
            stream.write(line)
    except OSError as exc:
        print(f"写入未知物种日志失败：{exc}", file=sys.stderr)


def load_name_table(path: str | os.PathLike[str]) -> NameTable:
    metadata: dict[str, str] = {}
    with open(path, "r", encoding="utf-8-sig", newline="") as stream:
        header_line = None
        for line in stream:
            if line.startswith("#"):
                content = line[1:].strip()
                key, separator, value = content.partition("=")
                if separator:
                    metadata[key.strip()] = value.strip()
                continue
            if line.strip():
                header_line = line
            break
        if header_line is None:
            raise NameTableError("名称表为空")

        reader = csv.DictReader(chain([header_line], stream), delimiter="\t")
        columns = set(reader.fieldnames or ())
        missing_columns = sorted(_REQUIRED_COLUMNS - columns)
        if missing_columns:
            raise NameTableError(f"名称表缺少列：{', '.join(missing_columns)}")

        records: dict[int, NameRecord] = {}
        for line_number, row in enumerate(reader, start=2):
            hash_text = (row.get("hash") or "").strip()
            if not hash_text:
                if any((row.get(column) or "").strip() for column in columns):
                    raise NameTableError(f"名称表第 {line_number} 行缺少 hash")
                continue
            try:
                name_hash = int(hash_text, 16)
            except ValueError as exc:
                raise NameTableError(f"名称表第 {line_number} 行 hash 无效：{hash_text!r}") from exc
            if not 0 <= name_hash <= 0xFFFFFFFF:
                raise NameTableError(f"名称表第 {line_number} 行 hash 超出范围：{hash_text!r}")
            class_text = (row.get("class") or "").strip()
            hunt_class: int | None = None
            if class_text:
                try:
                    hunt_class = int(class_text)
                except ValueError as exc:
                    raise NameTableError(
                        f"名称表第 {line_number} 行等级无效：{class_text!r}"
                    ) from exc
                if not 1 <= hunt_class <= 9:
                    raise NameTableError(
                        f"名称表第 {line_number} 行等级超出范围：{class_text!r}"
                    )
            records[name_hash] = NameRecord(
                key=row.get("key") or "",
                english=row.get("english") or "",
                chinese=row.get("chinese") or "",
                hunt_class=hunt_class,
            )
    if not records:
        raise NameTableError("名称表没有有效记录")
    return NameTable(
        records=records,
        game_version=metadata.get("game_version", ""),
        archives_version=metadata.get("archives_version", ""),
        source=metadata.get("source", ""),
        generated_at=metadata.get("generated_at", ""),
    )


def save_name_table(path: str | os.PathLike[str], table: NameTable) -> None:
    directory = os.path.dirname(os.path.abspath(os.fspath(path))) or "."
    fd, temp_path = tempfile.mkstemp(prefix=".name_table-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            metadata = {
                "game_version": table.game_version,
                "archives_version": table.archives_version,
                "source": table.source,
                "generated_at": table.generated_at,
            }
            for key, value in metadata.items():
                if value:
                    if "\n" in value or "\r" in value:
                        raise NameTableError(f"元数据 {key} 不能包含换行")
                    stream.write(f"# {key}={value}\n")
            writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
            writer.writerow(NAME_TABLE_COLUMNS)
            for name_hash in sorted(table.records):
                record = table.records[name_hash]
                writer.writerow([f"{name_hash:08x}", record.english, record.chinese])
        os.replace(temp_path, path)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError as exc:
            print(f"删除名称表临时文件失败：{exc}", file=sys.stderr)
        raise


def build_name_table(
    english: Mapping[int, str],
    chinese: Mapping[int, str],
    *,
    game_version: str,
    archives_version: str,
    source: str,
    generated_at: str,
    keys: Mapping[int, str] | None = None,
) -> NameTable:
    key_map = keys or {}
    records = {
        name_hash: NameRecord(
            key=key_map.get(name_hash, ""),
            english=english.get(name_hash, ""),
            chinese=chinese.get(name_hash, ""),
        )
        for name_hash in set(english) | set(chinese)
    }
    return NameTable(
        records=records,
        game_version=game_version,
        archives_version=archives_version,
        source=source,
        generated_at=generated_at,
    )


def load_startup_name_table() -> tuple[NameTable, str]:
    """Load the calibrated cache, falling back to the bundled reference table."""
    if os.path.exists(NAME_TABLE_PATH):
        warning = ""
        try:
            table = load_name_table(NAME_TABLE_PATH)
        except (OSError, NameTableError) as exc:
            warning = f"名称表缓存读取失败，已使用内置对照表：{exc}"
            print(warning, file=sys.stderr)
        else:
            warning = ""
            try:
                table = merge_reference_keys(
                    table, load_name_table(REFERENCE_NAME_TABLE_PATH)
                )
            except (OSError, NameTableError) as exc:
                warning = f"内置对照表读取失败，名称表键名未补齐：{exc}"
                print(warning, file=sys.stderr)
            return table, warning
        return load_name_table(REFERENCE_NAME_TABLE_PATH), warning
    return load_name_table(REFERENCE_NAME_TABLE_PATH), ""


def merge_reference_keys(table: NameTable, reference: NameTable) -> NameTable:
    records: dict[int, NameRecord] = {}
    for name_hash, record in table.records.items():
        reference_record = reference.records.get(name_hash)
        records[name_hash] = NameRecord(
            key=record.key or (reference_record.key if reference_record else ""),
            english=record.english,
            chinese=record.chinese,
            hunt_class=(
                record.hunt_class
                if record.hunt_class is not None
                else (reference_record.hunt_class if reference_record else None)
            ),
        )
    return NameTable(
        records=records,
        game_version=table.game_version,
        archives_version=table.archives_version,
        source=table.source,
        generated_at=table.generated_at,
    )
