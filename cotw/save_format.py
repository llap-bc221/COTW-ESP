"""theHunter: Call of the Wild 的 SAVE 容器读取。"""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass

SAVE_MAGIC = b"SAVE"
SAVE_COMP = b"COMP"
SAVE_HEADER_SIZE = 0x20


class SaveFormatError(RuntimeError):
    pass


@dataclass(frozen=True)
class SaveContainer:
    version: int
    unpacked_size: int
    payload: bytes


def parse_save_container(raw: bytes) -> SaveContainer:
    if len(raw) < SAVE_HEADER_SIZE:
        raise SaveFormatError("文件过短，缺少 SAVE 头")
    if raw[:4] != SAVE_MAGIC:
        raise SaveFormatError("SAVE 魔数不正确")
    if raw[0x10:0x14] != SAVE_COMP:
        raise SaveFormatError("不支持的 SAVE 压缩块")
    version = struct.unpack_from("<I", raw, 0x04)[0]
    unpacked_size = struct.unpack_from("<I", raw, 0x08)[0]
    try:
        payload = zlib.decompress(raw[SAVE_HEADER_SIZE:])
    except zlib.error as exc:
        raise SaveFormatError(f"SAVE 解压失败：{exc}") from exc
    if len(payload) != unpacked_size:
        raise SaveFormatError(
            f"SAVE 解压长度 {len(payload)} 与声明 {unpacked_size} 不一致"
        )
    return SaveContainer(version, unpacked_size, payload)


def load_save_container(path: str) -> SaveContainer:
    with open(path, "rb") as stream:
        raw = stream.read()
    return parse_save_container(raw)
