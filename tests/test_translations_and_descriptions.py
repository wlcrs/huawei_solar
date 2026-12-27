"""Static invariant tests for entity descriptions, translations, and services."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass

from custom_components.huawei_solar import (
    DEVICE_CLASS_TO_TRANSLATION_KEY,
    number,
    select,
    sensor,
    switch,
)
from custom_components.huawei_solar.const import SERVICES

INTEGRATION_DIR = Path(__file__).parent.parent / "custom_components" / "huawei_solar"
STRINGS_PATH = INTEGRATION_DIR / "strings.json"
EN_TRANSLATIONS_PATH = INTEGRATION_DIR / "translations" / "en.json"
SERVICES_YAML_PATH = INTEGRATION_DIR / "services.yaml"


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _collect_module_descriptions(module: Any, desc_cls: type) -> list[tuple[str, Any]]:
    """Collect all entity description instances exported at module level."""
    found: list[tuple[str, Any]] = []
    for attr_name, value in vars(module).items():
        if isinstance(value, desc_cls):
            found.append((attr_name, value))
        elif isinstance(value, tuple):
            for item in value:
                if isinstance(item, desc_cls):
                    found.append((attr_name, item))
    return found


@pytest.mark.parametrize(
    ("domain", "module", "desc_cls"),
    [
        ("sensor", sensor, sensor.HuaweiSolarSensorEntityDescription),
        ("number", number, number.HuaweiSolarNumberEntityDescription),
        ("select", select, select.HuaweiSolarSelectEntityDescription),
        ("switch", switch, switch.HuaweiSolarSwitchEntityDescription),
    ],
)
def test_all_entity_descriptions_have_valid_translations_and_metadata(
    domain: str, module: Any, desc_cls: type
) -> None:
    """Verify entity descriptions match strings.json/en.json and valid HA metadata (#1322, #1332, #1430)."""
    strings = _load_json(STRINGS_PATH)
    en_translations = _load_json(EN_TRANSLATIONS_PATH)

    descriptions = _collect_module_descriptions(module, desc_cls)
    assert descriptions

    strings_entities: dict[str, Any] = strings["entity"][domain]
    en_entities: dict[str, Any] = en_translations["entity"][domain]

    for attr_name, desc in descriptions:
        tkey = desc.translation_key
        assert tkey, f"{domain}.{attr_name} ({desc.key}) is missing a translation_key"
        assert tkey in strings_entities, (
            f"{domain}.{attr_name} translation_key {tkey!r} missing from strings.json"
        )
        assert tkey in en_entities, (
            f"{domain}.{attr_name} translation_key {tkey!r} missing from translations/en.json"
        )

        # Guard against #1430: empty string state_class breaks long-term statistics
        state_class = getattr(desc, "state_class", None)
        assert state_class is None or isinstance(state_class, SensorStateClass), (
            f"{domain}.{attr_name} ({desc.key}) has invalid state_class={state_class!r}"
        )

        # Enum sensors must declare non-empty options and have state translations
        if getattr(desc, "device_class", None) == SensorDeviceClass.ENUM:
            options = getattr(desc, "options", None)
            assert options, f"{domain}.{attr_name} ({desc.key}) is ENUM without options"
            state_translations = strings_entities[tkey].get("state", {})
            missing_opts = [opt for opt in options if opt not in state_translations]
            assert not missing_opts, (
                f"{domain}.{attr_name} ({tkey}) missing state translations for {missing_opts}"
            )


def test_translations_have_no_unresolved_key_references() -> None:
    """Verify strings.json and all translations/*.json have no raw [%key:...] references (#1322)."""
    files_to_check = [
        STRINGS_PATH,
        *sorted((INTEGRATION_DIR / "translations").glob("*.json")),
    ]
    unresolved_by_file: dict[str, list[str]] = {}
    for path in files_to_check:
        matches = re.findall(r"\[%key:[^\]]+%\]", path.read_text(encoding="utf-8"))
        if matches:
            unresolved_by_file[path.name] = matches
    assert unresolved_by_file == {}


def test_translations_have_no_single_quoted_placeholders() -> None:
    """Verify strings.json and translations/*.json do not wrap placeholders in single quotes."""
    files_to_check = [
        STRINGS_PATH,
        *sorted((INTEGRATION_DIR / "translations").glob("*.json")),
    ]
    quoted_by_file: dict[str, list[str]] = {}
    for path in files_to_check:
        matches = re.findall(r"'\{[^}]+\}'", path.read_text(encoding="utf-8"))
        if matches:
            quoted_by_file[path.name] = matches
    assert quoted_by_file == {}


def test_all_translation_files_are_valid_json() -> None:
    """Verify every translation file parses as valid JSON."""
    translation_files = sorted((INTEGRATION_DIR / "translations").glob("*.json"))
    assert translation_files
    for path in translation_files:
        parsed = _load_json(path)
        assert isinstance(parsed, dict)


def test_device_and_service_translations_complete() -> None:
    """Verify all device translation keys and services exist in strings.json, en.json, and services.yaml."""
    strings = _load_json(STRINGS_PATH)
    en_translations = _load_json(EN_TRANSLATIONS_PATH)
    services_yaml = yaml.safe_load(SERVICES_YAML_PATH.read_text(encoding="utf-8"))

    expected_device_keys = {
        *DEVICE_CLASS_TO_TRANSLATION_KEY.values(),
        "inverter",
        "power_meter",
        "connected_energy_storage",
        "battery_1",
        "battery_2",
    }
    for key in expected_device_keys:
        assert key in strings["device"], f"device.{key} missing from strings.json"
        assert key in en_translations["device"], (
            f"device.{key} missing from translations/en.json"
        )

    for service_name in SERVICES:
        assert service_name in services_yaml, (
            f"service {service_name} missing from services.yaml"
        )
        assert service_name in strings["services"], (
            f"service {service_name} missing from strings.json"
        )
        assert service_name in en_translations["services"], (
            f"service {service_name} missing from translations/en.json"
        )
