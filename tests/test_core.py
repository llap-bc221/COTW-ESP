from __future__ import annotations

import io
import ctypes
import json
import math
import os
import queue
import struct
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image, ImageDraw  # noqa: E402

from main import Engine, snapshot_is_fresh  # noqa: E402
from cotw.animal_model import AnimalDataSource, choose_animal_source  # noqa: E402
from cotw.calibration_cache import (  # noqa: E402
    CalibrationCache,
    CalibrationCacheError,
    load_calibration_cache,
    save_calibration_cache,
)
from cotw.config import (  # noqa: E402
    DEFAULT_OFFSETS,
    MARKER_STYLES,
    Config,
    migrate_legacy_data,
)
from cotw.data_status import load_data_status, record_data_status  # noqa: E402
from cotw.fur_data import FurVariant  # noqa: E402
from cotw.game_data import (  # noqa: E402
    LOCALIZATION_VPATH,
    extract_localization,
    hash32,
    locate_localization_file,
    read_game_version,
)
from cotw.names import (  # noqa: E402
    NameRecord,
    NameTable,
    build_name_table,
    load_name_table,
    merge_reference_keys,
    save_name_table,
)
from cotw.offsets import scan_camera, scan_world  # noqa: E402
from cotw.overlay import (  # noqa: E402
    _animal_color,
    _clear_dib_rects,
    _cluster_targets,
    _copy_premultiplied_rects,
    _font,
    _label_groups,
    _label_text,
    _marker_box,
    _mode_opacity,
    _select_group_fur,
    _target_opacity,
    _target_scale,
    premultiplied_bgra,
    render_overlay,
    render_overlay_with_rects,
)
from cotw.project import (  # noqa: E402
    camera_position_maps_to_origin,
    choose_layout,
    matrix_plausible,
    project,
)
from cotw.reader import (  # noqa: E402
    Animal,
    NEW_ANIMAL_RETRY_SECONDS,
    ReadRequirements,
    Snapshot,
    _compose_view_projection,
    _parse_animal,
    _prune_new_failures,
    _read_projection_scales,
    _read_full_view_projection,
    probe_world,
    read_snapshot,
    reset_frame_cache,
    valid_position,
)
from cotw.scoring_data import (  # noqa: E402
    ScoringRange,
    ScoringTable,
    active_scoring_table,
)
from cotw.species import parse_species, parse_species_info  # noqa: E402
from cotw.trophy import grade_for, is_great_one, thresholds  # noqa: E402
from cotw.win32 import (  # noqa: E402
    WS_CAPTION,
    WS_MAXIMIZE,
    WS_POPUP,
    ReadError,
    WindowRect,
    fullscreen_from_window_state,
)


class FakeProcess:
    base = 0x140000000
    module_size = 0x3000000

    def __init__(self):
        self.chunks: list[tuple[int, bytes]] = []

    def add(self, address: int, data: bytes):
        self.chunks.append((address, data))
        return self

    def read(self, address: int, size: int) -> bytes:
        end = address + size
        if size <= 0:
            return b""
        buffer = bytearray(size)
        covered = bytearray(size)
        for start, chunk in self.chunks:
            chunk_start = max(address, start)
            chunk_end = min(end, start + len(chunk))
            if chunk_start < chunk_end:
                left = chunk_start - address
                right = chunk_end - address
                data_offset = chunk_start - start
                buffer[left:right] = chunk[data_offset : data_offset + right - left]
                covered[left:right] = b"\x01" * (right - left)
        if not all(covered):
            raise RuntimeError(f"unmapped {address:#x}+{size:#x}")
        return bytes(buffer)

    def try_read(self, address: int, size: int):
        try:
            return self.read(address, size)
        except RuntimeError:
            return None

    def try_u64(self, address: int):
        raw = self.try_read(address, 8)
        return None if raw is None else struct.unpack("<Q", raw)[0]

    def u64(self, address: int):
        return struct.unpack("<Q", self.read(address, 8))[0]

    def f32(self, address: int, count: int = 1):
        return struct.unpack(f"<{count}f", self.read(address, 4 * count))


def q(value: int) -> bytes:
    return struct.pack("<Q", value)


def plant_anchor(pm, entity: int, position: tuple[float, float, float]) -> None:
    owner = 0x300000000 + (entity & 0xFFFFFF)
    pm.add(entity + 0x10, b"\x00" * 0x200)
    pm.add(entity + DEFAULT_OFFSETS["entity_anchor_link"], q(owner))
    pm.add(owner + DEFAULT_OFFSETS["entity_anchor_rva"], struct.pack("<3f", *position))


class SpeciesTests(unittest.TestCase):
    def test_common_path(self):
        name, sex, bird = parse_species(b"animals/whitetail_deer/whitetail_deer_male\x00")
        self.assertEqual(name, "白尾鹿")
        self.assertEqual(sex, "♂")
        self.assertFalse(bird)

    def test_female_bird(self):
        name, sex, bird = parse_species(b"birds/canada_goose/canada_goose_female\x00")
        self.assertEqual(name, "黑额黑雁")
        self.assertEqual(sex, "♀")
        self.assertTrue(bird)

    def test_species_info_exposes_scoring_key(self):
        info = parse_species_info(b"animals/mule_deer/mule_deer_male\x00")
        self.assertEqual(info.key, "mule_deer")
        self.assertEqual(info.name, "骡鹿")
        self.assertEqual(info.sex, "♂")
        self.assertFalse(info.is_bird)

    def test_unknown_without_hash_returns_unknown_name(self):
        name, sex, bird = parse_species(b"animals/mystery_beast/mystery_beast\x00")
        self.assertEqual(name, "未知物种")
        self.assertIsNone(sex)
        self.assertFalse(bird)

    def test_aliases_and_sex_suffixes_resolve_scoring_names(self):
        info = parse_species_info(
            b"animals/white_tailed_deer/white_tailed_deer_male.rtpc\x00"
        )
        self.assertEqual(info.key, "whitetail_deer")
        self.assertEqual(info.name, "白尾鹿")
        self.assertEqual(info.sex, "♂")

        info = parse_species_info(b"animals/merriam_turkey/merriam_turkey_female\x00")
        self.assertEqual(info.key, "wild_turkey")
        self.assertEqual(info.name, "大平原火鸡")
        self.assertEqual(info.sex, "♀")

        info = parse_species_info(b"animals/fallow-deer-female\x00")
        self.assertEqual(info.key, "fallow_deer")
        self.assertEqual(info.name, "黄鹿")
        self.assertEqual(info.sex, "♀")

    def test_all_scoring_species_resolve_to_chinese_names(self):
        table = active_scoring_table()
        for key in table.species_keys:
            with self.subTest(key=key):
                info = parse_species_info(
                    f"animals/{key}/{key}_male".encode("ascii")
                )
                self.assertEqual(info.key, key)
                self.assertEqual(info.name, table.chinese_name_for(key))
                self.assertTrue(
                    any("\u4e00" <= char <= "\u9fff" for char in info.name)
                )


class NameTableTests(unittest.TestCase):
    def test_round_trip_preserves_metadata_and_special_text(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "name_table.tsv"
            table = NameTable(
                records={
                    0x430803D2: NameRecord("", "WHITETAIL DEER", "白尾鹿"),
                    0x12345678: NameRecord(
                        "",
                        'LINE ONE\tTAB\nLINE TWO "QUOTED"',
                        "中文\t制表\n换行",
                    ),
                },
                game_version="3413561",
                archives_version="3412188",
                source="archives_win64/game75.arc::settings/hp_settings/string_ids.stringlookup",
                generated_at="2026-12-21T19:00:00+08:00",
            )
            save_name_table(path, table)
            loaded = load_name_table(path)
        self.assertEqual(loaded.game_version, table.game_version)
        self.assertEqual(loaded.archives_version, table.archives_version)
        self.assertEqual(loaded.source, table.source)
        self.assertEqual(loaded.generated_at, table.generated_at)
        self.assertEqual(loaded.records[0x430803D2], table.records[0x430803D2])
        self.assertEqual(loaded.records[0x12345678], table.records[0x12345678])

    def test_runtime_table_keys_are_restored_from_reference(self):
        runtime = NameTable(
            records={
                0x430803D2: NameRecord("", "WHITETAIL DEER", "白尾鹿")
            }
        )
        reference = NameTable(
            records={
                0x430803D2: NameRecord("whitetail_deer", "WHITETAIL DEER", "白尾鹿")
            }
        )
        merged = merge_reference_keys(runtime, reference)
        self.assertEqual(merged.records[0x430803D2].key, "whitetail_deer")
        self.assertEqual(merged.records[0x430803D2].chinese, "白尾鹿")

    def test_reference_class_is_loaded_and_merged_into_runtime_table(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reference.tsv"
            path.write_text(
                "hash\tkey\tenglish\tchinese\tclass\n"
                "430803d2\twhitetail_deer\tWHITETAIL DEER\t白尾鹿\t6\n",
                encoding="utf-8",
            )
            reference = load_name_table(path)
            self.assertEqual(reference.records[0x430803D2].hunt_class, 6)
            runtime = NameTable(
                records={
                    0x430803D2: NameRecord("", "WHITETAIL DEER", "白尾鹿")
                }
            )
            merged = merge_reference_keys(runtime, reference)
            self.assertEqual(merged.records[0x430803D2].hunt_class, 6)
        with patch("cotw.names._active_table", merged):
            info = parse_species_info(
                b"animals/whitetail_deer/whitetail_deer\x00", 0x430803D2
            )
        self.assertEqual(info.hunt_class, 6)

    def test_species_hash_name_overrides_ragdoll_resource_path(self):
        table = NameTable(
            records={
                0x430803D2: NameRecord("whitetail_deer", "WHITETAIL DEER", "白尾鹿")
            }
        )
        raw = (
            b"animations/hp_ragdoll/animals/whitetail/"
            b"whitetail_ragdoll_internal_organs_100.ragdoll\x00"
        )
        with patch("cotw.names._active_table", table):
            info = parse_species_info(raw, 0x430803D2)
        self.assertEqual(info.name, "白尾鹿")
        self.assertEqual(info.key, "whitetail_deer")
        self.assertNotIn("ragdoll", info.name.lower())

    def test_missing_hash_uses_unknown_label_and_logs_once(self):
        table = NameTable(records={})
        raw = (
            b"animations/hp_ragdoll/animals/moose/moose_internal_ragdoll_100.ragdoll\x00"
        )
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "unknown.log"
            with patch("cotw.names._active_table", table), patch(
                "cotw.names.UNKNOWN_SPECIES_LOG_PATH", str(log_path)
            ):
                fallback = parse_species_info(raw, 0x7FEDCBA9)
                repeated = parse_species_info(raw, 0x7FEDCBA9)
                unknown = parse_species_info(
                    b"animations/unknown/unknown_ragdoll\x00", 0x7FEDCBA8
                )
                lines = log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(fallback.key, "moose")
        self.assertEqual(fallback.name, "未知物种 #7fedcba9")
        self.assertEqual(repeated.name, fallback.name)
        self.assertEqual(unknown.name, "未知物种 #7fedcba8")
        self.assertEqual(
            sum("name_hash=0x7fedcba9" in line for line in lines), 1
        )
        self.assertTrue(any("fallback_key=moose" in line for line in lines))


class GameDataTests(unittest.TestCase):
    TEST_NAME_HASH = 0x12345678

    @classmethod
    def _make_adf(cls) -> bytes:
        english = "WHITETAIL DEER"
        chinese = "白尾鹿"
        text_blob = (english + "\0" + chinese + "\0").encode("utf-8")
        english_offset = 0
        chinese_offset = len(english.encode("utf-8")) + 1

        languages_offset = 32
        language_count = 2
        pairs_offset = languages_offset + language_count * 32
        text_offset = pairs_offset + language_count * 8
        buffer = bytearray(text_offset + len(text_blob))
        struct.pack_into("<3I", buffer, 0, languages_offset, 16, language_count)
        struct.pack_into("<3I", buffer, 16, text_offset, 16, len(text_blob))
        for index, string_offset in enumerate((english_offset, chinese_offset)):
            language_base = languages_offset + index * 32
            struct.pack_into("<3I", buffer, language_base, pairs_offset + index * 8, 16, 1)
            struct.pack_into(
                "<II", buffer, pairs_offset + index * 8, cls.TEST_NAME_HASH, string_offset
            )
        buffer[text_offset:text_offset + len(text_blob)] = text_blob

        instance_offset = 96
        instance_size = len(buffer)
        instance_table_offset = instance_offset + instance_size
        adf = bytearray(instance_table_offset + 24)
        adf[0:4] = b" FDA"
        struct.pack_into(
            "<10I",
            adf,
            4,
            4,
            1,
            instance_table_offset,
            0,
            0,
            0,
            0,
            0,
            0,
            len(adf),
        )
        adf[instance_offset:instance_offset + instance_size] = buffer
        struct.pack_into(
            "<4I", adf, instance_table_offset, 0, 0xC7254276, instance_offset, instance_size
        )
        return bytes(adf)

    def test_version_tab_and_adf_localization_extraction(self):
        with tempfile.TemporaryDirectory() as directory:
            game_dir = Path(directory)
            archives_dir = game_dir / "archives_win64"
            archives_dir.mkdir()
            (game_dir / "versions.77.txt").write_text(
                json.dumps({"code_final": "1234567", "archives": "7654321"}),
                encoding="utf-8",
            )
            adf = self._make_adf()
            tab_data = (
                b"TAB\0"
                + struct.pack("<HHI", 2, 1, 4096)
                + struct.pack("<III", hash32(LOCALIZATION_VPATH), 0, len(adf))
            )
            (archives_dir / "game1.tab").write_bytes(tab_data)
            (archives_dir / "game1.arc").write_bytes(adf)
            game_exe = game_dir / "theHunterCotW_F.exe"

            version = read_game_version(game_exe)
            arc_path, offset, size = locate_localization_file(game_dir)
            localization = extract_localization(
                game_exe, {self.TEST_NAME_HASH: ("WHITETAIL DEER", "白尾鹿")}
            )
            table = build_name_table(
                localization.english,
                localization.chinese,
                game_version=localization.game_version.code_final,
                archives_version=localization.game_version.archives,
                source=localization.source,
                generated_at="2026-12-21T19:00:00+08:00",
                keys={self.TEST_NAME_HASH: "whitetail_deer"},
            )

        self.assertEqual(version.code_final, "1234567")
        self.assertEqual(version.archives, "7654321")
        self.assertEqual(arc_path.name, "game1.arc")
        self.assertEqual(offset, 0)
        self.assertEqual(size, len(adf))
        self.assertEqual(localization.english[self.TEST_NAME_HASH], "WHITETAIL DEER")
        self.assertEqual(localization.chinese[self.TEST_NAME_HASH], "白尾鹿")
        self.assertEqual(table.game_version, "1234567")
        self.assertEqual(table.archives_version, "7654321")
        self.assertEqual(table.records[self.TEST_NAME_HASH].key, "whitetail_deer")
        self.assertEqual(table.records[self.TEST_NAME_HASH].chinese, "白尾鹿")
        self.assertIn("game1.arc", localization.source)


class ProjectionTests(unittest.TestCase):
    def test_center_projection(self):
        # Camera at origin looking down +Z.
        matrix = (
            1, 0, 0, 0,
            0, 1, 0, 0,
            0, 0, 0, 0,
            0, 0, 1, 0,
        )
        point = project(matrix, (0, 0, 10), 1000, 500, "row")
        self.assertIsNotNone(point)
        self.assertAlmostEqual(point.x, 500, places=3)
        self.assertAlmostEqual(point.y, 250, places=3)

    def test_right_projection(self):
        matrix = (
            1, 0, 0, 0,
            0, 1, 0, 0,
            0, 0, 0, 1,
            0, 0, 1, 0,
        )
        point = project(matrix, (1, 0, 10), 1000, 500, "row")
        self.assertIsNotNone(point)
        self.assertGreater(point.x, 500)

    def test_behind_camera_is_rejected(self):
        matrix = (
            1, 0, 0, 0,
            0, 1, 0, 0,
            0, 0, 0, 1,
            0, 0, 1, 0,
        )
        self.assertIsNone(project(matrix, (0, 0, -10), 1000, 500, "row"))

    def test_camera_origin_check(self):
        matrix = (
            1, 0, 0, 0,
            0, 1, 0, 0,
            0, 0, 0, 1,
            0, 0, 1, 0,
        )
        self.assertTrue(camera_position_maps_to_origin(matrix, (0, 0, 0), "row"))
        self.assertFalse(camera_position_maps_to_origin(matrix, (3, 4, 5), "row"))

    def test_layout_choice(self):
        matrix = (
            1, 0, 0, 0,
            0, 1, 0, 0,
            0, 0, 0, 1,
            0, 0, 1, 0,
        )
        choice = choose_layout(matrix, [(0, 0, 10), (2, 0, 12)], 1000, 500, "row")
        self.assertEqual(choice.layout, "row")
        self.assertGreaterEqual(choice.visible, 2)

    def test_matrix_plausible(self):
        self.assertFalse(matrix_plausible((0,) * 16))
        self.assertFalse(matrix_plausible((float("nan"),) * 16))
        self.assertTrue(
            matrix_plausible(
                (
                    1, 0, 0, 0,
                    0, 1, 0, 0,
                    0, 0, 0, 1,
                    0, 0, 1, 0,
                )
            )
        )


class ReaderTests(unittest.TestCase):
    def test_valid_position(self):
        self.assertTrue(valid_position((1.0, 2.0, 3.0)))
        self.assertFalse(valid_position((math.inf, 2.0, 3.0)))

    def test_probe_world_accepts_structure(self):
        pm = FakeProcess()
        world = 0x200000000
        manager = 0x200001000
        begin = 0x200002000
        entity = 0x200003000
        species = 0x200004000
        path = 0x200005000

        pm.add(pm.base + 0x1000, q(world))
        pm.add(world + 0xB8, q(manager))
        pm.add(manager + 0x28, q(begin) + q(begin + 8))
        pm.add(begin, q(entity))
        plant_anchor(pm, entity, (100.0, 20.0, -50.0))
        pm.add(entity + 0x28, q(species))
        pm.add(species + 0xC0, q(path))
        pm.add(path, b"animals/mule_deer/mule_deer_male\x00" + b"\x00" * 160)

        probe = probe_world(pm, 0x1000)
        self.assertIsNotNone(probe)
        self.assertEqual(probe.count, 1)
        self.assertEqual(probe.valid, 1)
        self.assertEqual(probe.sample, ["骡鹿"])

    def test_probe_world_still_counts_unknown_name_hash(self):
        pm = FakeProcess()
        world = 0x200000000
        manager = 0x200001000
        begin = 0x200002000
        entity = 0x200003000
        species = 0x200004000
        path = 0x200005000
        pm.add(pm.base + 0x1000, q(world))
        pm.add(world + 0xB8, q(manager))
        pm.add(manager + 0x28, q(begin) + q(begin + 8))
        pm.add(begin, q(entity))
        plant_anchor(pm, entity, (100.0, 20.0, -50.0))
        pm.add(entity + 0x28, q(species))
        pm.add(species + 0xC0, q(path))
        pm.add(species + 0x08, struct.pack("<I", 0xDEADBEEF))
        pm.add(path, b"animals/mule_deer/mule_deer_male\x00" + b"\x00" * 160)
        with tempfile.TemporaryDirectory() as directory, patch(
            "cotw.names._active_table", NameTable(records={})
        ), patch(
            "cotw.names.UNKNOWN_SPECIES_LOG_PATH",
            str(Path(directory) / "unknown.log"),
        ):
            probe = probe_world(pm, 0x1000)
        self.assertIsNotNone(probe)
        self.assertEqual(probe.valid, 1)
        self.assertEqual(probe.sample, [])

    def test_probe_world_rejects_bad_vector(self):
        pm = FakeProcess()
        world = 0x200000000
        manager = 0x200001000
        pm.add(pm.base + 0x1000, q(world))
        pm.add(world + 0xB8, q(manager))
        pm.add(manager + 0x28, q(0x200002000) + q(0x200001800))  # end < begin

        self.assertIsNone(probe_world(pm, 0x1000))

    def test_prune_new_failures_removes_stale_entries(self):
        now = 1000.0
        recent = now - NEW_ANIMAL_RETRY_SECONDS / 2.0
        expired = now - NEW_ANIMAL_RETRY_SECONDS
        failed = {
            1: recent,
            2: recent,
            3: recent,
            4: expired,
        }
        _prune_new_failures(failed, {1, 2, 4}, {2: object()}, now)
        self.assertEqual(set(failed), {1})


class ScanTests(unittest.TestCase):
    def _flat_process(self):
        pm = FakeProcess()
        pm.module = bytearray(pm.module_size)
        pm.add(pm.base, bytes(pm.module))

        original_add = pm.add

        def add(address, data):
            if pm.base <= address < pm.base + pm.module_size:
                start = address - pm.base
                pm.module[start : start + len(data)] = data
                pm.chunks = [
                    (s, d) for s, d in pm.chunks if s != pm.base
                ]
                original_add(pm.base, bytes(pm.module))
            else:
                original_add(address, data)
            return pm

        pm.add = add
        return pm

    def test_scan_world_finds_shifted_slot(self):
        pm = self._flat_process()
        world_rva = 0x1010
        world = 0x200000000
        manager = 0x200001000
        begin = 0x200002000
        entity = 0x200003000
        species = 0x200004000
        path = 0x200005000

        pm.add(pm.base + world_rva, q(world))
        pm.add(world + 0xB8, q(manager))
        pm.add(manager + 0x28, q(begin) + q(begin + 8))
        pm.add(begin, q(entity))
        plant_anchor(pm, entity, (100.0, 20.0, -50.0))
        pm.add(entity + 0x28, q(species))
        pm.add(species + 0xC0, q(path))
        pm.add(path, b"animals/mule_deer/mule_deer_male\x00" + b"\x00" * 160)

        found = scan_world(pm, 0x1000, span=0x200)
        self.assertIsNotNone(found)
        rva, probe = found
        self.assertEqual(rva, world_rva)
        self.assertEqual(probe.valid, 1)

    def test_scan_camera_finds_pair(self):
        pm = self._flat_process()
        camera_rva = 0x2020
        matrix = (
            1, 0, 0, -10,
            0, 1, 0, -2,
            0, 0, 0, 0,
            0, 0, 1, -20,
        )
        pm.add(pm.base + camera_rva, struct.pack("<3f", 10.0, 2.0, 20.0))
        pm.add(pm.base + camera_rva + 0x110, struct.pack("<16f", *matrix))

        found = scan_camera(pm, 0x2000, span=0x200)
        self.assertIsNotNone(found)
        cam, vp, layout = found
        self.assertEqual(cam, camera_rva)
        self.assertEqual(vp, camera_rva + 0x110)
        self.assertIn(layout, {"row", "col"})


def _identity_view_bytes() -> bytes:
    values = [0.0] * 16
    values[0] = values[5] = values[10] = values[15] = 1.0
    return struct.pack("<16f", *values)


def _projection_bytes(kx: float, ky: float) -> bytes:
    values = [0.0] * 16
    values[0], values[5] = kx, ky
    values[10], values[11], values[14], values[15] = -1.0, -1.0, -1.0, 0.0
    return struct.pack("<16f", *values)


class TrophyTests(unittest.TestCase):
    def test_white_tail_thresholds_from_local_distribution(self):
        levels = thresholds("whitetail_deer", "♂", 70.0)
        self.assertIsNotNone(levels)
        silver, gold, diamond = levels
        self.assertAlmostEqual(silver, 112.05, places=2)
        self.assertAlmostEqual(gold, 193.79, places=2)
        self.assertAlmostEqual(diamond, 255.10, places=2)

    def test_grade_bands(self):
        self.assertEqual(grade_for("whitetail_deer", "♂", 70.0, 0.0), "无")
        self.assertEqual(grade_for("whitetail_deer", "♂", 70.0, 112.0), "铜")
        self.assertEqual(grade_for("whitetail_deer", "♂", 70.0, 112.06), "银")
        self.assertEqual(grade_for("whitetail_deer", "♂", 70.0, 193.80), "金")
        self.assertEqual(grade_for("whitetail_deer", "♂", 70.0, 255.10), "钻")
        self.assertEqual(grade_for("whitetail_deer", "♀", 45.0, 50.0), "无")
        female = thresholds("ankole_watusi", "♀", 500.0)
        male = thresholds("ankole_watusi", "♂", 500.0)
        self.assertIsNotNone(female)
        self.assertIsNotNone(male)
        self.assertAlmostEqual(female[2], male[2], places=2)
        self.assertEqual(grade_for("ankole_watusi", "♀", 500.0, 397.0), "银")
        self.assertEqual(grade_for("whitetail_deer", None, 70.0, 200.0), "无")

    def test_species_diamond_lines_use_both_sex_distributions(self):
        bison_female = thresholds("plains_bison", "♀", 400.0)
        bison_male = thresholds("plains_bison", "♂", 800.0)
        self.assertIsNotNone(bison_female)
        self.assertIsNotNone(bison_male)
        self.assertAlmostEqual(bison_female[2], 183.5, places=1)
        self.assertAlmostEqual(bison_male[2], 183.5, places=1)
        self.assertNotEqual(grade_for("plains_bison", "♀", 400.0, 173.817), "钻")
        ankole = thresholds("ankole_watusi", "♀", 500.0)
        self.assertIsNotNone(ankole)
        self.assertAlmostEqual(ankole[2], 467.8, places=1)

    def test_great_one_uses_its_own_distribution(self):
        ordinary = thresholds("whitetail_deer", "♂", 70.0)
        great_one = thresholds("whitetail_deer", "♂", 105.0)
        self.assertIsNotNone(ordinary)
        self.assertIsNotNone(great_one)
        self.assertGreater(great_one[0], ordinary[2])
        self.assertEqual(grade_for("whitetail_deer", "♂", 105.0, 300.0), "珍禽异兽")

    def test_great_one_uses_internal_record_without_multiplier(self):
        self.assertTrue(is_great_one("moose", "♂", 658.392, 234.488))
        self.assertEqual(grade_for("moose", "♂", 658.392, 234.488), "珍禽异兽")
        self.assertFalse(is_great_one("moose", "♂", 612.44, 292.60))
        self.assertEqual(grade_for("moose", "♂", 612.44, 292.60), "钻")


class ReaderDataTests(unittest.TestCase):
    def _animal_process(
        self,
        path: bytes,
        flags: int,
        weight: float,
        score: float,
        name_hash: int | None = None,
        position: tuple[float, float, float] = (0.0, 1.0, 20.0),
    ):
        pm = FakeProcess()
        entity = 0x200003000
        species = 0x200004000
        path_address = 0x200005000
        plant_anchor(pm, entity, position)
        pm.add(entity + 0x28, q(species))
        pm.add(species + 0xC0, q(path_address))
        pm.add(path_address, path.ljust(160, b"\x00")[:160])
        if name_hash is not None:
            pm.add(
                species + DEFAULT_OFFSETS["species_name_hash"],
                struct.pack("<I", name_hash),
            )
        pm.add(entity + 0xD4, struct.pack("<I", flags))
        pm.add(entity + 0x178, struct.pack("<2f", 100.0, 100.0))
        pm.add(entity + 0xE0, b"\x00")
        pm.add(entity + 0x19C, struct.pack("<2f", weight, score))
        return pm, entity

    def test_high_bird_anchor_is_used_without_vertical_limit(self):
        pm, entity = self._animal_process(
            b"birds/canada_goose/canada_goose\x00",
            flags=2,
            weight=4.5,
            score=0.0,
            position=(0.4, 94.0, 20.2),
        )
        animal = _parse_animal(pm, entity, (0.0, 0.0, 0.0))
        self.assertIsNotNone(animal)
        self.assertTrue(animal.is_bird)
        self.assertAlmostEqual(animal.position[1], 94.0, places=3)

    def test_reads_chinese_name_sex_weight_score_and_grade(self):
        pm, entity = self._animal_process(
            b"animals/whitetail_deer/whitetail_deer_male\x00",
            flags=0,
            weight=70.0,
            score=200.0,
            name_hash=0x430803D2,
        )
        table = NameTable(
            records={
                0x430803D2: NameRecord("whitetail_deer", "WHITETAIL DEER", "白尾鹿")
            }
        )
        with patch("cotw.names._active_table", table):
            animal = _parse_animal(pm, entity, (0.0, 0.0, 0.0))
        self.assertIsNotNone(animal)
        self.assertEqual(animal.name, "白尾鹿")
        self.assertEqual(animal.sex, "♂")
        self.assertEqual(animal.label, "白尾鹿♂")
        self.assertAlmostEqual(animal.weight_kg, 70.0, places=4)
        self.assertAlmostEqual(animal.trophy_score, 200.0, places=4)
        self.assertEqual(animal.grade, "金")

    def test_species_hash_name_is_readable_without_resource_path(self):
        pm = FakeProcess()
        entity = 0x200003000
        species = 0x200004000
        plant_anchor(pm, entity, (0.0, 1.0, 20.0))
        pm.add(entity + 0x28, q(species))
        pm.add(
            species + DEFAULT_OFFSETS["species_name_hash"],
            struct.pack("<I", 0x430803D2),
        )
        pm.add(entity + 0xD4, struct.pack("<I", 0))
        pm.add(entity + 0x178, struct.pack("<2f", 100.0, 100.0))
        pm.add(entity + 0xE0, b"\x00")
        pm.add(entity + 0x19C, struct.pack("<2f", 70.0, 200.0))
        hunt_class = 6
        table = NameTable(
            records={
                0x430803D2: NameRecord(
                    "whitetail_deer", "WHITETAIL DEER", "白尾鹿", hunt_class
                )
            }
        )
        with patch("cotw.names._active_table", table):
            animal = _parse_animal(pm, entity, (0.0, 0.0, 0.0))
        self.assertIsNotNone(animal)
        self.assertEqual(animal.name, "白尾鹿")
        self.assertEqual(animal.species_key, "whitetail_deer")
        self.assertEqual(animal.hunt_class, hunt_class)

    def test_flags_fill_female_and_unscored_animal_has_no_grade(self):
        pm, entity = self._animal_process(
            b"animals/whitetail_deer/whitetail_deer\x00",
            flags=2,
            weight=45.0,
            score=0.0,
            name_hash=0x430803D2,
        )
        table = NameTable(
            records={
                0x430803D2: NameRecord("whitetail_deer", "WHITETAIL DEER", "白尾鹿")
            }
        )
        with patch("cotw.names._active_table", table):
            animal = _parse_animal(pm, entity, (0.0, 0.0, 0.0))
        self.assertIsNotNone(animal)
        self.assertEqual(animal.sex, "♀")
        self.assertEqual(animal.label, "白尾鹿♀")
        self.assertEqual(animal.grade, "无")

    def test_incomplete_health_read_drops_the_animal(self):
        pm, entity = self._animal_process(
            b"animals/whitetail_deer/whitetail_deer_male\x00", flags=0, weight=70.0, score=200.0
        )
        hp_address = entity + DEFAULT_OFFSETS["entity_hp_max"]
        original_read = pm.read

        def failing_read(address: int, size: int) -> bytes:
            if address <= hp_address < address + size:
                raise ReadError("模拟血量读取失败")
            return original_read(address, size)

        pm.read = failing_read
        self.assertIsNone(_parse_animal(pm, entity, (0.0, 0.0, 0.0)))

    def test_species_hash_name_wins_over_ragdoll_path(self):
        raw = (
            b"animations/hp_ragdoll/animals/whitetail/"
            b"whitetail_ragdoll_internal_organs_100.ragdoll\x00"
        )
        pm, entity = self._animal_process(raw, flags=0, weight=70.0, score=200.0)
        species = 0x200004000
        pm.add(
            species + DEFAULT_OFFSETS["species_name_hash"],
            struct.pack("<I", 0x430803D2),
        )
        table = NameTable(
            records={
                0x430803D2: NameRecord("whitetail_deer", "WHITETAIL DEER", "白尾鹿")
            }
        )
        with patch("cotw.names._active_table", table):
            animal = _parse_animal(pm, entity, (0.0, 0.0, 0.0))
        self.assertIsNotNone(animal)
        self.assertEqual(animal.name, "白尾鹿")
        self.assertEqual(animal.species_key, "whitetail_deer")
        self.assertEqual(animal.grade, "金")


class FovProjectionTests(unittest.TestCase):
    def setUp(self):
        reset_frame_cache()

    def _process(
        self,
        kx: float,
        ky: float,
        live_kx: float | None = None,
        live_ky: float | None = None,
    ) -> FakeProcess:
        pm = FakeProcess()
        actual_kx = kx if live_kx is None else live_kx
        actual_ky = ky if live_ky is None else live_ky
        pm.add(pm.base + DEFAULT_OFFSETS["view_rva"], _identity_view_bytes())
        pm.add(pm.base + DEFAULT_OFFSETS["camera_rva"], struct.pack("<3f", 0.0, 0.0, 0.0))
        pm.add(pm.base + DEFAULT_OFFSETS["proj_rva"], _projection_bytes(actual_kx, actual_ky))
        pm.add(pm.base + DEFAULT_OFFSETS["viewproj_rva"], _projection_bytes(actual_kx, actual_ky))
        return pm

    def test_auto_uses_live_projection_scales(self):
        pm = self._process(1.2, 2.0)
        matrix, layout, kx, ky, source, *_ = _compose_view_projection(
            pm, DEFAULT_OFFSETS, True, 60.0, 16.0 / 9.0
        )
        self.assertEqual(source, "live")
        self.assertEqual(layout, "row")
        self.assertAlmostEqual(kx, 1.2, places=5)
        self.assertAlmostEqual(ky, 2.0, places=5)
        self.assertAlmostEqual(matrix[0], 1.2, places=5)
        self.assertAlmostEqual(matrix[5], 2.0, places=5)

    def test_manual_fov_is_vertical_and_uses_window_aspect(self):
        pm = self._process(1.2, 2.0)
        _matrix, _layout, kx, ky, source, *_ = _compose_view_projection(
            pm, DEFAULT_OFFSETS, False, 60.0, 2.0
        )
        expected_ky = 1.0 / math.tan(math.radians(30.0))
        self.assertEqual(source, "manual")
        self.assertAlmostEqual(ky, expected_ky, places=6)
        self.assertAlmostEqual(kx, expected_ky / 2.0, places=6)

    def test_bad_live_projection_falls_back_to_manual(self):
        pm = self._process(3.0, 1.0)
        self.assertIsNone(_read_projection_scales(pm, DEFAULT_OFFSETS))
        _matrix, _layout, kx, ky, source, *_ = _compose_view_projection(
            pm, DEFAULT_OFFSETS, True, 60.0, 16.0 / 9.0
        )
        self.assertEqual(source, "fallback")
        expected_ky = 1.0 / math.tan(math.radians(30.0))
        self.assertAlmostEqual(ky, expected_ky, places=6)
        self.assertAlmostEqual(kx, expected_ky / (16.0 / 9.0), places=6)

    def test_live_scales_shift_markers_when_fov_changes(self):
        normal = self._process(1.2, 2.0)
        matrix, layout, *_ = _compose_view_projection(
            normal, DEFAULT_OFFSETS, True, 60.0, 16.0 / 9.0
        )
        point = (0.5, 0.0, -5.0)
        regular = project(matrix, point, 1000, 500, layout)
        zoomed_matrix, zoomed_layout, *_ = _compose_view_projection(
            self._process(1.2, 2.0, 2.4, 4.0), DEFAULT_OFFSETS, True, 60.0, 16.0 / 9.0
        )
        zoomed = project(zoomed_matrix, point, 1000, 500, zoomed_layout)
        self.assertAlmostEqual(regular.x, 560.0, places=4)
        self.assertAlmostEqual(regular.y, 250.0, places=4)
        self.assertAlmostEqual(zoomed.x, 620.0, places=4)
        self.assertAlmostEqual(zoomed.y, 250.0, places=4)

    def test_cached_view_uses_current_manual_projection_when_view_read_fails(self):
        pm = self._process(1.2, 2.0)
        _compose_view_projection(pm, DEFAULT_OFFSETS, False, 60.0, 16.0 / 9.0)
        pm.chunks = [
            (address, data)
            for address, data in pm.chunks
            if address != pm.base + DEFAULT_OFFSETS["view_rva"]
        ]
        matrix, layout, kx, ky, source, *_ = _compose_view_projection(
            pm, DEFAULT_OFFSETS, False, 80.0, 2.0
        )
        expected_ky = 1.0 / math.tan(math.radians(40.0))
        self.assertEqual(source, "manual")
        self.assertEqual(layout, "row")
        self.assertAlmostEqual(ky, expected_ky, places=6)
        self.assertAlmostEqual(kx, expected_ky / 2.0, places=6)
        self.assertAlmostEqual(matrix[0], kx, places=6)
        self.assertAlmostEqual(matrix[5], ky, places=6)

    def test_auto_detects_multiple_scope_magnifications(self):
        for magnification in (2.0, 4.0, 8.0, 12.0):
            with self.subTest(magnification=magnification):
                reset_frame_cache()
                pm = self._process(
                    0.5625,
                    1.0,
                    0.5625 * magnification,
                    magnification,
                )
                matrix, layout, kx, ky, source, scoped, zoom_ratio = _compose_view_projection(
                    pm, DEFAULT_OFFSETS, True, 60.0, 16.0 / 9.0
                )
                self.assertEqual(source, "live")
                self.assertEqual(layout, "row")
                self.assertTrue(scoped)
                self.assertAlmostEqual(zoom_ratio, magnification, places=4)
                self.assertAlmostEqual(kx, 0.5625 * magnification, places=4)
                self.assertAlmostEqual(ky, magnification, places=4)
                self.assertAlmostEqual(matrix[0], kx, places=4)
                self.assertAlmostEqual(matrix[5], ky, places=4)

    def test_unscoped_matrix_is_not_flagged_as_scoped(self):
        _matrix, _layout, _kx, _ky, source, scoped, zoom_ratio = _compose_view_projection(
            self._process(0.5625, 1.0), DEFAULT_OFFSETS, True, 60.0, 16.0 / 9.0
        )
        self.assertEqual(source, "live")
        self.assertFalse(scoped)
        self.assertAlmostEqual(zoom_ratio, 1.0, places=6)

    def test_scope_is_detected_when_proj_and_viewproj_scale_together(self):
        for magnification in (4.0, 8.0):
            with self.subTest(magnification=magnification):
                reset_frame_cache()
                pm = self._process(0.5625 * magnification, magnification)
                _matrix, _layout, _kx, _ky, source, scoped, zoom = _compose_view_projection(
                    pm, DEFAULT_OFFSETS, True, 60.0, 16.0 / 9.0
                )
                self.assertEqual(source, "live")
                self.assertTrue(scoped)
                self.assertAlmostEqual(zoom, magnification, places=5)

    def test_high_scale_live_matrix_is_returned_without_extra_rotation(self):
        pm = self._process(0.5625, 1.0, 13.02878, 23.16228)
        matrix, layout, kx, ky, source, scoped, zoom = _compose_view_projection(
            pm, DEFAULT_OFFSETS, True, 60.0, 16.0 / 9.0
        )
        expected, expected_kx, expected_ky = _read_full_view_projection(pm, DEFAULT_OFFSETS)
        self.assertEqual(source, "live")
        self.assertEqual(layout, "row")
        self.assertTrue(scoped)
        self.assertEqual(matrix, expected)
        self.assertAlmostEqual(kx, expected_kx, places=6)
        self.assertAlmostEqual(ky, expected_ky, places=6)
        self.assertAlmostEqual(zoom, expected_ky, places=6)

    def test_invalid_cached_viewproj_falls_back_to_view_projection_product(self):
        pm = self._process(13.02878, 23.16228)
        cached = pm.base + DEFAULT_OFFSETS["viewproj_rva"]
        pm.chunks = [(address, data) for address, data in pm.chunks if address != cached]
        pm.add(cached, b"\x00" * 64)
        matrix, layout, kx, ky, source, scoped, zoom = _compose_view_projection(
            pm, DEFAULT_OFFSETS, True, 60.0, 16.0 / 9.0
        )
        self.assertEqual(source, "live")
        self.assertEqual(layout, "row")
        self.assertTrue(scoped)
        self.assertAlmostEqual(kx, 13.02878, places=5)
        self.assertAlmostEqual(ky, 23.16228, places=5)
        self.assertAlmostEqual(zoom, ky, places=6)

    def test_calibrated_row_layout_still_reads_column_major_viewproj(self):
        pm = self._process(0.5625, 1.0)
        full = [
            1.2, 0.1, 0.0, 0.5,
            0.0, 2.0, 0.2, 0.4,
            0.0, 0.0, -1.0, -1.0,
            0.0, 0.0, -1.0, 0.0,
        ]
        column_major = [full[col * 4 + row] for row in range(4) for col in range(4)]
        viewproj_address = pm.base + DEFAULT_OFFSETS["viewproj_rva"]
        pm.chunks = [(address, data) for address, data in pm.chunks if address != viewproj_address]
        pm.add(viewproj_address, struct.pack("<16f", *column_major))
        for key in ("view_rva", "proj_rva"):
            address = pm.base + DEFAULT_OFFSETS[key]
            pm.chunks = [(a, data) for a, data in pm.chunks if a != address]
        offsets = dict(DEFAULT_OFFSETS, matrix_layout="row")
        matrix, layout, kx, ky, source, scoped, zoom = _compose_view_projection(
            pm, offsets, True, 60.0, 16.0 / 9.0
        )
        self.assertEqual(source, "live")
        self.assertEqual(layout, "row")
        self.assertTrue(scoped)
        self.assertAlmostEqual(zoom, math.hypot(2.0, 0.2), places=5)
        self.assertAlmostEqual(matrix[0], 1.2, places=5)
        self.assertAlmostEqual(matrix[1], 0.1, places=5)
        self.assertAlmostEqual(kx, math.hypot(1.2, 0.1), places=5)
        self.assertAlmostEqual(ky, math.hypot(2.0, 0.2), places=5)


class SnapshotConsistencyTests(unittest.TestCase):
    def _process(self):
        pm = FakeProcess()
        world = 0x200000000
        manager = 0x200001000
        begin = 0x200002000
        entity = 0x200003000
        species = 0x200004000
        path = 0x200005000

        pm.add(pm.base + DEFAULT_OFFSETS["world_rva"], q(world))
        projection_start = min(
            DEFAULT_OFFSETS[key]
            for key in ("camera_rva", "view_rva", "proj_rva", "viewproj_rva")
        )
        projection_end = max(
            DEFAULT_OFFSETS[key] + 64
            for key in ("camera_rva", "view_rva", "proj_rva", "viewproj_rva")
        )
        pm.add(pm.base + projection_start, b"\x00" * (projection_end - projection_start))
        pm.add(pm.base + DEFAULT_OFFSETS["camera_rva"], struct.pack("<3f", 0.0, 0.0, 0.0))
        pm.add(pm.base + DEFAULT_OFFSETS["view_rva"], _identity_view_bytes())
        pm.add(pm.base + DEFAULT_OFFSETS["proj_rva"], _projection_bytes(0.5625, 1.0))
        pm.add(pm.base + DEFAULT_OFFSETS["viewproj_rva"], _projection_bytes(0.5625, 1.0))
        pm.add(world + DEFAULT_OFFSETS["world_manager"], q(manager))
        pm.add(manager + 0x28, q(begin) + q(begin + 8))
        pm.add(begin, q(entity))
        plant_anchor(pm, entity, (0.0, 1.0, 20.0))
        pm.add(entity + DEFAULT_OFFSETS["entity_species"], q(species))
        pm.add(species + DEFAULT_OFFSETS["species_path"], q(path))
        pm.add(path, b"animals/whitetail_deer/whitetail_deer_male\x00".ljust(160, b"\x00"))
        pm.add(entity + DEFAULT_OFFSETS["entity_flags"], struct.pack("<I", 0))
        pm.add(entity + DEFAULT_OFFSETS["entity_hp_max"], struct.pack("<2f", 100.0, 100.0))
        pm.add(entity + DEFAULT_OFFSETS["entity_lifecycle"], b"\x00")
        pm.add(entity + DEFAULT_OFFSETS["entity_weight"], struct.pack("<2f", 70.0, 200.0))
        return pm, entity

    def _read(self, pm, offsets=None, auto_fov=True, requirements=None, cache=None):
        return read_snapshot(
            pm,
            offsets or DEFAULT_OFFSETS,
            800.0,
            False,
            True,
            auto_fov=auto_fov,
            manual_fov=60.0,
            aspect=16.0 / 9.0,
            cache=cache,
            requirements=requirements,
        )

    def _install_change_during_animal_read(self, pm, entity, target_address):
        original_read = pm.read
        changed = [False]

        def moving_read(address, size):
            data = original_read(address, size)
            if address == entity + DEFAULT_OFFSETS["entity_anchor_link"] and not changed[0]:
                changed[0] = True
                pm.chunks = [
                    (chunk_address, bytes([chunk[0] ^ 1]) + chunk[1:] if chunk_address == target_address else chunk)
                    for chunk_address, chunk in pm.chunks
                ]
            return data

        pm.read = moving_read
        return changed

    def _record_reads(self, pm):
        events = []
        original_read = pm.read

        def recording_read(address, size):
            events.append((address, size))
            return original_read(address, size)

        pm.read = recording_read
        return events

    def test_coherent_snapshot_is_returned(self):
        reset_frame_cache()
        pm, _entity = self._process()
        snapshot = self._read(pm)
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot.fov_source, "live")
        self.assertEqual(len(snapshot.animals), 1)

    def test_projection_and_list_are_each_read_once(self):
        reset_frame_cache()
        pm, entity = self._process()
        events = self._record_reads(pm)
        snapshot = self._read(pm)
        self.assertIsNotNone(snapshot)
        self.assertEqual(len(snapshot.animals), 1)
        projection_start = pm.base + min(
            DEFAULT_OFFSETS[key]
            for key in ("camera_rva", "view_rva", "proj_rva", "viewproj_rva")
        )
        projection_end = pm.base + max(
            DEFAULT_OFFSETS[key] + 64
            for key in ("camera_rva", "view_rva", "proj_rva", "viewproj_rva")
        )
        self.assertEqual(
            sum(
                1
                for read_address, size in events
                if read_address < projection_end
                and read_address + size > projection_start
            ),
            1,
        )
        self.assertEqual(
            sum(
                1
                for read_address, size in events
                if read_address == 0x200001000 + 0x28 and size == 16
            ),
            1,
        )
        self.assertEqual(
            sum(
                1
                for read_address, size in events
                if read_address == 0x200002000 and size == 8
            ),
            1,
        )
        entity_start = entity + DEFAULT_OFFSETS["entity_anchor_link"]
        entity_end = entity + DEFAULT_OFFSETS["entity_weight"] + 8
        self.assertEqual(
            sum(
                1
                for read_address, size in events
                if read_address < entity_end and read_address + size > entity_start
            ),
            1,
        )

    def test_unchecked_fields_are_not_read(self):
        reset_frame_cache()
        pm, entity = self._process()
        events = self._record_reads(pm)
        snapshot = self._read(
            pm,
            requirements=ReadRequirements(
                species=False, sex=False, vitals=False, stats=False
            ),
        )
        self.assertIsNotNone(snapshot)
        self.assertEqual(len(snapshot.animals), 1)
        animal = snapshot.animals[0]
        self.assertEqual(animal.name, "")
        self.assertIsNone(animal.sex)
        self.assertIsNone(animal.hp)
        self.assertIsNone(animal.weight_kg)
        for key in (
            "entity_species",
            "entity_flags",
            "entity_hp_max",
            "entity_lifecycle",
            "entity_weight",
        ):
            address = entity + DEFAULT_OFFSETS[key]
            self.assertFalse(
                any(read_address == address for read_address, _size in events),
                key,
            )

    def test_cached_snapshot_does_not_read_unchecked_fields(self):
        reset_frame_cache()
        pm, entity = self._process()
        events = self._record_reads(pm)
        cache = {}
        minimal = ReadRequirements(species=False, sex=False, vitals=False, stats=False)
        snapshot = None
        for _ in range(3):
            snapshot = self._read(pm, requirements=minimal, cache=cache)
        self.assertIsNotNone(snapshot)
        self.assertEqual(len(snapshot.animals), 1)
        for key in (
            "entity_species",
            "entity_flags",
            "entity_hp_max",
            "entity_lifecycle",
            "entity_weight",
        ):
            address = entity + DEFAULT_OFFSETS[key]
            self.assertFalse(
                any(read_address == address for read_address, _size in events),
                key,
            )

    def test_new_pointer_is_parsed_immediately(self):
        reset_frame_cache()
        pm, _entity = self._process()
        cache = {}
        snapshot = self._read(pm, requirements=ReadRequirements(), cache=cache)
        self.assertIsNotNone(snapshot)
        self.assertEqual(len(snapshot.animals), 1)

    def test_stats_requirement_reads_only_its_dependencies(self):
        reset_frame_cache()
        pm, entity = self._process()
        events = self._record_reads(pm)
        snapshot = self._read(
            pm,
            requirements=ReadRequirements(
                species=False, sex=False, vitals=False, stats=True
            ),
        )
        self.assertIsNotNone(snapshot)
        self.assertEqual(len(snapshot.animals), 1)
        animal = snapshot.animals[0]
        self.assertEqual(animal.species_key, "whitetail_deer")
        self.assertEqual(animal.sex, "♂")
        self.assertEqual(animal.weight_kg, 70.0)
        for key in ("entity_lifecycle", "entity_hp_max"):
            address = entity + DEFAULT_OFFSETS[key]
            self.assertFalse(
                any(
                    read_address <= address < read_address + size
                    for read_address, size in events
                ),
                key,
            )

    def test_animal_fields_refresh_after_requirement_changes(self):
        reset_frame_cache()
        pm, _entity = self._process()
        cache = {}
        minimal = ReadRequirements(species=False, sex=False, vitals=False, stats=False)
        self._read(pm, requirements=minimal, cache=cache)
        second = self._read(pm, requirements=minimal, cache=cache)
        self.assertIsNotNone(second)
        self.assertEqual(len(second.animals), 1)
        self.assertEqual(second.animals[0].name, "")
        enabled = self._read(pm, requirements=ReadRequirements(), cache=cache)
        self.assertIsNotNone(enabled)
        self.assertEqual(len(enabled.animals), 1)
        animal = enabled.animals[0]
        self.assertEqual(animal.species_key, "whitetail_deer")
        self.assertEqual(animal.sex, "♂")
        self.assertEqual(animal.hp, 100.0)
        self.assertEqual(animal.weight_kg, 70.0)

    def test_mid_frame_changes_do_not_reject_snapshot(self):
        reset_frame_cache()
        pm, entity = self._process()
        address = pm.base + DEFAULT_OFFSETS["viewproj_rva"]
        changed = self._install_change_during_animal_read(pm, entity, address)
        snapshot = self._read(pm)
        self.assertIsNotNone(snapshot)
        self.assertEqual(len(snapshot.animals), 1)
        self.assertEqual(snapshot.fov_source, "live")
        self.assertTrue(changed[0])

    def test_live_projection_does_not_require_legacy_view_rva(self):
        reset_frame_cache()
        pm, _entity = self._process()
        offsets = dict(DEFAULT_OFFSETS, view_rva=0)
        snapshot = self._read(pm, offsets)
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot.fov_source, "live")

    def test_manual_fov_ignores_viewproj_buffer_change(self):
        reset_frame_cache()
        pm, entity = self._process()
        address = pm.base + DEFAULT_OFFSETS["viewproj_rva"]
        changed = self._install_change_during_animal_read(pm, entity, address)
        snapshot = self._read(pm, auto_fov=False)
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot.fov_source, "manual")
        self.assertTrue(changed[0])


class CalibrationCacheTests(unittest.TestCase):
    def test_round_trip_keeps_versions_and_offsets(self):
        offsets = dict(DEFAULT_OFFSETS)
        offsets["world_rva"] = 0x12345678
        offsets["matrix_layout"] = "row"
        cache = CalibrationCache(
            adapted_game_version="3413561",
            archives_version="3412188",
            calibrated_at="2026-12-21T19:00:00+08:00",
            offsets=offsets,
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "calibration.json"
            save_calibration_cache(path, cache)
            loaded = load_calibration_cache(path)
        self.assertEqual(loaded, cache)

    def test_wrong_offset_type_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "calibration.json"
            path.write_text(
                '{"schema": 1, "adapted_game_version": "3413561", '
                '"archives_version": "3412188", "calibrated_at": "", '
                '"offsets": {"world_rva": "bad", "camera_rva": 1}}',
                encoding="utf-8",
            )
            with self.assertRaises(CalibrationCacheError):
                load_calibration_cache(path)


class ConfigTests(unittest.TestCase):
    def test_defaults_and_old_keys_are_not_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "config.json")
            with open(path, "w", encoding="utf-8") as stream:
                stream.write(
                    '{"alpha": 0.25, "box_alpha": 0.95, "show_boxes": false, "refresh_ms": 50, '
                    '"scope_tilt_fix": true, "scope_tilt_adjust": 0.5}'
                )
            with patch("cotw.config.CONFIG_PATH", path):
                cfg = Config.load()
            self.assertEqual(cfg.config_version, 24)
            self.assertAlmostEqual(cfg.alpha_unscoped, 1.0)
            self.assertAlmostEqual(cfg.alpha_scoped, 0.8)
            self.assertAlmostEqual(cfg.alpha_min_distance, 0.40)
            self.assertEqual(cfg.target_fps, 120)
            self.assertFalse(cfg.window_topmost)
            self.assertTrue(cfg.show_grade)
            self.assertTrue(cfg.show_corpses)
            self.assertTrue(cfg.fov_auto)
            self.assertAlmostEqual(cfg.manual_fov, 60.0)
            self.assertFalse(hasattr(cfg, "alpha"))
            self.assertFalse(hasattr(cfg, "scope_tilt_fix"))
            self.assertFalse(hasattr(cfg, "scope_tilt_adjust"))
            self.assertTrue(cfg.show_markers)
            self.assertTrue(cfg.show_labels)
            self.assertTrue(cfg.group_targets)
            self.assertFalse(hasattr(cfg, "declutter"))
            self.assertFalse(hasattr(cfg, "max_edge_markers"))
            self.assertAlmostEqual(cfg.max_distance, 500.0)
            self.assertAlmostEqual(cfg.scale_max, 1.0)
            self.assertAlmostEqual(cfg.scale_min, 0.6186379928315413)

    def test_load_creates_default_config_when_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "config.json")
            with patch("cotw.config.CONFIG_PATH", path):
                cfg = Config.load()
            self.assertTrue(os.path.exists(path))
            self.assertEqual(cfg.config_version, 24)
            self.assertFalse(cfg.show_class)
            self.assertTrue(cfg.show_score_percent)
            self.assertTrue(cfg.show_alive)
            self.assertTrue(cfg.show_corpses)
            self.assertAlmostEqual(cfg.alpha_min_distance, 0.50)
            self.assertEqual(cfg.merge_threshold_level, 2)
            self.assertEqual(cfg.animal_warm_limit, 60)
            self.assertEqual(cfg.bird_warm_limit, 60)
            self.assertEqual(cfg.target_fps, 120)

    def test_version_22_config_migrates_prompt_style_defaults(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "config.json")
            with open(path, "w", encoding="utf-8") as stream:
                stream.write(
                    '{"config_version": 22, "max_distance": 650.0, '
                    '"alpha_unscoped": 0.5, "alpha_scoped": 0.4, '
                    '"alpha_min_distance": 0.2, "scale_max": 2.0, "scale_min": 0.5}'
                )
            with patch("cotw.config.CONFIG_PATH", path):
                cfg = Config.load()
            self.assertEqual(cfg.config_version, 24)
            self.assertAlmostEqual(cfg.max_distance, 500.0)
            self.assertAlmostEqual(cfg.alpha_unscoped, 1.0)
            self.assertAlmostEqual(cfg.alpha_scoped, 0.8)
            self.assertAlmostEqual(cfg.alpha_min_distance, 0.40)
            self.assertAlmostEqual(cfg.scale_max, 1.0)
            self.assertAlmostEqual(cfg.scale_min, 0.6186379928315413)

    def test_save_round_trip_and_clamp(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "config.json")
            with patch("cotw.config.CONFIG_PATH", path):
                cfg = Config(
                    alpha_unscoped=0.7,
                    alpha_scoped=0.35,
                    max_distance=650.0,
                    scale_max=1.5,
                    scale_min=0.7,
                    target_fps=90,
                    window_topmost=True,
                    show_grade=False,
                    manual_fov=70.0,
                )
                cfg.save()
                loaded = Config.load()
                self.assertAlmostEqual(loaded.alpha_unscoped, 0.7)
                self.assertAlmostEqual(loaded.alpha_scoped, 0.35)
                self.assertAlmostEqual(loaded.max_distance, 650.0)
                self.assertAlmostEqual(loaded.scale_max, 1.5)
                self.assertAlmostEqual(loaded.scale_min, 0.7)
                self.assertEqual(loaded.target_fps, 90)
                self.assertTrue(loaded.window_topmost)
                self.assertFalse(loaded.show_grade)
                self.assertAlmostEqual(loaded.manual_fov, 70.0)
                self.assertAlmostEqual(loaded.frame_interval, 1.0 / 90.0)
                bad = Config(
                    alpha_unscoped=0.01,
                    alpha_scoped=2.0,
                    target_fps=75,
                    manual_fov=999.0,
                    max_distance=50.0,
                    scale_max=0.5,
                    scale_min=1.5,
                )
                bad.clamp()
                self.assertAlmostEqual(bad.alpha_unscoped, 0.10)
                self.assertAlmostEqual(bad.alpha_scoped, 1.0)
                self.assertEqual(bad.target_fps, 120)
                self.assertAlmostEqual(bad.manual_fov, 120.0)
                self.assertAlmostEqual(bad.max_distance, 100.0)
                self.assertAlmostEqual(bad.scale_max, 1.0)
                self.assertAlmostEqual(bad.scale_min, 1.0)

    def test_malformed_values_fall_back_per_field(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "config.json")
            with open(path, "w", encoding="utf-8") as stream:
                stream.write(
                    '{"alpha_unscoped": null, "alpha_scoped": "half", "target_fps": 75, '
                    '"window_topmost": "yes", "manual_fov": "wide", '
                    '"show_names": "false", "max_distance": true, '
                    '"compass_labels": 2.5, "label_size": 16}'
                )
            with patch("cotw.config.CONFIG_PATH", path), redirect_stderr(io.StringIO()):
                cfg = Config.load()
            self.assertAlmostEqual(cfg.alpha_unscoped, 1.0)
            self.assertAlmostEqual(cfg.alpha_scoped, 0.8)
            self.assertEqual(cfg.target_fps, 120)
            self.assertFalse(cfg.window_topmost)
            self.assertAlmostEqual(cfg.manual_fov, 60.0)
            self.assertTrue(cfg.show_names)
            self.assertAlmostEqual(cfg.max_distance, 500.0)
            self.assertFalse(hasattr(cfg, "compass_labels"))
            self.assertEqual(cfg.label_size, 16)

class FullscreenDetectionTests(unittest.TestCase):
    def test_fullscreen_requires_borderless_window_covering_monitor(self):
        monitor = WindowRect(0, 0, 1920, 1080)
        fullscreen_client = WindowRect(0, 0, 1920, 1080)
        self.assertTrue(
            fullscreen_from_window_state(WS_POPUP, fullscreen_client, monitor)
        )
        self.assertFalse(
            fullscreen_from_window_state(
                WS_POPUP | WS_MAXIMIZE, fullscreen_client, monitor
            )
        )
        self.assertFalse(
            fullscreen_from_window_state(
                WS_POPUP | WS_CAPTION, fullscreen_client, monitor
            )
        )
        self.assertFalse(
            fullscreen_from_window_state(
                WS_POPUP, WindowRect(0, 31, 1920, 1017), monitor
            )
        )


class SnapshotFreshnessTests(unittest.TestCase):
    def test_stale_or_missing_receipt_is_rejected(self):
        self.assertTrue(snapshot_is_fresh(10.0, 10.2, max_age=0.5))
        self.assertFalse(snapshot_is_fresh(10.0, 10.6, max_age=0.5))
        self.assertFalse(snapshot_is_fresh(None, 10.0, max_age=0.5))


def _demo_matrix(width: int, height: int, vertical_fov: float = 70.0):
    ky = 1.0 / math.tan(math.radians(vertical_fov) * 0.5)
    kx = ky / (width / height)
    return (
        kx, 0.0, 0.0, 0.0,
        0.0, ky, 0.0, 0.0,
        0.0, 0.0, 0.0, 1.0,
        0.0, 0.0, 1.0, 0.0,
    ), kx, ky


def _demo_snapshot(width: int = 1000, height: int = 500) -> Snapshot:
    matrix, kx, ky = _demo_matrix(width, height)
    animals = (
        Animal(1, "白尾鹿", "♂", False, (0.0, 1.0, 20.0), 20.0, 100.0, 100.0, True,
               "whitetail_deer", 70.0, 200.0, "金"),
        Animal(2, "加拿大黑雁", "♀", True, (4.0, 1.0, 30.0), 30.3, 100.0, 100.0, True,
               "canada_goose", 4.5, 5.0, "银"),
    )
    return Snapshot(
        animals=animals,
        camera=(0.0, 0.0, 0.0),
        matrix=matrix,
        layout="row",
        world=0,
        manager=0,
        timestamp=time.time(),
        proj_x=kx,
        proj_y=ky,
        fov_source="live",
    )


class OverlayRenderTests(unittest.TestCase):
    def test_great_one_uses_animated_rainbow_color(self):
        animal = replace(_demo_snapshot().animals[0], grade="珍禽异兽")
        first = _animal_color(animal, Config(), 0.0)
        second = _animal_color(animal, Config(), 0.5)
        self.assertNotEqual(first, second)

    def test_marker_styles_render(self):
        snapshot = _demo_snapshot()
        for style in MARKER_STYLES:
            image = render_overlay(
                snapshot,
                replace(Config(), marker_style=style, show_labels=False),
                1000,
                500,
            )
            self.assertGreater(image.getchannel("A").getextrema()[1], 0)

    def test_target_opacity_combines_distance_and_scope_mode(self):
        cfg = Config(
            alpha_unscoped=1.0,
            alpha_scoped=0.5,
            alpha_min_distance=0.4,
            max_distance=800.0,
        )
        self.assertAlmostEqual(_mode_opacity(cfg, False), 1.0)
        self.assertAlmostEqual(_mode_opacity(cfg, True), 0.5)
        self.assertAlmostEqual(_target_opacity(0.0, cfg, False), 1.0)
        self.assertAlmostEqual(_target_opacity(400.0, cfg, False), 0.70)
        self.assertAlmostEqual(_target_opacity(800.0, cfg, False), 0.40)
        self.assertAlmostEqual(_target_opacity(0.0, cfg, True), 0.5)
        self.assertAlmostEqual(_target_opacity(800.0, cfg, True), 0.40)
        tuned = Config(
            alpha_unscoped=0.8,
            alpha_scoped=0.6,
            alpha_min_distance=0.4,
            max_distance=400.0,
        )
        self.assertAlmostEqual(_target_opacity(200.0, tuned, False), 0.60)
        self.assertAlmostEqual(_target_opacity(200.0, tuned, True), 0.50)
        self.assertAlmostEqual(
            _target_opacity(400.0, replace(cfg, alpha_min_distance=0.8), True), 0.50
        )

    def test_target_scale_is_linear_with_distance(self):
        cfg = Config(max_distance=640.0, scale_max=1.7, scale_min=0.3)
        start = _target_scale(0.0, cfg)
        finish = _target_scale(640.0, cfg)
        self.assertAlmostEqual(start, cfg.scale_max)
        self.assertAlmostEqual(finish, cfg.scale_min)
        self.assertGreater(start, finish)
        self.assertAlmostEqual(_target_scale(320.0, cfg), (start + finish) / 2.0)
        self.assertGreater(_target_scale(160.0, cfg), _target_scale(480.0, cfg))

    def test_pixel_opacity_switches_between_hip_and_scope(self):
        snapshot = _demo_snapshot()
        cfg = Config(alpha_unscoped=1.0, alpha_scoped=0.5)
        full = render_overlay(snapshot, cfg, 1000, 500)
        scoped = render_overlay(replace(snapshot, scoped=True), cfg, 1000, 500)
        self.assertEqual(full.mode, "RGBA")
        self.assertEqual(full.size, (1000, 500))
        self.assertGreaterEqual(full.getchannel("A").getextrema()[1], 240)
        self.assertLessEqual(scoped.getchannel("A").getextrema()[1], 128)
        self.assertGreater(scoped.getchannel("A").getextrema()[1], 10)
        self.assertEqual(len(premultiplied_bgra(scoped)), 1000 * 500 * 4)

    def test_near_markers_are_more_opaque_than_far_markers(self):
        snapshot = _demo_snapshot()
        cfg = Config(alpha_unscoped=1.0, max_distance=800.0)
        near_animal = snapshot.animals[0]
        far_animal = replace(near_animal, distance=790.0)
        near = render_overlay(replace(snapshot, animals=(near_animal,)), cfg, 1000, 500)
        far = render_overlay(replace(snapshot, animals=(far_animal,)), cfg, 1000, 500)
        near_alpha = near.getchannel("A").getextrema()[1]
        far_alpha = far.getchannel("A").getextrema()[1]
        self.assertGreater(near_alpha, far_alpha)
        self.assertGreaterEqual(far_alpha, 50)

    def test_marker_scales_around_projected_position(self):
        snapshot = _demo_snapshot()
        animal = snapshot.animals[0]
        position = (0.0, 1.0, 20.0)
        anchor = project(snapshot.matrix, position, 1000, 500, "row")
        base = _marker_box(animal, snapshot.matrix, 1000, 500, "row", 1.0)
        self.assertIsNotNone(base)
        for scale in (0.5, 2.0):
            with self.subTest(scale=scale):
                box = _marker_box(animal, snapshot.matrix, 1000, 500, "row", scale)
                self.assertIsNotNone(box)
                self.assertAlmostEqual(box.cx, anchor.x, places=5)
                self.assertAlmostEqual(box.cy, anchor.y, places=5)
                self.assertAlmostEqual(box.width, base.width * scale, places=5)
                self.assertAlmostEqual(box.height, base.height * scale, places=5)

    def test_bird_and_dead_markers_use_model_position(self):
        snapshot = _demo_snapshot()
        animal = snapshot.animals[0]
        center = project(snapshot.matrix, animal.position, 1000, 500, "row")
        self.assertIsNotNone(center)
        for variant in (
            replace(animal, is_bird=True),
            replace(animal, alive=False),
        ):
            with self.subTest(variant=variant):
                box = _marker_box(variant, snapshot.matrix, 1000, 500, "row")
                self.assertIsNotNone(box)
                self.assertAlmostEqual(box.cx, center.x, places=5)
                self.assertAlmostEqual(box.cy, center.y, places=5)

    def test_labels_and_markers_shrink_with_distance(self):
        snapshot = _demo_snapshot()
        animal = snapshot.animals[0]
        cfg = Config(
            max_distance=800.0,
            scale_max=2.0,
            scale_min=0.5,
            alpha_unscoped=1.0,
            alpha_min_distance=1.0,
            show_distance=False,
            show_health=False,
            label_size=20,
        )
        near_animal = replace(animal, distance=20.0, position=(0.0, 1.0, 20.0))
        far_animal = replace(animal, distance=700.0, position=(0.0, 1.0, 700.0))
        for show_labels, show_markers in ((True, False), (False, True)):
            with self.subTest(show_labels=show_labels):
                config = replace(cfg, show_labels=show_labels, show_markers=show_markers)
                near = render_overlay(
                    replace(snapshot, animals=(near_animal,)), config, 1000, 500
                )
                far = render_overlay(
                    replace(snapshot, animals=(far_animal,)), config, 1000, 500
                )
                near_box = near.getbbox()
                far_box = far.getbbox()
                self.assertIsNotNone(near_box)
                self.assertIsNotNone(far_box)
                self.assertGreater(near_box[2] - near_box[0], far_box[2] - far_box[0])

    def test_targets_beyond_render_distance_are_not_rendered(self):
        snapshot = _demo_snapshot()
        animal = replace(snapshot.animals[0], distance=401.0)
        image = render_overlay(
            replace(snapshot, animals=(animal,)),
            Config(max_distance=400.0),
            1000,
            500,
        )
        self.assertEqual(image.getchannel("A").getextrema()[1], 0)

    def test_marker_ignores_estimated_body_height(self):
        snapshot = _demo_snapshot()
        animal = snapshot.animals[0]
        anchor = project(snapshot.matrix, animal.position, 1000, 500, "row")
        first = _marker_box(animal, snapshot.matrix, 1000, 500, "row")
        second = _marker_box(replace(animal, species_key="moose"), snapshot.matrix, 1000, 500, "row")
        self.assertEqual((first.left, first.top, first.right, first.bottom), (second.left, second.top, second.right, second.bottom))
        self.assertAlmostEqual(first.cx, anchor.x, places=5)

    def test_same_species_overlapping_labels_group_with_count_and_best_color(self):
        snapshot = _demo_snapshot()
        first = replace(snapshot.animals[0], position=(0.0, 1.0, 200.0), distance=200.0)
        second = replace(first, address=2, position=(0.8, 1.0, 200.0), distance=200.2, grade="银")
        config = Config(show_names=True, show_distance=False, show_health=False)
        boxes = [
            _marker_box(animal, snapshot.matrix, 1000, 500, "row")
            for animal in (first, second)
        ]
        image = Image.new("RGBA", (1000, 500), (0, 0, 0, 0))
        tops = {box.animal.address: box.top for box in boxes}
        groups = _label_groups(
            boxes, tops, config, ImageDraw.Draw(image), _font(config.label_size), 1000, 500
        )
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0][1], "白尾鹿*2")
        self.assertEqual(groups[0][2], _animal_color(first, config))
        with_distance = _label_groups(
            boxes,
            tops,
            replace(config, show_distance=True),
            ImageDraw.Draw(image),
            _font(config.label_size),
            1000,
            500,
        )
        self.assertEqual(with_distance[0][1], "白尾鹿*2\n200m")
        separate_config = replace(config, group_targets=False)
        separate = _label_groups(
            boxes, tops, separate_config, ImageDraw.Draw(image), _font(config.label_size), 1000, 500
        )
        self.assertEqual(len(separate), 2)

    def test_target_grouping_uses_screen_distance_threshold(self):
        snapshot = _demo_snapshot()
        first = replace(snapshot.animals[0], position=(0.0, 1.0, 200.0), distance=200.0)
        near = replace(first, address=2, position=(1.0, 1.0, 200.0), distance=200.0)
        far = replace(first, address=3, position=(80.0, 1.0, 200.0), distance=215.4)
        config = Config()
        close_boxes = [
            _marker_box(animal, snapshot.matrix, 1000, 500, "row")
            for animal in (first, near)
        ]
        self.assertEqual(len(_cluster_targets(close_boxes, config)), 1)
        far_boxes = [
            _marker_box(animal, snapshot.matrix, 1000, 500, "row")
            for animal in (first, far)
        ]
        self.assertEqual(len(_cluster_targets(far_boxes, config)), 2)

    def test_targets_closer_than_merge_distance_do_not_group(self):
        snapshot = _demo_snapshot()
        first = replace(snapshot.animals[0], position=(0.0, 1.0, 40.0), distance=40.0)
        second = replace(first, address=2, position=(0.8, 1.0, 40.0), distance=40.2)
        boxes = [
            _marker_box(animal, snapshot.matrix, 1000, 500, "row")
            for animal in (first, second)
        ]
        self.assertEqual(len(_cluster_targets(boxes, Config())), 2)

    def test_target_grouping_separates_by_world_distance(self):
        snapshot = _demo_snapshot()
        first = snapshot.animals[0]
        near = replace(
            first,
            position=(0.0, 1.0, 150.0),
            distance=150.0,
        )
        far = replace(
            first,
            address=2,
            position=(0.0, 1.0, 350.0),
            distance=350.0,
        )
        near_box = _marker_box(near, snapshot.matrix, 1000, 500, "row")
        far_box = _marker_box(far, snapshot.matrix, 1000, 500, "row")
        self.assertLess(
            math.hypot(near_box.cx - far_box.cx, near_box.cy - far_box.cy),
            48.0,
        )
        self.assertEqual(len(_cluster_targets([near_box, far_box], Config())), 2)

    def test_target_group_split_waits_configured_delay(self):
        snapshot = _demo_snapshot()
        first = replace(snapshot.animals[0], position=(0.0, 1.0, 200.0), distance=200.0)
        near = replace(first, address=2, position=(0.8, 1.0, 200.0), distance=200.2)
        far = replace(near, position=(80.0, 1.0, 200.0), distance=215.4)
        config = Config()
        close_boxes = [
            _marker_box(animal, snapshot.matrix, 1000, 500, "row")
            for animal in (first, near)
        ]
        far_boxes = [
            _marker_box(animal, snapshot.matrix, 1000, 500, "row")
            for animal in (first, far)
        ]
        state = {}
        self.assertEqual(len(_cluster_targets(close_boxes, config, state, now=0.0)), 1)
        self.assertEqual(len(_cluster_targets(far_boxes, config, state, now=0.2)), 1)
        self.assertEqual(len(_cluster_targets(far_boxes, config, state, now=0.39)), 1)
        self.assertEqual(len(_cluster_targets(far_boxes, config, state, now=0.41)), 2)

    def test_group_cache_reuses_members_within_refresh_interval(self):
        snapshot = _demo_snapshot()
        first = replace(
            snapshot.animals[0], position=(0.0, 1.0, 200.0), distance=200.0
        )
        near = replace(
            first, address=2, position=(0.8, 1.0, 200.0), distance=200.2
        )
        boxes = [
            replace(
                _marker_box(animal, snapshot.matrix, 1000, 500, "row"),
                direction=animal.position,
            )
            for animal in (first, near)
        ]
        state = {}
        thresholds = (0.1, 0.2)
        self.assertEqual(
            len(
                _cluster_targets(
                    boxes,
                    Config(),
                    state,
                    now=0.0,
                    angular_thresholds=thresholds,
                )
            ),
            1,
        )
        with patch(
            "cotw.overlay._direction_angle",
            side_effect=AssertionError("分组被重复计算"),
        ):
            groups = _cluster_targets(
                boxes,
                Config(),
                state,
                now=0.05,
                angular_thresholds=thresholds,
            )
        self.assertEqual(len(groups), 1)

    def test_label_distance_order_change_waits_configured_delay(self):
        snapshot = _demo_snapshot()
        first = snapshot.animals[0]
        second = replace(
            first,
            address=2,
            position=(-12.0, 1.0, 20.0),
            distance=45.0,
        )
        config = Config(
            group_targets=False,
            show_names=True,
            show_distance=False,
            show_health=False,
        )
        image = Image.new("RGBA", (1000, 500), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)

        def groups_for(first_animal, second_animal, now):
            boxes = [
                _marker_box(animal, snapshot.matrix, 1000, 500, "row")
                for animal in (first_animal, second_animal)
            ]
            tops = {box.animal.address: box.top for box in boxes}
            groups = _label_groups(
                boxes,
                tops,
                config,
                draw,
                _font(config.label_size),
                1000,
                500,
                state,
                now=now,
            )
            return [group[5] for group in groups]

        state = {}
        initial = groups_for(first, second, 0.0)
        self.assertEqual(initial, [first.address, second.address])
        swapped_first = replace(first, distance=60.0)
        swapped_second = replace(second, distance=10.0)
        pending = groups_for(swapped_first, swapped_second, 0.5)
        self.assertEqual(pending, initial)
        applied = groups_for(swapped_first, swapped_second, 1.6)
        self.assertEqual(applied, [second.address, first.address])

    def test_more_than_two_labels_stack_in_same_direction(self):
        snapshot = _demo_snapshot()
        base = snapshot.animals[0]
        animals = tuple(
            replace(
                base,
                address=index,
                name="藏狐",
                species_key=f"species_{index}",
                position=(0.0, 1.0, 20.0),
                distance=20.0,
            )
            for index in (1, 2, 3)
        )
        snapshot = replace(snapshot, animals=animals)
        config = Config(
            show_names=True,
            show_distance=False,
            show_health=False,
            show_markers=False,
        )
        with patch("cotw.overlay._draw_pill") as draw_pill:
            render_overlay_with_rects(snapshot, config, 1000, 500, layout_state={})
        self.assertEqual(draw_pill.call_count, 3)

    def test_living_and_dead_same_species_never_group_together(self):
        snapshot = _demo_snapshot()
        living = snapshot.animals[0]
        dead = replace(living, address=2, alive=False)
        config = Config(show_names=True, show_distance=False, show_health=False)
        boxes = [
            _marker_box(animal, snapshot.matrix, 1000, 500, "row")
            for animal in (living, dead)
        ]
        tops = {box.animal.address: box.top for box in boxes}
        image = Image.new("RGBA", (1000, 500), (0, 0, 0, 0))
        groups = _label_groups(
            boxes, tops, config, ImageDraw.Draw(image), _font(config.label_size), 1000, 500
        )
        self.assertEqual(len(groups), 2)

    def test_different_species_with_same_display_name_never_group(self):
        snapshot = _demo_snapshot()
        first = replace(snapshot.animals[0], name="野猪", species_key="wild_hog")
        second = replace(
            first,
            address=2,
            species_key="wild_boar",
            position=(0.8, 1.0, 20.0),
            distance=20.2,
        )
        config = Config(show_distance=False, show_health=False)
        boxes = [
            _marker_box(animal, snapshot.matrix, 1000, 500, "row")
            for animal in (first, second)
        ]
        tops = {box.animal.address: box.top for box in boxes}
        image = Image.new("RGBA", (1000, 500), (0, 0, 0, 0))
        groups = _label_groups(
            boxes, tops, config, ImageDraw.Draw(image), _font(config.label_size), 1000, 500
        )
        self.assertEqual(len(groups), 2)

    def test_dead_group_label_keeps_zero_health(self):
        snapshot = _demo_snapshot()
        first = replace(
            snapshot.animals[0],
            alive=False,
            hp=0.0,
            hp_max=100.0,
            position=(0.0, 1.0, 200.0),
            distance=200.0,
        )
        second = replace(
            first, address=2, position=(0.8, 1.0, 200.0), distance=200.2
        )
        config = Config(show_distance=False, show_health=True)
        boxes = [
            _marker_box(animal, snapshot.matrix, 1000, 500, "row")
            for animal in (first, second)
        ]
        tops = {box.animal.address: box.top for box in boxes}
        image = Image.new("RGBA", (1000, 500), (0, 0, 0, 0))
        groups = _label_groups(
            boxes, tops, config, ImageDraw.Draw(image), _font(config.label_size), 1000, 500
        )
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0][1], "白尾鹿*2\n0%")

    def test_labels_and_markers_can_be_hidden_independently(self):
        snapshot = _demo_snapshot()
        neither = render_overlay(
            snapshot, Config(show_labels=False, show_markers=False), 1000, 500
        )
        self.assertEqual(neither.getchannel("A").getextrema()[1], 0)
        markers_only = render_overlay(
            snapshot, Config(show_labels=False, show_markers=True), 1000, 500
        )
        labels_only = render_overlay(
            snapshot, Config(show_labels=True, show_markers=False), 1000, 500
        )
        self.assertGreater(markers_only.getchannel("A").getextrema()[1], 0)
        self.assertGreater(labels_only.getchannel("A").getextrema()[1], 0)

    def test_alive_and_corpse_visibility_toggles_are_independent(self):
        snapshot = _demo_snapshot()
        alive = snapshot.animals[0]
        dead = replace(snapshot.animals[1], address=3, alive=False)
        snapshot = replace(snapshot, animals=(alive, dead))
        config = Config(
            show_birds=True,
            show_names=False,
            show_class=False,
            show_distance=False,
            show_health=False,
            show_labels=False,
            show_markers=True,
            group_targets=False,
        )
        both = render_overlay(snapshot, config, 1000, 500)
        alive_only = render_overlay(
            snapshot, replace(config, show_corpses=False), 1000, 500
        )
        dead_only = render_overlay(
            snapshot, replace(config, show_alive=False), 1000, 500
        )
        neither = render_overlay(
            snapshot, replace(config, show_alive=False, show_corpses=False), 1000, 500
        )
        opaque = lambda image: sum(image.getchannel("A").histogram()[1:])
        self.assertGreater(opaque(both), opaque(alive_only))
        self.assertGreater(opaque(both), opaque(dead_only))
        self.assertGreater(opaque(alive_only), 0)
        self.assertGreater(opaque(dead_only), 0)
        self.assertEqual(opaque(neither), 0)

    def test_label_drops_grade_word_and_color_toggle_uses_neutral(self):
        animal = _demo_snapshot().animals[0]
        text = _label_text(animal, Config())
        self.assertIn("白尾鹿♂", text)
        self.assertNotIn("金", text)
        self.assertEqual(_animal_color(animal, Config(show_grade=True)), (255, 209, 92))
        self.assertEqual(_animal_color(animal, Config(show_grade=False)), (154, 164, 178))

    def test_hunt_class_label_uses_circled_digit_before_name(self):
        animal = replace(_demo_snapshot().animals[0], hunt_class=5)
        config = Config(
            show_names=True,
            show_class=True,
            show_score_percent=False,
            show_distance=False,
            show_health=False,
            show_markers=False,
            group_targets=False,
        )
        lines = _label_text(animal, config).splitlines()
        self.assertEqual(lines, ["⑤ 白尾鹿♂"])
        snapshot = replace(_demo_snapshot(), animals=(animal,))
        with_class = render_overlay(snapshot, config, 1000, 500)
        without_class = render_overlay(
            snapshot, replace(config, show_class=False), 1000, 500
        )
        opaque_with = sum(with_class.getchannel("A").histogram()[1:])
        opaque_without = sum(without_class.getchannel("A").histogram()[1:])
        self.assertGreater(opaque_with, opaque_without)

    def test_every_hunt_class_uses_its_circled_digit(self):
        animal = _demo_snapshot().animals[0]
        config = Config(
            show_names=True,
            show_class=True,
            show_score_percent=False,
            show_distance=False,
            show_health=False,
        )
        for level, marker in enumerate("①②③④⑤⑥⑦⑧⑨", start=1):
            text = _label_text(replace(animal, hunt_class=level), config)
            self.assertTrue(text.startswith(f"{marker} "), text)

    def test_dead_animal_label_shows_zero_health(self):
        animal = replace(_demo_snapshot().animals[0], alive=False, hp=0.0, hp_max=100.0)
        text = _label_text(animal, Config(show_health=True))
        self.assertIn("0%", text)

        unavailable = replace(animal, hp=None, hp_max=None)
        self.assertIn("0%", _label_text(unavailable, Config(show_health=True)))

    def test_transparent_background_without_targets(self):
        snapshot = _demo_snapshot()
        empty = Snapshot((), snapshot.camera, snapshot.matrix, "row", 0, 0, time.time(),
                         snapshot.forward, snapshot.right, proj_x=snapshot.proj_x, proj_y=snapshot.proj_y)
        image = render_overlay(empty, Config(), 1000, 500)
        self.assertEqual(image.getchannel("A").getextrema()[1], 0)

    def test_reused_canvas_matches_fresh_frame_after_content_changes(self):
        snapshot = _demo_snapshot()
        width, height = 1000, 500
        canvas, dirty = render_overlay_with_rects(snapshot, Config(), width, height)
        smaller = replace(snapshot, scoped=True, animals=snapshot.animals[:1])
        config = Config(
            alpha_unscoped=0.8,
            alpha_scoped=0.5,
        )
        reused, _ = render_overlay_with_rects(
            smaller, config, width, height, canvas=canvas, previous_dirty=dirty
        )
        fresh, _ = render_overlay_with_rects(smaller, config, width, height)
        self.assertEqual(reused.tobytes(), fresh.tobytes())

    def test_incremental_dib_copy_matches_full_premultiplied_frame(self):
        snapshot = _demo_snapshot()
        width, height = 1000, 500
        buffer = (ctypes.c_ubyte * (width * height * 4))()
        address = ctypes.addressof(buffer)
        canvas = None
        previous_render: list[tuple[int, int, int, int]] = []
        previous_dib: list[tuple[int, int, int, int]] = []
        frames = [
            (snapshot, Config(alpha_unscoped=1.0)),
            (replace(snapshot, scoped=True, animals=snapshot.animals[:1]),
             Config(alpha_scoped=0.5)),
        ]
        for frame, config in frames:
            image, dirty = render_overlay_with_rects(
                frame, config, width, height, canvas=canvas, previous_dirty=previous_render
            )
            _clear_dib_rects(address, previous_dib, width, height)
            _copy_premultiplied_rects(image, dirty, address, width, height)
            self.assertEqual(bytes(buffer), premultiplied_bgra(image))
            canvas, previous_render, previous_dib = image, dirty, dirty


class ScoringPercentageTests(unittest.TestCase):
    def test_weight_is_gender_split_while_score_uses_species_range(self):
        table = ScoringTable(
            [
                ScoringRange("test", "male", 100.0, 200.0, 50.0, 150.0, False),
                ScoringRange("test", "female", 50.0, 100.0, 10.0, 50.0, False),
                ScoringRange("test", "male", 200.0, 300.0, 200.0, 300.0, True),
            ]
        )
        normal = table.percentages("test", "male", 150.0, 110.0)
        self.assertIsNotNone(normal)
        self.assertEqual((normal.weight, normal.score), (50, 71))
        female = table.percentages("test", "female", 75.0, 30.0)
        self.assertIsNotNone(female)
        self.assertEqual((female.weight, female.score), (50, 14))
        great = table.percentages("test", "male", 250.0, 250.0, great_one=True)
        self.assertIsNotNone(great)
        self.assertEqual((great.weight, great.score), (50, 50))
        self.assertIsNone(table.percentages("missing", "male", 150.0, 110.0))

    def test_percentages_clamp_and_handle_missing_species_score_range(self):
        table = ScoringTable(
            [
                ScoringRange("test", "male", 100.0, 200.0, 50.0, 150.0, False),
                ScoringRange("test", "female", 100.0, 200.0, 0.0, 0.0, False),
            ]
        )
        low = table.percentages("test", "male", 0.0, 0.0)
        self.assertIsNotNone(low)
        self.assertEqual((low.weight, low.score), (1, 1))
        high = table.percentages("test", "male", 999.0, 999.0)
        self.assertIsNotNone(high)
        self.assertEqual((high.weight, high.score), (100, 100))
        female = table.percentages("test", "female", 150.0, 20.0)
        self.assertIsNotNone(female)
        self.assertEqual((female.weight, female.score), (50, 1))
        no_range = ScoringTable(
            [ScoringRange("test", "female", 100.0, 200.0, 0.0, 0.0, False)]
        )
        missing = no_range.percentages("test", "female", 150.0, 20.0)
        self.assertIsNotNone(missing)
        self.assertEqual((missing.weight, missing.score), (50, None))

    def test_percentage_label_layout_and_order(self):
        table = ScoringTable(
            [ScoringRange("whitetail_deer", "male", 100.0, 200.0, 50.0, 150.0, False)]
        )
        animal = replace(
            _demo_snapshot().animals[0],
            weight_kg=150.0,
            trophy_score=110.0,
            grade="无",
        )
        single = Config(
            show_score_percent=True,
            show_weight_percent=False,
            show_distance=False,
            show_health=False,
        )
        multiple = Config(
            show_score_percent=True,
            show_weight_percent=True,
            show_distance=True,
            show_health=False,
        )
        with patch("cotw.overlay.active_scoring_table", return_value=table):
            self.assertEqual(_label_text(animal, single), "白尾鹿♂ 60%")
            self.assertEqual(
                _label_text(animal, multiple).splitlines(),
                ["白尾鹿♂", "60% 50%", "20m"],
            )

    def test_grouped_label_does_not_show_percentages(self):
        snapshot = _demo_snapshot()
        first = replace(
            snapshot.animals[0],
            position=(0.0, 1.0, 200.0),
            distance=200.0,
            weight_kg=150.0,
            trophy_score=110.0,
        )
        second = replace(
            first,
            address=2,
            position=(0.8, 1.0, 200.0),
            distance=200.2,
            grade="银",
        )
        table = ScoringTable(
            [ScoringRange("whitetail_deer", "male", 100.0, 200.0, 50.0, 150.0, False)]
        )
        config = Config(
            show_score_percent=True,
            show_weight_percent=True,
            show_distance=True,
            show_health=False,
        )
        boxes = [
            _marker_box(animal, snapshot.matrix, 1000, 500, "row")
            for animal in (first, second)
        ]
        image = Image.new("RGBA", (1000, 500), (0, 0, 0, 0))
        tops = {box.animal.address: box.top for box in boxes}
        with patch("cotw.overlay.active_scoring_table", return_value=table):
            groups = _label_groups(
                boxes,
                tops,
                config,
                ImageDraw.Draw(image),
                _font(config.label_size),
                1000,
                500,
            )
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0][1], "白尾鹿*2\n200m")
        self.assertNotIn("%", groups[0][1])

    def test_group_rare_fur_prefers_higher_rarity_then_table_order(self):
        rare = FurVariant("test", "male", "rare", "稀有", 2, 50, 1)
        rarer = FurVariant("test", "male", "rarer", "更稀有", 3, 50, 9)
        tie = FurVariant("test", "male", "tie", "同稀有度", 2, 50, 2)
        self.assertIs(_select_group_fur([rare, None, rarer]), rarer)
        self.assertIs(_select_group_fur([tie, rare]), rare)
        self.assertIsNone(_select_group_fur([None]))


class ExtractionTaskTests(unittest.TestCase):
    def test_engine_allows_only_one_pending_or_running_extraction(self):
        engine = Engine(
            Config(),
            queue.Queue(),
            queue.Queue(),
            queue.Queue(),
            tasks=queue.Queue(),
        )
        self.assertTrue(engine.request_task("fur"))
        self.assertFalse(engine.request_task("scoring"))
        self.assertEqual(engine._take_pending_task(), "fur")
        self.assertIsNone(engine._take_pending_task())
        self.assertTrue(engine.request_task("scoring"))
        self.assertEqual(engine._take_pending_task(), "scoring")
        with engine._task_lock:
            engine._task_running = True
        self.assertFalse(engine.request_task("fur"))
        with engine._task_lock:
            engine._task_running = False
        self.assertTrue(engine.request_task("fur"))


class DataStatusTests(unittest.TestCase):
    def test_status_file_tracks_success_and_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "data_status.json"
            record_data_status(
                "scoring",
                ok=True,
                rows=12,
                game_version="3413561",
                archives_version="3412188",
                path=path,
            )
            record_data_status(
                "fur",
                ok=False,
                error="读取失败",
                game_version="3413561",
                archives_version="3412188",
                path=path,
            )
            status = load_data_status(path)
            self.assertTrue(status["scoring"]["ok"])
            self.assertEqual(status["scoring"]["rows"], 12)
            self.assertEqual(status["scoring"]["game_version"], "3413561")
            self.assertFalse(status["fur"]["ok"])
            self.assertEqual(status["fur"]["error"], "读取失败")


class AnimalDataModelTests(unittest.TestCase):
    def test_source_priority_prefers_matching_local_save(self):
        self.assertEqual(
            choose_animal_source(local_save_available=True, save_matches=True),
            AnimalDataSource.LOCAL_SAVE,
        )
        self.assertEqual(
            choose_animal_source(local_save_available=True, save_matches=False),
            AnimalDataSource.MEMORY,
        )
        self.assertEqual(
            choose_animal_source(local_save_available=False, save_matches=True),
            AnimalDataSource.MEMORY,
        )

    def test_legacy_data_folder_migrates_missing_files_without_overwriting(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy = root / "ESP_data"
            data = root / "data"
            (legacy / "nested").mkdir(parents=True)
            (legacy / "config.json").write_text("old", encoding="utf-8")
            (legacy / "new.tsv").write_text("new", encoding="utf-8")
            (legacy / "nested" / "x.txt").write_text("x", encoding="utf-8")
            data.mkdir()
            (data / "config.json").write_text("current", encoding="utf-8")

            migrated = migrate_legacy_data(str(legacy), str(data))

            self.assertEqual(migrated, ("nested", "new.tsv"))
            self.assertEqual(
                (data / "config.json").read_text(encoding="utf-8"), "current"
            )
            self.assertEqual((data / "new.tsv").read_text(encoding="utf-8"), "new")
            self.assertEqual(
                (data / "nested" / "x.txt").read_text(encoding="utf-8"), "x"
            )
            self.assertEqual(migrate_legacy_data(str(legacy), str(data)), ())


class TrophyDataTests(unittest.TestCase):
    def test_grade_uses_current_scoring_table(self):
        table = ScoringTable(
            [
                ScoringRange(
                    "test_animal",
                    "male",
                    0.0,
                    100.0,
                    100.0,
                    200.0,
                    False,
                    "TEST ANIMAL",
                    "测试动物",
                    1,
                )
            ]
        )
        with patch("cotw.trophy.active_scoring_table", return_value=table):
            self.assertEqual(grade_for("test_animal", "♂", 50.0, 125.0), "银")
            self.assertEqual(grade_for("test_animal", "♂", 50.0, 120.0), "银")
            self.assertEqual(grade_for("test_animal", "♂", 50.0, 119.0), "铜")


if __name__ == "__main__":
    unittest.main()
