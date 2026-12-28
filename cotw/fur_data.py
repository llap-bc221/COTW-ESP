"""从当前游戏归档中提取动物毛色权重。

数据链路：game*.tab -> game*.arc -> AAF -> SARC -> global/global_animal_types.blo -> RTPC。
脚本只读游戏文件，默认输出 cotw/fur_variants.tsv。
"""

from __future__ import annotations

import argparse
import csv
import math
import re
import struct
import sys
import zlib
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from cotw.game_data import GameDataError, hash32, read_game_version
from .config import FUR_DATA_PATH, FUR_REFERENCE_PATH

ANIMAL_ARCHIVE_PATH = "global/global_animal_types.bl"
ANIMAL_BLO_PATH = "global/global_animal_types.blo"

CLASS_HASH = hash32("_class")
NAME_HASH = hash32("name")
GENDER_HASH = hash32("gender")
INDEX_HASH = hash32("index")
PROBABILITY_HASH = hash32("probability")
GREAT_ONE_HASH = 0xEB13FCD3
TYPE_NAME_HASH = hash32("type_name")
RARITY_HASH = 0xC82AF7B4

ANIMAL_CLASS = "CAnimalType"
VISUAL_SETTINGS_CLASS = "CAnimalTypeVisualVariationSettings"
VARIATION_CLASS = "SAnimalTypeVisualVariation"

TYPE_U32 = 1
TYPE_STRING = 3


class FurExtractionError(RuntimeError):
    """当前游戏版本无法完成毛皮数据提取。"""


class FurTableError(RuntimeError):
    """毛皮数据表缺失或格式无效。"""


@dataclass(frozen=True)
class FurVariant:
    species_key: str
    gender: str
    fur_key: str
    name: str
    rarity: int
    weight: int
    fur_order: int


class FurTable:
    def __init__(self, variants: list[FurVariant]) -> None:
        buckets: dict[tuple[str, str], list[FurVariant]] = defaultdict(list)
        for variant in variants:
            buckets[(variant.species_key, variant.gender)].append(variant)
        for bucket in buckets.values():
            bucket.sort(key=lambda variant: variant.fur_order)
        self._buckets = dict(buckets)

    def decode(
        self,
        species_key: str,
        gender: str,
        seed: int,
        great_one: bool = False,
    ) -> FurVariant | None:
        bucket = f"great_one_{gender}" if great_one else gender
        variants = self._buckets.get((species_key, bucket))
        if not variants:
            return None
        total = sum(max(0, variant.weight) for variant in variants)
        if total <= 0:
            return None
        probability = seed_to_probability(seed)
        if not math.isfinite(probability):
            return None
        cumulative = 0.0
        for variant in variants:
            if variant.weight <= 0:
                continue
            cumulative += variant.weight / total
            if cumulative >= probability:
                return variant
        return None


def seed_to_probability(seed: int) -> float:
    state = (0x343FD * seed + 0x269EC3) & 0xFFFFFFFF
    converted = (((state >> 16) | 0x3F8000) << 8) & 0xFFFFFFFF
    return abs(struct.unpack("<f", struct.pack("<I", converted))[0]) - 1.0


def load_fur_table(path: Path | None = None) -> FurTable:
    if path is None:
        path = active_fur_table_path()
    variants: list[FurVariant] = []
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, delimiter="\t")
            required = {"species_key", "gender", "fur_key", "weight", "fur_order", "rarity"}
            missing = required - set(reader.fieldnames or ())
            if missing:
                raise FurTableError(
                    f"毛皮数据表 {path} 缺少字段：{', '.join(sorted(missing))}"
                )
            for row in reader:
                try:
                    variant = FurVariant(
                        species_key=row["species_key"],
                        gender=row["gender"],
                        fur_key=row["fur_key"],
                        name=(row.get("fur_chinese") or "").strip()
                        or (row.get("fur_english") or "").strip()
                        or row["fur_key"],
                        rarity=int(row["rarity"]),
                        weight=int(row["weight"]),
                        fur_order=int(row["fur_order"]),
                    )
                except (KeyError, TypeError, ValueError) as exc:
                    raise FurTableError(f"毛皮数据表条目无效：{exc}") from exc
                variants.append(variant)
    except (OSError, UnicodeError, csv.Error, FurTableError) as exc:
        if isinstance(exc, FurTableError):
            raise
        raise FurTableError(f"无法读取毛皮数据表 {path}：{exc}") from exc
    return FurTable(variants)


def active_fur_table_path() -> Path:
    for candidate in (Path(FUR_DATA_PATH), Path(FUR_REFERENCE_PATH)):
        if candidate.is_file():
            return candidate
    raise FurTableError(
        f"未找到毛皮数据表：{FUR_DATA_PATH} / {FUR_REFERENCE_PATH}"
    )


_ACTIVE_FUR_TABLE: FurTable | None = None
_ACTIVE_FUR_TABLE_ERROR: FurTableError | None = None


def active_fur_table() -> FurTable:
    global _ACTIVE_FUR_TABLE, _ACTIVE_FUR_TABLE_ERROR
    if _ACTIVE_FUR_TABLE is None:
        if _ACTIVE_FUR_TABLE_ERROR is not None:
            raise _ACTIVE_FUR_TABLE_ERROR
        candidates = []
        for candidate in (Path(FUR_DATA_PATH), Path(FUR_REFERENCE_PATH)):
            if candidate.is_file() and candidate not in candidates:
                candidates.append(candidate)
        if not candidates:
            _ACTIVE_FUR_TABLE_ERROR = FurTableError(
                f"未找到毛皮数据表：{FUR_DATA_PATH} / {FUR_REFERENCE_PATH}"
            )
            raise _ACTIVE_FUR_TABLE_ERROR
        errors: list[str] = []
        for candidate in candidates:
            try:
                _ACTIVE_FUR_TABLE = load_fur_table(candidate)
                break
            except FurTableError as exc:
                errors.append(str(exc))
                if candidate != candidates[-1]:
                    print(
                        f"毛皮数据表不可用，尝试其他数据来源：{exc}",
                        file=sys.stderr,
                    )
        if _ACTIVE_FUR_TABLE is None:
            _ACTIVE_FUR_TABLE_ERROR = FurTableError(
                "没有可用的毛皮数据表：" + "；".join(errors)
            )
            raise _ACTIVE_FUR_TABLE_ERROR
    return _ACTIVE_FUR_TABLE


def reset_active_fur_table() -> None:
    global _ACTIVE_FUR_TABLE, _ACTIVE_FUR_TABLE_ERROR
    _ACTIVE_FUR_TABLE = None
    _ACTIVE_FUR_TABLE_ERROR = None


@dataclass(frozen=True)
class ArchiveEntry:
    tab_path: Path
    arc_path: Path
    offset: int
    size: int
    name_hash: int


@dataclass
class RtpcNode:
    name_hash: int
    data_offset: int
    prop_count: int
    child_count: int
    props: list[tuple[int, int, object]]
    children: list["RtpcNode"]


@dataclass
class VariantRecord:
    index: int
    type_name: str
    probability: int
    gender: int
    great_one: bool
    rarity: int | None


def _find_game_exe(explicit: str | None) -> Path:
    if explicit:
        path = Path(explicit)
        if path.is_dir():
            path = path / "theHunterCotW_F.exe"
        if path.is_file():
            return path
        raise FurExtractionError(f"游戏可执行文件不存在：{path}")

    candidates: list[Path] = []
    import os

    if os.environ.get("COTW_GAME_EXE"):
        candidates.append(Path(os.environ["COTW_GAME_EXE"]))

    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            steam_path, _ = winreg.QueryValueEx(key, "SteamPath")
        steam_root = Path(steam_path)
        candidates.append(
            steam_root / "steamapps" / "common" / "theHunterCotW" / "theHunterCotW_F.exe"
        )
        library_file = steam_root / "steamapps" / "libraryfolders.vdf"
        if library_file.is_file():
            text = library_file.read_text(encoding="utf-8", errors="replace")
            for match in re.finditer(r'"path"\s+"([^"]+)"', text):
                library = Path(match.group(1).replace("\\\\", "\\"))
                candidates.append(
                    library
                    / "steamapps"
                    / "common"
                    / "theHunterCotW"
                    / "theHunterCotW_F.exe"
                )
    except (ImportError, OSError, ValueError):
        pass

    for root in (
        Path(r"C:\Program Files (x86)\Steam\steamapps\common"),
        Path(r"C:\Program Files\Steam\steamapps\common"),
        Path(r"D:\SteamLibrary\steamapps\common"),
        Path(r"E:\SteamLibrary\steamapps\common"),
    ):
        candidates.append(root / "theHunterCotW" / "theHunterCotW_F.exe")

    for path in candidates:
        if path.is_file():
            return path
    raise FurExtractionError("未找到 theHunterCotW_F.exe，请使用 --game 指定游戏目录或可执行文件。")


def _locate_archive_file(game_exe: Path, virtual_path: str) -> ArchiveEntry:
    archives_dir = game_exe.parent / "archives_win64"
    if not archives_dir.is_dir():
        raise FurExtractionError(f"未找到游戏归档目录：{archives_dir}")
    target_hash = hash32(virtual_path)
    target_bytes = virtual_path.encode("utf-8")
    tab_paths = sorted(
        archives_dir.glob("game*.tab"),
        key=lambda path: (
            int(match.group(1)) if (match := re.search(r"(\d+)", path.stem)) else 10**9,
            path.name,
        ),
    )
    for tab_path in tab_paths:
        tab_data = tab_path.read_bytes()
        if tab_data[:4] != b"TAB\0":
            continue
        version = struct.unpack_from("<H", tab_data, 4)[0]
        if version != 2:
            continue
        arc_path = tab_path.with_suffix(".arc")
        if not arc_path.is_file():
            continue
        arc_size = arc_path.stat().st_size
        for pos in range(12, len(tab_data) - 11, 12):
            name_hash, offset, size = struct.unpack_from("<III", tab_data, pos)
            if name_hash != target_hash or size <= 0 or offset + size > arc_size:
                continue
            return ArchiveEntry(tab_path, arc_path, offset, size, name_hash)
    raise FurExtractionError(
        f"未在 archives_win64 中找到 {target_bytes.decode('utf-8')}（哈希 {target_hash:#010x}）"
    )


def _read_archive_entry(entry: ArchiveEntry) -> bytes:
    with entry.arc_path.open("rb") as stream:
        stream.seek(entry.offset)
        data = stream.read(entry.size)
    if len(data) != entry.size:
        raise FurExtractionError(f"归档条目读取不完整：{entry.arc_path.name}")
    return data


def _decompress_aaf(data: bytes) -> bytes:
    if data[:4] != b"AAF\x00":
        return data
    pos = 4 + 4 + 28
    total_size, _section_size, section_count = struct.unpack_from("<III", data, pos)
    pos += 12
    output = bytearray()
    for _ in range(section_count):
        section_start = pos
        compressed_length, uncompressed_length, padded_length = struct.unpack_from(
            "<III", data, pos
        )
        pos += 12
        if data[pos:pos + 4] != b"EWAM":
            raise FurExtractionError("AAF 段标记不是 EWAM。")
        pos += 4
        chunk = zlib.decompress(data[pos:pos + compressed_length], -15)
        if len(chunk) != uncompressed_length:
            raise FurExtractionError(
                f"AAF 段解压长度不一致：{len(chunk)} != {uncompressed_length}"
            )
        output.extend(chunk)
        pos = section_start + padded_length
    if len(output) != total_size:
        raise FurExtractionError(f"AAF 解压总长度不一致：{len(output)} != {total_size}")
    return bytes(output)


def _extract_sarc_file(data: bytes, wanted_path: str) -> bytes:
    version, magic, ver2, dir_length = struct.unpack_from("<I4sII", data, 0)
    if version != 4 or magic != b"SARC":
        raise FurExtractionError("AAF 内未找到 SARC 目录。")
    entries: list[tuple[str, int, int]] = []
    if ver2 == 2:
        pos = 16
        directory_end = pos + dir_length
        while pos + 12 <= directory_end:
            string_length = struct.unpack_from("<I", data, pos)[0]
            pos += 4
            if string_length == 0:
                break
            name = data[pos:pos + string_length].rstrip(b"\0").decode("utf-8", "replace")
            pos += string_length
            offset, length = struct.unpack_from("<II", data, pos)
            pos += 8
            entries.append((name, offset, length))
    elif ver2 == 3:
        strings_length = struct.unpack_from("<I", data, 16)[0]
        strings = data[20:20 + strings_length].split(b"\0")
        names = [item.decode("utf-8", "replace") for item in strings if item]
        pos = 20 + strings_length
        for name in names:
            _string_offset, offset, length, _v_hash, _ext_hash = struct.unpack_from(
                "<IIIII", data, pos
            )
            pos += 20
            entries.append((name, offset, length))
    else:
        raise FurExtractionError(f"不支持的 SARC 版本：{ver2}")

    for name, offset, length in entries:
        if name == wanted_path:
            return data[offset:offset + length]
    raise FurExtractionError(f"SARC 中未找到 {wanted_path}")


def _read_rtpc_node(data: bytes, pos: int) -> tuple[RtpcNode, int]:
    name_hash, data_offset, prop_count, child_count = struct.unpack_from("<IIHH", data, pos)
    prop_pos = data_offset
    props: list[tuple[int, int, object]] = []
    for _ in range(prop_count):
        prop_name_hash, raw_value, prop_type = struct.unpack_from("<IIB", data, prop_pos)
        prop_pos += 9
        if prop_type == TYPE_STRING:
            end = data.find(b"\0", raw_value)
            if end < 0:
                raise FurExtractionError("RTPC 字符串未终止。")
            value: object = data[raw_value:end].decode("utf-8", "replace")
        elif prop_type == TYPE_U32:
            value = raw_value
        else:
            value = raw_value
        props.append((prop_name_hash, prop_type, value))
    child_pos = (prop_pos + 3) & ~3
    children: list[RtpcNode] = []
    for _ in range(child_count):
        child, child_pos = _read_rtpc_node(data, child_pos)
        children.append(child)
    return RtpcNode(name_hash, data_offset, prop_count, child_count, props, children), pos + 12


def _parse_rtpc(data: bytes) -> RtpcNode:
    if data[:4] != b"RTPC":
        raise FurExtractionError("动物类型文件不是 RTPC 格式。")
    version = struct.unpack_from("<I", data, 4)[0]
    if version not in (1, 2):
        raise FurExtractionError(f"不支持的 RTPC 版本：{version}")
    root, _ = _read_rtpc_node(data, 8)
    return root


def _walk(node: RtpcNode):
    yield node
    for child in node.children:
        yield from _walk(child)


def _prop(node: RtpcNode, name_hash: int, default=None):
    for prop_hash, _prop_type, value in node.props:
        if prop_hash == name_hash:
            return value
    return default


def _node_class(node: RtpcNode) -> str | None:
    value = _prop(node, CLASS_HASH)
    return value if isinstance(value, str) else None


def _variant_nodes(animal: RtpcNode) -> list[RtpcNode]:
    found: list[RtpcNode] = []
    for node in _walk(animal):
        if node is animal or _node_class(node) != VISUAL_SETTINGS_CLASS:
            continue
        for candidate in _walk(node):
            if candidate is not node and _node_class(candidate) == VARIATION_CLASS:
                found.append(candidate)
    return found


def _buckets(animal: RtpcNode) -> dict[str, list[VariantRecord]]:
    buckets: dict[str, list[VariantRecord]] = defaultdict(list)
    for node in _variant_nodes(animal):
        type_name = _prop(node, TYPE_NAME_HASH)
        if not isinstance(type_name, str) or not type_name:
            continue
        probability = _prop(node, PROBABILITY_HASH, 0)
        gender = _prop(node, GENDER_HASH, 0)
        great_one_value = _prop(node, GREAT_ONE_HASH, 0)
        rarity_value = _prop(node, RARITY_HASH, None)
        index = _prop(node, INDEX_HASH, 0)
        try:
            probability_int = int(probability)
            gender_int = int(gender)
            great_one = bool(int(great_one_value))
            index_int = int(index)
        except (TypeError, ValueError):
            continue
        try:
            rarity = int(rarity_value) if rarity_value is not None else None
        except (TypeError, ValueError):
            rarity = None
        record = VariantRecord(
            index_int, type_name, probability_int, gender_int, great_one, rarity
        )
        prefix = "great_one_" if great_one else ""
        if gender_int in (0, 1):
            buckets[f"{prefix}male"].append(record)
        if gender_int in (0, 2):
            buckets[f"{prefix}female"].append(record)
    return dict(buckets)


def _extract_animal_blo(game_exe: Path) -> bytes:
    entry = _locate_archive_file(game_exe, ANIMAL_ARCHIVE_PATH)
    archive_data = _read_archive_entry(entry)
    bundle = _decompress_aaf(archive_data)
    return _extract_sarc_file(bundle, ANIMAL_BLO_PATH)


def _read_species_table(path: Path) -> dict[str, dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as stream:
        result: dict[str, dict[str, str]] = {}
        for row in csv.DictReader(stream, delimiter="\t"):
            key = row.get("key")
            if key:
                result.setdefault(key, row)
        return result


def _read_baseline(path: Path | None) -> dict[tuple[str, str], list[dict[str, str]]]:
    if path is None or not path.is_file():
        return {}
    grouped: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)
    with path.open("r", encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream, delimiter="\t"):
            grouped[(row["species_key"], row["gender"])].append(row)
    for rows in grouped.values():
        rows.sort(key=lambda row: int(row.get("fur_order", "0") or 0))
    return grouped


def _humanize_identifier(identifier: str) -> str:
    return " ".join(part.capitalize() for part in identifier.split("_") if part)


def _match_old_key(old_key: str, suffix: str) -> bool:
    if old_key == suffix:
        return True
    if old_key.startswith(suffix + "_"):
        rest = old_key[len(suffix) + 1:]
        return rest.isdigit()
    return False


def _build_rows(
    root: RtpcNode,
    species_meta: dict[str, dict[str, str]],
    baseline: dict[tuple[str, str], list[dict[str, str]]],
) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for node in _walk(root):
        if _node_class(node) != ANIMAL_CLASS:
            continue
        species_key = _prop(node, NAME_HASH)
        if not isinstance(species_key, str) or not species_key:
            continue
        meta = species_meta.get(species_key)
        if meta is None:
            print(f"警告：物种表中没有 {species_key}", file=sys.stderr)
            meta = {"english": species_key, "chinese": "", "class": ""}
        for gender, records in _buckets(node).items():
            old_rows = baseline.get((species_key, gender), [])
            old_suffix_matches: dict[str, list[dict[str, str]]] = defaultdict(list)
            group_suffixes = {
                record.type_name.removeprefix("animal_visual_variation_")
                for record in records
            }
            for old_row in old_rows:
                old_key = old_row.get("fur_key", "")
                matches = [
                    suffix
                    for suffix in group_suffixes
                    if _match_old_key(old_key, suffix)
                ]
                if not matches:
                    continue
                best_suffix = max(matches, key=len)
                old_suffix_matches[best_suffix].append(old_row)
            for match_rows in old_suffix_matches.values():
                match_rows.sort(key=lambda row: int(row.get("fur_order", "0") or 0))

            used_keys: set[str] = set()
            records_by_suffix: dict[str, list[VariantRecord]] = defaultdict(list)
            for record in records:
                records_by_suffix[record.type_name.removeprefix("animal_visual_variation_")].append(record)

            assigned: dict[int, tuple[str, str, str]] = {}
            for suffix, group_records in records_by_suffix.items():
                candidates = old_suffix_matches.get(suffix, [])
                for position, record in enumerate(group_records):
                    old_row = candidates[position] if position < len(candidates) else None
                    if old_row is not None:
                        fur_key = old_row.get("fur_key", "") or suffix
                        english = old_row.get("fur_english", "") or _humanize_identifier(suffix)
                        chinese = old_row.get("fur_chinese", "")
                    else:
                        fur_key = suffix
                        if fur_key in used_keys:
                            counter = 2
                            while f"{suffix}_{counter}" in used_keys:
                                counter += 1
                            fur_key = f"{suffix}_{counter}"
                        english = _humanize_identifier(suffix)
                        chinese = ""
                    used_keys.add(fur_key)
                    assigned[id(record)] = (fur_key, english, chinese)

            total_weight = sum(record.probability for record in records)
            for order, record in enumerate(records, 1):
                fur_key, english, chinese = assigned[id(record)]
                rows.append(
                    {
                        "species_key": species_key,
                        "species_english": meta.get("english", ""),
                        "species_chinese": meta.get("chinese", ""),
                        "hunt_class": meta.get("class", ""),
                        "gender": gender,
                        "fur_order": str(order),
                        "fur_key": fur_key,
                        "fur_english": english,
                        "fur_chinese": chinese,
                        "weight": str(record.probability),
                        "total_weight": str(total_weight),
                        "variant_index": str(record.index),
                        "type_name": record.type_name,
                        "rarity": "" if record.rarity is None else str(record.rarity),
                        "great_one": "1" if record.great_one else "0",
                    }
                )

    rows.sort(
        key=lambda row: (
            int(row["hunt_class"]) if row["hunt_class"].lstrip("-").isdigit() else 10**9,
            row["species_english"].casefold(),
            row["species_key"],
            {"male": 0, "female": 1, "great_one_male": 2, "great_one_female": 3}.get(
                row["gender"], 9
            ),
            int(row["fur_order"]),
        )
    )
    return rows


def extract(
    game_exe: Path,
    output: Path,
    baseline_path: Path | None,
    species_table_path: Path,
) -> int:
    version = read_game_version(game_exe)
    print(f"游戏版本：{version.code_final}，归档版本：{version.archives}")
    species_meta = _read_species_table(species_table_path)
    baseline = _read_baseline(baseline_path)
    root = _parse_rtpc(_extract_animal_blo(game_exe))
    rows = _build_rows(root, species_meta, baseline)
    if not rows:
        raise FurExtractionError("没有提取到任何毛色记录。")
    fields = [
        "species_key",
        "species_english",
        "species_chinese",
        "hunt_class",
        "gender",
        "fur_order",
        "fur_key",
        "fur_english",
        "fur_chinese",
        "weight",
        "total_weight",
        "variant_index",
        "type_name",
        "rarity",
        "great_one",
    ]
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, delimiter="\t", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--game", default=None, help="游戏目录或 theHunterCotW_F.exe")
    parser.add_argument(
        "--output",
        default=str(REPO_ROOT / "cotw" / "fur_variants.tsv"),
        help="输出 TSV 路径",
    )
    parser.add_argument(
        "--baseline",
        default=None,
        help="可选的旧毛皮表，用其中文/英文名和旧毛色键进行对齐",
    )
    parser.add_argument(
        "--species-table",
        default=str(REPO_ROOT / "cotw" / "species_hash_names.tsv"),
        help="物种名称表路径",
    )
    args = parser.parse_args()
    game_exe = _find_game_exe(args.game)
    output = Path(args.output)
    baseline_path = Path(args.baseline) if args.baseline else output
    rows = extract(game_exe, output, baseline_path, Path(args.species_table))
    print(f"已写入 {output}，共 {rows} 条毛色记录。")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (FurExtractionError, GameDataError, OSError, ValueError, zlib.error, struct.error) as exc:
        print(f"提取失败：{exc}", file=sys.stderr)
        raise SystemExit(1)
