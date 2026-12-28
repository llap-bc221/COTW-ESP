"""Avalanche ADF v4 存档文档解析。

只实现读取所需的结构、数组和原生值，不提供写入。存档容器解压后可能带有
5 字节前缀；所有内部偏移都相对该 ADF 文档起点。
"""
from __future__ import annotations

import struct
from dataclasses import dataclass

ADF_MAGIC = 0x41444620
SUPPORTED_VERSION = 4
BASE_PREFIX = 5
MAX_DEPTH = 32
MAX_ARRAY_COUNT = 1_000_000

TYPE_STRUCTURE = 1
TYPE_POINTER = 2
TYPE_ARRAY = 3
TYPE_INLINE_ARRAY = 4
TYPE_NATIVE = 5
TYPE_DEFAULTED_NATIVE = 7

_NATIVE_TYPES = {
    0x0CA2821D: ("UInt8", 1, "<B"),
    0x580D0A62: ("Int8", 1, "<b"),
    0x86D152BD: ("UInt16", 2, "<H"),
    0xD13FCF93: ("Int16", 2, "<h"),
    0x075E4E4F: ("UInt32", 4, "<I"),
    0x192FE633: ("Int32", 4, "<i"),
    0xA139E01F: ("UInt64", 8, "<Q"),
    0x7515A207: ("Float", 4, "<f"),
    0x34B4DBF8: ("String", None, None),
}


class AdfError(RuntimeError):
    pass


@dataclass(frozen=True)
class AdfField:
    name: str
    type_hash: int
    offset: int


@dataclass(frozen=True)
class AdfDefinition:
    dtype: int
    size: int
    type_hash: int
    name: str
    element_hash: int
    inline_count: int
    fields: tuple[AdfField, ...]


@dataclass(frozen=True)
class AdfInstance:
    type_hash: int
    offset: int
    size: int


class AdfDocument:
    def __init__(self, payload: bytes) -> None:
        if not isinstance(payload, (bytes, bytearray, memoryview)):
            raise AdfError("ADF 文档必须是字节串")
        self._payload = bytes(payload)
        self._base = 0
        if len(self._payload) < 4:
            raise AdfError("ADF 文档过短")
        if struct.unpack_from("<I", self._payload, 0)[0] != ADF_MAGIC:
            if len(self._payload) > BASE_PREFIX + 4 and (
                struct.unpack_from(
                    "<I", self._payload, BASE_PREFIX
                )[0]
                == ADF_MAGIC
            ):
                self._base = BASE_PREFIX
            else:
                raise AdfError("缺少 ADF 魔数")
        self._doc = self._payload[self._base :]
        if len(self._doc) < 0x40:
            raise AdfError("ADF 头不完整")
        if self._u32(0x04) != SUPPORTED_VERSION:
            raise AdfError(
                f"不支持的 ADF 版本：{self._u32(0x04)}"
            )
        self.total_size = len(self._doc)
        self._parse_header()
        self._names = self._parse_names()
        self._definitions, self._by_hash = self._parse_definitions()
        self._instances = self._parse_instances()

    def _u32(self, offset: int) -> int:
        return struct.unpack_from("<I", self._doc, offset)[0]

    def _check(self, offset: int, size: int, label: str) -> None:
        if offset < 0 or size < 0 or offset + size > self.total_size:
            raise AdfError(f"{label} 超出 ADF 文档范围")

    def _parse_header(self) -> None:
        self.instances_offset = self._u32(0x0C)
        self.definition_count = self._u32(0x10)
        self.definitions_offset = self._u32(0x14)
        self.name_count = self._u32(0x20)
        self.names_offset = self._u32(0x24)
        declared_size = self._u32(0x28)
        if declared_size != self.total_size:
            raise AdfError(
                f"ADF 声明长度 {declared_size} 与实际 {self.total_size} 不一致"
            )
        for value, label in (
            (self.instances_offset, "实例表"),
            (self.definitions_offset, "定义表"),
            (self.names_offset, "名称表"),
        ):
            if not 0x40 <= value <= self.total_size:
                raise AdfError(f"{label}偏移无效")
        if not (
            self.instances_offset
            <= self.definitions_offset
            <= self.names_offset
        ):
            raise AdfError("ADF 表顺序无效")

    def _parse_names(self) -> list[str]:
        if self.name_count == 0:
            raise AdfError("ADF 名称表为空")
        self._check(self.names_offset, self.name_count, "名称长度表")
        lengths = self._doc[
            self.names_offset : self.names_offset + self.name_count
        ]
        cursor = self.names_offset + self.name_count
        names: list[str] = []
        for index, length in enumerate(lengths):
            self._check(cursor, length + 1, f"名称 {index}")
            if self._doc[cursor + length] != 0:
                raise AdfError(f"名称 {index} 缺少终止符")
            names.append(
                self._doc[cursor : cursor + length].decode(
                    "latin-1", errors="replace"
                )
            )
            cursor += length + 1
        if cursor != self.total_size:
            raise AdfError("ADF 名称表未覆盖到文档末尾")
        return names

    def _name(self, index: int) -> str:
        if index == 0:
            return ""
        if not 0 <= index < len(self._names):
            raise AdfError(f"名称索引越界：{index}")
        return self._names[index]

    def _parse_definitions(
        self,
    ) -> tuple[list[AdfDefinition], dict[int, AdfDefinition]]:
        definitions: list[AdfDefinition] = []
        by_hash: dict[int, AdfDefinition] = {}
        cursor = self.definitions_offset
        for index in range(self.definition_count):
            self._check(cursor, 40, f"定义 {index}")
            (
                dtype,
                size,
                _unknown08,
                type_hash,
                name_id,
                _reserved,
                _flags,
                element_hash,
                _unknown58,
                field_count,
            ) = struct.unpack_from("<10I", self._doc, cursor)
            if dtype not in (
                TYPE_STRUCTURE,
                TYPE_POINTER,
                TYPE_ARRAY,
                TYPE_INLINE_ARRAY,
                TYPE_NATIVE,
                TYPE_DEFAULTED_NATIVE,
            ):
                raise AdfError(f"未知 ADF 定义类型：{dtype}")
            cursor += 40
            fields: list[AdfField] = []
            if dtype == TYPE_STRUCTURE:
                for field_index in range(field_count):
                    self._check(cursor, 32, f"定义 {index} 字段")
                    (
                        field_name_id,
                        _field_reserved,
                        field_type_hash,
                        _field_size,
                        field_offset,
                        _field_reserved2,
                        _default_raw,
                        _field_reserved3,
                    ) = struct.unpack_from("<8I", self._doc, cursor)
                    fields.append(
                        AdfField(
                            self._name(field_name_id),
                            field_type_hash,
                            field_offset & 0x00FFFFFF,
                        )
                    )
                    cursor += 32
            definition = AdfDefinition(
                dtype,
                size,
                type_hash,
                self._name(name_id),
                element_hash,
                _unknown58,
                tuple(fields),
            )
            definitions.append(definition)
            by_hash.setdefault(type_hash, definition)
        if cursor != self.names_offset:
            raise AdfError("ADF 定义表长度与名称表偏移不一致")
        return definitions, by_hash

    def _parse_instances(self) -> list[AdfInstance]:
        gap = self.definitions_offset - self.instances_offset
        if gap <= 0 or gap % 24:
            raise AdfError("ADF 实例表长度无效")
        instances: list[AdfInstance] = []
        for index in range(gap // 24):
            offset = self.instances_offset + index * 24
            self._check(offset, 24, f"实例 {index}")
            (
                _name_hash,
                type_hash,
                object_offset,
                object_size,
                _pad1,
                _pad2,
            ) = struct.unpack_from("<6I", self._doc, offset)
            if object_offset + object_size > self.instances_offset:
                raise AdfError(f"实例 {index} 超出数据区")
            instances.append(
                AdfInstance(type_hash, object_offset, object_size)
            )
        if not instances:
            raise AdfError("ADF 没有实例")
        return instances

    def parse(self) -> dict:
        root = self._instances[0]
        definition = self._by_hash.get(root.type_hash)
        if definition is None or definition.dtype != TYPE_STRUCTURE:
            raise AdfError("ADF 根实例不是结构")
        return self._read_structure(
            definition, root.offset, root.offset, 0
        )

    def _resolve(self, type_hash: int):
        definition = self._by_hash.get(type_hash)
        if definition is not None:
            return "definition", definition
        native = _NATIVE_TYPES.get(type_hash)
        if native is not None:
            return "native", native
        raise AdfError(f"未知 ADF 类型：{type_hash:08X}")

    def _read_native(self, type_hash: int, offset: int):
        name, size, fmt = _NATIVE_TYPES[type_hash]
        if size is None:
            self._check(offset, 8, "字符串值")
            rel, length = struct.unpack_from("<2I", self._doc, offset)
            start = self._base + rel
            if start < 0 or start + length > len(self._payload):
                raise AdfError("字符串值超出文档")
            return self._payload[start : start + length].decode(
                "latin-1", errors="replace"
            )
        self._check(offset, size, f"原生值 {name}")
        return struct.unpack_from(fmt, self._doc, offset)[0]

    def _read_array(
        self,
        element_hash: int,
        count: int,
        offset: int,
        instance_base: int,
        depth: int,
    ):
        if count < 0 or count > MAX_ARRAY_COUNT:
            raise AdfError(f"数组元素数量无效：{count}")
        kind, info = self._resolve(element_hash)
        if kind == "native":
            name, size, fmt = info
            if size is None:
                raise AdfError("不支持字符串数组")
            self._check(offset, size * count, f"原生数组 {name}")
            if count == 0:
                return []
            return list(
                struct.unpack_from(
                    f"<{count}{fmt[1]}", self._doc, offset
                )
            )
        stride = info.size
        if stride <= 0:
            raise AdfError("数组元素大小无效")
        self._check(offset, stride * count, "结构数组")
        values = []
        for index in range(count):
            here = offset + index * stride
            if info.dtype == TYPE_STRUCTURE:
                values.append(
                    self._read_structure(
                        info, here, instance_base, depth + 1
                    )
                )
            elif info.dtype in (TYPE_NATIVE, TYPE_DEFAULTED_NATIVE):
                values.append(self._read_native(info.type_hash, here))
            else:
                values.append(None)
        return values

    def _read_structure(
        self,
        definition: AdfDefinition,
        offset: int,
        instance_base: int,
        depth: int,
    ) -> dict:
        if depth > MAX_DEPTH:
            raise AdfError("ADF 结构嵌套过深")
        result: dict = {}
        for field in definition.fields:
            here = offset + field.offset
            try:
                kind, info = self._resolve(field.type_hash)
            except AdfError:
                result[field.name] = None
                continue
            if kind == "native":
                result[field.name] = self._read_native(
                    field.type_hash, here
                )
                continue
            if info.dtype == TYPE_STRUCTURE:
                result[field.name] = self._read_structure(
                    info, here, instance_base, depth + 1
                )
            elif info.dtype in (TYPE_ARRAY, TYPE_POINTER):
                self._check(here, 16, "数组槽")
                rel, _capacity, count = struct.unpack_from(
                    "<3I", self._doc, here
                )
                if count == 0:
                    result[field.name] = []
                    continue
                target = instance_base + rel
                try:
                    result[field.name] = self._read_array(
                        info.element_hash,
                        count,
                        target,
                        instance_base,
                        depth + 1,
                    )
                except AdfError:
                    if info.dtype == TYPE_ARRAY:
                        raise
                    result[field.name] = []
            elif info.dtype == TYPE_INLINE_ARRAY:
                result[field.name] = self._read_array(
                    info.element_hash,
                    info.inline_count,
                    here,
                    instance_base,
                    depth + 1,
                )
            else:
                result[field.name] = None
        return result


def parse_adf(payload: bytes) -> dict:
    return AdfDocument(payload).parse()
