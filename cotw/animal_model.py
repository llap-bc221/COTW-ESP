"""动物数据来源与界面列表接口。"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol


class AnimalDataSource(str, Enum):
    MEMORY = "memory"
    LOCAL_SAVE = "local_save"

    @property
    def label(self) -> str:
        return "本机存档" if self is AnimalDataSource.LOCAL_SAVE else "内存"


def choose_animal_source(
    *,
    local_save_available: bool,
    save_matches: bool,
) -> AnimalDataSource:
    """本机存档可用且与当前实体匹配时优先使用存档，否则回落内存。"""
    if local_save_available and save_matches:
        return AnimalDataSource.LOCAL_SAVE
    return AnimalDataSource.MEMORY


@dataclass(frozen=True)
class AnimalSourceStatus:
    """当前动物数据来源及切换原因。"""

    source: AnimalDataSource
    reason: str
    matched: int = 0
    total: int = 0
    reserve_index: int | None = None
    save_path: str = ""


@dataclass(frozen=True)
class VisibleAnimal:
    """供后续视野列表与投影高亮使用的稳定接口。"""

    entity_id: str
    name: str
    species_key: str
    grade: str
    distance: float
    name_hash: int | None = None
    screen_rect: tuple[int, int, int, int] | None = None
    source: AnimalDataSource = AnimalDataSource.MEMORY
    selected: bool = False


class VisibleAnimalProvider(Protocol):
    def visible_animals(self) -> tuple[VisibleAnimal, ...]:
        ...

    def select_animal(self, entity_id: str | None) -> None:
        ...

    def selected_entity_id(self) -> str | None:
        ...
