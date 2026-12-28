"""Translate the game's species resource path into current species data."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .names import log_unknown_species_hash, lookup_name_hash
from .scoring_data import ScoringDataError, ScoringTable, active_scoring_table

_MALE = re.compile(r"(?:^|[_-]|/)(male|m)$", re.IGNORECASE)
_FEMALE = re.compile(r"(?:^|[_-]|/)(female|f)$", re.IGNORECASE)
_SEX_SUFFIX = re.compile(r"(?:_|-)(?:male|female|m|f)$", re.IGNORECASE)
_NOISE = re.compile(
    r"(?:_(?:ragdoll|skeleton|mesh|model|adult|juvenile|young|mature|"
    r"albino|melanistic|leucistic|piebald|golden|great_one)|\.(?:rtpc|gdcc|mesh|dds))$",
    re.IGNORECASE,
)
_ALIASES = {
    "whitetaileddeer": "whitetail_deer",
    "blacktaileddeer": "blacktail_deer",
    "whitetailedjackrabbit": "jackrabbit",
    "rockymountainbighornsheep": "bighorn_sheep",
    "bighornsheep": "bighorn_sheep",
    "brownbear": "eurasian_brown_bear",
    "europeanbison": "eu_bison",
    "europeanhare": "eu_hare",
    "europeanrabbit": "eu_rabbit",
    "merriamturkey": "wild_turkey",
    "merriamsturkey": "wild_turkey",
    "commonraccoon": "raccoon",
    "northamericanraccoon": "raccoon",
    "bobwhitequail": "northern_bobwhite_quail",
    "northernbobwhite": "northern_bobwhite_quail",
    "southeasternspanishibex": "southeastern_ibex",
    "easterngraykangaroo": "eastern_grey_kangaroo",
    "greenwingedteal": "green_wing_teal",
    "ringneckedpheasant": "pheasant",
    "ringneckpheasant": "pheasant",
    "himalayantahr": "tahr",
    "grantcaribou": "caribou",
    "mountainreindeer": "reindeer",
    "mountainlion": "puma",
    "homosapiens": "homo_sapien",
}


def _normalize_identifier(value: str) -> str:
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]", "", value.lower())


_SPECIES_INDEX_CACHE: tuple[ScoringTable | None, dict[str, str]] = (None, {})


def _scoring_table() -> ScoringTable | None:
    try:
        return active_scoring_table()
    except ScoringDataError:
        return None


def _species_index() -> tuple[ScoringTable | None, dict[str, str]]:
    global _SPECIES_INDEX_CACHE
    table = _scoring_table()
    if table is not _SPECIES_INDEX_CACHE[0]:
        normalized = (
            {_normalize_identifier(key): key for key in table.species_keys}
            if table is not None
            else {}
        )
        _SPECIES_INDEX_CACHE = (table, normalized)
    return _SPECIES_INDEX_CACHE


@dataclass(frozen=True)
class SpeciesInfo:
    key: str
    name: str
    sex: str | None
    is_bird: bool
    hunt_class: int | None = None
    name_hash: int | None = None


def _strip_noise(segment: str) -> str:
    value = segment
    while True:
        stripped = _NOISE.sub("", value)
        if stripped == value:
            break
        value = stripped
    return value.rstrip("_")


def _strip_sex(segment: str) -> str:
    value = segment
    while True:
        stripped = _SEX_SUFFIX.sub("", value)
        if stripped == value:
            break
        value = stripped
    return value.rstrip("_")


def _candidate_variants(segment: str):
    pending = [segment]
    seen: set[str] = set()
    while pending:
        value = pending.pop(0)
        if not value or value in seen:
            continue
        seen.add(value)
        yield value
        without_noise = _strip_noise(value)
        without_sex = _strip_sex(value)
        for candidate in (without_noise, without_sex, _strip_sex(without_noise)):
            if candidate and candidate not in seen:
                pending.append(candidate)


def _resolve_key(candidate: str) -> str:
    lowered = candidate.lower().strip("_")
    table, normalized_keys = _species_index()
    if table is not None and table.contains_species(lowered):
        return lowered
    normalized = _normalize_identifier(lowered)
    alias = _ALIASES.get(normalized)
    if alias is not None:
        return alias
    return normalized_keys.get(normalized, "")


def _find_key(parts: list[str], animal_start: int | None) -> str:
    ordered: list[str] = []
    if animal_start is not None and animal_start < len(parts):
        ordered.append(parts[animal_start])
    if parts and parts[-1] not in ordered:
        ordered.append(parts[-1])
    seen: set[str] = set()
    for segment in ordered:
        if not segment or segment in seen:
            continue
        seen.add(segment)
        for candidate in _candidate_variants(segment):
            key = _resolve_key(candidate)
            if key:
                return key
    return ""


def _find_sex(parts: list[str]) -> str | None:
    for segment in reversed(parts):
        cleaned = _strip_noise(segment)
        if _MALE.search(cleaned):
            return "♂"
        if _FEMALE.search(cleaned):
            return "♀"
    return None


def parse_species_info(
    raw: bytes,
    name_hash: int | None = None,
    *,
    allow_path_name: bool = True,
) -> SpeciesInfo:
    """Return species key, Chinese name, sex symbol and bird flag."""
    text = raw.split(b"\x00", 1)[0].decode("ascii", "ignore").strip()
    if not text and name_hash is None and not allow_path_name:
        return SpeciesInfo("", "未知物种", None, False)

    normalized = text.replace("\\", "/").lower()
    parts = [p for p in normalized.split("/") if p]
    is_bird = "/birds/" in "/" + normalized or normalized.startswith("birds/")

    animal_start = None
    for index, part in enumerate(parts):
        if part in {"animals", "birds"}:
            animal_start = index + 1
            break

    key = _find_key(parts, animal_start)
    table, _ = _species_index()
    sex = _find_sex(parts)
    hunt_class = None
    if name_hash is not None:
        record = lookup_name_hash(name_hash)
        if record is not None:
            key = record.key or key
            name = record.chinese.strip()
            hunt_class = record.hunt_class
            if not name:
                name = f"未知物种 #{name_hash:08x}"
                log_unknown_species_hash(name_hash, text, key)
        else:
            name = f"未知物种 #{name_hash:08x}"
            log_unknown_species_hash(name_hash, text, key)
    elif allow_path_name and key and table is not None:
        name = table.chinese_name_for(key) or "未知物种"
    else:
        name = "未知物种"
    if hunt_class is None and table is not None and key:
        hunt_class = table.hunt_class_for(key)
    return SpeciesInfo(
        key=key,
        name=name,
        sex=sex,
        is_bird=is_bird,
        hunt_class=hunt_class,
        name_hash=name_hash,
    )


def parse_species(
    raw: bytes,
    name_hash: int | None = None,
    *,
    allow_path_name: bool = True,
) -> tuple[str, str | None, bool]:
    """Return (Chinese display name, sex symbol, is_bird)."""
    info = parse_species_info(raw, name_hash, allow_path_name=allow_path_name)
    return info.name, info.sex, info.is_bird
