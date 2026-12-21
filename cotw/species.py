"""Translate the game's species resource path into the local Chinese catalogue."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .catalog import CATALOG

_MALE = re.compile(r"(?:_|/)(male|m)$", re.IGNORECASE)
_FEMALE = re.compile(r"(?:_|/)(female|f)$", re.IGNORECASE)
_NOISE = re.compile(
    r"(?:_(?:ragdoll|skeleton|mesh|model|adult|juvenile|young|mature|"
    r"albino|melanistic|leucistic|piebald|golden|great_one)|\.(?:rtpc|gdcc|mesh|dds))$",
    re.IGNORECASE,
)
_FALLBACK_NAMES = {
    "fallow_deer": "黇鹿",
    "roe_deer": "狍鹿",
    "sika_deer": "梅花鹿",
    "axis_deer": "斑轴鹿",
    "red_deer": "马鹿",
    "whitetail_deer": "白尾鹿",
    "blacktail_deer": "黑尾鹿",
    "mule_deer": "骡鹿",
    "reindeer": "山地驯鹿",
    "moose": "驼鹿",
    "roosevelt_elk": "罗斯福麋鹿",
    "pronghorn": "叉角羚",
    "canada_goose": "黑额黑雁",
    "mallard": "绿头鸭",
    "wild_boar": "野猪",
}


@dataclass(frozen=True)
class SpeciesInfo:
    key: str
    name: str
    sex: str | None
    is_bird: bool


def _humanize(segment: str) -> str:
    segment = _NOISE.sub("", segment)
    segment = segment.replace("-", " ").replace("_", " ")
    segment = re.sub(r"\s+", " ", segment).strip()
    return " ".join(word.capitalize() for word in segment.split(" ")) if segment else ""


def parse_species_info(raw: bytes) -> SpeciesInfo:
    """Return catalogue key, Chinese name, sex symbol and bird flag."""
    text = raw.split(b"\x00", 1)[0].decode("ascii", "ignore").strip()
    if not text:
        return SpeciesInfo("", "未知物种", None, False)

    normalized = text.replace("\\", "/").lower()
    parts = [p for p in normalized.split("/") if p]
    is_bird = "/birds/" in "/" + normalized or normalized.startswith("birds/")

    species_part = ""
    for index, part in enumerate(parts):
        if part in {"animals", "birds"} and index + 1 < len(parts):
            species_part = parts[index + 1]
            break
    if not species_part:
        species_part = parts[-1] if parts else ""

    candidates = [species_part, _NOISE.sub("", species_part), species_part.rstrip("_")]
    key = next((candidate for candidate in candidates if candidate in CATALOG), "")
    sex: str | None = None
    if _MALE.search(normalized):
        sex = "♂"
    elif _FEMALE.search(normalized):
        sex = "♀"

    if key:
        name = CATALOG[key]["name"]
    else:
        name = _FALLBACK_NAMES.get(species_part) or _humanize(species_part) or "未知物种"
    return SpeciesInfo(key=key, name=name, sex=sex, is_bird=is_bird)


def parse_species(raw: bytes) -> tuple[str, str | None, bool]:
    """Return (Chinese display name, sex symbol, is_bird)."""
    info = parse_species_info(raw)
    return info.name, info.sex, info.is_bird
