"""
test_event_types.py — таблиця типів подій (docs/event_types.json).

Номер типу події — контракт із прошитими пристроями: у флеші польових
контролерів лежать записи зі старими номерами, і хмара підписує архів за цією
таблицею. Тому наявні номери мінятися не можуть, лише додаватися нові.
Ці тести падають, якщо контракт порушено.

    python -m pytest tools/tests/test_event_types.py -v
"""

import json
from pathlib import Path

import pytest

from generate_ui import EventTypesGenerator, PROJECT_ROOT

COMMITTED = PROJECT_ROOT / "docs" / "event_types.json"


# ── Розбір enum ──────────────────────────────────────────────────

def test_parses_every_type_from_enum():
    types = EventTypesGenerator().parse()
    assert len(types) == 22, f"очікувалось 22 типи, розібрано {len(types)}"
    assert set(types) == set(range(1, 23))


def test_cloud_annotation_wins_over_mechanical_name():
    types = EventTypesGenerator().parse()
    # @cloud розгортає скорочення C++
    assert types[13] == "alarm_continuous_run"   # EVENT_ALARM_CONT_RUN
    assert types[15] == "alarm_short_cycle"      # EVENT_ALARM_SHORT_CYC
    assert types[20] == "alarm_compressor_block" # EVENT_ALARM_COMP_BLOCK
    assert types[22] == "alarm_condenser_block"  # EVENT_ALARM_COND_BLOCK
    # без анотації — механічно з імені символа
    assert types[1] == "compressor_on"
    assert types[18] == "alarm_door"


def test_names_are_unique_and_snake_case():
    types = EventTypesGenerator().parse()
    assert len(set(types.values())) == len(types)
    for name in types.values():
        assert name == name.lower()
        assert " " not in name


# ── Закоммічений файл = стан enum ────────────────────────────────

def test_committed_file_matches_enum():
    """Файл у docs/ мусить бути перегенерований разом зі зміною enum."""
    assert COMMITTED.exists(), "docs/event_types.json не згенеровано"
    doc = json.loads(COMMITTED.read_text(encoding="utf-8"))
    types = EventTypesGenerator().parse()
    assert doc["types"] == {str(k): types[k] for k in sorted(types)}
    assert doc["version"] == EventTypesGenerator.VERSION


def test_committed_file_covers_all_types():
    doc = json.loads(COMMITTED.read_text(encoding="utf-8"))
    assert len(doc["types"]) == 22


# ── Контракт: номери лише додаються ──────────────────────────────

def test_renumbering_existing_type_is_rejected():
    """Найдорожча помилка: зсунуті номери підписують аварії чужими іменами."""
    types = {1: "compressor_on", 13: "alarm_pulldown"}
    committed = {"types": {"1": "compressor_on", "13": "alarm_continuous_run"}}
    violations = EventTypesGenerator.check_frozen(types, committed)
    assert len(violations) == 1
    assert "13" in violations[0]
    assert "alarm_continuous_run" in violations[0]


def test_removing_existing_type_is_rejected():
    types = {1: "compressor_on"}
    committed = {"types": {"1": "compressor_on", "2": "compressor_off"}}
    violations = EventTypesGenerator.check_frozen(types, committed)
    assert len(violations) == 1
    assert "compressor_off" in violations[0]


def test_appending_new_type_is_allowed():
    types = {1: "compressor_on", 2: "compressor_off", 23: "alarm_new"}
    committed = {"types": {"1": "compressor_on", "2": "compressor_off"}}
    assert EventTypesGenerator.check_frozen(types, committed) == []


def test_no_committed_file_is_allowed():
    types = {1: "compressor_on"}
    assert EventTypesGenerator.check_frozen(types, None) == []
    assert EventTypesGenerator.check_frozen(types, {}) == []


def test_generate_raises_on_broken_contract():
    committed = {"types": {"13": "alarm_pulldown"}}  # 13 насправді continuous_run
    with pytest.raises(ValueError, match="перейменовано"):
        EventTypesGenerator().generate(committed=committed)


# ── Помилки в самому enum ────────────────────────────────────────

def _write_enum(tmp_path: Path, body: str) -> Path:
    header = tmp_path / "fake_header.h"
    header.write_text(
        "enum EventType : uint8_t {\n" + body + "\n};\n", encoding="utf-8")
    return header


def test_duplicate_number_is_rejected(tmp_path):
    header = _write_enum(tmp_path,
                         "    EVENT_A = 1,\n    EVENT_B = 1,")
    with pytest.raises(ValueError, match="Дубльований номер"):
        EventTypesGenerator().parse(header)


def test_duplicate_name_is_rejected(tmp_path):
    header = _write_enum(tmp_path,
                         "    EVENT_A = 1,  ///< @cloud same\n"
                         "    EVENT_B = 2,  ///< @cloud same")
    with pytest.raises(ValueError, match="Дубльоване імʼя"):
        EventTypesGenerator().parse(header)


def test_gap_in_numbering_is_rejected(tmp_path):
    header = _write_enum(tmp_path,
                         "    EVENT_A = 1,\n    EVENT_C = 3,")
    with pytest.raises(ValueError, match="Пропущені номери"):
        EventTypesGenerator().parse(header)


def test_missing_enum_is_rejected(tmp_path):
    header = tmp_path / "empty.h"
    header.write_text("// нічого тут немає\n", encoding="utf-8")
    with pytest.raises(ValueError, match="не знайдено"):
        EventTypesGenerator().parse(header)
