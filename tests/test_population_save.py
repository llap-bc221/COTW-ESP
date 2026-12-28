from __future__ import annotations

import os
import struct
import sys
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cotw.animal_model import AnimalDataSource  # noqa: E402
from cotw.population_save import (  # noqa: E402
    ListMatchError,
    ListMatchGate,
    PopulationWatcher,
    SaveAnimal,
    SavePopulation,
    SaveWatcherState,
    find_current_population_file,
    load_save_species_table,
    match_population,
)
from cotw.reader import Animal, Snapshot  # noqa: E402
from cotw.save_format import parse_save_container  # noqa: E402


def _save_animal(
    *,
    seed: int,
    weight: float,
    species_key: str = "prong_horn",
    name: str = "叉角羚",
    memory_hash: int = 0x27292CB5,
    sex: str = "♂",
    gender_key: str = "male",
    fur_name: str = "深色",
) -> SaveAnimal:
    return SaveAnimal(
        species_hash=758166478,
        species_key=species_key,
        name=name,
        sex=sex,
        gender_key=gender_key,
        weight_kg=weight,
        trophy_score=98.0,
        fur_key="dark",
        fur_name=fur_name,
        fur_rarity=1,
        visual_seed=seed,
        memory_hash=memory_hash,
        hunt_class=3,
        is_scripted=False,
        group_index=0,
        spawn_area=100,
        grade="金",
    )


def _snapshot(*animals: Animal) -> Snapshot:
    return Snapshot(
        animals=tuple(animals),
        camera=(0.0, 0.0, 0.0),
        matrix=(1.0,),
        layout="row",
        world=1,
        manager=2,
        timestamp=time.monotonic(),
    )


def _memory_animal(
    *,
    seed: int,
    weight: float,
    name_hash: int = 0x27292CB5,
    address: int = 1000,
) -> Animal:
    return Animal(
        address=address,
        name="叉角羚",
        sex="♂",
        is_bird=False,
        position=(1.0, 2.0, 3.0),
        distance=10.0,
        hp=100.0,
        hp_max=100.0,
        alive=True,
        species_key="prong_horn",
        weight_kg=weight,
        trophy_score=98.0,
        grade="银",
        hunt_class=3,
        visual_seed=seed,
        name_hash=name_hash,
        data_source=AnimalDataSource.MEMORY,
    )


class SaveContainerTests(unittest.TestCase):
    def test_parse_compressed_container(self):
        payload = b"\x01\x01\x00\x00\x00payload"
        header = bytearray(0x20)
        header[:4] = b"SAVE"
        struct.pack_into("<I", header, 0x04, 0x00335D13)
        struct.pack_into("<I", header, 0x08, len(payload))
        header[0x10:0x14] = b"COMP"
        container = parse_save_container(bytes(header) + zlib.compress(payload))
        self.assertEqual(container.payload, payload)
        self.assertEqual(container.unpacked_size, len(payload))

    def test_reject_bad_tag(self):
        header = bytearray(0x20)
        header[:4] = b"SAVE"
        header[0x10:0x14] = b"NOPE"
        with self.assertRaises(Exception):
            parse_save_container(bytes(header))


class SaveSpeciesTests(unittest.TestCase):
    def test_current_map_species_mapping_includes_memory_hash(self):
        record = load_save_species_table()[758166478]
        self.assertEqual(record.key, "prong_horn")
        self.assertEqual(record.memory_hash, 0x27292CB5)
        self.assertEqual(record.hunt_class, 3)


class SaveMatchingTests(unittest.TestCase):
    def test_matches_by_seed_species_weight_and_sex(self):
        save = _save_animal(seed=1812415488, weight=58.05)
        population = SavePopulation(
            reserve_index=22,
            source_path="animal_population_22",
            modified_ns=1,
            file_size=1,
            animals=(save,),
            by_seed={save.visual_seed: (save,)},
            parsed_at=0.0,
        )
        memory = _memory_animal(seed=1812415488, weight=58.05)
        snapshot, status = match_population(
            _snapshot(memory),
            SaveWatcherState(
                population,
                "",
                1,
                0.0,
                reserve_index=22,
                save_path="animal_population_22",
            ),
        )
        self.assertIs(status.source, AnimalDataSource.LOCAL_SAVE)
        self.assertEqual(status.matched, 1)
        matched = snapshot.animals[0]
        self.assertIs(matched.data_source, AnimalDataSource.LOCAL_SAVE)
        self.assertEqual(matched.fur_name, "深色")
        self.assertEqual(matched.address, memory.address)
        self.assertEqual(matched.position, memory.position)
        self.assertEqual(matched.name_hash, memory.name_hash)

    def test_weight_mismatch_falls_back_to_memory(self):
        save = _save_animal(seed=1812415488, weight=58.05)
        population = SavePopulation(
            22,
            "animal_population_22",
            1,
            1,
            (save,),
            {save.visual_seed: (save,)},
            0.0,
        )
        snapshot, status = match_population(
            _snapshot(_memory_animal(seed=1812415488, weight=61.0)),
            SaveWatcherState(population, "", 1, 0.0, 22),
        )
        self.assertIs(status.source, AnimalDataSource.MEMORY)
        self.assertEqual(status.matched, 0)
        self.assertIn("未匹配", status.reason)
        self.assertIs(snapshot.animals[0].data_source, AnimalDataSource.MEMORY)

    def test_unavailable_save_reports_reason(self):
        snapshot, status = match_population(
            _snapshot(_memory_animal(seed=1, weight=58.05)),
            SaveWatcherState(None, "未找到本机存档目录", 1, 0.0),
        )
        self.assertIs(status.source, AnimalDataSource.MEMORY)
        self.assertIn("未找到本机存档目录", status.reason)
        self.assertEqual(len(snapshot.animals), 1)

    def test_partial_matches_keep_unmatched_memory_animal(self):
        first = _save_animal(seed=111, weight=58.0)
        population = SavePopulation(
            22,
            "animal_population_22",
            1,
            1,
            (first,),
            {111: (first,)},
            0.0,
        )
        snapshot, status = match_population(
            _snapshot(
                _memory_animal(seed=111, weight=58.0, address=1),
                _memory_animal(seed=222, weight=58.0, address=2),
            ),
            SaveWatcherState(population, "", 1, 0.0, 22),
        )
        self.assertIs(status.source, AnimalDataSource.LOCAL_SAVE)
        self.assertEqual((status.matched, status.total), (1, 2))
        self.assertIn("使用内存", status.reason)
        self.assertIs(
            snapshot.animals[1].data_source, AnimalDataSource.MEMORY
        )


class SaveWatcherTests(unittest.TestCase):
    def test_no_population_file_reports_reason(self):
        with tempfile.TemporaryDirectory() as folder:
            watcher = PopulationWatcher()
            watcher._save_dir = Path(folder)
            state = watcher.poll_once()
            self.assertIsNone(state.population)
            self.assertIn("没有动物种群文件", state.error)

    def test_invalid_population_file_reports_parse_error(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "animal_population_22"
            path.write_bytes(b"not a save")
            watcher = PopulationWatcher()
            watcher._save_dir = Path(folder)
            state = watcher.poll_once()
            self.assertIsNone(state.population)
            self.assertIn("存档读取失败", state.error)

    def test_newest_population_file_is_selected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            old = root / "animal_population_1"
            new = root / "animal_population_2"
            old.write_bytes(b"old")
            new.write_bytes(b"new")
            now = time.time_ns()
            os.utime(old, ns=(now - 10_000_000_000, now - 10_000_000_000))
            os.utime(new, ns=(now, now))
            path, error = find_current_population_file(root)
            self.assertEqual(error, "")
            self.assertEqual(path, new)


class ListMatchGateTests(unittest.TestCase):
    def test_requires_open_list(self):
        gate = ListMatchGate()
        with self.assertRaises(ListMatchError):
            gate.match(
                _snapshot(_memory_animal(seed=1, weight=58.0)),
                SaveWatcherState(None, "未找到本机存档目录", 1, 0.0),
            )

    def test_limits_matching_to_once_per_ten_seconds(self):
        save = _save_animal(seed=1812415488, weight=58.05)
        population = SavePopulation(
            22,
            "animal_population_22",
            1,
            1,
            (save,),
            {save.visual_seed: (save,)},
            0.0,
        )
        state = SaveWatcherState(population, "", 1, 0.0, 22)
        snapshot = _snapshot(
            _memory_animal(seed=1812415488, weight=58.05)
        )
        gate = ListMatchGate()
        gate.set_list_open(True)
        with patch("cotw.population_save.time.monotonic", return_value=100.0):
            gate.match(snapshot, state)
        with patch("cotw.population_save.time.monotonic", return_value=105.0):
            with self.assertRaises(ListMatchError):
                gate.match(snapshot, state)
        with patch("cotw.population_save.time.monotonic", return_value=110.0):
            gate.match(snapshot, state)


if __name__ == "__main__":
    unittest.main()
