"""Read version metadata and localized strings from the installed game."""
from __future__ import annotations

import json
import re
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

LOCALIZATION_VPATH = "settings/hp_settings/string_ids.stringlookup"


class GameDataError(RuntimeError):
    """Game version or localization data could not be read."""


@dataclass(frozen=True)
class GameVersion:
    code_final: str
    archives: str


@dataclass(frozen=True)
class LocalizationData:
    game_version: GameVersion
    english: dict[int, str]
    chinese: dict[int, str]
    source: str


def read_game_version(game_exe: str | Path) -> GameVersion:
    game_dir = Path(game_exe).parent
    candidates = list(game_dir.glob("versions.*.txt"))
    if not candidates:
        raise GameDataError("未找到游戏目录中的 versions.*.txt")
    candidates.sort(key=lambda path: (path.stat().st_mtime, path.name), reverse=True)
    errors: list[str] = []
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8-sig") as stream:
                data = json.load(stream)
        except (OSError, ValueError, TypeError) as exc:
            errors.append(f"{path.name}: {exc}")
            continue
        if not isinstance(data, dict):
            errors.append(f"{path.name}: 根节点不是对象")
            continue
        code_final = data.get("code_final")
        if code_final is None or str(code_final).strip() == "":
            errors.append(f"{path.name}: 缺少 code_final")
            continue
        archives = data.get("archives", "")
        return GameVersion(
            code_final=str(code_final).strip(),
            archives="" if archives is None else str(archives).strip(),
        )
    detail = "；".join(errors) if errors else "没有可用的版本记录"
    raise GameDataError(f"游戏版本读取失败：{detail}")


# Bob Jenkins' lookup3 (hashlittle2), public domain.
def _rot(value: int, count: int) -> int:
    return ((value << count) | (value >> (32 - count))) & 0xFFFFFFFF


def _mix(a: int, b: int, c: int) -> tuple[int, int, int]:
    a = (a - c) & 0xFFFFFFFF
    a ^= _rot(c, 4)
    c = (c + b) & 0xFFFFFFFF
    b = (b - a) & 0xFFFFFFFF
    b ^= _rot(a, 6)
    a = (a + c) & 0xFFFFFFFF
    c = (c - b) & 0xFFFFFFFF
    c ^= _rot(b, 8)
    b = (b + a) & 0xFFFFFFFF
    a = (a - c) & 0xFFFFFFFF
    a ^= _rot(c, 16)
    c = (c + b) & 0xFFFFFFFF
    b = (b - a) & 0xFFFFFFFF
    b ^= _rot(a, 19)
    a = (a + c) & 0xFFFFFFFF
    c = (c - b) & 0xFFFFFFFF
    c ^= _rot(b, 4)
    b = (b + a) & 0xFFFFFFFF
    return a, b, c


def _final(a: int, b: int, c: int) -> tuple[int, int, int]:
    c ^= b
    c = (c - _rot(b, 14)) & 0xFFFFFFFF
    a ^= c
    a = (a - _rot(c, 11)) & 0xFFFFFFFF
    b ^= a
    b = (b - _rot(a, 25)) & 0xFFFFFFFF
    c ^= b
    c = (c - _rot(b, 16)) & 0xFFFFFFFF
    a ^= c
    a = (a - _rot(c, 4)) & 0xFFFFFFFF
    b ^= a
    b = (b - _rot(a, 14)) & 0xFFFFFFFF
    c ^= b
    c = (c - _rot(b, 24)) & 0xFFFFFFFF
    return a, b, c


def hash32(data: bytes | str) -> int:
    if isinstance(data, str):
        data = data.encode("utf-8")
    length = lenpos = len(data)
    a = b = c = (0xDEADBEEF + length) & 0xFFFFFFFF
    pos = 0
    while lenpos > 12:
        a = (a + int.from_bytes(data[pos:pos + 4], "little")) & 0xFFFFFFFF
        b = (b + int.from_bytes(data[pos + 4:pos + 8], "little")) & 0xFFFFFFFF
        c = (c + int.from_bytes(data[pos + 8:pos + 12], "little")) & 0xFFFFFFFF
        a, b, c = _mix(a, b, c)
        pos += 12
        lenpos -= 12
    if lenpos == 12:
        a = (a + int.from_bytes(data[pos:pos + 4], "little")) & 0xFFFFFFFF
        b = (b + int.from_bytes(data[pos + 4:pos + 8], "little")) & 0xFFFFFFFF
        c = (c + int.from_bytes(data[pos + 8:pos + 12], "little")) & 0xFFFFFFFF
    else:
        if 0 < lenpos < 4:
            a = (a + int.from_bytes(data[pos:pos + lenpos], "little")) & 0xFFFFFFFF
        elif lenpos >= 4:
            a = (a + int.from_bytes(data[pos:pos + 4], "little")) & 0xFFFFFFFF
        if 4 < lenpos < 8:
            b = (b + int.from_bytes(data[pos + 4:pos + lenpos], "little")) & 0xFFFFFFFF
        elif lenpos >= 8:
            b = (b + int.from_bytes(data[pos + 4:pos + 8], "little")) & 0xFFFFFFFF
        if 8 < lenpos < 12:
            c = (c + int.from_bytes(data[pos + 8:pos + lenpos], "little")) & 0xFFFFFFFF
    if lenpos == 0:
        return c
    a, b, c = _final(a, b, c)
    return c


def locate_localization_file(game_dir: str | Path) -> tuple[Path, int, int]:
    game_dir = Path(game_dir)
    archives_dir = game_dir / "archives_win64"
    if not archives_dir.is_dir():
        raise GameDataError(f"未找到游戏归档目录：{archives_dir}")
    target_hash = hash32(LOCALIZATION_VPATH)
    found_non_adf: str = ""
    tab_paths = sorted(
        archives_dir.glob("game*.tab"),
        key=lambda path: (
            int(match.group(1)) if (match := re.search(r"(\d+)", path.stem)) else 10**9,
            path.name,
        ),
    )
    for tab_path in tab_paths:
        try:
            tab_data = tab_path.read_bytes()
        except OSError as exc:
            print(f"读取归档索引失败 {tab_path.name}：{exc}", file=sys.stderr)
            continue
        if tab_data[:4] != b"TAB\0":
            continue
        arc_path = tab_path.with_suffix(".arc")
        if not arc_path.is_file():
            continue
        try:
            arc_size = arc_path.stat().st_size
        except OSError:
            continue
        for pos in range(12, len(tab_data) - 11, 12):
            name_hash, offset, size = struct.unpack_from("<III", tab_data, pos)
            if name_hash != target_hash or size <= 0 or offset + size > arc_size:
                continue
            try:
                with open(arc_path, "rb") as stream:
                    stream.seek(offset)
                    magic = stream.read(4)
            except OSError as exc:
                print(
                    f"读取本地化归档失败 {arc_path.name}：{exc}",
                    file=sys.stderr,
                )
                continue
            if magic == b" FDA":
                return arc_path, offset, size
            found_non_adf = f"{arc_path.name} @ {offset:#x}"
    if found_non_adf:
        raise GameDataError(
            f"已找到本地化文件 {LOCALIZATION_VPATH}（{found_non_adf}），"
            "但内容不是可解析的 ADF 格式"
        )
    raise GameDataError(
        f"未在 {archives_dir} 中定位到 {LOCALIZATION_VPATH}"
        f"（路径哈希 {target_hash:#010x}）"
    )


def _string_at(text_blob: bytes, offset: int) -> str:
    if offset >= len(text_blob):
        raise GameDataError(f"字符串偏移超出本地化文本范围：{offset:#x}")
    end = text_blob.find(b"\0", offset)
    if end < 0:
        end = len(text_blob)
    return text_blob[offset:end].decode("utf-8", "replace")


# StringLookup ADF layout identified with the help of deca (MIT).
def _parse_string_lookup(data: bytes) -> tuple[list[list[tuple[int, int]]], bytes]:
    if len(data) < 64 or data[:4] != b" FDA":
        raise GameDataError("本地化文件不是 ADF 格式")
    (
        version,
        instance_count,
        instance_table_offset,
        _typedef_count,
        _typedef_offset,
        _stringhash_count,
        _stringhash_offset,
        _nametable_count,
        _nametable_offset,
        total_size,
    ) = struct.unpack_from("<10I", data, 4)
    if version != 4:
        raise GameDataError(f"不支持的 ADF 版本：{version}")
    if total_size > len(data) or total_size < 64:
        raise GameDataError("ADF 大小字段无效")
    if instance_count < 1 or instance_table_offset + 24 > len(data):
        raise GameDataError("ADF 缺少实例表")
    _name_hash, _type_hash, instance_offset, instance_size = struct.unpack_from(
        "<4I", data, instance_table_offset
    )
    if instance_offset + instance_size > len(data) or instance_size < 32:
        raise GameDataError("ADF 实例数据范围无效")
    buffer = data[instance_offset:instance_offset + instance_size]
    languages_offset, _languages_flags, language_count = struct.unpack_from(
        "<3I", buffer, 0
    )
    text_offset, _text_flags, text_size = struct.unpack_from("<3I", buffer, 16)
    if not 0 < language_count <= 64:
        raise GameDataError(f"语言数量无效：{language_count}")
    if (
        languages_offset + language_count * 32 > len(buffer)
        or text_offset + text_size > len(buffer)
    ):
        raise GameDataError("ADF 语言表或文本区范围无效")
    text_blob = buffer[text_offset:text_offset + text_size]
    languages: list[list[tuple[int, int]]] = []
    for language_index in range(language_count):
        base = languages_offset + language_index * 32
        pairs_offset, _pairs_flags, pair_count = struct.unpack_from("<3I", buffer, base)
        if pair_count == 0:
            languages.append([])
            continue
        if pairs_offset + pair_count * 8 > len(buffer):
            raise GameDataError(f"第 {language_index} 个语言的字符串表范围无效")
        pairs = list(
            struct.iter_unpack(
                "<II", buffer[pairs_offset:pairs_offset + pair_count * 8]
            )
        )
        for _name_hash, string_offset in pairs:
            if string_offset >= len(text_blob):
                raise GameDataError(f"第 {language_index} 个语言包含越界的字符串偏移")
        languages.append(pairs)
    return languages, text_blob


def _decode_language(pairs: list[tuple[int, int]], text_blob: bytes) -> dict[int, str]:
    return {name_hash: _string_at(text_blob, offset) for name_hash, offset in pairs}


def _sample_pairs(pairs: list[tuple[int, int]], limit: int = 256) -> list[tuple[int, int]]:
    if len(pairs) <= limit:
        return pairs
    step = max(1, len(pairs) // limit)
    return pairs[::step][:limit]


def _detect_languages(
    languages: list[list[tuple[int, int]]],
    text_blob: bytes,
    reference: Mapping[int, tuple[str, str]],
) -> tuple[int, int]:
    reference_items = [
        (name_hash, english, chinese)
        for name_hash, (english, chinese) in reference.items()
        if english or chinese
    ]
    english_scores: list[int] = []
    chinese_scores: list[int] = []
    for pairs in languages:
        by_hash = dict(pairs)
        english_score = 0
        chinese_score = 0
        if reference_items:
            for name_hash, expected_english, expected_chinese in reference_items:
                offset = by_hash.get(name_hash)
                if offset is None:
                    continue
                value = _string_at(text_blob, offset)
                if expected_english and value == expected_english:
                    english_score += 1
                if expected_chinese and value.strip() == expected_chinese.strip():
                    chinese_score += 1
        english_scores.append(english_score)
        chinese_scores.append(chinese_score)
    english_index = max(range(len(languages)), key=lambda index: english_scores[index])
    chinese_index = max(range(len(languages)), key=lambda index: chinese_scores[index])
    if english_scores[english_index] == 0:
        english_index = 0
    if chinese_scores[chinese_index] == 0:
        chinese_scores = []
        for pairs in languages:
            cjk = 0
            for _name_hash, offset in _sample_pairs(pairs):
                cjk += sum(
                    1 for char in _string_at(text_blob, offset)
                    if "\u4e00" <= char <= "\u9fff"
                )
            chinese_scores.append(cjk)
        chinese_index = max(range(len(languages)), key=lambda index: chinese_scores[index])
    if english_index == chinese_index:
        english_index = 0 if chinese_index != 0 else 1
    return english_index, chinese_index


def extract_localization(
    game_exe: str | Path,
    reference: Mapping[int, tuple[str, str]] | None = None,
) -> LocalizationData:
    game_exe = Path(game_exe)
    version = read_game_version(game_exe)
    arc_path, offset, size = locate_localization_file(game_exe.parent)
    try:
        with open(arc_path, "rb") as stream:
            stream.seek(offset)
            data = stream.read(size)
    except OSError as exc:
        raise GameDataError(f"读取本地化归档失败：{exc}") from exc
    if len(data) != size:
        raise GameDataError("本地化文件读取不完整")
    try:
        languages, text_blob = _parse_string_lookup(data)
    except GameDataError:
        raise
    except (struct.error, ValueError) as exc:
        raise GameDataError(f"本地化文件解析失败：{exc}") from exc
    english_index, chinese_index = _detect_languages(
        languages, text_blob, reference or {}
    )
    english = _decode_language(languages[english_index], text_blob)
    chinese = _decode_language(languages[chinese_index], text_blob)
    return LocalizationData(
        game_version=version,
        english=english,
        chinese=chinese,
        source=f"archives_win64/{arc_path.name}::{LOCALIZATION_VPATH}",
    )
