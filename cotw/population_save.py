"""本机动物种群存档的读取、缓存监听与内存实体匹配。"""
from __future__ import annotations

import csv
import math
import os
import threading
import time
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from .adf import AdfError, parse_adf
from .animal_model import (
    AnimalDataSource,
    AnimalSourceStatus,
    choose_animal_source,
)
from .fur_data import FurTable, FurTableError, active_fur_table
from .reader import Animal, Snapshot
from .save_format import SaveFormatError, load_save_container
from .trophy import grade_for

SAVE_SPECIES_PATH = Path(__file__).with_name("save_species_hashes.tsv")
SAVE_ROOTS = (
    Path("Avalanche Studios") / "COTW" / "Saves",
    Path("Avalanche Studios") / "Epic Games Store" / "COTW" / "Saves",
)
LIST_MATCH_INTERVAL_SECONDS = 10.0


class ListMatchError(RuntimeError):
    """动物列表未打开或匹配间隔不足时拒绝匹配。"""


@dataclass(frozen=True)
class SaveSpeciesRecord:
    save_hash: int
    key: str
    memory_hash: int
    english: str
    chinese: str
    hunt_class: int | None


@dataclass(frozen=True)
class SaveAnimal:
    species_hash: int
    species_key: str
    name: str
    sex: str | None
    gender_key: str | None
    weight_kg: float | None
    trophy_score: float | None
    fur_key: str | None
    fur_name: str | None
    fur_rarity: int | None
    visual_seed: int | None
    memory_hash: int | None
    hunt_class: int | None
    is_scripted: bool
    group_index: int
    spawn_area: int | None
    grade: str

@dataclass(frozen=True)
class SavePopulation:
    reserve_index: int
    source_path: str
    modified_ns: int
    file_size: int
    animals: tuple[SaveAnimal, ...]
    by_seed: dict[int, tuple[SaveAnimal, ...]]
    parsed_at: float
    unknown_species_hashes: tuple[int, ...] = ()
    fur_error: str = ""


@dataclass(frozen=True)
class SaveWatcherState:
    population: SavePopulation | None
    error: str
    version: int
    updated_at: float
    reserve_index: int | None = None
    save_path: str = ""
    modified_ns: int | None = None


@lru_cache(maxsize=4)
def _load_save_species_table(path_text: str) -> dict[int, SaveSpeciesRecord]:
    records: dict[int, SaveSpeciesRecord] = {}
    with open(path_text, "r", encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, delimiter="\t")
        required = {
            "hash",
            "key",
            "memory_hash",
            "english",
            "chinese",
            "class",
        }
        if not required.issubset(reader.fieldnames or ()):
            raise ValueError("存档物种映射表缺少字段")
        for row in reader:
            save_hash = int(row["hash"], 16)
            memory_hash = int(row["memory_hash"], 16)
            hunt_class = int(row["class"]) if row.get("class") else None
            records[save_hash] = SaveSpeciesRecord(
                save_hash=save_hash,
                key=row["key"].strip(),
                memory_hash=memory_hash,
                english=row["english"].strip(),
                chinese=row["chinese"].strip(),
                hunt_class=hunt_class,
            )
    return records


def load_save_species_table(
    path: str | os.PathLike[str] | None = None,
) -> dict[int, SaveSpeciesRecord]:
    return _load_save_species_table(str(path or SAVE_SPECIES_PATH))


def _documents_directory() -> Path | None:
    if os.name == "nt":
        try:
            import ctypes
            import ctypes.wintypes as wt

            class Guid(ctypes.Structure):
                _fields_ = [
                    ("Data1", ctypes.c_uint32),
                    ("Data2", ctypes.c_uint16),
                    ("Data3", ctypes.c_uint16),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

            documents_id = Guid(
                0xFDD39AD0,
                0x238F,
                0x46AF,
                (ctypes.c_ubyte * 8)(
                    0xAD, 0xB4, 0x6C, 0x85, 0x48, 0x03, 0x69, 0xC7
                ),
            )
            shell32 = ctypes.WinDLL("shell32", use_last_error=True)
            ole32 = ctypes.WinDLL("ole32")
            shell32.SHGetKnownFolderPath.argtypes = [
                ctypes.POINTER(Guid),
                wt.DWORD,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_wchar_p),
            ]
            shell32.SHGetKnownFolderPath.restype = ctypes.c_long
            output = ctypes.c_wchar_p()
            result = shell32.SHGetKnownFolderPath(
                ctypes.byref(documents_id),
                0,
                None,
                ctypes.byref(output),
            )
            if result == 0 and output.value:
                try:
                    return Path(output.value)
                finally:
                    ole32.CoTaskMemFree(output)
        except (AttributeError, OSError):
            pass
    return None


def _documents_candidates() -> list[Path]:
    candidates: list[Path] = []

    def add(path: Path | None) -> None:
        if path is None:
            return
        try:
            resolved = path.expanduser()
        except (OSError, RuntimeError):
            return
        if resolved not in candidates:
            candidates.append(resolved)

    add(_documents_directory())
    add(Path.home() / "Documents")
    for variable in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        value = os.environ.get(variable)
        if value:
            add(Path(value) / "Documents")
    return candidates


def save_roots() -> list[Path]:
    roots: list[Path] = []
    for documents in _documents_candidates():
        for relative in SAVE_ROOTS:
            root = documents / relative
            if root not in roots:
                roots.append(root)
    return roots


def population_file_index(path: str | os.PathLike[str]) -> int:
    suffix = Path(path).name.rsplit("_", 1)[-1]
    if not suffix.isdigit():
        raise ValueError(f"不是动物种群存档：{path}")
    return int(suffix)


def _list_population_files(folder: Path) -> list[Path]:
    try:
        return [
            path
            for path in folder.glob("animal_population_*")
            if path.is_file() and path.name.rsplit("_", 1)[-1].isdigit()
        ]
    except OSError:
        return []


def _account_directories(save_dir: Path | None) -> list[Path]:
    if save_dir is not None:
        if _list_population_files(save_dir):
            return [save_dir]
        children = []
        try:
            for child in save_dir.iterdir():
                if child.is_dir() and _list_population_files(child):
                    children.append(child)
        except OSError:
            pass
        return children
    accounts: list[Path] = []
    for root in save_roots():
        try:
            if not root.is_dir():
                continue
            for child in root.iterdir():
                if child.is_dir() and _list_population_files(child):
                    accounts.append(child)
        except OSError:
            continue
    return accounts


def find_current_population_file(
    save_dir: str | os.PathLike[str] | None = None,
) -> tuple[Path | None, str]:
    override = Path(save_dir) if save_dir is not None else None
    accounts = _account_directories(override)
    if not accounts:
        if override is not None:
            return None, f"存档目录中没有动物种群文件：{override}"
        return None, "未找到本机存档目录"
    candidates: list[Path] = []
    for account in accounts:
        candidates.extend(_list_population_files(account))
    if not candidates:
        return None, "存档目录中没有 animal_population_* 文件"
    try:
        selected = max(
            candidates,
            key=lambda path: (path.stat().st_mtime_ns, path.name),
        )
    except OSError as exc:
        return None, f"读取存档信息失败：{exc}"
    return selected, ""


def load_population_file(
    path: str | os.PathLike[str],
    *,
    modified_ns: int | None = None,
    file_size: int | None = None,
    fur_table: FurTable | None = None,
) -> SavePopulation:
    file_path = Path(path)
    if modified_ns is None or file_size is None:
        stat = file_path.stat()
        modified_ns = stat.st_mtime_ns
        file_size = stat.st_size
    fur_error = ""
    if fur_table is None:
        try:
            fur_table = active_fur_table()
        except FurTableError as exc:
            fur_error = str(exc)
            fur_table = None
    species_table = load_save_species_table()
    container = load_save_container(str(file_path))
    root = parse_adf(container.payload)
    animals: list[SaveAnimal] = []
    unknown_hashes: set[int] = set()
    populations = root.get("Populations") or []
    if not isinstance(populations, list):
        raise AdfError("Populations 不是数组")
    for population in populations:
        if not isinstance(population, dict):
            continue
        species_hash = int(population.get("NameHashId") or 0)
        record = species_table.get(species_hash)
        if record is None:
            unknown_hashes.add(species_hash)
        groups = population.get("Groups") or []
        if not isinstance(groups, list):
            continue
        for group_index, group in enumerate(groups):
            if not isinstance(group, dict):
                continue
            spawn_area = group.get("SpawnAreadId")
            raw_animals = group.get("Animals") or []
            if not isinstance(raw_animals, list):
                continue
            for raw in raw_animals:
                if not isinstance(raw, dict):
                    continue
                raw_gender = raw.get("Gender")
                if raw_gender == 1:
                    gender_key, sex = "male", "♂"
                elif raw_gender == 2:
                    gender_key, sex = "female", "♀"
                else:
                    gender_key, sex = None, None
                weight = raw.get("Weight")
                weight_kg = (
                    float(weight)
                    if isinstance(weight, (int, float))
                    and math.isfinite(weight)
                    and 0.0 < weight < 10_000.0
                    else None
                )
                score = raw.get("Score")
                trophy_score = (
                    float(score)
                    if isinstance(score, (int, float))
                    and math.isfinite(score)
                    and 0.0 <= score < 100_000.0
                    else None
                )
                seed_raw = raw.get("VisualVariationSeed")
                visual_seed = (
                    int(seed_raw)
                    if isinstance(seed_raw, (int, float))
                    and 0 <= int(seed_raw) <= 0xFFFFFFFF
                    else None
                )
                key = record.key if record is not None else ""
                name = (
                    record.chinese
                    if record is not None and record.chinese
                    else record.english
                    if record is not None and record.english
                    else f"未知物种 #{species_hash:08x}"
                )
                grade = (
                    grade_for(
                        key,
                        sex,
                        weight_kg,
                        trophy_score,
                    )
                    if key
                    else "无"
                )
                variant = None
                if fur_table is not None and key and gender_key and visual_seed is not None:
                    variant = fur_table.decode(
                        key,
                        gender_key,
                        visual_seed,
                        great_one=grade == "珍禽异兽",
                    )
                animals.append(
                    SaveAnimal(
                        species_hash=species_hash,
                        species_key=key,
                        name=name,
                        sex=sex,
                        gender_key=gender_key,
                        weight_kg=weight_kg,
                        trophy_score=trophy_score,
                        fur_key=variant.fur_key if variant else None,
                        fur_name=variant.name if variant else None,
                        fur_rarity=variant.rarity if variant else None,
                        visual_seed=visual_seed,
                        memory_hash=record.memory_hash if record else None,
                        hunt_class=record.hunt_class if record else None,
                        is_scripted=bool(raw.get("IsScripted")),
                        group_index=group_index,
                        spawn_area=(
                            int(spawn_area)
                            if isinstance(spawn_area, int)
                            else None
                        ),
                        grade=grade,
                    )
                )
    by_seed: dict[int, list[SaveAnimal]] = {}
    for animal in animals:
        if animal.visual_seed is None:
            continue
        by_seed.setdefault(animal.visual_seed, []).append(animal)
    return SavePopulation(
        reserve_index=population_file_index(file_path),
        source_path=str(file_path),
        modified_ns=int(modified_ns),
        file_size=int(file_size),
        animals=tuple(animals),
        by_seed={key: tuple(value) for key, value in by_seed.items()},
        parsed_at=time.monotonic(),
        unknown_species_hashes=tuple(sorted(unknown_hashes)),
        fur_error=fur_error,
    )


class PopulationWatcher:
    def __init__(
        self,
        save_dir: str | os.PathLike[str] | None = None,
        interval: float = 2.0,
    ) -> None:
        self._save_dir = Path(save_dir) if save_dir is not None else None
        self._interval = max(0.2, float(interval))
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._version = 0
        self._cached_path: Path | None = None
        self._cached_mtime_ns: int | None = None
        self._cached_size: int | None = None
        self._cached_population: SavePopulation | None = None
        self._state = SaveWatcherState(
            None,
            "正在读取本机存档…",
            self._version,
            time.monotonic(),
        )

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="cotw-save-watch",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self._interval + 1.0)
            self._thread = None

    def current(self) -> SaveWatcherState:
        with self._lock:
            return self._state

    def poll_once(self) -> SaveWatcherState:
        path, error = find_current_population_file(self._save_dir)
        if path is None:
            self._cached_path = None
            self._cached_mtime_ns = None
            self._cached_size = None
            self._cached_population = None
            return self._publish(None, error, None, None)
        try:
            stat = path.stat()
        except OSError as exc:
            return self._publish(
                None, f"读取存档信息失败：{exc}", None, None
            )
        if (
            path == self._cached_path
            and stat.st_mtime_ns == self._cached_mtime_ns
            and stat.st_size == self._cached_size
            and self._cached_population is not None
        ):
            with self._lock:
                return self._state
        try:
            population = load_population_file(
                path,
                modified_ns=stat.st_mtime_ns,
                file_size=stat.st_size,
            )
        except (OSError, SaveFormatError, AdfError, ValueError) as exc:
            self._cached_path = path
            self._cached_mtime_ns = None
            self._cached_size = None
            self._cached_population = None
            return self._publish(
                None,
                f"存档读取失败：{exc}",
                path,
                None,
            )
        self._cached_path = path
        self._cached_mtime_ns = stat.st_mtime_ns
        self._cached_size = stat.st_size
        self._cached_population = population
        return self._publish(population, "", path, stat.st_mtime_ns)

    def _publish(
        self,
        population: SavePopulation | None,
        error: str,
        path: Path | None,
        modified_ns: int | None,
    ) -> SaveWatcherState:
        reserve_index = None
        if path is not None:
            try:
                reserve_index = population_file_index(path)
            except ValueError:
                reserve_index = None
        with self._lock:
            changed = (
                population is not self._state.population
                or error != self._state.error
                or reserve_index != self._state.reserve_index
                or (str(path) if path else "") != self._state.save_path
                or modified_ns != self._state.modified_ns
            )
            if changed:
                self._version += 1
            self._state = SaveWatcherState(
                population=population,
                error=error,
                version=self._version,
                updated_at=time.monotonic(),
                reserve_index=reserve_index,
                save_path=str(path) if path else "",
                modified_ns=modified_ns,
            )
            return self._state

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                self._publish(None, f"存档监听失败：{exc}", None, None)
            self._stop.wait(self._interval)


def _species_matches(memory: Animal, save: SaveAnimal) -> bool:
    if save.memory_hash is not None and memory.name_hash is not None:
        if save.memory_hash != memory.name_hash:
            return False
    elif save.species_key and memory.species_key:
        if save.species_key != memory.species_key:
            return False
    else:
        return False
    return True


def _weight_matches(memory: Animal, save: SaveAnimal) -> bool:
    if memory.weight_kg is None or save.weight_kg is None:
        return False
    return math.isclose(
        memory.weight_kg,
        save.weight_kg,
        rel_tol=1e-4,
        abs_tol=0.05,
    )


def _sex_matches(memory: Animal, save: SaveAnimal) -> bool:
    if memory.sex and save.sex:
        return memory.sex == save.sex
    return True


def match_population(
    snapshot: Snapshot,
    state: SaveWatcherState,
) -> tuple[Snapshot, AnimalSourceStatus]:
    """纯匹配函数；实时叠层不得调用，后续动物列表只能通过 ListMatchGate 调用。"""
    total = len(snapshot.animals)
    population = state.population
    if population is None:
        reason = state.error or "本机存档不可用"
        return snapshot, AnimalSourceStatus(
            AnimalDataSource.MEMORY,
            reason,
            total=total,
            save_path=state.save_path,
        )
    if total == 0:
        return snapshot, AnimalSourceStatus(
            AnimalDataSource.MEMORY,
            "当前范围内没有内存实体，无法匹配本机存档",
            total=0,
            reserve_index=state.reserve_index,
            save_path=state.save_path,
        )
    matched = 0
    animals: list[Animal] = []
    for memory in snapshot.animals:
        save = None
        if memory.visual_seed is not None:
            candidates = population.by_seed.get(
                memory.visual_seed, ()
            )
            for candidate in candidates:
                if not _species_matches(memory, candidate):
                    continue
                if not _weight_matches(memory, candidate):
                    continue
                if not _sex_matches(memory, candidate):
                    continue
                save = candidate
                break
        if save is None:
            animals.append(memory)
            continue
        matched += 1
        animals.append(
            replace(
                memory,
                name=save.name,
                sex=save.sex,
                species_key=save.species_key,
                weight_kg=save.weight_kg,
                trophy_score=save.trophy_score,
                grade=(
                    grade_for(
                        save.species_key,
                        save.sex,
                        save.weight_kg,
                        save.trophy_score,
                    )
                    if save.species_key
                    else "无"
                ),
                hunt_class=save.hunt_class
                if save.hunt_class is not None
                else memory.hunt_class,
                visual_seed=save.visual_seed,
                fur_key=save.fur_key,
                fur_name=save.fur_name,
                data_source=AnimalDataSource.LOCAL_SAVE,
            )
        )
    if matched == 0:
        return snapshot, AnimalSourceStatus(
            AnimalDataSource.MEMORY,
            "已读取本机存档，但内存实体未匹配（种子、物种、重量或性别不一致）",
            total=total,
            reserve_index=state.reserve_index,
            save_path=state.save_path,
        )
    source = choose_animal_source(
        local_save_available=True,
        save_matches=True,
    )
    return replace(snapshot, animals=tuple(animals)), AnimalSourceStatus(
        source,
        (
            f"已匹配 {matched}/{total} 个内存实体"
            if matched == total
            else f"已匹配 {matched}/{total} 个内存实体，"
            f"{total - matched} 个未匹配实体使用内存"
        ),
        matched=matched,
        total=total,
        reserve_index=state.reserve_index,
        save_path=state.save_path,
    )


class ListMatchGate:
    """动物列表专用存档匹配入口。

    实时叠层不调用本类。后续只有动物列表打开时才允许调用，并且两次匹配至少
    间隔 10 秒，避免每次刷新都解析或匹配整份种群。
    """

    def __init__(self, interval: float = LIST_MATCH_INTERVAL_SECONDS) -> None:
        self._interval = max(0.0, float(interval))
        self._list_open = False
        self._last_match_at: float | None = None
        self._lock = threading.Lock()

    def set_list_open(self, is_open: bool) -> None:
        with self._lock:
            self._list_open = bool(is_open)

    def match(
        self,
        snapshot: Snapshot,
        state: SaveWatcherState,
    ) -> tuple[Snapshot, AnimalSourceStatus]:
        with self._lock:
            if not self._list_open:
                raise ListMatchError("动物列表尚未打开，禁止执行存档匹配")
            now = time.monotonic()
            if (
                self._last_match_at is not None
                and now - self._last_match_at < self._interval
            ):
                raise ListMatchError("存档匹配间隔不足 10 秒")
            self._last_match_at = now
        return match_population(snapshot, state)
