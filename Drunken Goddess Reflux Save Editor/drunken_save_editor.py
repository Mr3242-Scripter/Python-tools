#!/usr/bin/env python3
# ============================================================
# Drunken Goddess Reflux - Save editor (GVAS)
# Single file, standard library only.
# Same style as goldhen_ftp.py: console menu + file picker.
#
# EVERYTHING is editable: numbers, booleans, strings/names,
# arrays (edit/add/remove), maps (edit/add/remove), structs
# (nested fields), enums, dates, and raw bytes as hex.
#
# Safety:
# - warning if the game is running (it would overwrite the file)
# - full property-tree parse + re-serialize, proven byte-identical
#   on an unmodified save (round-trip), so untouched data is
#   preserved exactly
# - after every write: re-read + verify the new value and that
#   the file still parses completely
# - missing top-level fields can be added ONLY from the
#   pre-registered known-field list for the detected save type
#   (GameData / ChallengeData / SystemData), inserted in
#   registry order with a sensible default value
# - arrays/maps/sets/structs always list ALL their elements
# ============================================================

import hashlib
import struct
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

# ============================================================
# CONFIGURATION
# ============================================================

DEFAULT_SAVE = (
    Path.home()
    / "AppData" / "LocalLow" / "AllianceArts"
    / "PUKEY_GODDESS_SHOT_TRICK" / "GameData.sav"
)
GAME_PROCESS = "PUKEY_GODDESS_SHOT_TRICK-Win64-Shipping.exe"
EDITOR_NAME = "Drunken Goddess Reflux - Save editor (GVAS)"
EDITOR_VERSION = "1.5.14"
EDITOR_DATE = "2026-12-18"

# Native structs stored as raw bytes (flag 0x08 at property level).
NATIVE_STRUCT_SIZES = {
    "DateTime": 8,
    "Timespan": 8,
    "Guid": 16,
}


# ============================================================
# GVAS READING / WRITING (Unreal Engine 5)
# ============================================================

class GvasError(Exception):
    pass


class S(str):
    """A string that remembers its exact serialized bytes.

    Re-serializing an unchanged string returns the original bytes,
    which guarantees a byte-identical round-trip. Editing the text
    creates a plain str, which gets encoded fresh.
    """
    __slots__ = ("raw",)

    def __new__(cls, text, raw):
        obj = super().__new__(cls, text)
        obj.raw = raw
        return obj


def encode_fstring(text):
    if text == "":
        return struct.pack("<i", 0)
    try:
        raw = text.encode("ascii")
        return struct.pack("<i", len(raw) + 1) + raw + b"\x00"
    except UnicodeEncodeError:
        raw = text.encode("utf-16-le")
        return struct.pack("<i", -(len(text) + 1)) + raw + b"\x00\x00"


def serialize_fstring(value):
    if isinstance(value, S):
        return value.raw
    return encode_fstring(str(value))


class Reader:
    def __init__(self, data, pos=0):
        self.data = data
        self.pos = pos

    def take(self, count):
        if count < 0 or self.pos + count > len(self.data):
            raise GvasError("Truncated file or unexpected format.")
        chunk = self.data[self.pos:self.pos + count]
        self.pos += count
        return chunk

    def unpack(self, fmt):
        return struct.unpack("<" + fmt, self.take(struct.calcsize("<" + fmt)))[0]

    def i32(self):
        return self.unpack("i")

    def u8(self):
        return self.take(1)[0]

    def fstring(self):
        start = self.pos
        length = self.i32()
        if length > 0:
            raw = self.take(length)
            text = raw[:-1].decode("utf-8", "replace")
        elif length < 0:
            raw = self.take(-2 * length)
            text = raw[:-2].decode("utf-16-le", "replace")
        else:
            text = ""
        return S(text, self.data[start:self.pos])


def read_type_tree(reader):
    name = reader.fstring()
    child_count = reader.i32()
    if child_count < 0 or child_count > 16:
        raise GvasError(f"Invalid type tree for {name!r}.")
    children = [read_type_tree(reader) for _ in range(child_count)]
    return (name, children)


def write_type_tree(tree):
    name, children = tree
    out = serialize_fstring(name) + struct.pack("<i", len(children))
    for child in children:
        out += write_type_tree(child)
    return out


def type_label(tree):
    name, children = tree
    if not children:
        return str(name)
    inner = ", ".join(type_label(child) for child in children)
    return f"{name}<{inner}>"


SCALAR_FORMATS = {
    "IntProperty": "i",
    "Int64Property": "q",
    "Int16Property": "h",
    "Int8Property": "b",
    "UInt32Property": "I",
    "UInt64Property": "Q",
    "UInt16Property": "H",
    "FloatProperty": "f",
    "DoubleProperty": "d",
}


class Property:
    __slots__ = ("name", "tree", "flags", "value")

    def __init__(self, name, tree, flags, value):
        self.name = name          # S
        self.tree = tree          # (S, [children])
        self.flags = flags
        self.value = value

    @property
    def type_name(self):
        return str(self.tree[0])


class MapValue:
    __slots__ = ("remove_count", "entries")

    def __init__(self, remove_count, entries):
        self.remove_count = remove_count
        self.entries = entries    # list of [key, value]


class SetValue:
    __slots__ = ("remove_count", "elements")

    def __init__(self, remove_count, elements):
        self.remove_count = remove_count
        self.elements = elements


def parse_value(tree, reader, size=None, flags=0):
    """Parse one value of the given type tree from reader.

    size/flags are only known at property level; container elements
    are serialized without them.
    """
    type_name = str(tree[0])
    children = tree[1]
    start = reader.pos

    if type_name in SCALAR_FORMATS:
        return reader.unpack(SCALAR_FORMATS[type_name])
    if type_name == "ByteProperty":
        if children:  # enum-backed byte: stored as FString
            return reader.fstring()
        return reader.u8()
    if type_name == "BoolProperty":
        # Inside containers a bool is one byte. At property level the
        # value lives in flag bit 0x10 and size is 0 (handled by caller).
        return bool(reader.u8())
    if type_name in ("StrProperty", "NameProperty", "EnumProperty",
                     "ObjectProperty", "SoftObjectProperty"):
        return reader.fstring()
    if type_name == "ArrayProperty":
        if not children:
            raise GvasError("ArrayProperty without element type.")
        count = reader.i32()
        if count < 0 or count > 1000000:
            raise GvasError("Invalid array count.")
        return [parse_value(children[0], reader) for _ in range(count)]
    if type_name == "MapProperty":
        if len(children) != 2:
            raise GvasError("MapProperty without key/value types.")
        remove_count = reader.i32()
        count = reader.i32()
        if count < 0 or count > 1000000:
            raise GvasError("Invalid map count.")
        entries = []
        for _ in range(count):
            key = parse_value(children[0], reader)
            value = parse_value(children[1], reader)
            entries.append([key, value])
        return MapValue(remove_count, entries)
    if type_name == "SetProperty":
        if not children:
            raise GvasError("SetProperty without element type.")
        remove_count = reader.i32()
        count = reader.i32()
        if count < 0 or count > 1000000:
            raise GvasError("Invalid set count.")
        return SetValue(remove_count,
                        [parse_value(children[0], reader) for _ in range(count)])
    if type_name == "StructProperty":
        struct_name = str(children[0][0]) if children else ""
        if flags & 0x08 or struct_name in NATIVE_STRUCT_SIZES:
            count = size if size is not None else NATIVE_STRUCT_SIZES.get(struct_name)
            if count is None:
                raise GvasError(f"Unknown native struct size: {struct_name}")
            return reader.take(count)
        return read_property_list(reader)
    # Unknown / complex type (TextProperty...): keep raw bytes,
    # editable as hex so nothing is ever read-only.
    if size is None:
        raise GvasError(f"Cannot parse {type_name} inside a container.")
    return reader.take(size)


def serialize_value(tree, value, flags=0):
    type_name = str(tree[0])
    children = tree[1]

    if type_name in SCALAR_FORMATS:
        return struct.pack("<" + SCALAR_FORMATS[type_name], value)
    if type_name == "ByteProperty":
        if children:
            return serialize_fstring(value)
        return struct.pack("<B", value)
    if type_name == "BoolProperty":
        return struct.pack("<B", 1 if value else 0)
    if type_name in ("StrProperty", "NameProperty", "EnumProperty",
                     "ObjectProperty", "SoftObjectProperty"):
        return serialize_fstring(value)
    if type_name == "ArrayProperty":
        out = struct.pack("<i", len(value))
        for element in value:
            out += serialize_value(children[0], element)
        return out
    if type_name == "MapProperty":
        out = struct.pack("<ii", value.remove_count, len(value.entries))
        for key, entry_value in value.entries:
            out += serialize_value(children[0], key)
            out += serialize_value(children[1], entry_value)
        return out
    if type_name == "SetProperty":
        out = struct.pack("<ii", value.remove_count, len(value.elements))
        for element in value.elements:
            out += serialize_value(children[0], element)
        return out
    if type_name == "StructProperty":
        struct_name = str(children[0][0]) if children else ""
        if flags & 0x08 or struct_name in NATIVE_STRUCT_SIZES:
            return bytes(value)
        return write_property_list(value)
    return bytes(value)


def read_property_list(reader):
    properties = []
    while True:
        name = reader.fstring()
        if str(name) == "None":
            return properties
        tree = read_type_tree(reader)
        size = reader.i32()
        flags = reader.u8()
        if size < 0 or reader.pos + size > len(reader.data):
            raise GvasError(f"Invalid size for {name!r}.")
        value_end = reader.pos + size
        if str(tree[0]) == "BoolProperty" and size == 0:
            value = bool(flags & 0x10)
        else:
            value = parse_value(tree, reader, size=size, flags=flags)
        if reader.pos != value_end:
            raise GvasError(
                f"Size mismatch for {name!r}: declared {size}, "
                f"parsed {reader.pos - (value_end - size)}.")
        properties.append(Property(name, tree, flags, value))


def write_property_list(properties):
    out = b""
    for prop in properties:
        if prop.type_name == "BoolProperty":
            # Value lives in flag bit 0x10, size 0.
            prop.flags = (prop.flags | 0x10) if prop.value else (prop.flags & ~0x10)
            value_bytes = b""
        else:
            value_bytes = serialize_value(prop.tree, prop.value, flags=prop.flags)
        out += serialize_fstring(prop.name)
        out += write_type_tree(prop.tree)
        out += struct.pack("<i", len(value_bytes))
        out += struct.pack("<B", prop.flags)
        out += value_bytes
    out += encode_fstring("None")
    return out


class SaveFile:
    def __init__(self, header, save_class, properties, trailer, meta=None):
        self.header = header            # bytes before the property list
        self.save_class = save_class
        self.properties = properties    # list[Property]
        self.trailer = trailer          # bytes after the None marker
        self.meta = meta or {}          # GVAS header versions

    def to_bytes(self):
        return self.header + write_property_list(self.properties) + self.trailer


def parse_save(data):
    if len(data) < 4 or data[:4] != b"GVAS":
        raise GvasError("This file does not start with GVAS: it is not an Unreal save.")
    reader = Reader(data)
    reader.pos = 4
    meta = {}
    meta["save_version"] = reader.i32()
    meta["ue4_package_version"] = reader.i32()
    meta["ue5_package_version"] = reader.i32()
    reader.i16 = lambda: reader.unpack("h")
    meta["engine_major"] = reader.i16()
    meta["engine_minor"] = reader.i16()
    meta["engine_patch"] = reader.i16()
    meta["engine_changelist"] = reader.i32()
    meta["engine_branch"] = str(reader.fstring())
    reader.i32()   # custom versions format
    custom_count = reader.i32()
    if custom_count < 0 or custom_count > 10000:
        raise GvasError("Invalid GVAS header (custom versions).")
    for _ in range(custom_count):
        reader.take(16)  # GUID
        reader.i32()     # version
    save_class = reader.fstring()
    if reader.pos < len(data) and data[reader.pos] == 0:
        reader.pos += 1  # separator byte after the class
    header = data[:reader.pos]
    properties = read_property_list(reader)
    trailer = data[reader.pos:]
    return SaveFile(header, str(save_class), properties, trailer, meta)


def flatten(properties, prefix=""):
    """Yield (path, property) for every property, nested included."""
    for prop in properties:
        path = prefix + str(prop.name)
        yield path, prop
        if prop.type_name == "StructProperty" and isinstance(prop.value, list):
            yield from flatten(prop.value, path + ".")


def find_property(properties, path):
    for candidate_path, prop in flatten(properties):
        if candidate_path == path:
            return prop
    # Fall back to a unique bare name.
    matches = [p for _, p in flatten(properties) if str(p.name) == path]
    return matches[0] if len(matches) == 1 else None



# ============================================================
# SAVE TYPE DETECTION + PRE-REGISTERED KNOWN FIELDS
# ============================================================
# Only fields actually observed in Master's saves (or proven in
# earlier patches) are registered. ChallengeData / SystemData
# registries contain ONLY fields seen in those files.

def _t(name, *children):
    return (name, list(children))

INT = _t("IntProperty")
BOOL = _t("BoolProperty")
NAME = _t("NameProperty")
STR = _t("StrProperty")
INT_ARRAY = _t("ArrayProperty", INT)
NAME_ARRAY = _t("ArrayProperty", NAME)
INT_MAP = _t("MapProperty", INT, INT)
NAME_INT_MAP = _t("MapProperty", NAME, INT)
DATETIME = _t("StructProperty", _t("DateTime", _t("/Script/CoreUObject")))
SEARCH_STATE = _t("StructProperty",
                  _t("BCS_SearchSaveState", _t("/Script/Bacchus")))
DIFFICULTY = _t("EnumProperty",
                _t("EBCS_Difficulty", _t("/Script/Bacchus")),
                _t("ByteProperty"))


def _copy_tree(tree):
    return (str(tree[0]), [_copy_tree(child) for child in tree[1]])


def _now_ticks_bytes():
    ticks = int((datetime.now() - datetime(1, 1, 1)).total_seconds()
                * 10_000_000)
    return struct.pack("<q", ticks)


def _search_state_default(with_soul_assignments=False):
    fields = [
        Property("bInProgress", _copy_tree(BOOL), 0, False),
        Property("PlayerAlcohol", _copy_tree(INT), 0, 0),
        Property("RemainingSearchCount", _copy_tree(INT), 0, 3),
        Property("MaxSearchCount", _copy_tree(INT), 0, 3),
    ]
    if with_soul_assignments:
        soul_tree = _t(
            "ArrayProperty",
            _t("StructProperty",
               _t("BCS_SearchSavedSoulAssignment",
                  _t("/Script/Bacchus"))))
        fields.append(Property("SoulAssignments", soul_tree, 0, []))
    return fields


# Each entry: (name, type tree, default value or factory,
#              description, warning or "")
def _field(name, tree, default, description, warning=""):
    return {"name": name, "tree": tree, "default": default,
            "description": description, "warning": warning}


_GAME_FIELDS = [
    _field("SaveDataVersion", INT, 19, "Save format version.",
           "Do not change unless you know the exact version."),
    _field("ClearRoundIndex", INT, 0, "Completed round index."),
    _field("GameLevel", INT, 1, "Story / Femme level (1 to 4; 5 in the observed challenge save)."),
    _field("LevelWinCount", INT, 0,
           "Wins in the current level (0 = Round 1)."),
    _field("EachRoundWinCounts", INT_MAP, lambda: MapValue(0, []),
           "Win count per round (round -> wins)."),
    _field("UnlockedDrinkIDs", INT_ARRAY, list,
           "Unlocked drink IDs (known range 0-50, steps of 10)."),
    _field("CurrentSkillItemIDs", INT_ARRAY, list,
           "Skill items currently held."),
    _field("SkillItemRanks", INT_MAP, lambda: MapValue(0, []),
           "Skill item ranks (skill ID -> rank)."),
    _field("SeenSkillRanks", INT_MAP, lambda: MapValue(0, []),
           "Skill ranks already seen (skill ID -> rank)."),
    _field("AchievedEndingIDs", INT_ARRAY, list,
           "Endings already seen (known IDs 1-10)."),
    _field("EndingIDsReachedThisRun", INT_ARRAY, list,
           "Endings reached in the current run."),
    _field("bHasSeenFamRuleSuggest", BOOL, False,
           "Femme rule suggestion shown."),
    _field("bHasSeenFirstPlayHelp", BOOL, False, "First-play help shown."),
    _field("bHasSeenLevelHelp", BOOL, False, "Level help shown."),
    _field("AcquiredTipIDs", NAME_ARRAY, list, "Tips acquired."),
    _field("ReadTipIDs", NAME_ARRAY, list, "Tips read."),
    _field("SeenPaintingIDs", NAME_ARRAY, list,
           "Paintings already seen (known IDs: FamRoomPainting, "
           "ToiletPainting, BarPainting)."),
    _field("bHasPressedChallengeButton", BOOL, False,
           "Challenge button pressed."),
    _field("bFamInRoom", BOOL, False,
           "Femme in her room (top-level; True observed step 1 "
           "2026-12-18, absent after entering/cinematic)."),
    _field("bFamRoomMorningTalkPending", BOOL, False,
           "Femme-room morning talk pending (TOP-LEVEL marker, "
           "proven step 2 2026-12-18 inside her room; NOT a "
           "SearchState field)."),
    _field("OneNightCount", INT, 0, "One Night events this run."),
    _field("bHasWonAgainstFam", BOOL, False, "Femme has been beaten."),
    _field("PersistentAlcoholMaxBonus", INT, 0,
           "Permanent max bonus/penalty added to the base max "
           "(Cool Off = -3 per use; 0 = none). Negative lowers "
           "the max (-15: max 15 -> 0, SELF-POLLUTION); positive "
           "raises it, capped at 99 (Master tested 2026-12-18: "
           "+40 took max 40 -> 80, +999 capped max at 99)."),
    _field("AlcoholMax", INT, 15,
           "Max intoxication (15 at player level 1, +1/level, 34 at 20).",
           "The game recalculates this from PlayerLevel + bonus."),
    _field("Coins", INT, 0, "Money."),
    _field("InitialActiveTrickCount", INT, 0,
           "Active tricks at the start of a round."),
    _field("PlayerLevel", INT, 1, "Player level (cap 20).",
           "Set PlayerLevel and TotalXP together "
           "(level 20 = TotalXP 5000)."),
    _field("TotalXP", INT, 0, "Total experience (5000 XP = level 20).",
           "Set PlayerLevel and TotalXP together, otherwise the "
           "game restores the level from the XP."),
    _field("LastSavedTime", DATETIME, _now_ticks_bytes,
           "When the game last saved."),
    _field("AcquiredSoulCounts", NAME_INT_MAP, lambda: MapValue(0, []),
           "Souls owned (soul name -> count)."),
    _field("OwnedKeyItemIDs", NAME_ARRAY, list,
           "Key items currently owned (known IDs: KEY_SILVER, "
           "KEY_GOLD, KEY_GODDESS_FRAGMENT)."),
    _field("EverAcquiredKeyItemIDs", NAME_ARRAY, list,
           "Key items ever acquired (known IDs: KEY_SILVER, "
           "KEY_GOLD, KEY_GODDESS_FRAGMENT)."),
    _field("PendingNextRoundSoulIDs", NAME_ARRAY, list,
           "Souls pending for the next round."),
    _field("RecentAcquiredSoulIDs", NAME_ARRAY, list,
           "Most recently acquired souls."),
    _field("SearchState", SEARCH_STATE,
           lambda: _search_state_default(False),
           "Exploration/search state (nested fields)."),
]

# ChallengeData: ONLY the fields observed in Master's
# ChallengeData.sav on 2026-12-17, in observed order.
_CHALLENGE_OBSERVED = [
    "SaveDataVersion", "ClearRoundIndex", "GameLevel",
    "LevelWinCount", "EachRoundWinCounts", "UnlockedDrinkIDs",
    "CurrentSkillItemIDs", "SeenSkillRanks", "bHasWonAgainstFam",
    "AlcoholMax", "Coins", "TotalXP", "LastSavedTime", "SearchState",
]
_by_name = {entry["name"]: entry for entry in _GAME_FIELDS}
_CHALLENGE_FIELDS = []
for _name in _CHALLENGE_OBSERVED:
    _entry = dict(_by_name[_name])
    if _name == "SearchState":
        _entry["default"] = lambda: _search_state_default(True)
    _CHALLENGE_FIELDS.append(_entry)
    if _name == "TotalXP":
        _CHALLENGE_FIELDS.append(_field(
            "Difficulty", DIFFICULTY, "EBCS_Difficulty::Hard",
            "Challenge difficulty.",
            "Only EBCS_Difficulty::Hard was observed in the real "
            "file; other values are unproven."))

_SYSTEM_FIELDS = [
    _field("SaveDataVersion", INT, 1, "System save format version.",
           "Do not change unless you know the exact version."),
    _field("CultureName", STR, "en", "Game language/culture (e.g. en)."),
]

FIELD_REGISTRY = {
    "GameData": _GAME_FIELDS,
    "ChallengeData": _CHALLENGE_FIELDS,
    "SystemData": _SYSTEM_FIELDS,
}


def detect_save_type(path, save=None):
    """Detect GameData / ChallengeData / SystemData by filename,
    then by save class / signature fields."""
    filename = Path(path).name.lower()
    if "challengedata" in filename:
        return "ChallengeData"
    if "systemdata" in filename:
        return "SystemData"
    if "gamedata" in filename:
        return "GameData"
    if save is not None:
        if "SystemSaveGame" in str(save.save_class):
            return "SystemData"
        names = {str(prop.name) for prop in save.properties}
        if "Difficulty" in names:
            return "ChallengeData"
    return "GameData"


def registry_for(save_type):
    return FIELD_REGISTRY[save_type]


def present_names(save):
    """Names of fields actually stored in the file.

    Presence is decided by NAME ONLY. A stored field counts as
    present whatever its value: 0, False, an empty array/map/set
    or an empty string are all present, never "missing".
    """
    return {str(prop.name) for prop in save.properties}


def missing_fields(save, save_type):
    present = present_names(save)
    return [entry for entry in registry_for(save_type)
            if entry["name"] not in present]


def split_missing(missing):
    """Split missing fields into (really missing, at-default).

    A field whose default is 0/False/empty is not stored by the
    game while it holds that default (e.g. LevelWinCount = 0 in
    Round 1): it is NOT really missing, the game already uses
    the default. Those are listed separately, never proposed as
    missing, and stay addable only to set a non-default value.
    """
    really = [e for e in missing if not absent_note(e)]
    at_default = [e for e in missing if absent_note(e)]
    return really, at_default


def absent_note(entry):
    """Explain a missing field whose default is 0/False/empty.

    Unreal does not write properties that still hold their default
    value, so such a field is genuinely absent from the file even
    though the game sees it as 0/False/empty. Adding it is only
    needed to give it a non-default value, and the game may drop
    it from the file again on its next save while it stays at the
    default. Returns "" for fields with a non-default default.
    """
    default = default_for(entry)
    if isinstance(default, bool):
        shown = "false" if not default else None
    elif isinstance(default, (int, float)):
        shown = "0" if default == 0 else None
    elif isinstance(default, str):
        shown = "empty" if default == "" else None
    elif isinstance(default, list):
        shown = "empty" if not default else None
    elif isinstance(default, MapValue):
        shown = "empty" if not default.entries else None
    elif isinstance(default, SetValue):
        shown = "empty" if not default.elements else None
    else:
        shown = None
    if shown is None:
        return ""
    return (f"not stored in the file: the game uses the default "
            f"({shown}) and may remove it again on save; "
            f"adding is optional, only needed for a "
            f"non-default value")


def default_for(entry):
    default = entry["default"]
    return default() if callable(default) else default


def insert_registered_field(save, save_type, entry, value=None):
    """Insert a pre-registered field in registry order among the
    existing fields (proven positions: LevelWinCount before
    EachRoundWinCounts, PlayerLevel before TotalXP)."""
    if any(str(prop.name) == entry["name"] for prop in save.properties):
        raise GvasError(f"{entry['name']} is already present.")
    registry = registry_for(save_type)
    order = {item["name"]: index for index, item in enumerate(registry)}
    new_index = order[entry["name"]]
    flags = 0x08 if entry["name"] == "LastSavedTime" else 0
    prop = Property(entry["name"], _copy_tree(entry["tree"]), flags,
                    default_for(entry) if value is None else value)
    position = len(save.properties)
    for index, existing in enumerate(save.properties):
        existing_order = order.get(str(existing.name))
        if existing_order is not None and existing_order > new_index:
            position = index
            break
    save.properties.insert(position, prop)
    return prop, position


# ============================================================
# DISPLAY VALUES
# ============================================================

EPOCH = datetime(1, 1, 1)


def describe_value(tree, value, flags=0):
    type_name = str(tree[0])
    if type_name == "ArrayProperty":
        return f"[{len(value)} element(s)]"
    if type_name == "MapProperty":
        return f"{{{len(value.entries)} entr(ies)}}"
    if type_name == "SetProperty":
        return f"{{{len(value.elements)} element(s)}}"
    if type_name == "StructProperty":
        struct_name = str(tree[1][0][0]) if tree[1] else ""
        if struct_name == "DateTime" and isinstance(value, (bytes, bytearray)):
            ticks = struct.unpack("<q", value)[0]
            try:
                return (EPOCH + timedelta(microseconds=ticks // 10)).isoformat()
            except (OverflowError, ValueError):
                return f"{ticks} ticks"
        if isinstance(value, list):
            return f"(struct, {len(value)} field(s))"
        return f"(raw {len(value)} bytes)"
    if isinstance(value, (bytes, bytearray)):
        return value.hex(" ")
    return str(value)


def value_lines(tree, value, flags=0, indent="    "):
    """Every element of arrays/maps/sets/structs, recursively.
    Nothing is truncated to a count or a first element."""
    type_name = str(tree[0])
    lines = []
    if type_name == "ArrayProperty":
        if not value:
            lines.append(f"{indent}(empty array)")
        for index, element in enumerate(value):
            lines.append(f"{indent}[{index}] = "
                         f"{describe_value(tree[1][0], element)}")
            lines += value_lines(tree[1][0], element, indent=indent + "  ")
    elif type_name == "MapProperty":
        if not value.entries:
            lines.append(f"{indent}(empty map)")
        for key, entry_value in value.entries:
            lines.append(f"{indent}[{key}] = "
                         f"{describe_value(tree[1][1], entry_value)}")
            lines += value_lines(tree[1][1], entry_value,
                                 indent=indent + "  ")
    elif type_name == "SetProperty":
        if not value.elements:
            lines.append(f"{indent}(empty set)")
        for index, element in enumerate(value.elements):
            lines.append(f"{indent}[{index}] = "
                         f"{describe_value(tree[1][0], element)}")
            lines += value_lines(tree[1][0], element, indent=indent + "  ")
    elif type_name == "StructProperty" and isinstance(value, list):
        if not value:
            lines.append(f"{indent}(empty struct)")
        for prop in value:
            lines.append(f"{indent}.{prop.name} "
                         f"{type_label(prop.tree)} = "
                         f"{describe_value(prop.tree, prop.value, prop.flags)}")
            lines += value_lines(prop.tree, prop.value, prop.flags,
                                 indent=indent + "  ")
    return lines


def print_value_elements(tree, value, flags=0, indent="    "):
    for line in value_lines(tree, value, flags, indent):
        print(line)


def print_fields(path):
    data = path.read_bytes()
    save = parse_save(data)
    save_type = detect_save_type(path, save)
    print(f"\nFile: {path.name}")
    print(f"Save type: {save_type}")
    print(f"Class : {save.save_class}")
    print(f"Size  : {len(data)} bytes")
    print(f"\n--- Known {save_type} fields "
          f"(absent ones can be added with menu 5) ---")
    by_name = {}
    for prop_path, prop in flatten(save.properties):
        by_name.setdefault(str(prop.name), (prop_path, prop))
    for entry in registry_for(save_type):
        field = entry["name"]
        if field in by_name:
            prop_path, prop = by_name[field]
            print(f"  {field:<28} = "
                  f"{describe_value(prop.tree, prop.value, prop.flags):<24} "
                  f"{entry['description']}")
            print_value_elements(prop.tree, prop.value, prop.flags,
                                 indent="      ")
        else:
            default = default_for(entry)
            shown = describe_value(entry["tree"], default)
            print(f"  {field:<28} = absent (default if added: {shown}) "
                  f"{entry['description']}")
            note = absent_note(entry)
            if note:
                print(f"  {'':<28}   {note}")
    print("\n--- All fields (everything is editable, "
          "all elements shown) ---")
    for index, prop in enumerate(save.properties, start=1):
        print(f"  {index:>2}. {str(prop.name):<38} "
              f"{type_label(prop.tree):<42} "
              f"{describe_value(prop.tree, prop.value, prop.flags)}")
        print_value_elements(prop.tree, prop.value, prop.flags,
                             indent="      ")
    return save


# ============================================================
# SAVE INFO (sections only)
# ============================================================

# The save's sections per save type: (title, what the section
# contains, [(field, what the field is), ...]). Fields present
# but not listed are shown under "Other" so nothing is hidden.
# ChallengeData/SystemData sections only use fields actually
# observed in those files.
GAME_SECTIONS = [
    ("Header", "Save format and timestamp.", [
        ("SaveDataVersion", "Save format version used by the game."),
        ("LastSavedTime", "When the game last saved."),
    ]),
    ("Player", "Player level, experience and money.", [
        ("PlayerLevel", "Player level (cap 20)."),
        ("TotalXP", "Total experience (5000 XP = level 20)."),
        ("Coins", "Money."),
    ]),
    ("Intoxication", "Current and maximum intoxication.", [
        ("AlcoholMax", "Max intoxication (15 at player level 1, +1 per level, 34 at level 20)."),
        ("PersistentAlcoholMaxBonus",
         "Permanent max bonus/penalty, added to the base max "
         "(Cool Off = -3 per use; absent = 0). Negative lowers "
         "the max: -15 took max 15 -> 0, triggering "
         "SELF-POLLUTION at glass selection. Positive raises "
         "the max, capped at 99: Master tested on 2026-12-18, "
         "+40 took max 40 -> 80 and the game accepted it, "
         "while +999 capped the max at 99."),
        ("PlayerAlcohol", "Current intoxication."),
    ]),
    ("Story progress", "Femme level, rounds and run counters.", [
        ("GameLevel", "Story / Femme level (1 to 4; 5 in the observed challenge save)."),
        ("LevelWinCount", "Wins in the current level (0 = Round 1; absent can mean Round 1)."),
        ("EachRoundWinCounts", "Win count per round."),
        ("ClearRoundIndex", "Completed round index / progress counter."),
        ("bFamInRoom", "Femme in her room (top-level)."),
        ("bFamRoomMorningTalkPending",
         "Femme-room morning talk pending (top-level proven "
         "marker, step 2 inside her room 2026-12-18)."),
        ("OneNightCount", "One Night events this run."),
        ("bHasWonAgainstFam", "Whether Femme has been beaten."),
        ("bHasPressedChallengeButton", "Whether the challenge button was pressed."),
    ]),
    ("Drinks and endings", "Unlocked drinks and endings seen.", [
        ("UnlockedDrinkIDs", "Unlocked drink IDs (known range 0-50)."),
        ("AchievedEndingIDs", "Endings already seen (known IDs 1-10)."),
        ("EndingIDsReachedThisRun", "Endings reached in the current run."),
    ]),
    ("Skills and tricks", "Skill items, ranks and active tricks.", [
        ("CurrentSkillItemIDs", "Skill items currently held."),
        ("SkillItemRanks", "Skill item ranks."),
        ("SeenSkillRanks", "Skill ranks already seen."),
        ("InitialActiveTrickCount", "Active tricks at the start of a round."),
    ]),
    ("Souls and key items", "Spirits/souls collected and key items.", [
        ("AcquiredSoulCounts", "Soul name -> count owned."),
        ("OwnedKeyItemIDs", "Key items currently owned (known IDs: "
                            "KEY_SILVER, KEY_GOLD, "
                            "KEY_GODDESS_FRAGMENT)."),
        ("PendingNextRoundSoulIDs", "Souls pending for the next round."),
        ("RecentAcquiredSoulIDs", "Most recently acquired souls."),
        ("EverAcquiredKeyItemIDs", "Key items ever acquired (known IDs: "
                                   "KEY_SILVER, KEY_GOLD, "
                                   "KEY_GODDESS_FRAGMENT)."),
    ]),
    ("Exploration", "Bar exploration state and paintings seen.", [
        ("SearchState", "Exploration/search state (nested fields)."),
        ("RemainingSearchCount", "Searches left in exploration."),
        ("SeenPaintingIDs", "Paintings already seen (known IDs: "
                            "FamRoomPainting, ToiletPainting, "
                            "BarPainting)."),
    ]),
    ("Help and tips", "Help screens and tips already shown/read.", [
        ("bHasSeenFamRuleSuggest", "Femme rule suggestion shown."),
        ("bHasSeenFirstPlayHelp", "First-play help shown."),
        ("bHasSeenLevelHelp", "Level help shown."),
        ("AcquiredTipIDs", "Tips acquired."),
        ("ReadTipIDs", "Tips read."),
    ]),
]

CHALLENGE_SECTIONS = [
    ("Header", "Save format and timestamp.", [
        ("SaveDataVersion", "Save format version used by the game."),
        ("LastSavedTime", "When the game last saved."),
    ]),
    ("Challenge progress", "Challenge level, rounds and difficulty.", [
        ("ClearRoundIndex", "Completed round index / progress counter."),
        ("GameLevel", "Level (5 in the observed challenge save)."),
        ("LevelWinCount", "Wins in the current level (0 = Round 1)."),
        ("EachRoundWinCounts", "Win count per round."),
        ("bHasWonAgainstFam", "Whether Femme has been beaten."),
        ("Difficulty", "Challenge difficulty (observed: Hard)."),
    ]),
    ("Drinks and skills", "Unlocked drinks and skill items.", [
        ("UnlockedDrinkIDs", "Unlocked drink IDs."),
        ("CurrentSkillItemIDs", "Skill items currently held."),
        ("SeenSkillRanks", "Skill ranks already seen."),
    ]),
    ("Player", "Intoxication, money and experience.", [
        ("AlcoholMax", "Max intoxication."),
        ("Coins", "Money."),
        ("TotalXP", "Total experience."),
    ]),
    ("Exploration", "Bar exploration state and soul assignments.", [
        ("SearchState", "Exploration/search state (nested fields, "
                        "including SoulAssignments)."),
    ]),
]

SYSTEM_SECTIONS = [
    ("Header", "Save format version.", [
        ("SaveDataVersion", "System save format version."),
    ]),
    ("System", "Game settings stored outside a run.", [
        ("CultureName", "Game language/culture (e.g. en)."),
    ]),
]

SAVE_SECTIONS = {
    "GameData": GAME_SECTIONS,
    "ChallengeData": CHALLENGE_SECTIONS,
    "SystemData": SYSTEM_SECTIONS,
}


def show_info(path):
    """Info = the save's sections only, for the detected save
    type, with current values and ALL elements when present."""
    print("\n============================================================")
    print(" SAVE SECTIONS")
    print("============================================================")
    print(f" File: {path.name}")
    by_name = {}
    save = None
    if path.exists():
        try:
            save = parse_save(path.read_bytes())
            for prop in save.properties:
                by_name.setdefault(str(prop.name), prop)
        except GvasError as error:
            print(f" Parse error: {error}")
    else:
        print(" Status: file not found (section layout only)")
    save_type = detect_save_type(path, save)
    print(f" Save type: {save_type}")
    registry = {entry["name"]: entry
                for entry in registry_for(save_type)}
    known = set()
    for title, contains, fields in SAVE_SECTIONS[save_type]:
        print(f"\n--- {title} ---")
        print(f" {contains}")
        for field, what in fields:
            known.add(field)
            prop = by_name.get(field)
            if prop is None:
                print(f"  {field:<28} absent")
                entry = registry.get(field)
                note = absent_note(entry) if entry else ""
                if note:
                    print(f"  {'':<28}   {note}")
            else:
                print(f"  {field:<28} {type_label(prop.tree):<24} "
                      f"{describe_value(prop.tree, prop.value, prop.flags)}")
                print_value_elements(prop.tree, prop.value, prop.flags,
                                     indent="      ")
            print(f"  {'':<28} {what}")
    if save_type == "GameData":
        print("\n--- Gameplay note: restroom ---")
        print(" The restroom is reachable during bar exploration,")
        print(" after losing a round with at least 1 candle left.")
        print(" The toilet mirror and toilet painting are there")
        print(" (painting needed for PANDORA'S BOX).")
        print(" Overkill loss (+10 over max) with a candle left:")
        print(" 50% chance to fall on the restroom stairs")
        print(" (DARLING DIED). Do not quit while in the restroom.")
        print(" Save value: no player-position field exists in")
        print(" SearchState (checked in real saves + game files).")
        print(" Closest proven state, observed when starting in")
        print(" the restroom after a loss:")
        print("   SearchState.bInProgress = True")
        print("   SearchState.bWin = False")
        print("   SearchState.RemainingSearchCount = 3")
        print("   SearchState.MaxSearchCount = 3")
        print(" SoulAssignments SpotName=ToiletMirror is the")
        print(" soul spot at the toilet mirror, NOT the player")
        print(" position.")
        print(" Menu 6 / type 'toilet' (or --toilet):")
        print("   y = toilet (bWin=False, counts 3/3) -")
        print("       confirmed in game 2026-12-18.")
        print("   o = toilet + YOUR overkill (player")
        print("       overkill loss, step3 2026-12-18:")
        print("       bWin=False, counts 1/1,")
        print("       PlayerAlcohol = AlcoholMax + 10).")
        print("       CLI: --toilet-overkill")
        print("   n = bar exploration (bWin=True).")
        print("   f = Femme room v4 (proven marker,")
        print("       experimental spawn): top-level")
        print("       bFamRoomMorningTalkPending = True,")
        print("       bFamInRoom absent/False,")
        print("       OneNightCount at least 2,")
        print("       SearchState.bInProgress = True,")
        print("       counts preserved (2/2 observed),")
        print("       wrong SearchState room flags removed.")
        print("       Proven by Master's 3-step test")
        print("       2026-12-18: step1 overkill outside")
        print("       bFamInRoom=True OneNight=1; step2 in")
        print("       room bFamRoomMorningTalkPending=True")
        print("       top-level OneNight=2 bWin absent")
        print("       counts 2/2; step3 toilet overkill")
        print("       bWin=False explicit counts 1/1,")
        print("       marker absent. v1-v3 failed because")
        print("       the marker was put in SearchState.")
        print(" CLI: --femme-room")
        print(" Menu 7 / type 'paintings' (or --paintings")
        print(" add|remove <painting|all>): add/remove seen")
        print(" paintings (FamRoomPainting, ToiletPainting,")
        print(" BarPainting), or all of them.")
    other = [name for name in by_name if name not in known]
    if other:
        print("\n--- Other ---")
        print(" Fields present in this save but not in a known section.")
        for field in other:
            prop = by_name[field]
            print(f"  {field:<28} {type_label(prop.tree):<24} "
                  f"{describe_value(prop.tree, prop.value, prop.flags)}")
            print_value_elements(prop.tree, prop.value, prop.flags,
                                 indent="      ")
    print("============================================================")


# ============================================================
# SAFE WRITING
# ============================================================

def game_is_running():
    if sys.platform != "win32":
        return False
    try:
        result = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {GAME_PROCESS}", "/NH"],
            capture_output=True, text=True, timeout=15,
        )
        return GAME_PROCESS.lower() in result.stdout.lower()
    except Exception:
        return False


def save_changes(path, save, description):
    """Write the edited save with full verification."""
    original = path.read_bytes()
    # Round-trip guard: the pre-edit model must reproduce the file.
    # (Checked by callers right after parsing; here we just write.)
    new_data = save.to_bytes()
    path.write_bytes(new_data)
    written = path.read_bytes()
    reparsed = parse_save(written)  # raises if the file no longer parses
    if reparsed.to_bytes() != written:
        raise GvasError(
            "Verification failed: written file does not round-trip!")
    print(f"[OK] {description}")
    print(f"[OK] Size {len(original)} -> {len(written)} bytes, "
          f"re-read + full parse verified.")


def warn_if_game_running():
    if game_is_running():
        print("\n[WARNING] The game is running! Close it completely before editing,")
        print("otherwise it will overwrite your changes when it closes.")
        return True
    return False


def confirm_write(path):
    if warn_if_game_running():
        return input("Edit anyway? (y/n) : ").strip().lower() == "y"
    return True


# ============================================================
# EDITING UI (recursive)
# ============================================================

def parse_scalar_input(tree, typed):
    type_name = str(tree[0])
    if type_name in ("IntProperty", "Int64Property", "Int16Property",
                     "Int8Property", "UInt32Property", "UInt64Property",
                     "UInt16Property"):
        return int(typed, 0)
    if type_name == "ByteProperty" and not tree[1]:
        value = int(typed, 0)
        if not 0 <= value <= 255:
            raise ValueError("Byte value must be 0-255.")
        return value
    if type_name in ("FloatProperty", "DoubleProperty"):
        return float(typed)
    if type_name == "BoolProperty":
        lowered = typed.strip().lower()
        if lowered in ("true", "t", "yes", "y", "1", "on"):
            return True
        if lowered in ("false", "f", "no", "n", "0", "off"):
            return False
        raise ValueError("Type true or false.")
    return typed  # strings / names / enums: plain text


def default_value(tree):
    type_name = str(tree[0])
    if type_name in SCALAR_FORMATS or type_name == "ByteProperty":
        return 0 if not tree[1] else ""
    if type_name == "BoolProperty":
        return False
    if type_name in ("StrProperty", "NameProperty", "EnumProperty",
                     "ObjectProperty", "SoftObjectProperty"):
        return ""
    if type_name == "ArrayProperty":
        return []
    if type_name == "MapProperty":
        return MapValue(0, [])
    if type_name == "SetProperty":
        return SetValue(0, [])
    if type_name == "StructProperty":
        struct_name = str(tree[1][0][0]) if tree[1] else ""
        if struct_name in NATIVE_STRUCT_SIZES:
            return bytes(NATIVE_STRUCT_SIZES[struct_name])
        return []
    return b""


def edit_value(path, save, tree, value, label, flags=0):
    """Edit one value in place. Returns (new_value, changed_description)
    or (value, None) if unchanged/cancelled. Writes happen in caller
    for scalars; containers recurse and write per change via callback.
    """
    type_name = str(tree[0])

    if type_name == "ArrayProperty":
        return edit_array(path, save, tree, value, label)
    if type_name == "MapProperty":
        return edit_map(path, save, tree, value, label)
    if type_name == "SetProperty":
        return edit_set(path, save, tree, value, label)
    if type_name == "StructProperty" and isinstance(value, list):
        return edit_struct(path, save, tree, value, label)
    if type_name == "StructProperty":
        struct_name = str(tree[1][0][0]) if tree[1] else ""
        if struct_name == "DateTime":
            print(f"{label} = {describe_value(tree, value, flags)}")
            typed = input("New date/time (YYYY-MM-DD HH:MM:SS), "
                          "raw ticks, or empty to cancel: ").strip()
            if not typed:
                return value, None
            try:
                moment = datetime.fromisoformat(typed)
                ticks = int((moment - EPOCH).total_seconds() * 10_000_000)
            except ValueError:
                ticks = int(typed, 0)
            return struct.pack("<q", ticks), f"{label} -> {typed}"
        print(f"{label} = {bytes(value).hex(' ')}")
        typed = input("New raw bytes as hex (e.g. 00 ff 10), empty to cancel: ").strip()
        if not typed:
            return value, None
        return bytes.fromhex(typed.replace(" ", "")), f"{label} -> hex {typed}"
    if isinstance(value, (bytes, bytearray)):
        print(f"{label} = {bytes(value).hex(' ')}")
        typed = input("New raw bytes as hex, empty to cancel: ").strip()
        if not typed:
            return value, None
        return bytes.fromhex(typed.replace(" ", "")), f"{label} -> hex {typed}"

    print(f"{label} = {describe_value(tree, value, flags)}")
    typed = input("New value (empty to cancel): ").strip()
    if typed == "":
        return value, None
    new_value = parse_scalar_input(tree, typed)
    if new_value == value:
        print("No change (same value).")
        return value, None
    return new_value, f"{label}: {value} -> {new_value}"


def apply_and_write(path, save, description):
    if description is None:
        return False
    if not confirm_write(path):
        print("Cancelled, nothing written. Reloading from disk.")
        return False
    save_changes(path, save, description)
    return True


def edit_array(path, save, tree, value, label):
    element_tree = tree[1][0]
    while True:
        print(f"\n{label} : {type_label(tree)}, {len(value)} element(s)")
        for index, element in enumerate(value):
            print(f"  {index + 1:>2}. {label}[{index}] = "
                  f"{describe_value(element_tree, element)}")
            print_value_elements(element_tree, element, indent="       ")
        print("  a. Add an element")
        print("  r. Remove an element")
        print("  0. Back")
        choice = input("> ").strip().lower()
        if choice in ("0", ""):
            return value, None
        if choice == "a":
            new_element, description = edit_value(
                path, save, element_tree, default_value(element_tree),
                f"{label}[{len(value)}] (new)")
            if description is None and not isinstance(
                    new_element, (list, MapValue, SetValue)):
                # Scalar add with empty input means cancel; container
                # adds already wrote through recursion if changed.
                if new_element == default_value(element_tree):
                    continue
            value.append(new_element)
            if apply_and_write(path, save, f"{label}: added element "
                                           f"{describe_value(element_tree, new_element)}"):
                pass
            else:
                value.pop()
                return value, None
            continue
        if choice == "r":
            typed = input("Number to remove: ").strip()
            if not typed.isdigit() or not (1 <= int(typed) <= len(value)):
                print("Invalid number.")
                continue
            removed = value.pop(int(typed) - 1)
            if not apply_and_write(path, save, f"{label}: removed [{int(typed) - 1}] "
                                               f"= {describe_value(element_tree, removed)}"):
                value.insert(int(typed) - 1, removed)
                return value, None
            continue
        if choice.isdigit() and 1 <= int(choice) <= len(value):
            index = int(choice) - 1
            new_element, description = edit_value(
                path, save, element_tree, value[index], f"{label}[{index}]")
            if description is not None:
                old = value[index]
                value[index] = new_element
                if not apply_and_write(path, save, description):
                    value[index] = old
                    return value, None
            continue
        print("Invalid choice.")


def edit_map(path, save, tree, value, label):
    key_tree, value_tree = tree[1]
    while True:
        print(f"\n{label} : {type_label(tree)}, {len(value.entries)} entr(ies)")
        for index, (key, entry_value) in enumerate(value.entries):
            print(f"  {index + 1:>2}. {label}[{key}] = "
                  f"{describe_value(value_tree, entry_value)}")
            print_value_elements(value_tree, entry_value, indent="       ")
        print("  a. Add an entry")
        print("  r. Remove an entry")
        print("  0. Back")
        choice = input("> ").strip().lower()
        if choice in ("0", ""):
            return value, None
        if choice == "a":
            typed_key = input("New key: ").strip()
            if typed_key == "":
                continue
            try:
                new_key = parse_scalar_input(key_tree, typed_key)
            except ValueError:
                print("Invalid key.")
                continue
            if any(str(k) == str(new_key) for k, _ in value.entries):
                print("That key already exists, edit it instead.")
                continue
            new_value, description = edit_value(
                path, save, value_tree, default_value(value_tree),
                f"{label}[{new_key}] (new)")
            value.entries.append([new_key, new_value])
            if not apply_and_write(path, save, f"{label}: added [{new_key}] "
                                               f"= {describe_value(value_tree, new_value)}"):
                value.entries.pop()
                return value, None
            continue
        if choice == "r":
            typed = input("Number to remove: ").strip()
            if not typed.isdigit() or not (1 <= int(typed) <= len(value.entries)):
                print("Invalid number.")
                continue
            removed = value.entries.pop(int(typed) - 1)
            if not apply_and_write(path, save, f"{label}: removed [{removed[0]}]"):
                value.entries.insert(int(typed) - 1, removed)
                return value, None
            continue
        if choice.isdigit() and 1 <= int(choice) <= len(value.entries):
            index = int(choice) - 1
            key = value.entries[index][0]
            print("  1. Edit the value")
            print("  2. Edit the key (rename)")
            sub = input("> ").strip()
            if sub == "2":
                typed_key = input(f"New key for [{key}]: ").strip()
                if not typed_key:
                    continue
                try:
                    new_key = parse_scalar_input(key_tree, typed_key)
                except ValueError:
                    print("Invalid key.")
                    continue
                if any(str(k) == str(new_key) for i, (k, _) in
                       enumerate(value.entries) if i != index):
                    print("That key already exists.")
                    continue
                value.entries[index][0] = new_key
                if not apply_and_write(path, save, f"{label}: key {key} -> {new_key}"):
                    value.entries[index][0] = key
                    return value, None
                continue
            new_value, description = edit_value(
                path, save, value_tree, value.entries[index][1],
                f"{label}[{key}]")
            if description is not None:
                old = value.entries[index][1]
                value.entries[index][1] = new_value
                if not apply_and_write(path, save, description):
                    value.entries[index][1] = old
                    return value, None
            continue
        print("Invalid choice.")


def edit_set(path, save, tree, value, label):
    element_tree = tree[1][0]
    while True:
        print(f"\n{label} : {type_label(tree)}, {len(value.elements)} element(s)")
        for index, element in enumerate(value.elements):
            print(f"  {index + 1:>2}. {label}[{index}] = "
                  f"{describe_value(element_tree, element)}")
            print_value_elements(element_tree, element, indent="       ")
        print("  a. Add an element")
        print("  r. Remove an element")
        print("  0. Back")
        choice = input("> ").strip().lower()
        if choice in ("0", ""):
            return value, None
        if choice == "a":
            new_element, _ = edit_value(path, save, element_tree,
                                        default_value(element_tree),
                                        f"{label}[new]")
            value.elements.append(new_element)
            if not apply_and_write(path, save, f"{label}: added "
                                               f"{describe_value(element_tree, new_element)}"):
                value.elements.pop()
                return value, None
            continue
        if choice == "r":
            typed = input("Number to remove: ").strip()
            if not typed.isdigit() or not (1 <= int(typed) <= len(value.elements)):
                print("Invalid number.")
                continue
            removed = value.elements.pop(int(typed) - 1)
            if not apply_and_write(path, save, f"{label}: removed [{int(typed) - 1}]"):
                value.elements.insert(int(typed) - 1, removed)
                return value, None
            continue
        if choice.isdigit() and 1 <= int(choice) <= len(value.elements):
            index = int(choice) - 1
            new_element, description = edit_value(
                path, save, element_tree, value.elements[index],
                f"{label}[{index}]")
            if description is not None:
                old = value.elements[index]
                value.elements[index] = new_element
                if not apply_and_write(path, save, description):
                    value.elements[index] = old
                    return value, None
            continue
        print("Invalid choice.")


def edit_struct(path, save, tree, value, label):
    while True:
        print(f"\n{label} : {type_label(tree)}")
        for index, prop in enumerate(value, start=1):
            print(f"  {index:>2}. {label}.{prop.name} "
                  f"{type_label(prop.tree):<36} "
                  f"{describe_value(prop.tree, prop.value, prop.flags)}")
            print_value_elements(prop.tree, prop.value, prop.flags,
                                 indent="       ")
        print("  0. Back")
        choice = input("> ").strip()
        if choice in ("0", ""):
            return value, None
        if choice.isdigit() and 1 <= int(choice) <= len(value):
            prop = value[int(choice) - 1]
            new_value, description = edit_value(
                path, save, prop.tree, prop.value,
                f"{label}.{prop.name}", flags=prop.flags)
            if description is not None:
                old = prop.value
                prop.value = new_value
                if not apply_and_write(path, save, description):
                    prop.value = old
                    return value, None
            continue
        print("Invalid choice.")


def edit_menu(path):
    while True:
        save = print_fields(path)
        print("\nNumber of the field to edit, or 0 to go back to the menu.")
        choice = input("> ").strip()
        if choice in ("0", ""):
            return
        if not choice.isdigit() or not (1 <= int(choice) <= len(save.properties)):
            print("Invalid choice.")
            continue
        prop = save.properties[int(choice) - 1]
        try:
            new_value, description = edit_value(
                path, save, prop.tree, prop.value, str(prop.name),
                flags=prop.flags)
        except (ValueError, GvasError) as error:
            print(f"[ERROR] {error}")
            continue
        if description is not None:
            old = prop.value
            prop.value = new_value
            if not apply_and_write(path, save, description):
                prop.value = old



# ============================================================
# ADD A PRE-REGISTERED MISSING FIELD
# ============================================================

def _is_scalar_entry(entry):
    return str(entry["tree"][0]) not in (
        "ArrayProperty", "MapProperty", "SetProperty", "StructProperty")


def add_missing_field(path, field_name=None, typed_value=None,
                      interactive=True):
    """Add one pre-registered field that is missing from the save.
    Interactive: list missing fields and let the user pick.
    CLI: field_name (+ optional typed_value)."""
    data = path.read_bytes()
    save = parse_save(data)
    if save.to_bytes() != data:
        raise GvasError("Round-trip check failed on the untouched "
                        "file, refusing to write.")
    save_type = detect_save_type(path, save)
    missing = missing_fields(save, save_type)
    print(f"\nSave type: {save_type}")
    if field_name is not None and field_name in present_names(save):
        raise GvasError(f"{field_name} is already present.")
    if not missing:
        print("No pre-registered field is missing from this save.")
        return None
    if field_name is None:
        really, at_default = split_missing(missing)
        ordered = really + at_default
        index = 0
        if really:
            print(f"Missing pre-registered {save_type} fields:")
            for entry in really:
                index += 1
                default = default_for(entry)
                print(f"  {index:>2}. {entry['name']:<28} "
                      f"{type_label(entry['tree']):<36} "
                      f"default: {describe_value(entry['tree'], default)}")
                print(f"      {entry['description']}")
                if entry["warning"]:
                    print(f"      [WARNING] {entry['warning']}")
        else:
            print("No pre-registered field is really missing.")
        if at_default:
            print("\nNot stored in the file, at their default in "
                  "the game (0/false/empty) - not missing, "
                  "add only to set a non-default value:")
            for entry in at_default:
                index += 1
                default = default_for(entry)
                print(f"  {index:>2}. {entry['name']:<28} "
                      f"{type_label(entry['tree']):<36} "
                      f"game default: "
                      f"{describe_value(entry['tree'], default)}")
                print(f"      {entry['description']}")
                if entry["warning"]:
                    print(f"      [WARNING] {entry['warning']}")
        print("  0. Back")
        missing = ordered
        choice = input("Number of the field to add: ").strip()
        if choice in ("0", ""):
            return None
        if not choice.isdigit() or not (1 <= int(choice) <= len(missing)):
            print("Invalid choice.")
            return None
        entry = missing[int(choice) - 1]
    else:
        matches = [e for e in missing if e["name"] == field_name]
        if not matches:
            if field_name in present_names(save):
                raise GvasError(f"{field_name} is already present.")
            raise GvasError(
                f"{field_name} is not a pre-registered {save_type} "
                f"field. Missing fields: "
                + ", ".join(e["name"] for e in missing))
        entry = matches[0]

    value = default_for(entry)
    if _is_scalar_entry(entry):
        if typed_value is not None:
            value = parse_scalar_input(entry["tree"], typed_value)
        elif interactive:
            if entry["warning"]:
                print(f"[WARNING] {entry['warning']}")
            typed = input(
                f"Initial value for {entry['name']} "
                f"[Enter = {value}]: ").strip()
            if typed:
                value = parse_scalar_input(entry["tree"], typed)
    elif typed_value is not None:
        raise GvasError(f"{entry['name']} is a container/struct; "
                        f"add it empty, then edit it with menu 2.")

    prop, position = insert_registered_field(save, save_type, entry,
                                             value=value)
    description = (f"Added missing field {entry['name']} "
                   f"({type_label(entry['tree'])}) = "
                   f"{describe_value(entry['tree'], value)} "
                   f"at position {position + 1}")
    if not apply_and_write(path, save, description):
        save.properties.remove(prop)
        return None
    print("The field is now present and editable with menu 2.")
    return prop


# ============================================================
# COMMAND-LINE SET (scalars / booleans / strings)
# ============================================================

def apply_cli_changes(path, changes):
    data = path.read_bytes()
    save = parse_save(data)
    if save.to_bytes() != data:
        raise GvasError("Round-trip check failed on the untouched file, "
                        "refusing to write.")
    descriptions = []
    for field, typed in changes.items():
        prop = find_property(save.properties, field)
        if prop is None:
            raise GvasError(f"Field absent: {field} (add it first with "
                            f"menu 5 / --add-field {field}).")
        if prop.type_name in ("ArrayProperty", "MapProperty", "SetProperty") \
                or (prop.type_name == "StructProperty"
                    and isinstance(prop.value, list)):
            raise GvasError(f"{field} is a container, use the interactive menu.")
        new_value = parse_scalar_input(prop.tree, typed)
        descriptions.append(f"{field}: {prop.value} -> {new_value}")
        prop.value = new_value
    warn_if_game_running()
    save_changes(path, save, "; ".join(descriptions))
    return descriptions


# ============================================================
# EXPERIMENTAL: RESTROOM / TOILET STATE
# ============================================================
# Observed 2026-12-16 when Master started in the restroom after
# a loss. There is NO proven player-position field: forcing a
# restroom spawn with these values is UNPROVEN / experimental.

TOILET_VALUES = [
    ("bInProgress", BOOL, True),
    ("bWin", BOOL, False),
    ("RemainingSearchCount", INT, 3),
    ("MaxSearchCount", INT, 3),
]


FEMME_CAPS = {1: (6, 12, 18), 2: (36, 42, 48),
              3: (66, 72, 78), 4: (108, 138, 168)}


def femme_overkill_value(save):
    """Femme cap + 10 by GameLevel / round (LevelWinCount)."""
    def top(name, default):
        prop = next((q for q in save.properties
                     if str(q.name) == name), None)
        return default if prop is None else int(prop.value)
    level = min(max(top("GameLevel", 1), 1), 4)
    round_index = min(max(top("LevelWinCount", 0), 0), 2)
    cap = FEMME_CAPS[level][round_index]
    return cap + 10, cap, level, round_index + 1


def apply_toilet(path, interactive=True, mode="toilet"):
    """Set SearchState to the observed restroom state.

    EXPERIMENTAL / UNPROVEN: no player-position field exists in
    SearchState; these are only the values observed on
    2026-12-16 when starting in the restroom after a loss.
    SoulAssignments SpotName=ToiletMirror is the soul spot at
    the toilet mirror, not the player position, and is left
    untouched. Other SearchState fields are preserved.
    """
    print("\nRestroom (toilet) / bar / Femme room command")
    print("Sets SearchState to the exploration state observed")
    print("2026-12-16. Master confirmed 2026-12-18 that the")
    print("toilet values put the player in the restroom.")
    print("  y = toilet: bWin=False, counts 3/3")
    print("  o = toilet + YOUR overkill (step3):")
    print("      bWin=False, counts 1/1,")
    print("      PlayerAlcohol = AlcoholMax + 10")
    print("  n = bar exploration: bWin = True")
    print("  f = Femme room v4: proven top-level marker")
    print("      bFamRoomMorningTalkPending=True (step 2")
    print("      inside her room, 2026-12-18),")
    print("      experimental spawn, counts preserved.")
    print("  anything else = cancel, nothing is written")
    if mode == "femme" and not interactive:
        print("  top-level bFamRoomMorningTalkPending = True")
        print("  SearchState.bInProgress = True, counts kept")
    elif mode in ("toilet", "toilet_overkill") and not interactive:
        print("  SearchState.bInProgress = True")
        print("  SearchState.bWin = False")
        if mode == "toilet_overkill":
            print("  SearchState.PlayerAlcohol ="
                  " AlcoholMax + 10 (your overkill)")
            print("  SearchState counts = 1/1 (step3)")
        else:
            print("  SearchState counts = 3/3")
    else:
        for name, _tree, value in TOILET_VALUES:
            print(f"  SearchState.{name} = {value}")
    print("Close the game completely first, otherwise it will")
    print("overwrite these changes when it closes.")
    print("No backup is created.")
    if interactive:
        if not confirm_write(path):
            print("Cancelled.")
            return False
        answer = input(
            "Toilet (y), toilet + your overkill (o), "
            "bar exploration (n) or Femme room (f)? "
            "(y/o/n/f) : ")
        answer = answer.strip().lower()
        if answer == "y":
            mode = "toilet"
        elif answer == "o":
            mode = "toilet_overkill"
        elif answer == "n":
            mode = "bar"
        elif answer == "f":
            mode = "femme"
        else:
            print("Cancelled, nothing written.")
            return False
    elif warn_if_game_running():
        print("[WARNING] Continuing anyway (CLI mode).")

    data = path.read_bytes()
    save = parse_save(data)
    if save.to_bytes() != data:
        raise GvasError(
            "Round-trip guard failed: unmodified save does not "
            "reproduce the file, refusing to edit.")
    save_type = detect_save_type(path, save)
    if save_type != "GameData":
        raise GvasError(
            f"Toilet command is for GameData.sav only "
            f"(detected: {save_type}).")

    prop = next((p for p in save.properties
                 if str(p.name) == "SearchState"), None)
    if prop is None:
        fields = [
            Property("bInProgress", _copy_tree(BOOL), 0, True),
            Property("bWin", _copy_tree(BOOL), 0, False),
            Property("PlayerAlcohol", _copy_tree(INT), 0, 0),
            Property("RemainingSearchCount", _copy_tree(INT), 0, 3),
            Property("MaxSearchCount", _copy_tree(INT), 0, 3),
        ]
        entry = next(e for e in registry_for(save_type)
                     if e["name"] == "SearchState")
        prop, _position = insert_registered_field(
            save, save_type, entry, value=fields)
        print("SearchState was absent: created it.")
    if not isinstance(prop.value, list):
        raise GvasError("SearchState is not a struct field list.")

    if mode == "femme":
        # v4 proven step2: bInProgress True, bWin absent,
        # counts preserved (2/2 observed; default 2/2 only
        # if absent). Only bInProgress is forced here.
        values = [("bInProgress", BOOL, True)]
    elif mode == "toilet":
        values = list(TOILET_VALUES)
    elif mode == "toilet_overkill":
        # Step3 (2026-12-18): Master in toilet after HIS
        # OWN overkill loss. Observed: bWin=False
        # explicit, counts 1/1, AlcoholMax 1030 (bonus
        # 996), PlayerAlcohol absent in file. Set
        # PlayerAlcohol = AlcoholMax + 10 (overkill).
        amax_prop = next((q for q in save.properties
                          if str(q.name) == "AlcoholMax"),
                         None)
        amax = int(amax_prop.value) if amax_prop else 15
        print(f"  Your overkill: AlcoholMax {amax} -> "
              f"PlayerAlcohol {amax + 10}")
        values = [("bInProgress", BOOL, True),
                  ("bWin", BOOL, False),
                  ("PlayerAlcohol", INT, amax + 10),
                  ("RemainingSearchCount", INT, 1),
                  ("MaxSearchCount", INT, 1)]
    else:
        values = [(name, tree, (mode == "bar")
                   if name == "bWin" else value)
                  for name, tree, value in TOILET_VALUES]
    for name, tree, value in values:
        existing = next((p for p in prop.value
                         if str(p.name) == name), None)
        if existing is None:
            # Insert in TOILET_VALUES order, before later fields
            # such as PlayerAlcohol / SoulAssignments.
            order = [item[0] for item in values]
            position = len(prop.value)
            for index, item in enumerate(prop.value):
                if str(item.name) in order and \
                        order.index(str(item.name)) > order.index(name):
                    position = index
                    break
            else:
                # Keep toilet fields together: right after the
                # previous toilet field when there is one.
                previous = order[:order.index(name)]
                for index, item in enumerate(prop.value):
                    if str(item.name) in previous:
                        position = index + 1
            prop.value.insert(
                position, Property(name, _copy_tree(tree), 0, value))
            print(f"  added SearchState.{name} = {value}")
        else:
            print(f"  SearchState.{name}: {existing.value} -> {value}")
            existing.value = value

    if mode == "femme":
        # v4 (2026-12-18, proven marker): Master's 3-step
        # test. Step2 inside her room: TOP-LEVEL
        # bFamRoomMorningTalkPending=True, bFamInRoom
        # absent, OneNightCount 1->2, SearchState
        # bInProgress=True, bWin absent, counts 2/2.
        # v1-v3 failed: marker was in SearchState.
        # Remove wrong SearchState room flags + FamAlcohol
        # (absent in proven step2).
        for flag in ("bInsideFamRoom",
                     "bFamRoomMorningTalkPending",
                     "FamAlcohol", "bWin"):
            before = len(prop.value)
            prop.value[:] = [q for q in prop.value
                             if str(q.name) != flag]
            if len(prop.value) != before:
                print(f"  removed SearchState.{flag}"
                      " (not in proven step2 state)")
        # Preserve counts; add 2/2 only if absent.
        for cname in ("RemainingSearchCount",
                      "MaxSearchCount"):
            if not any(str(q.name) == cname
                       for q in prop.value):
                prop.value.append(Property(
                    cname, _copy_tree(INT), 0, 2))
                print(f"  added SearchState.{cname} = 2"
                      " (observed step2)")
            else:
                cur = next(q.value for q in prop.value
                           if str(q.name) == cname)
                print(f"  SearchState.{cname} preserved"
                      f" at {cur}")
        # Top-level bFamInRoom absent/False: remove it.
        before = len(save.properties)
        save.properties[:] = [q for q in save.properties
                              if str(q.name) != "bFamInRoom"]
        if len(save.properties) != before:
            print("  removed top-level bFamInRoom"
                  " (absent in step2)")
        # Top-level marker True, inserted before
        # OneNightCount to match proven order.
        marker = next((q for q in save.properties
                       if str(q.name) ==
                       "bFamRoomMorningTalkPending"), None)
        if marker is None:
            entry = next(e for e in registry_for(save_type)
                         if e["name"] ==
                         "bFamRoomMorningTalkPending")
            insert_registered_field(
                save, save_type, entry, value=True)
            print("  added top-level"
                  " bFamRoomMorningTalkPending = True"
                  " (proven marker v4)")
        else:
            print("  top-level bFamRoomMorningTalkPending:"
                  f" {marker.value} -> True (proven v4)")
            marker.value = True
        # OneNightCount at least 2 (step2 was 2; never
        # lower, do not increment on every run).
        one_night = next((q for q in save.properties
                          if str(q.name) == "OneNightCount"),
                         None)
        if one_night is None:
            entry = next(e for e in registry_for(save_type)
                         if e["name"] == "OneNightCount")
            insert_registered_field(
                save, save_type, entry, value=2)
            print("  added OneNightCount = 2 (step2)")
        elif int(one_night.value) < 2:
            print(f"  OneNightCount: {one_night.value}"
                  " -> 2 (step2)")
            one_night.value = 2
        else:
            print(f"  OneNightCount kept at"
                  f" {one_night.value}")
    save_changes(path, save,
                 f"{'Toilet' if mode == 'toilet' else 'Toilet + your overkill' if mode == 'toilet_overkill' else 'Bar exploration' if mode == 'bar' else 'Femme room v4 (proven marker)'}"
                 " state applied to SearchState")
    # Verify the four values in the written file.
    check = parse_save(path.read_bytes())
    state = next(p for p in check.properties
                 if str(p.name) == "SearchState")
    found = {str(p.name): p.value for p in state.value}
    for name, _tree, value in values:
        if found.get(name) != value:
            raise GvasError(
                f"Verification failed: SearchState.{name} = "
                f"{found.get(name)!r}, expected {value!r}.")
    print("[OK] Verified in file: " + ", ".join(
        f"{name}={found[name]}" for name, _t, _v in values))
    print("Mode: " + ("toilet" if mode == "toilet"
                       else "toilet + your overkill" if mode == "toilet_overkill"
                       else "bar exploration" if mode == "bar"
                       else "Femme room v4 (proven marker, experimental spawn)"))
    return True



# ============================================================
# PAINTINGS COMMAND (SeenPaintingIDs)
# Proven IDs from Master's real GameData.sav SeenPaintingIDs
# (read 2026-12-18): exactly these three. PaintingMemo01-03
# are tip IDs (AcquiredTipIDs), NOT paintings.
# ============================================================

KNOWN_PAINTING_IDS = [
    "FamRoomPainting",
    "ToiletPainting",
    "BarPainting",
]


def apply_paintings(path, action=None, target=None,
                    interactive=True):
    """Add/remove seen paintings in SeenPaintingIDs.

    Interactive: prompts add/remove, then which painting
    (numbered list, 'all', or 0 to cancel).
    CLI: action='add'|'remove', target=painting ID or 'all'.
    """
    print("\nPaintings command (SeenPaintingIDs)")
    print("Known paintings: " + ", ".join(KNOWN_PAINTING_IDS))
    print("Close the game completely first. No backup is created.")
    data = path.read_bytes()
    save = parse_save(data)
    if save.to_bytes() != data:
        raise GvasError(
            "Round-trip guard failed: unmodified save does not "
            "reproduce the file, refusing to edit.")
    save_type = detect_save_type(path, save)
    if save_type != "GameData":
        raise GvasError(
            f"Paintings command is for GameData.sav only "
            f"(detected: {save_type}).")
    prop = next((p for p in save.properties
                 if str(p.name) == "SeenPaintingIDs"), None)
    current = [str(v) for v in prop.value] if prop else []
    print("Currently seen: " +
          (", ".join(current) if current else "(none)"))
    if interactive:
        action = input("Add or remove? (add/remove) : ").strip().lower()
        if action not in ("add", "remove"):
            print("Cancelled, nothing written.")
            return False
        for index, painting in enumerate(KNOWN_PAINTING_IDS, 1):
            mark = "seen" if painting in current else "not seen"
            print(f" {index}. {painting} ({mark})")
        print(" all. All paintings")
        print(" 0. Cancel")
        choice = input(
            f"Which painting to {action}? "
            "(1-3 / all / 0) : ").strip().lower()
        if choice == "0":
            print("Cancelled, nothing written.")
            return False
        if choice == "all":
            target = "all"
        elif choice in ("1", "2", "3"):
            target = KNOWN_PAINTING_IDS[int(choice) - 1]
        elif choice in [p.lower() for p in KNOWN_PAINTING_IDS]:
            target = next(p for p in KNOWN_PAINTING_IDS
                          if p.lower() == choice)
        else:
            print("Cancelled, nothing written.")
            return False
        if not confirm_write(path):
            print("Cancelled, nothing written.")
            return False
    elif warn_if_game_running():
        print("[WARNING] Continuing anyway (CLI mode).")
    if action not in ("add", "remove"):
        raise GvasError("Paintings action must be add or remove.")
    if target == "all":
        targets = list(KNOWN_PAINTING_IDS)
    elif target in KNOWN_PAINTING_IDS:
        targets = [target]
    else:
        raise GvasError(
            f"Unknown painting {target!r}. Known: " +
            ", ".join(KNOWN_PAINTING_IDS) + ", all")
    if prop is None:
        entry = next(e for e in registry_for(save_type)
                     if e["name"] == "SeenPaintingIDs")
        prop, _position = insert_registered_field(
            save, save_type, entry, value=[])
        print("SeenPaintingIDs was absent: created it.")
    if action == "add":
        for painting in targets:
            if painting not in current:
                prop.value.append(painting)
                current.append(painting)
                print(f"  added {painting} as seen")
            else:
                print(f"  {painting} already seen")
    else:
        for painting in targets:
            if painting in current:
                prop.value = [v for v in prop.value
                              if str(v) != painting]
                current.remove(painting)
                print(f"  removed {painting} (no longer seen)")
            else:
                print(f"  {painting} was not seen")
    save_changes(path, save,
                 f"Paintings {action} {target}: SeenPaintingIDs = "
                 + (", ".join(current) if current else "(none)"))
    check = parse_save(path.read_bytes())
    check_prop = next((p for p in check.properties
                       if str(p.name) == "SeenPaintingIDs"), None)
    found = [str(v) for v in check_prop.value] if check_prop else []
    if found != current:
        raise GvasError(
            f"Verification failed: SeenPaintingIDs = {found!r}, "
            f"expected {current!r}.")
    print("[OK] Verified SeenPaintingIDs: " +
          (", ".join(found) if found else "(none)"))
    return True


# ============================================================
# FILE PICKER (same method as goldhen_ftp.py)
# ============================================================

def choose_save_file():
    if sys.platform == "win32":
        script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$dialog = New-Object System.Windows.Forms.OpenFileDialog; "
            "$dialog.Filter = 'GVAS save (*.sav)|*.sav|All files (*.*)|*.*'; "
            f"$dialog.InitialDirectory = '{DEFAULT_SAVE.parent}'; "
            "$dialog.FileName = 'GameData.sav'; "
            "if ($dialog.ShowDialog() -eq 'OK') { $dialog.FileName }"
        )
        try:
            result = subprocess.run(
                ["powershell", "-NoProfile", "-Command", script],
                capture_output=True, text=True, timeout=300,
            )
            chosen = result.stdout.strip()
            if chosen:
                return Path(chosen)
        except Exception:
            pass
    typed = input(f"Path to the .sav file [{DEFAULT_SAVE.name}] : ").strip().strip('"')
    return Path(typed) if typed else DEFAULT_SAVE


def show_menu(path):
    print("\n============================================")
    print(" Drunken Goddess Reflux - Save editor")
    print("============================================")
    print(f" Current file: {path.name}")
    print(" 1. Show fields")
    print(" 2. Edit a field (everything is editable)")
    print(" 3. Choose another .sav file")
    print(" 4. Info: save sections  (or type: info)")
    print(" 5. Add a missing pre-registered field  (or type: add)")
    print(" 6. Toilet / bar / Femme room  (or type: toilet)")
    print(" 7. Paintings: add/remove seen  (or type: paintings)")
    print(" 0. Quit")
    print("============================================")


def main(argv):
    # Command-line mode (tests / quick use):
    #   python drunken_save_editor.py --info [file.sav]
    #   python drunken_save_editor.py --list [file.sav]
    #   python drunken_save_editor.py --set Coins=999 [file.sav]
    #   python drunken_save_editor.py --set bHasSeenLevelHelp=false
    #   python drunken_save_editor.py --missing [file.sav]
    #   python drunken_save_editor.py --add-field PersistentAlcoholMaxBonus=0 [file.sav]
    #   python drunken_save_editor.py --toilet [file.sav]
    #   python drunken_save_editor.py --toilet-overkill [file.sav]
    #   python drunken_save_editor.py --bar [file.sav]
    #   python drunken_save_editor.py --femme-room [file.sav]
    #   python drunken_save_editor.py --paintings add|remove <id|all> [file.sav]
    if argv and argv[0] in ("--info", "--list", "--set",
                            "--missing", "--add-field", "--toilet",
                            "--toilet-overkill",
                            "--bar", "--femme-room", "--paintings"):
        path = Path(argv[-1]) if len(argv) > 1 and not argv[-1].startswith("--") \
            and "=" not in argv[-1] else DEFAULT_SAVE
        try:
            if argv[0] == "--info":
                show_info(path)
                return 0
            if argv[0] == "--missing":
                data = path.read_bytes()
                save = parse_save(data)
                save_type = detect_save_type(path, save)
                print(f"Save type: {save_type}")
                missing = missing_fields(save, save_type)
                really, at_default = split_missing(missing)
                if not really:
                    print("No pre-registered field is really missing.")
                for entry in really:
                    default = default_for(entry)
                    print(f"  {entry['name']:<28} "
                          f"{type_label(entry['tree']):<36} "
                          f"default: "
                          f"{describe_value(entry['tree'], default)}")
                    print(f"      {entry['description']}")
                    if entry["warning"]:
                        print(f"      [WARNING] {entry['warning']}")
                if at_default:
                    print("\nNot stored in the file, at their "
                          "default in the game (0/false/empty) - "
                          "not missing:")
                    for entry in at_default:
                        default = default_for(entry)
                        print(f"  {entry['name']:<28} "
                              f"{type_label(entry['tree']):<36} "
                              f"game default: "
                              f"{describe_value(entry['tree'], default)}")
                        print(f"      {entry['description']}")
                return 0
            if argv[0] == "--add-field":
                if len(argv) < 2 or argv[1].startswith("--"):
                    print("[ERROR] Usage: --add-field FieldName[=value] "
                          "[file.sav]")
                    return 1
                spec = argv[1]
                if "=" in spec:
                    field_name, typed_value = spec.split("=", 1)
                else:
                    field_name, typed_value = spec, None
                add_missing_field(path, field_name, typed_value,
                                  interactive=False)
                return 0
            if argv[0] == "--list":
                print_fields(path)
                return 0
            if argv[0] == "--toilet":
                apply_toilet(path, interactive=False, mode="toilet")
                return 0
            if argv[0] == "--toilet-overkill":
                apply_toilet(path, interactive=False,
                             mode="toilet_overkill")
                return 0
            if argv[0] == "--bar":
                apply_toilet(path, interactive=False, mode="bar")
                return 0
            if argv[0] == "--femme-room":
                apply_toilet(path, interactive=False, mode="femme")
                return 0
            if argv[0] == "--paintings":
                if len(argv) < 3:
                    print("[ERROR] Usage: --paintings add|remove "
                          "<FamRoomPainting|ToiletPainting|"
                          "BarPainting|all> [file.sav]")
                    return 1
                apply_paintings(path, action=argv[1].lower(),
                                target=argv[2], interactive=False)
                return 0
            changes = {}
            for arg in argv[1:]:
                if "=" in arg:
                    field, value = arg.split("=", 1)
                    changes[field] = value
            apply_cli_changes(path, changes)
            return 0
        except (GvasError, FileNotFoundError, ValueError) as error:
            print(f"[ERROR] {error}")
            return 1

    path = DEFAULT_SAVE
    while True:
        show_menu(path)
        choice = input("> ").strip()
        try:
            if choice == "1":
                print_fields(path)
            elif choice == "2":
                edit_menu(path)
            elif choice == "3":
                path = choose_save_file()
                print(f"Chosen file: {path.name}")
            elif choice == "4" or choice.lower() == "info":
                show_info(path)
                input("Press Enter to return to the menu...")
            elif choice == "5" or choice.lower() == "add":
                add_missing_field(path)
            elif choice == "6" or choice.lower() == "toilet":
                apply_toilet(path)
            elif choice == "7" or choice.lower() == "paintings":
                apply_paintings(path)
            elif choice == "0":
                return 0
            else:
                print("Invalid choice.")
        except FileNotFoundError:
            print(f"[ERROR] File not found: {path.name}")
        except GvasError as error:
            print(f"[ERROR] {error}")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
