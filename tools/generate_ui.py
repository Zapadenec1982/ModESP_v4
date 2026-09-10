#!/usr/bin/env python3
"""
ModESP v4 — Manifest-driven Code Generator

Reads module manifests and project.json, validates, and generates:
  1. data/ui.json              — merged UI schema for runtime (GET /api/ui)
  2. generated/state_meta.h    — constexpr metadata for API validation
  3. generated/mqtt_topics.h   — MQTT topic strings
  4. generated/display_screens.h — display/LCD menu data
  5. docs/event_types.json     — таблиця типів подій (контракт з хмарою)

WebUI (data/www/) is STATIC — not generated. It loads ui.json at runtime.

Usage:
  python tools/generate_ui.py
  python tools/generate_ui.py --project project.json --modules-dir modules \\
                              --output-data data --output-gen generated
"""

import json
import os
import re
import sys
import argparse
from pathlib import Path
from datetime import datetime

# Fix console encoding on Windows
if sys.platform == 'win32':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')


# ═══════════════════════════════════════════════════════════════
#  Configuration
# ═══════════════════════════════════════════════════════════════

PROJECT_ROOT = Path(__file__).parent.parent

# Widget type → compatible state types
WIDGET_TYPE_COMPAT = {
    "gauge":        {"float", "int"},
    "slider":       {"float", "int"},
    "number_input": {"float", "int"},
    "select":       {"int", "string"},
    "indicator":    {"bool"},
    "toggle":       {"bool"},
    "button":       {"bool"},
    "status_text":  {"string"},
    "value":        {"float", "int", "bool", "string"},
    "chart":        {"float"},
}


# ═══════════════════════════════════════════════════════════════
#  Manifest Validator
# ═══════════════════════════════════════════════════════════════

class ManifestValidator:
    """Validates module manifests and cross-module consistency."""

    def __init__(self):
        self.errors = []
        self.warnings = []

    def validate_manifest(self, manifest, path):
        """Validate a single manifest. Returns True if valid."""
        name = manifest.get("module", "<unknown>")

        # Check manifest_version
        mv = manifest.get("manifest_version")
        if mv is None:
            self.errors.append(f"[{name}] Missing 'manifest_version' in {path}")
        elif mv != 1:
            self.errors.append(f"[{name}] Unsupported manifest_version={mv} in {path} (expected 1)")

        # Required top-level fields
        for field in ("module", "state"):
            if field not in manifest:
                self.errors.append(f"[{name}] Missing required field '{field}' in {path}")

        if "state" not in manifest:
            return len(self.errors) == 0

        state = manifest["state"]

        # Validate each state key
        prefix = f"{name}."
        for key, info in state.items():
            # V13: state key should start with <module>.
            if not key.startswith(prefix):
                self.warnings.append(
                    f"[{name}] State key '{key}' does not start with '{prefix}'")

            if "type" not in info:
                self.errors.append(f"[{name}] State key '{key}' missing 'type'")
            if "access" not in info:
                self.errors.append(f"[{name}] State key '{key}' missing 'access'")

            # readwrite keys must have min/max/step (unless options present)
            if info.get("access") == "readwrite":
                if info.get("type") in ("float", "int") and "options" not in info:
                    for prop in ("min", "max", "step"):
                        if prop not in info:
                            self.errors.append(
                                f"[{name}] Readwrite key '{key}' missing '{prop}'")

        # Validate UI widgets reference existing state keys or inputs
        inputs = manifest.get("inputs", {})
        ui = manifest.get("ui", {})
        for card in ui.get("cards", []):
            for w in card.get("widgets", []):
                wkey = w.get("key", "")
                wtype = w.get("widget", "")

                # Chart widget використовує data_source, не state key
                if wtype == "chart":
                    continue

                # Check key exists in state or inputs (cross-module)
                if wkey in state:
                    state_type = state[wkey].get("type", "")
                elif wkey in inputs:
                    state_type = inputs[wkey].get("type", "")
                else:
                    self.errors.append(
                        f"[{name}] Widget key '{wkey}' not found in state or inputs")
                    continue

                # Check widget type compatibility
                compat = WIDGET_TYPE_COMPAT.get(wtype)
                if compat and state_type not in compat:
                    self.errors.append(
                        f"[{name}] Widget '{wtype}' incompatible with "
                        f"state type '{state_type}' for key '{wkey}'")

        # Validate MQTT keys reference existing state keys
        mqtt = manifest.get("mqtt", {})
        for key in mqtt.get("publish", []):
            if key not in state:
                self.errors.append(
                    f"[{name}] MQTT publish key '{key}' not found in state")
        for key in mqtt.get("subscribe", []):
            if key not in state:
                self.errors.append(
                    f"[{name}] MQTT subscribe key '{key}' not found in state")

        # Validate display keys reference existing state keys
        display = manifest.get("display", {})
        mv = display.get("main_value", {})
        if mv and mv.get("key") and mv["key"] not in state:
            self.errors.append(
                f"[{name}] Display main_value key '{mv['key']}' not found in state")
        for item in display.get("menu_items", []):
            if item.get("key") and item["key"] not in state:
                self.errors.append(
                    f"[{name}] Display menu_item key '{item['key']}' not found in state")

        # V14: features.*.controls_settings keys must exist in state
        features = manifest.get("features", {})
        for feat_name, feat in features.items():
            for cs_key in feat.get("controls_settings", []):
                if cs_key not in state:
                    self.errors.append(
                        f"[{name}] Feature '{feat_name}' controls_settings "
                        f"key '{cs_key}' not found in state")

        # V16: constraints.*.values.*.requires_feature must exist in features
        constraints = manifest.get("constraints", {})
        for c_key, constraint in constraints.items():
            for val_str, rule in constraint.get("values", {}).items():
                rf = rule.get("requires_feature")
                if rf and rf not in features:
                    self.errors.append(
                        f"[{name}] Constraint '{c_key}' value '{val_str}' "
                        f"requires_feature '{rf}' not found in features")

        # V17: options values must be int
        for key, info in state.items():
            if "options" in info:
                for opt in info["options"]:
                    if not isinstance(opt.get("value"), int):
                        self.errors.append(
                            f"[{name}] State key '{key}' option value "
                            f"'{opt.get('value')}' must be int")

        # V18: state key with options but UI widget != "select" → warning
        for card in ui.get("cards", []):
            for w in card.get("widgets", []):
                wkey = w.get("key", "")
                wtype = w.get("widget", "")
                if wkey in state and "options" in state.get(wkey, {}) and wtype != "select":
                    self.warnings.append(
                        f"[{name}] State key '{wkey}' has options but "
                        f"widget is '{wtype}' (expected 'select')")

        # V19: visible_when format validation (cards + widgets)
        def _validate_visible_when(vw, context):
            if not isinstance(vw, dict):
                self.errors.append(f"[{name}] {context}: visible_when must be object")
                return
            if "key" not in vw or not isinstance(vw["key"], str):
                self.errors.append(f"[{name}] {context}: visible_when must have 'key' (string)")
                return
            ops = [op for op in ("eq", "neq", "in") if op in vw]
            if len(ops) != 1:
                self.errors.append(
                    f"[{name}] {context}: visible_when must have exactly one operator "
                    f"(eq/neq/in), found: {ops}")
                return
            op = ops[0]
            if op == "in" and not isinstance(vw["in"], list):
                self.errors.append(f"[{name}] {context}: visible_when 'in' must be array")

        for card in ui.get("cards", []):
            if "visible_when" in card:
                _validate_visible_when(card["visible_when"],
                                       f"card '{card.get('title', '?')}'")
            for w in card.get("widgets", []):
                if "visible_when" in w:
                    _validate_visible_when(w["visible_when"],
                                           f"widget '{w.get('key', '?')}'")

        return len(self.errors) == 0

    def validate_cross_module(self, manifests, active_modules=None):
        """Check for duplicate state keys and validate inputs across modules.

        Args:
            manifests: list of loaded module manifests
            active_modules: list of module names from project.json (for inputs validation)
        """
        # Збираємо всі state keys та їх типи з усіх модулів
        seen_keys = {}
        # module_name → {key → type} — для inputs cross-validation
        module_state_map = {}
        for m in manifests:
            name = m.get("module", "?")
            state = m.get("state", {})
            module_state_map[name] = {
                k: v.get("type", "") for k, v in state.items()
            }
            for key in state:
                if key in seen_keys:
                    self.errors.append(
                        f"Duplicate state key '{key}' in modules "
                        f"'{seen_keys[key]}' and '{name}'")
                else:
                    seen_keys[key] = name

        # V15: features.requires_roles must exist in equipment.requires[].role
        equipment_roles = set()
        for m in manifests:
            if m.get("module") == "equipment":
                for req in m.get("requires", []):
                    equipment_roles.add(req.get("role", ""))
                break
        if equipment_roles:
            for m in manifests:
                mod_name = m.get("module", "?")
                for feat_name, feat in m.get("features", {}).items():
                    for role in feat.get("requires_roles", []):
                        if role not in equipment_roles:
                            self.errors.append(
                                f"[{mod_name}] Feature '{feat_name}' "
                                f"requires_role '{role}' not found in "
                                f"equipment.requires")

        # Валідація inputs секцій
        if active_modules is None:
            active_modules = [m.get("module", "?") for m in manifests]
        for m in manifests:
            self._validate_inputs(m, module_state_map, active_modules)

    def _validate_inputs(self, manifest, module_state_map, active_modules):
        """Validate inputs section of a single manifest (cross-module).

        Rules from docs/10 section 3.2a:
        1. Key in inputs CANNOT also be in state of same module
        2. source_module must exist in project.json OR optional=true
        3. source_module must have this key in its state
        4. type must match the type in source module's state
        5. optional=false + source missing → ERROR
        6. optional=true + source missing → WARNING
        """
        inputs = manifest.get("inputs")
        if not inputs:
            return

        name = manifest.get("module", "?")
        own_state = manifest.get("state", {})

        for key, info in inputs.items():
            source_module = info.get("source_module", "")
            expected_type = info.get("type", "")
            optional = info.get("optional", True)

            # Правило 1: ключ не може бути одночасно в state і inputs
            if key in own_state:
                self.errors.append(
                    f"[{name}] Input key '{key}' conflicts with own state "
                    f"(key cannot be in both 'state' and 'inputs')")
                continue

            # Правила 2, 5, 6: source_module повинен існувати
            if source_module not in active_modules:
                if optional:
                    self.warnings.append(
                        f"[{name}] Input '{key}': source_module '{source_module}' "
                        f"not in project.json (optional, skipping)")
                else:
                    self.errors.append(
                        f"[{name}] Input '{key}': source_module '{source_module}' "
                        f"not in project.json (required)")
                continue

            # Правило 3: source_module повинен мати цей ключ в state
            source_state = module_state_map.get(source_module, {})
            if key not in source_state:
                self.errors.append(
                    f"[{name}] Input '{key}': not found in state of "
                    f"source_module '{source_module}'")
                continue

            # Правило 4: тип повинен збігатися
            actual_type = source_state[key]
            if expected_type and actual_type and expected_type != actual_type:
                self.errors.append(
                    f"[{name}] Input '{key}': type mismatch — "
                    f"expected '{expected_type}', source has '{actual_type}'")

    def report(self):
        """Print validation results. Returns True if no errors."""
        for w in self.warnings:
            print(f"  WARNING: {w}")
        for e in self.errors:
            print(f"  ERROR: {e}")
        return len(self.errors) == 0


# ═══════════════════════════════════════════════════════════════
#  Manifest Loader
# ═══════════════════════════════════════════════════════════════

class ManifestLoader:
    """Loads and validates module manifests."""

    def __init__(self, modules_dir, validator):
        self.modules_dir = Path(modules_dir)
        self.validator = validator

    def load_module(self, name):
        """Load manifest for a single module."""
        path = self.modules_dir / name / "manifest.json"
        if not path.exists():
            self.validator.errors.append(
                f"No manifest for module '{name}' at {path}")
            return None

        with open(path, "r", encoding="utf-8") as f:
            try:
                manifest = json.load(f)
            except json.JSONDecodeError as e:
                self.validator.errors.append(
                    f"Invalid JSON in {path}: {e}")
                return None

        self.validator.validate_manifest(manifest, path)
        return manifest

    def load_all(self, module_names):
        """Load manifests for all specified modules."""
        manifests = []
        for name in module_names:
            m = self.load_module(name)
            if m:
                manifests.append(m)
                n_keys = len(m.get("state", {}))
                n_widgets = sum(
                    len(c.get("widgets", []))
                    for c in m.get("ui", {}).get("cards", []))
                print(f"  + {name}: {n_keys} state keys, {n_widgets} widgets")

        self.validator.validate_cross_module(manifests, module_names)
        return manifests


# ═══════════════════════════════════════════════════════════════
#  Driver Manifest Validator
# ═══════════════════════════════════════════════════════════════

# Допустимі категорії та hardware types для драйверів
VALID_DRIVER_CATEGORIES = {"sensor", "actuator", "io"}
VALID_HARDWARE_TYPES = {
    "gpio_output", "gpio_input", "onewire_bus",
    "adc_channel", "pwm_channel", "i2c_bus",
    "i2c_expander_output", "i2c_expander_input",
}
VALID_KEY_RE = re.compile(r'^[a-z0-9_]+$')


class DriverManifestValidator:
    """Validates driver manifests."""

    def __init__(self):
        self.errors = []
        self.warnings = []

    def validate(self, manifest, path):
        """Validate a single driver manifest. Returns True if valid."""
        name = manifest.get("driver", "<unknown>")

        # manifest_version
        mv = manifest.get("manifest_version")
        if mv is None:
            self.errors.append(f"[driver:{name}] Missing 'manifest_version' in {path}")
        elif mv != 1:
            self.errors.append(f"[driver:{name}] Unsupported manifest_version={mv} in {path}")

        # Обов'язкові поля
        for field in ("driver", "category", "hardware_type", "provides"):
            if field not in manifest:
                self.errors.append(f"[driver:{name}] Missing required field '{field}' in {path}")

        # driver key format
        driver_key = manifest.get("driver", "")
        if driver_key and not VALID_KEY_RE.match(driver_key):
            self.errors.append(
                f"[driver:{name}] Invalid driver key '{driver_key}' — must be [a-z0-9_]")

        # category
        cat = manifest.get("category")
        if cat and cat not in VALID_DRIVER_CATEGORIES:
            self.errors.append(
                f"[driver:{name}] Invalid category '{cat}' — must be one of {VALID_DRIVER_CATEGORIES}")

        # hardware_type
        hw_type = manifest.get("hardware_type")
        if hw_type and hw_type not in VALID_HARDWARE_TYPES:
            self.warnings.append(
                f"[driver:{name}] Unknown hardware_type '{hw_type}'")

        # settings validation
        for setting in manifest.get("settings", []):
            self._validate_setting(name, setting, path)

        return len(self.errors) == 0

    def _validate_setting(self, driver_name, setting, path):
        """Validate a single driver setting."""
        key = setting.get("key", "<no_key>")

        if "key" not in setting:
            self.errors.append(f"[driver:{driver_name}] Setting missing 'key' in {path}")
            return
        if "type" not in setting:
            self.errors.append(f"[driver:{driver_name}] Setting '{key}' missing 'type' in {path}")
            return
        if "default" not in setting:
            self.errors.append(f"[driver:{driver_name}] Setting '{key}' missing 'default' in {path}")

        # key format
        if not VALID_KEY_RE.match(key):
            self.errors.append(
                f"[driver:{driver_name}] Setting key '{key}' must be [a-z0-9_]")

        # float/int settings MUST have min, max, step
        stype = setting.get("type")
        if stype in ("float", "int"):
            for prop in ("min", "max", "step"):
                if prop not in setting:
                    self.errors.append(
                        f"[driver:{driver_name}] Setting '{key}' (type={stype}) missing '{prop}'")

    def report(self):
        """Print validation results. Returns True if no errors."""
        for w in self.warnings:
            print(f"  WARNING: {w}")
        for e in self.errors:
            print(f"  ERROR: {e}")
        return len(self.errors) == 0


# ═══════════════════════════════════════════════════════════════
#  Driver Manifest Loader
# ═══════════════════════════════════════════════════════════════

class DriverManifestLoader:
    """Loads and validates driver manifests referenced by modules."""

    def __init__(self, drivers_dir, validator):
        self.drivers_dir = Path(drivers_dir)
        self.validator = validator

    def load_driver(self, name):
        """Load manifest for a single driver."""
        path = self.drivers_dir / name / "manifest.json"
        if not path.exists():
            self.validator.errors.append(
                f"No manifest for driver '{name}' at {path}")
            return None

        with open(path, "r", encoding="utf-8") as f:
            try:
                manifest = json.load(f)
            except json.JSONDecodeError as e:
                self.validator.errors.append(
                    f"Invalid JSON in {path}: {e}")
                return None

        self.validator.validate(manifest, path)
        return manifest

    def load_required(self, module_manifests):
        """Load only drivers referenced in module requires[].driver fields."""
        needed = set()
        for m in module_manifests:
            for req in m.get("requires", []):
                drivers = req.get("driver", [])
                if isinstance(drivers, str):
                    drivers = [drivers]
                needed.update(drivers)

        loaded = {}
        for name in sorted(needed):
            dm = self.load_driver(name)
            if dm:
                loaded[name] = dm
                n_settings = len(dm.get("settings", []))
                print(f"  + driver/{name}: category={dm.get('category')}, "
                      f"{n_settings} settings")
        return loaded


# ═══════════════════════════════════════════════════════════════
#  Cross-Validation (module <-> driver)
# ═══════════════════════════════════════════════════════════════

# Маппінг типу секції board.json → hardware_type
BOARD_SECTION_TO_HW_TYPE = {
    "gpio_outputs": "gpio_output",
    "gpio_inputs": "gpio_input",
    "onewire_buses": "onewire_bus",
    "adc_channels": "adc_channel",
    "pwm_channels": "pwm_channel",
    "i2c_buses": "i2c_bus",
    "expander_outputs": "i2c_expander_output",
    "expander_inputs": "i2c_expander_input",
}


def cross_validate(module_manifests, driver_manifests, errors, warnings):
    """Cross-validate module requires vs driver manifests.

    Checks:
    1. Each requires[].driver has a loaded driver manifest
    2. driver.category matches requires[].type (sensor↔sensor, actuator↔actuator)
    """
    for m in module_manifests:
        mod_name = m.get("module", "?")
        for req in m.get("requires", []):
            role = req.get("role", "?")
            req_type = req.get("type", "")  # sensor / actuator
            optional = req.get("optional", False)

            drivers = req.get("driver", [])
            if isinstance(drivers, str):
                drivers = [drivers]

            for drv_name in drivers:
                if drv_name not in driver_manifests:
                    if optional:
                        warnings.append(
                            f"[{mod_name}] Optional require '{role}' references "
                            f"driver '{drv_name}' which has no manifest")
                    else:
                        errors.append(
                            f"[{mod_name}] Require '{role}' references "
                            f"driver '{drv_name}' which has no manifest")
                    continue

                drv = driver_manifests[drv_name]
                drv_cat = drv.get("category", "")

                # Category mismatch check
                if req_type and drv_cat and req_type != drv_cat:
                    errors.append(
                        f"[{mod_name}] Require '{role}' type='{req_type}' but "
                        f"driver '{drv_name}' category='{drv_cat}'")


# ═══════════════════════════════════════════════════════════════
#  Feature Resolver
# ═══════════════════════════════════════════════════════════════

class FeatureResolver:
    """Визначає які features активні на основі bindings."""

    def __init__(self, bindings_data, equipment_manifest):
        self.bound_roles = set()
        for b in bindings_data.get("bindings", []):
            self.bound_roles.add(b["role"])
        self.all_equipment_roles = set()
        for r in equipment_manifest.get("requires", []):
            self.all_equipment_roles.add(r["role"])

    def resolve_module(self, module_manifest):
        """Повертає dict {feature_name: bool} для одного модуля."""
        features = module_manifest.get("features", {})
        result = {}
        for name, feat in features.items():
            if feat.get("always_active", False):
                result[name] = True
            else:
                required = set(feat.get("requires_roles", []))
                result[name] = required.issubset(self.bound_roles)
        return result

    def resolve_all(self, manifests):
        """Повертає dict {module_name: {feature_name: bool}}."""
        result = {}
        for m in manifests:
            result[m.get("module", "?")] = self.resolve_module(m)
        return result

    # Маппінг feature → equipment.has_* state key (для runtime disabled options)
    FEATURE_TO_STATE = {
        "defrost_electric":  "equipment.has_defrost_relay",
        "defrost_hot_gas":   "equipment.has_defrost_relay",
        "defrost_by_sensor": "equipment.has_evap_temp",
        "fan_temp_control":  "equipment.has_evap_temp",
        "night_di":          "equipment.has_night_input",
    }

    def resolve_constraints(self, module_manifest, active_features):
        """Повертає ВСІ options + requires_state/disabled_hint для runtime перевірки.
        Повертає dict {setting_key: [options_with_requires_state]}."""
        constraints = module_manifest.get("constraints", {})
        state = module_manifest.get("state", {})
        result = {}
        for key, constraint in constraints.items():
            if constraint.get("type") != "enum_filter":
                continue
            # Беремо оригінальні options зі state definition
            original_options = state.get(key, {}).get("options", [])
            if not original_options:
                continue
            # Додаємо ВСІ options + requires_state для runtime disabled
            filtered = []
            for opt in original_options:
                val_str = str(opt["value"])
                rule = constraint.get("values", {}).get(val_str, {})
                new_opt = dict(opt)
                feat = rule.get("requires_feature")
                if feat and feat in self.FEATURE_TO_STATE:
                    new_opt["requires_state"] = self.FEATURE_TO_STATE[feat]
                    new_opt["disabled_hint"] = rule.get("disabled_hint", "Недоступно")
                filtered.append(new_opt)
            result[key] = filtered
        return result

    def get_disabled_info(self, key, module_manifest, active_features):
        """Для setting key → (disabled: bool, reason: str|None)."""
        for feat_name, feat in module_manifest.get("features", {}).items():
            if key in feat.get("controls_settings", []):
                if not active_features.get(feat_name, True):
                    missing = set(feat.get("requires_roles", [])) - self.bound_roles
                    reason = f"Потрібно: {', '.join(sorted(missing))}" if missing else feat.get("description", "")
                    return True, reason
                return False, None
        return False, None


# ═══════════════════════════════════════════════════════════════
#  UI JSON Generator  (data/ui.json)
# ═══════════════════════════════════════════════════════════════

class UIJsonGenerator:
    """Generates merged ui.json for runtime serving via GET /api/ui."""

    # SSoT: визначення system/network сторінок винесено з Python-коду
    # у декларативний JSON (раніше — хардкод у _network_page/_system_page).
    SYSTEM_PAGES_PATH = Path(__file__).resolve().parent.parent / "data" / "system_pages.json"

    def _load_system_pages(self):
        with open(self.SYSTEM_PAGES_PATH, "r", encoding="utf-8") as f:
            return json.load(f)

    def generate(self, project, manifests, driver_manifests=None,
                 board=None, bindings=None, resolver=None, system_pages=None):
        # System page definitions — з data/system_pages.json (або передані явно)
        self._system_pages = system_pages if system_pages is not None \
            else self._load_system_pages()
        # Глобальна карта всіх state keys з усіх модулів (для cross-module widget keys)
        self._all_state = {}
        for m in manifests:
            for key, info in m.get("state", {}).items():
                self._all_state[key] = info

        # Зберігаємо resolver для використання у _build_widget
        self._resolver = resolver

        # Для кожного модуля обчислюємо active features та constraints
        self._module_features = {}
        self._module_constraints = {}
        if resolver:
            for m in manifests:
                mod_name = m.get("module", "?")
                active = resolver.resolve_module(m)
                self._module_features[mod_name] = active
                self._module_constraints[mod_name] = resolver.resolve_constraints(m, active)

        pages = []

        # System pages
        sys_cfg = project.get("system", {})
        sys_pages = sys_cfg.get("pages", {})
        if sys_pages.get("dashboard", True):
            pages.append(self._dashboard_page(manifests))
        # Module pages (inserted between dashboard and system pages)
        for m in manifests:
            ui = m.get("ui")
            if not ui:
                continue
            page = self._module_page(m, ui)
            pages.append(page)
        # Bindings page (equipment overview)
        if bindings and board:
            # Витягуємо requires з equipment manifest
            equip_requires = []
            for m in manifests:
                if m.get("module") == "equipment":
                    equip_requires = m.get("requires", [])
                    break
            pages.append(self._bindings_page(
                bindings, board, driver_manifests or {},
                equip_requires))
        if sys_pages.get("network", True):
            cloud_provider = sys_cfg.get("cloud_provider", "mqtt")
            pages.append(self._network_page(cloud_provider))
        # firmware cards merged into _system_page
        if sys_pages.get("system", True):
            pages.append(self._system_page())

        # Sort by order
        pages.sort(key=lambda p: p.get("order", 50))

        # Build state_meta for frontend
        state_meta = {}
        for m in manifests:
            for key, info in m.get("state", {}).items():
                entry = {
                    "type": info.get("type", "string"),
                    "access": info.get("access", "read"),
                }
                if info.get("unit"):
                    entry["unit"] = info["unit"]
                if info.get("access") == "readwrite":
                    if "options" in info:
                        entry["options"] = info["options"]
                    else:
                        for prop in ("min", "max", "step"):
                            if prop in info:
                                entry[prop] = info[prop]
                state_meta[key] = entry

        return {
            "device_name": sys_cfg.get("device_name", "ModESP"),
            "project": project.get("project", "unknown"),
            "version": project.get("version", "0.0.0"),
            "generated": datetime.now().isoformat(timespec="seconds"),
            "pages": pages,
            "state_meta": state_meta,
        }

    def _module_page(self, manifest, ui):
        """Build page from module UI section."""
        page = {
            "id": ui.get("page_id", manifest["module"]),
            "title": ui.get("page", manifest["module"]),
            "icon": ui.get("icon", "cube"),
            "order": ui.get("order", 50),
            "module": manifest["module"],
            "cards": [],
        }
        for card in ui.get("cards", []):
            page_card = {"title": card["title"], "widgets": []}
            if "group" in card:
                page_card["group"] = card["group"]
            if card.get("collapsible"):
                page_card["collapsible"] = True
            if "visible_when" in card:
                page_card["visible_when"] = card["visible_when"]
            for opt_field in ("icon", "icon_color", "subtitle", "summary_keys", "wide"):
                if opt_field in card:
                    page_card[opt_field] = card[opt_field]

            for w in card.get("widgets", []):
                widget = self._build_widget(w, manifest)
                page_card["widgets"].append(widget)
            page["cards"].append(page_card)
        return page

    def _build_widget(self, w, manifest):
        """Build a widget dict with state metadata merged in."""
        key = w["key"]
        widget = {"key": key, "widget": w["widget"]}
        # Шукаємо state info спочатку в поточному модулі, потім в глобальній карті
        state_info = manifest.get("state", {}).get(key, {})
        if not state_info and hasattr(self, '_all_state'):
            state_info = self._all_state.get(key, {})

        mod_name = manifest.get("module", "?")

        # Select: якщо є options в state definition
        if "options" in state_info:
            widget["widget"] = "select"
            constraints_map = self._module_constraints.get(mod_name, {})
            if key in constraints_map:
                widget["options"] = constraints_map[key]
            else:
                widget["options"] = state_info["options"]

        # Pull metadata from state definition
        if state_info.get("unit"):
            widget["unit"] = state_info["unit"]
        if state_info.get("description"):
            widget["description"] = state_info["description"]
        # i18n key for language pack lookup
        widget["i18n_key"] = f"state.{key}"
        if state_info.get("access") == "readwrite":
            widget["editable"] = True
            if "options" not in state_info:
                for prop in ("min", "max", "step"):
                    if prop in state_info:
                        widget[prop] = state_info[prop]
        if state_info.get("enum"):
            widget["enum"] = state_info["enum"]

        # Feature disabled check
        if self._resolver:
            active_features = self._module_features.get(mod_name, {})
            disabled, reason = self._resolver.get_disabled_info(key, manifest, active_features)
            if disabled:
                widget["disabled"] = True
                widget["disabled_reason"] = reason

        # Widget-specific props from manifest ui section
        for prop in ("size", "color_zones", "on_label", "off_label",
                     "on_color", "off_color", "format", "label",
                     "api_endpoint", "confirm",
                     "data_source", "default_hours"):
            if prop in w:
                widget[prop] = w[prop]
        # visible_when passthrough
        if "visible_when" in w:
            widget["visible_when"] = w["visible_when"]
        return widget

    def _dashboard_page(self, manifests):
        """Dashboard: first card from each module + system info."""
        cards = []
        for m in manifests:
            ui = m.get("ui", {})
            if ui.get("cards"):
                first_card = ui["cards"][0]
                card = {"title": ui.get("page", m["module"]), "widgets": []}
                for w in first_card.get("widgets", []):
                    widget = self._build_widget(w, m)
                    card["widgets"].append(widget)
                cards.append(card)
        return {
            "id": "dashboard",
            "title": "Dashboard",
            "icon": "home",
            "order": 0,
            "system": True,
            "cards": cards,
        }

    def _network_page(self, cloud_provider="mqtt"):
        """Network page: combined status + WiFi/AP + cloud settings (MQTT or AWS).

        Структура завантажується з data/system_pages.json (SSoT).
        Тут лише складання cloud-варіанту (mqtt/aws) у статус-картку.
        """
        spec = self._system_pages["network"]
        cloud = spec["cloud"].get(cloud_provider) or spec["cloud"]["mqtt"]
        sc = spec["status_card"]
        # Порядок ключів важливий — ui.json пишеться без sort_keys
        status_card = {
            "title": sc["title"],
            "icon": sc["icon"],
            "subtitle": cloud["subtitle"],
            "wide": sc["wide"],
            "widgets": spec["wifi_status_widgets"] + cloud["status_widgets"],
        }
        page = dict(spec["page"])  # id, title, icon, order, system
        page["cards"] = [status_card, spec["wifi_card"], spec["ap_card"], cloud["card"]]
        return page

    def _system_page(self):
        """System page: завантажується з data/system_pages.json (SSoT)."""
        return self._system_pages["system"]


    def _bindings_page(self, bindings, board, driver_manifests,
                        equip_requires=None):
        """Equipment page: shows current bindings + free hardware."""
        binding_list = bindings.get("bindings", [])

        # Збираємо всі hardware ids з board.json
        all_hw_ids = set()
        for section in BOARD_SECTION_TO_HW_TYPE:
            for item in board.get(section, []):
                all_hw_ids.add(item.get("id", ""))

        # Визначаємо зайняті hardware ids
        used_hw_ids = {b.get("hardware") for b in binding_list}

        # Картка "Призначене обладнання"
        bound_widgets = []
        for b in binding_list:
            hw = b.get("hardware", "?")
            role = b.get("role", "?")
            driver = b.get("driver", "?")
            module = b.get("module", "?")
            addr = b.get("address")
            label = f"{hw} \u2192 {role} ({driver} \u2192 {module})"
            if addr:
                label += f" [{addr}]"
            bound_widgets.append({
                "key": f"_binding.{hw}",
                "widget": "value",
                "description": label,
            })

        # Картка "Вільне обладнання"
        free_hw = sorted(all_hw_ids - used_hw_ids)
        free_widgets = []
        for hw_id in free_hw:
            # Визначаємо тип hardware
            hw_type = "?"
            for section, htype in BOARD_SECTION_TO_HW_TYPE.items():
                for item in board.get(section, []):
                    if item.get("id") == hw_id:
                        hw_type = htype
                        break
            free_widgets.append({
                "key": f"_hw.{hw_id}",
                "widget": "value",
                "description": f"{hw_id} ({hw_type}) \u2014 не призначено",
            })

        cards = []
        if bound_widgets:
            cards.append({
                "title": "Призначене обладнання",
                "widgets": bound_widgets,
            })
        if free_widgets:
            cards.append({
                "title": "Вільне обладнання",
                "widgets": free_widgets,
            })
        if not cards:
            cards.append({
                "title": "Обладнання",
                "widgets": [{
                    "key": "_binding.empty",
                    "widget": "value",
                    "description": "Немає налаштованих підключень",
                }],
            })

        # Roles metadata для BindingsEditor
        roles = []
        for req in (equip_requires or []):
            drivers = req.get("driver", [])
            if isinstance(drivers, str):
                drivers = [drivers]

            # Збираємо hw_types та requires_address з усіх допустимих драйверів
            hw_types = []
            requires_address = False
            for drv_name in drivers:
                drv = driver_manifests.get(drv_name, {})
                hw_t = drv.get("hardware_type", "")
                if hw_t and hw_t not in hw_types:
                    hw_types.append(hw_t)
                if drv.get("requires_address", False):
                    requires_address = True

            role_entry = {
                "role": req["role"],
                "type": req["type"],
                "drivers": drivers,
                "hw_types": hw_types,
                "requires_address": requires_address,
                "label": req.get("label", req["role"]),
                "optional": req.get("optional", False),
            }
            # Backward compat: single driver → також emit driver/hw_type
            if len(drivers) == 1:
                role_entry["driver"] = drivers[0]
                role_entry["hw_type"] = hw_types[0] if hw_types else ""
            roles.append(role_entry)

        # Hardware inventory з board.json (для select options у BindingsEditor)
        hardware = []
        for section, hw_type in BOARD_SECTION_TO_HW_TYPE.items():
            for item in board.get(section, []):
                hw_entry = {
                    "id": item.get("id", ""),
                    "hw_type": hw_type,
                    "label": item.get("label", item.get("id", "")),
                }
                if "gpio" in item:
                    hw_entry["gpio"] = item["gpio"]
                hardware.append(hw_entry)

        return {
            "id": "bindings",
            "title": "Обладнання",
            "icon": "link",
            "order": 80,
            "system": True,
            "access_level": "service",
            "cards": cards,
            "roles": roles,
            "hardware": hardware,
        }


# ═══════════════════════════════════════════════════════════════
#  C++ Header Generators
# ═══════════════════════════════════════════════════════════════

class StateMetaGenerator:
    """Generates generated/state_meta.h — constexpr metadata for API validation."""

    def generate(self, manifests):
        # Підрахунок ВСІХ state keys з маніфестів для auto-capacity
        total_manifest_keys = sum(len(m.get("state", {})) for m in manifests)
        capacity = total_manifest_keys + 32  # +32 для runtime ключів (_ota.*, wifi.*, mqtt.*, system.*)

        lines = [
            "#pragma once",
            "// Auto-generated by generate_ui.py \u2014 DO NOT EDIT",
            "",
            "#include <cstdint>",
            "#include <cstddef>",
            "",
            f"// SharedState auto-capacity: {total_manifest_keys} manifest keys + 32 runtime margin",
            f"#define MODESP_MAX_STATE_ENTRIES {capacity}",
            "",
            "namespace modesp::gen {",
            "",
            "struct StateMeta {",
            "    const char* key;",
            '    const char* type;     // "float", "int", "bool", "string"',
            "    bool writable;",
            "    bool persist;",
            "    float min_val;",
            "    float max_val;",
            "    float step;",
            "    float default_val;",
            "};",
            "",
        ]

        # Include readwrite keys AND read-only keys with persist=true
        rw_entries = []
        for m in manifests:
            for key, info in m.get("state", {}).items():
                if info.get("access") == "readwrite" or info.get("persist", False):
                    rw_entries.append((key, info))

        lines.append("static constexpr StateMeta STATE_META[] = {")
        if rw_entries:
            for key, info in rw_entries:
                stype = info.get("type", "float")
                writable = "true" if info.get("access") == "readwrite" else "false"
                persist = "true" if info.get("persist", False) else "false"
                # Для keys з options — min/max обчислюються з values
                options = info.get("options")
                if options:
                    values = [opt["value"] for opt in options]
                    min_v = float(min(values))
                    max_v = float(max(values))
                    step_v = 1.0
                else:
                    min_v = float(info.get("min", 0.0))
                    max_v = float(info.get("max", 0.0))
                    step_v = float(info.get("step", 1.0))
                default_v = float(info.get("default", 0.0))
                lines.append(
                    f'    {{"{key}", "{stype}", {writable}, {persist}, '
                    f'{min_v}f, {max_v}f, {step_v}f, {default_v}f}},')
        else:
            # Empty array fallback — avoid zero-size array in C++
            lines.append('    {"", "", false, false, 0.0f, 0.0f, 0.0f, 0.0f},  // placeholder')
        lines.append("};")
        lines.append(
            f"static constexpr size_t STATE_META_COUNT = "
            f"{max(len(rw_entries), 1) if not rw_entries else len(rw_entries)};")
        lines.append("")

        # Lookup helper
        lines.extend([
            "// Lookup helper (linear search \u2014 small array, compile-time size)",
            "inline const StateMeta* find_state_meta(const char* key) {",
            "    for (size_t i = 0; i < STATE_META_COUNT; i++) {",
            "        const char* a = STATE_META[i].key;",
            "        const char* b = key;",
            "        while (*a && *a == *b) { a++; b++; }",
            "        if (*a == *b) return &STATE_META[i];",
            "    }",
            "    return nullptr;",
            "}",
            "",
            "} // namespace modesp::gen",
            "",
        ])

        return "\n".join(lines)


class MqttTopicsGenerator:
    """Generates generated/mqtt_topics.h"""

    def generate(self, manifests):
        pub_keys = []
        sub_keys = []
        for m in manifests:
            mqtt = m.get("mqtt", {})
            pub_keys.extend(mqtt.get("publish", []))
            sub_keys.extend(mqtt.get("subscribe", []))

        lines = [
            "#pragma once",
            "// Auto-generated by generate_ui.py \u2014 DO NOT EDIT",
            "",
            "namespace modesp::gen {",
            "",
        ]

        # Publish
        lines.append("static constexpr const char* MQTT_PUBLISH[] = {")
        if pub_keys:
            for key in pub_keys:
                lines.append(f'    "{key}",')
        else:
            lines.append('    "",  // empty')
        lines.append("};")
        lines.append(f"static constexpr size_t MQTT_PUBLISH_COUNT = {len(pub_keys)};")
        lines.append("")

        # Subscribe
        lines.append("static constexpr const char* MQTT_SUBSCRIBE[] = {")
        if sub_keys:
            for key in sub_keys:
                lines.append(f'    "{key}",')
        else:
            lines.append('    "",  // empty')
        lines.append("};")
        lines.append(f"static constexpr size_t MQTT_SUBSCRIBE_COUNT = {len(sub_keys)};")
        lines.append("")
        lines.append("} // namespace modesp::gen")
        lines.append("")

        return "\n".join(lines)


class EventTypesGenerator:
    """Generates docs/event_types.json — таблиця типів подій журналу.

    Джерело істини — enum EventType у datalogger_module.h: саме ці номери
    лежать у флеші польових пристроїв і приїжджають у backfill як поле `ty`.
    Хмара підписує архівні події за цією таблицею, тож файл комітиться в repo
    і звіряється в CI з обох боків.

    Імʼя типу виводиться механічно (EVENT_ прибирається, решта в нижній
    регістр), крім випадків з анотацією `@cloud <name>` — вона потрібна там,
    де скорочення в C++ треба розгорнути в читабельне імʼя (CONT_RUN →
    continuous_run).
    """

    HEADER = PROJECT_ROOT / "modules" / "datalogger" / "include" / "datalogger_module.h"
    VERSION = 1

    ENUM_RE = re.compile(r"enum\s+EventType\s*:\s*uint8_t\s*\{(.*?)\};", re.S)
    ENTRY_RE = re.compile(
        r"^\s*(EVENT_[A-Z0-9_]+)\s*=\s*(\d+)\s*,?(?:\s*(?://|///<)(.*))?$")
    CLOUD_RE = re.compile(r"@cloud\s+([a-z][a-z0-9_]*)")

    def parse(self, header_path=None):
        """Парсить enum → {id: name}. Кидає ValueError на розбіжності."""
        path = Path(header_path) if header_path else self.HEADER
        text = path.read_text(encoding="utf-8")

        m = self.ENUM_RE.search(text)
        if not m:
            raise ValueError(f"enum EventType не знайдено у {path}")

        types = {}
        symbols = {}
        for line in m.group(1).splitlines():
            entry = self.ENTRY_RE.match(line)
            if not entry:
                continue
            symbol, raw_id, comment = entry.group(1), entry.group(2), entry.group(3) or ""
            type_id = int(raw_id)

            if type_id in types:
                raise ValueError(
                    f"Дубльований номер типу події {type_id}: "
                    f"{symbols[type_id]} і {symbol}")

            cloud = self.CLOUD_RE.search(comment)
            name = cloud.group(1) if cloud else symbol[len("EVENT_"):].lower()

            if name in types.values():
                dup = next(k for k, v in types.items() if v == name)
                raise ValueError(
                    f"Дубльоване імʼя типу події '{name}': {dup} і {type_id}")

            types[type_id] = name
            symbols[type_id] = symbol

        if not types:
            raise ValueError(f"enum EventType порожній у {path}")

        missing = [n for n in range(1, max(types) + 1) if n not in types]
        if missing:
            raise ValueError(f"Пропущені номери типів подій: {missing}")

        return types

    @staticmethod
    def check_frozen(types, committed):
        """Звіряє свіжу таблицю з уже закомміченою.

        Номер типу — контракт із прошитими пристроями: у флеші польових
        контролерів лежать записи зі старими номерами, а хмара підписує архів
        за цією таблицею. Тому наявні записи мінятися не можуть — лише
        додаватися нові. Повертає список порушень (порожній = все гаразд).
        """
        violations = []
        old_types = (committed or {}).get("types", {})
        for raw_id, old_name in sorted(old_types.items(), key=lambda kv: int(kv[0])):
            type_id = int(raw_id)
            if type_id not in types:
                violations.append(
                    f"тип {type_id} ('{old_name}') зник з enum EventType — "
                    f"номери можна лише додавати")
            elif types[type_id] != old_name:
                violations.append(
                    f"тип {type_id} перейменовано: '{old_name}' → "
                    f"'{types[type_id]}' — номер уже у флеші польових пристроїв")
        return violations

    def generate(self, header_path=None, committed=None):
        types = self.parse(header_path)

        violations = self.check_frozen(types, committed)
        if violations:
            raise ValueError(
                "таблиця типів подій розійшлася з docs/event_types.json:\n  - "
                + "\n  - ".join(violations))

        doc = {
            "version": self.VERSION,
            "_comment": ("Generated from enum EventType in "
                         "modules/datalogger/include/datalogger_module.h. "
                         "Numbers are a contract with flashed field devices: "
                         "append only, never renumber."),
            "types": {str(k): types[k] for k in sorted(types)},
        }
        return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


class DisplayScreensGenerator:
    """Generates generated/display_screens.h for LCD/OLED menus."""

    def generate(self, manifests):
        main_values = []
        menu_items = []

        for m in manifests:
            display = m.get("display", {})
            mv = display.get("main_value")
            if mv:
                main_values.append({
                    "module": m["module"],
                    "key": mv["key"],
                    "format": mv.get("format", "%s"),
                })
            for item in display.get("menu_items", []):
                menu_items.append({
                    "label": item["label"],
                    "key": item["key"],
                })

        lines = [
            "#pragma once",
            "// Auto-generated by generate_ui.py \u2014 DO NOT EDIT",
            "",
            "#include <cstddef>",
            "",
            "namespace modesp::gen {",
            "",
            "struct DisplayMainValue {",
            "    const char* module;",
            "    const char* key;",
            "    const char* format;",
            "};",
            "",
            "struct DisplayMenuItem {",
            "    const char* label;",
            "    const char* key;",
            "};",
            "",
        ]

        # Main values
        lines.append("static constexpr DisplayMainValue MAIN_VALUES[] = {")
        if main_values:
            for v in main_values:
                lines.append(
                    f'    {{"{v["module"]}", "{v["key"]}", "{v["format"]}"}},')
        else:
            lines.append('    {"", "", ""},  // empty')
        lines.append("};")
        lines.append(f"static constexpr size_t MAIN_VALUES_COUNT = {len(main_values)};")
        lines.append("")

        # Menu items
        lines.append("static constexpr DisplayMenuItem MENU_ITEMS[] = {")
        if menu_items:
            for item in menu_items:
                lines.append(f'    {{"{item["label"]}", "{item["key"]}"}},')
        else:
            lines.append('    {"", ""},  // empty')
        lines.append("};")
        lines.append(f"static constexpr size_t MENU_ITEMS_COUNT = {len(menu_items)};")
        lines.append("")
        lines.append("} // namespace modesp::gen")
        lines.append("")

        return "\n".join(lines)


class FeaturesConfigGenerator:
    """Generates generated/features_config.h — constexpr feature flags."""

    def generate(self, manifests, resolver):
        """Generate features_config.h with active feature flags."""
        all_features = resolver.resolve_all(manifests)

        lines = [
            "#pragma once",
            "// Auto-generated by generate_ui.py — DO NOT EDIT",
            "",
            "#include <cstddef>",
            "",
            "namespace modesp::gen {",
            "",
            "struct FeatureConfig {",
            "    const char* module;",
            "    const char* feature;",
            "    bool active;",
            "};",
            "",
        ]

        entries = []
        for mod_name in sorted(all_features.keys()):
            features = all_features[mod_name]
            for feat_name in sorted(features.keys()):
                active = "true" if features[feat_name] else "false"
                entries.append(
                    f'    {{"{mod_name}", "{feat_name}", {active}}}')

        lines.append("static constexpr FeatureConfig FEATURES[] = {")
        if entries:
            lines.append(",\n".join(entries) + ",")
        else:
            lines.append('    {"", "", false},  // placeholder')
        lines.append("};")
        lines.append(f"static constexpr size_t FEATURES_COUNT = {max(len(entries), 1) if not entries else len(entries)};")
        lines.append("")

        # Lookup helper
        lines.extend([
            "// Lookup helper — is feature active for module?",
            "inline bool is_feature_active(const char* module, const char* feature) {",
            "    for (size_t i = 0; i < FEATURES_COUNT; i++) {",
            "        // strcmp module",
            "        const char* a = FEATURES[i].module;",
            "        const char* b = module;",
            "        while (*a && *a == *b) { a++; b++; }",
            "        if (*a != *b) continue;",
            "        // strcmp feature",
            "        a = FEATURES[i].feature;",
            "        b = feature;",
            "        while (*a && *a == *b) { a++; b++; }",
            "        if (*a == *b) return FEATURES[i].active;",
            "    }",
            "    return false;  // unknown feature → inactive",
            "}",
            "",
            "} // namespace modesp::gen",
            "",
        ])

        return "\n".join(lines)


# ═══════════════════════════════════════════════════════════════
#  Main
# ═══════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(description="ModESP v4 UI & Code Generator")
    parser.add_argument("--project", type=Path,
                        default=PROJECT_ROOT / "project.json",
                        help="Path to project.json")
    parser.add_argument("--modules-dir", type=Path,
                        default=PROJECT_ROOT / "modules",
                        help="Path to modules directory")
    parser.add_argument("--drivers-dir", type=Path,
                        default=PROJECT_ROOT / "drivers",
                        help="Path to drivers directory")
    parser.add_argument("--output-data", type=Path,
                        default=PROJECT_ROOT / "data",
                        help="Output path for data files (ui.json)")
    parser.add_argument("--output-gen", type=Path,
                        default=PROJECT_ROOT / "generated",
                        help="Output path for generated C++ headers")
    parser.add_argument("--minify", action="store_true",
                        help="Minify ui.json output")
    args = parser.parse_args()

    print("=" * 60)
    print("  ModESP v4 \u2014 UI & Code Generator")
    print("=" * 60)

    # Load project config
    if not args.project.exists():
        print(f"ERROR: {args.project} not found")
        sys.exit(1)

    with open(args.project, "r", encoding="utf-8") as f:
        project = json.load(f)

    print(f"\nProject: {project.get('project', '?')} v{project.get('version', '?')}")
    print(f"Modules: {', '.join(project.get('modules', []))}")

    # Load and validate module manifests
    print("\nLoading module manifests...")
    validator = ManifestValidator()
    loader = ManifestLoader(args.modules_dir, validator)
    manifests = loader.load_all(project.get("modules", []))

    # Load and validate driver manifests
    print("\nLoading driver manifests...")
    drv_validator = DriverManifestValidator()
    drv_loader = DriverManifestLoader(args.drivers_dir, drv_validator)
    driver_manifests = drv_loader.load_required(manifests)

    # Cross-validate module <-> driver
    cross_errors = []
    cross_warnings = []
    cross_validate(manifests, driver_manifests, cross_errors, cross_warnings)

    # Load board.json and bindings.json for bindings page
    board = None
    bindings = None
    board_path = args.output_data / "board.json"
    bindings_path = args.output_data / "bindings.json"
    if board_path.exists():
        with open(board_path, "r", encoding="utf-8") as f:
            board = json.load(f)
    if bindings_path.exists():
        with open(bindings_path, "r", encoding="utf-8") as f:
            bindings = json.load(f)

    # Print validation results
    print("\nValidating...")
    ok = validator.report()

    if not drv_validator.report():
        ok = False

    for w in cross_warnings:
        print(f"  WARNING: {w}")
    for e in cross_errors:
        print(f"  ERROR: {e}")
        ok = False

    if not ok:
        print("\nERROR: Validation failed. Fix errors above.")
        sys.exit(1)
    print("  All checks passed.")

    # Create FeatureResolver if bindings available
    resolver = None
    if bindings:
        equipment_manifest = None
        for m in manifests:
            if m.get("module") == "equipment":
                equipment_manifest = m
                break
        if equipment_manifest:
            resolver = FeatureResolver(bindings, equipment_manifest)
            all_features = resolver.resolve_all(manifests)
            print("\nFeatures:")
            for mod_name, features in sorted(all_features.items()):
                active = [f for f, v in features.items() if v]
                inactive = [f for f, v in features.items() if not v]
                if active:
                    print(f"  {mod_name}: {', '.join(active)}")
                if inactive:
                    print(f"  {mod_name} (disabled): {', '.join(inactive)}")

    # Generate ui.json
    print("\nGenerating files...")
    ui_gen = UIJsonGenerator()
    ui_schema = ui_gen.generate(project, manifests, driver_manifests,
                                board, bindings, resolver)

    data_dir = args.output_data
    gen_dir = args.output_gen
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(gen_dir, exist_ok=True)

    files_written = 0

    # 1. ui.json
    ui_json_path = data_dir / "ui.json"
    with open(ui_json_path, "w", encoding="utf-8") as f:
        if args.minify:
            json.dump(ui_schema, f, ensure_ascii=False, separators=(',', ':'))
        else:
            json.dump(ui_schema, f, ensure_ascii=False, indent=2)
    ui_size = os.path.getsize(ui_json_path)
    print(f"  + {ui_json_path} ({len(ui_schema['pages'])} pages, {ui_size} bytes)")
    files_written += 1

    # 2. state_meta.h
    meta_gen = StateMetaGenerator()
    meta_h = meta_gen.generate(manifests)
    meta_path = gen_dir / "state_meta.h"
    with open(meta_path, "w", encoding="utf-8") as f:
        f.write(meta_h)
    print(f"  + {meta_path}")
    files_written += 1

    # 3. mqtt_topics.h
    mqtt_gen = MqttTopicsGenerator()
    mqtt_h = mqtt_gen.generate(manifests)
    mqtt_path = gen_dir / "mqtt_topics.h"
    with open(mqtt_path, "w", encoding="utf-8") as f:
        f.write(mqtt_h)
    print(f"  + {mqtt_path}")
    files_written += 1

    # 4. display_screens.h
    display_gen = DisplayScreensGenerator()
    display_h = display_gen.generate(manifests)
    display_path = gen_dir / "display_screens.h"
    with open(display_path, "w", encoding="utf-8") as f:
        f.write(display_h)
    print(f"  + {display_path}")
    files_written += 1

    # 4b. docs/event_types.json — контракт таблиці типів подій з хмарою
    evt_gen = EventTypesGenerator()
    evt_path = PROJECT_ROOT / "docs" / "event_types.json"
    committed = None
    if evt_path.exists():
        try:
            with open(evt_path, "r", encoding="utf-8") as f:
                committed = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            print(f"WARNING: не вдалося прочитати {evt_path} для звірки: {e}")
    try:
        evt_json = evt_gen.generate(committed=committed)
    except ValueError as e:
        print(f"ERROR: event_types.json: {e}")
        sys.exit(1)
    evt_path.parent.mkdir(parents=True, exist_ok=True)
    with open(evt_path, "w", encoding="utf-8") as f:
        f.write(evt_json)
    print(f"  + {evt_path}")
    files_written += 1

    # 5. features_config.h (only if resolver available)
    if resolver:
        feat_gen = FeaturesConfigGenerator()
        feat_h = feat_gen.generate(manifests, resolver)
        feat_path = gen_dir / "features_config.h"
        with open(feat_path, "w", encoding="utf-8") as f:
            f.write(feat_h)
        print(f"  + {feat_path}")
        files_written += 1
    else:
        # Generate empty fallback so C++ compiles without bindings
        feat_path = gen_dir / "features_config.h"
        with open(feat_path, "w", encoding="utf-8") as f:
            f.write("#pragma once\n"
                    "// Auto-generated by generate_ui.py — DO NOT EDIT\n"
                    "// No bindings.json found — all features default to false\n\n"
                    "#include <cstddef>\n\n"
                    "namespace modesp::gen {\n\n"
                    "struct FeatureConfig {\n"
                    "    const char* module;\n"
                    "    const char* feature;\n"
                    "    bool active;\n"
                    "};\n\n"
                    "static constexpr FeatureConfig FEATURES[] = {\n"
                    '    {"", "", false},  // placeholder\n'
                    "};\n"
                    "static constexpr size_t FEATURES_COUNT = 0;\n\n"
                    "inline bool is_feature_active(const char*, const char*) {\n"
                    "    return false;\n"
                    "}\n\n"
                    "} // namespace modesp::gen\n")
        print(f"  + {feat_path} (fallback — no bindings)")
        files_written += 1

    # ── i18n: build language packs ───────────────────────────
    i18n_out = args.output_data / "www" / "i18n"
    i18n_out.mkdir(exist_ok=True)

    # Discover available languages from module i18n files
    available_langs = set()
    for mod_name in project.get("modules", []):
        i18n_dir = args.modules_dir / mod_name / "i18n"
        if i18n_dir.is_dir():
            for f in i18n_dir.glob("*.json"):
                available_langs.add(f.stem)

    for lang in sorted(available_langs):
        merged = {}
        # Merge per-module i18n files
        for mod_name in project.get("modules", []):
            i18n_file = args.modules_dir / mod_name / "i18n" / f"{lang}.json"
            if i18n_file.is_file():
                with open(i18n_file, "r", encoding="utf-8") as f:
                    mod_i18n = json.load(f)
                merged.update(mod_i18n)

        # Merge system strings (per-language)
        sys_i18n_path = args.output_data / "i18n" / f"system_{lang}.json"
        sys_i18n = {}
        if sys_i18n_path.is_file():
            with open(sys_i18n_path, "r", encoding="utf-8") as f:
                sys_i18n = json.load(f)
            # System strings use UA key → EN value format
            for ua_key, en_val in sys_i18n.items():
                merged[f"sys.{ua_key}"] = en_val

        # Also include chrome strings from webui/src/i18n/{lang}.js if exists
        chrome_path = PROJECT_ROOT / "webui" / "src" / "i18n" / f"{lang}.js"
        # Chrome strings stay in JS files (imported by Svelte), not merged here

        # Build flat reverse map: every EN value keyed by its UA original
        reverse = {}

        # Simple approach: scan ALL values in merged dict
        # and create reverse entries for any value found in ui.json
        all_ua_texts = set()
        for page in ui_schema.get("pages", []):
            if page.get("title"): all_ua_texts.add(page["title"])
            for card in page.get("cards", []):
                for f in ("title", "subtitle"):
                    if card.get(f): all_ua_texts.add(card[f])
                for w in card.get("widgets", []):
                    for f in ("description", "unit", "on_label", "off_label", "label", "confirm", "disabled_hint"):
                        if w.get(f): all_ua_texts.add(w[f])
                    for opt in w.get("options", []):
                        if opt.get("label"): all_ua_texts.add(opt["label"])
                        if opt.get("disabled_hint"): all_ua_texts.add(opt["disabled_hint"])
                    if w.get("actions"):
                        for a in w["actions"]:
                            if a.get("label"): all_ua_texts.add(a["label"])
                            if a.get("confirm"): all_ua_texts.add(a["confirm"])

        # For each UA text in ui.json, find ANY value in merged that matches
        # Build inverted index: EN value → structured key
        en_to_ua = {}  # structured_key → EN value
        for k, v in merged.items():
            en_to_ua[k] = v

        # Now: for each UA text, search module i18n files for a match
        # Module i18n files map structured_key → EN, and we know the UA text
        # We need: UA text → EN text
        # Strategy: for each module, load its i18n and its manifest to build UA→EN
        for mod_name in project.get("modules", []):
            mf_path = args.modules_dir / mod_name / "manifest.json"
            i18n_file = args.modules_dir / mod_name / "i18n" / f"{lang}.json"
            if not mf_path.is_file() or not i18n_file.is_file():
                continue
            with open(mf_path, "r", encoding="utf-8") as f:
                mf = json.load(f)
            with open(i18n_file, "r", encoding="utf-8") as f:
                mod_en = json.load(f)

            # State descriptions
            for key, info in mf.get("state", {}).items():
                for field in ("description", "unit", "on_label", "off_label"):
                    ua = info.get(field, "")
                    ek = f"state.{key}.{field}"
                    if ua and ek in mod_en:
                        reverse[ua] = mod_en[ek]
                # Options
                for opt in info.get("options", []):
                    ua = opt.get("label", "")
                    ek = f"state.{key}.options.{opt.get('value','')}"
                    if ua and ek in mod_en:
                        reverse[ua] = mod_en[ek]

            # UI page/card titles
            ui = mf.get("ui", {})
            pk = f"page.{mod_name}.title"
            if ui.get("page") and pk in mod_en:
                reverse[ui["page"]] = mod_en[pk]
            for ci, card in enumerate(ui.get("cards", [])):
                cid = card.get("id", f"card{ci}")
                for field in ("title", "subtitle"):
                    ua = card.get(field, "")
                    ek = f"card.{mod_name}.{cid}.{field}"
                    if ua and ek in mod_en:
                        reverse[ua] = mod_en[ek]
                # Widget labels
                for w in card.get("widgets", []):
                    for field in ("label", "confirm"):
                        ua = w.get(field, "")
                        ek = f"widget.{w.get('key','')}.{field}"
                        if ua and ek in mod_en:
                            reverse[ua] = mod_en[ek]

            # Constraints disabled_hint
            for key, c in mf.get("constraints", {}).items():
                for val_str, rule in c.get("values", {}).items():
                    ua = rule.get("disabled_hint", "")
                    ek = f"constraint.{key}.{val_str}.disabled_hint"
                    if ua and ek in mod_en:
                        reverse[ua] = mod_en[ek]

        # System strings (UA key → translated value)
        for ua_key, trans_val in sys_i18n.items():
            reverse[ua_key] = trans_val
        # Merge reverse into strings (frontend uses this for card/page titles)
        merged.update(reverse)

        # Write merged language pack
        lang_pack = {
            "lang": lang,
            "version": 1,
            "keys": len(merged),
            "strings": merged,
        }
        out_path = i18n_out / f"{lang}.json"
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(lang_pack, f, ensure_ascii=False, separators=(",", ":"))
        print(f"  + {out_path} ({len(merged)} keys, {out_path.stat().st_size} bytes)")
        files_written += 1

    # Write i18n manifest
    i18n_manifest = {"languages": ["uk"] + sorted(available_langs), "default": "uk"}
    manifest_path = i18n_out / "manifest.json"
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(i18n_manifest, f, ensure_ascii=False, indent=2)
    print(f"  + {manifest_path} (languages: {i18n_manifest['languages']})")
    files_written += 1

    # Validate: check that module i18n covers all translatable fields
    _translatable = set()
    for page in ui_schema.get("pages", []):
        for card in page.get("cards", []):
            for w in card.get("widgets", []):
                i18n_key = w.get("i18n_key")
                if i18n_key:
                    _translatable.add(i18n_key + ".description")
    # Simple coverage report
    for lang in sorted(available_langs):
        lang_file = i18n_out / f"{lang}.json"
        if lang_file.is_file():
            with open(lang_file, "r", encoding="utf-8") as f:
                pack = json.load(f)
            keys = set(pack.get("strings", {}).keys())
            # Count state description keys
            desc_keys = {k for k in keys if k.startswith("state.") and k.endswith(".description")}
            # ASCII-маркер замість ✓ — інакше cp1251-консоль (укр. локаль Windows)
            # ламає вивід idf.py при configure: UnicodeEncodeError на U+2713.
            print(f"  + {lang}: {len(keys)} keys ({len(desc_keys)} descriptions)")

    # Summary
    total_keys = sum(len(m.get("state", {})) for m in manifests)
    total_widgets = sum(
        sum(len(c.get("widgets", []))
            for c in m.get("ui", {}).get("cards", []))
        for m in manifests
    )
    print(f"\n{'=' * 60}")
    print(f"  {len(manifests)} modules, {total_keys} state keys, "
          f"{len(ui_schema['pages'])} pages, {files_written} files generated")
    print(f"{'=' * 60}")


if __name__ == "__main__":
    main()
