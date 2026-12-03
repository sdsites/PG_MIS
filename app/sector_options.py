"""Canonical PG sectors and backward-compatible livestock options."""
import re

PG_SECTOR_OPTIONS = ["Agri", "Piggery", "Goatery", "Fishery"]
LEGACY_LIVESTOCK_SECTOR = "ARDD"
LIVESTOCK_SECTORS = ("ARDD", "Piggery", "Goatery")
SUPPORTED_PG_SECTORS = (*PG_SECTOR_OPTIONS, LEGACY_LIVESTOCK_SECTOR)
ARDD_ACTIVITY_OPTIONS = ["Goatery", "Piggery"]
ARDD_UNIT_OPTIONS = {
    "Goatery": ["GPU", "GFU"],
    "Piggery": ["PPU", "PFU"],
}


def normalize_pg_sector(value):
    raw = str(value or "").strip()
    mapping = {name.lower(): name for name in SUPPORTED_PG_SECTORS}
    mapping["arrd"] = LEGACY_LIVESTOCK_SECTOR
    return mapping.get(raw.lower(), raw)


def registration_sector_options(existing_sector):
    """ARDD is available only for editing a previously registered ARDD PG."""
    options = list(PG_SECTOR_OPTIONS)
    if normalize_pg_sector(existing_sector) == LEGACY_LIVESTOCK_SECTOR:
        options.append(LEGACY_LIVESTOCK_SECTOR)
    return options


def livestock_activities(sector):
    sector = normalize_pg_sector(sector)
    if sector in ARDD_UNIT_OPTIONS:
        return [sector]
    return list(ARDD_ACTIVITY_OPTIONS)


def livestock_units(sector):
    return {activity: ARDD_UNIT_OPTIONS[activity] for activity in livestock_activities(sector)}


def sector_query(sector):
    """Exact case-insensitive MongoDB match, including the legacy ARRD typo."""
    sector = normalize_pg_sector(sector)
    pattern = r"^(?:ARDD|ARRD)$" if sector == LEGACY_LIVESTOCK_SECTOR else "^" + re.escape(sector) + "$"
    return {"$regex": pattern, "$options": "i"}
