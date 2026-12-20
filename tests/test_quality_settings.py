"""Quality-routing and extraction-probe settings: defaults, validation and UI.

Mirrors the ``reranker_history`` pattern in ``test_config.py``,
``test_plugin_api.py`` and ``test_surfaces.py``: manifest defaults must match
``DEFAULTS``, ``load_settings`` normalizes booleans (garbage keeps the
default), the API refuses non-bool values before any write, and the desktop
pane renders a switch per setting with the correct default-checked logic.
"""

from __future__ import annotations

from pathlib import Path

from sluice import api
from sluice.config import DEFAULTS, load_settings, manifest_schema

ROOT = Path(__file__).resolve().parents[1]
DESKTOP = ROOT / "desktop" / "plugin.js"

QUALITY_KEYS = ("quality_routing", "extraction_probe")


class FakeContext:
    """The ``get_config`` surface ``load_settings`` uses."""

    def __init__(self, values: dict | None = None) -> None:
        self.values = dict(values or {})

    def get_config(self, key, default=None):
        return self.values.get(key, default)


def test_quality_defaults_match_manifest():
    assert DEFAULTS["quality_routing"] is True
    assert DEFAULTS["extraction_probe"] is False

    schema = manifest_schema()
    for key in QUALITY_KEYS:
        assert schema[key]["type"] == "bool", key
        assert schema[key]["default"] is DEFAULTS[key], key
        assert schema[key]["label"].strip(), key
        assert schema[key]["description"].strip(), key


def test_quality_manifest_descriptions_say_what_the_settings_do():
    schema = manifest_schema()

    quality = schema["quality_routing"]["description"].lower()
    assert "category" in quality
    assert "within tiers" in quality
    assert "auto" in quality
    assert "adaptive" in quality

    probe = schema["extraction_probe"]["description"].lower()
    assert "opt-in" in probe
    assert "local http" in probe
    assert "at most two" in probe
    assert "top candidates" in probe
    assert "robots" in probe
    assert "no browser" in probe
    assert "successful gemini" in probe


def test_quality_settings_are_normalized_on_load():
    loaded = load_settings(
        FakeContext({"quality_routing": "off", "extraction_probe": "on"})
    )
    assert loaded["quality_routing"] is False
    assert loaded["extraction_probe"] is True

    loaded = load_settings(
        FakeContext({"quality_routing": False, "extraction_probe": True})
    )
    assert loaded["quality_routing"] is False
    assert loaded["extraction_probe"] is True

    # Unrecognized values keep the shipped defaults, as reranker_history does.
    loaded = load_settings(
        FakeContext({"quality_routing": "maybe", "extraction_probe": "maybe"})
    )
    assert loaded["quality_routing"] is True
    assert loaded["extraction_probe"] is False

    loaded = load_settings(FakeContext({}))
    assert loaded["quality_routing"] is True
    assert loaded["extraction_probe"] is False


def test_quality_settings_validation_and_payload():
    written: list[dict] = []

    def writer(values):
        written.append(dict(values))
        return list(values)

    for values in (
        {"quality_routing": True},
        {"quality_routing": False},
        {"extraction_probe": True},
        {"extraction_probe": False},
        {"quality_routing": True, "extraction_probe": True},
    ):
        written.clear()
        result = api.save_settings_payload(values, writer=writer)
        assert result["ok"] is True, (values, result)
        assert written == [values]

    for values in (
        {"quality_routing": "true"},
        {"quality_routing": 1},
        {"quality_routing": None},
        {"extraction_probe": "false"},
        {"extraction_probe": 0},
        {"extraction_probe": None},
    ):
        written.clear()
        result = api.save_settings_payload(values, writer=writer)
        assert result["ok"] is False, (values, result)
        assert list(values)[0] in result["error"]
        assert written == [], f"refused values must not reach the writer: {values}"

    payload = api.settings_payload(settings=dict(DEFAULTS))
    for key in QUALITY_KEYS:
        assert key in payload["editable"], key
        assert payload["values"][key] == DEFAULTS[key], key
        assert payload["schema"][key]["type"] == "bool", key
        assert payload["schema"][key]["label"].strip(), key
        assert payload["schema"][key]["description"].strip(), key


def test_desktop_pane_exposes_quality_settings_switches():
    source = DESKTOP.read_text(encoding="utf-8")
    for key in QUALITY_KEYS:
        assert f"meta('{key}').label" in source, key
        assert f"meta('{key}').description" in source, key
        assert f"{{ ...prev, {key}: on }}" in source, key
    # Default-true reported like reranker_history; default-false only when on.
    assert "values.quality_routing !== false" in source
    assert "values.extraction_probe === true" in source
    # The probe is a Gemini-ranking feature, shown under the same modes as
    # reranker_history.
    probe_at = source.index("meta('extraction_probe')")
    window = source[probe_at - 300 : probe_at]
    assert "values.reranker_mode === 'gemini'" in window
    assert "values.reranker_mode === 'gemini_choice'" in window
