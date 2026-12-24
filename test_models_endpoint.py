#!/usr/bin/env python3
"""测试修改后的 /v1/models 端点"""

import json
import importlib.resources

from codebuddy_proxy.backend_profile import DOMESTIC_PROFILE


def load_packaged_config():
    """Load the domestic catalog through the same package resource as runtime."""

    resource = importlib.resources.files("codebuddy_proxy").joinpath(
        DOMESTIC_PROFILE.models_resource
    )
    with resource.open("r", encoding="utf-8") as config_stream:
        return json.load(config_stream)


def test_local_config():
    """Verify that the packaged catalog contains a usable model list."""
    models = load_packaged_config()["models"]
    assert isinstance(models, list) and models


def test_model_fields():
    """Require distinct model identifiers and nonempty display names."""
    models = load_packaged_config()["models"]
    assert all(model["id"] and model["name"] for model in models)
    assert len({model["id"] for model in models}) == len(models)


def test_codex_format_simulation():
    """Exercise the same normalization and conversion used for the catalog."""
    from codebuddy_proxy.__main__ import model_to_codex_format, normalize_model_format

    for model in load_packaged_config()["models"]:
        converted = model_to_codex_format(normalize_model_format(model))
        assert converted["slug"] == model["id"]
        assert converted["display_name"] == model["name"]


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__]))
