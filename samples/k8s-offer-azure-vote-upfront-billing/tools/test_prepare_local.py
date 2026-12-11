# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
"""Tests for local override isolation and bundle preparation."""

import json
from pathlib import Path

import pytest
import yaml

from prepare_local import prepare_bundle


@pytest.fixture
def sample(tmp_path: Path) -> Path:
    """Create a minimal sample with the same artifact layout as the real one."""
    chart = tmp_path / "chart"
    chart.mkdir()
    (chart / "values.yaml").write_text(
        "replicaCount: 1\nglobal:\n  azure:\n"
        "    identity:\n      clientId: DONOTMODIFY\n"
        "    images:\n      frontend:\n        registry: shared.example\n        tag: stable\n"
        "      billing:\n        registry: shared.example\n        tag: billing-stable\n",
        encoding="utf-8",
    )
    (chart / "Chart.yaml").write_text(
        "apiVersion: v2\nname: test\nversion: 1.0.0\n", encoding="utf-8",
    )
    (tmp_path / "manifest.yaml").write_text(
        "applicationName: test\nregistryServer: shared.example\n"
        "helmChart: ./chart\nclusterArmTemplate: ./mainTemplate.json\n"
        "uiDefinition: ./createUIDefinition.json\n",
        encoding="utf-8",
    )
    (tmp_path / "mainTemplate.json").write_text(json.dumps({
        "parameters": {"clusterResourceName": {"type": "string"}},
        "variables": {"plan-name": "DONOTMODIFY"},
    }), encoding="utf-8")
    (tmp_path / "createUIDefinition.json").write_text("{}", encoding="utf-8")
    (tmp_path / ".local").mkdir()
    return tmp_path


def test_given_overrides_when_prepared_then_only_staged_artifacts_change(sample: Path) -> None:
    # Arrange
    originals = {
        path: path.read_bytes() for path in sample.rglob("*") if path.is_file()
    }
    (sample / ".local/config.yaml").write_text(
        "manifest:\n  registryServer: personal.example\n"
        "values:\n  global:\n    azure:\n      images:\n"
        "        frontend:\n          registry: personal.example\n"
        "        billing:\n          registry: billing.example\n          tag: billing-dev\n"
        "parameters:\n  clusterResourceName:\n    value: personal-cluster\n",
        encoding="utf-8",
    )

    # Act
    build = prepare_bundle(sample)
    values = yaml.safe_load((build / "bundle/chart/values.yaml").read_text())

    # Assert
    assert values["global"]["azure"]["images"]["frontend"] == {
        "registry": "personal.example", "tag": "stable",
    }
    assert values["global"]["azure"]["images"]["billing"] == {
        "registry": "billing.example", "tag": "billing-dev",
    }
    assert values["global"]["azure"]["identity"]["clientId"] == "DONOTMODIFY"
    assert yaml.safe_load((build / "bundle/manifest.yaml").read_text())["registryServer"] == "personal.example"
    assert json.loads((build / "parameters.json").read_text())["parameters"] == {
        "clusterResourceName": {"value": "personal-cluster"},
    }
    assert all(path.read_bytes() == content for path, content in originals.items())
    assert sorted(path.name for path in (build / "bundle").iterdir()) == [
        "chart", "createUIDefinition.json", "mainTemplate.json", "manifest.yaml",
    ]
    assert (build / "bundle/mainTemplate.json").read_bytes() == originals[sample / "mainTemplate.json"]


@pytest.mark.parametrize("config", [
    "",
    "values: [",
    "unexpected: {}\n",
    "values: null\n",
    "values:\n  global: replaced\n",
    "values:\n  global:\n    azure:\n      identity:\n        clientId: personal\n",
    "manifest:\n  helmChart: ../other\n",
    "parameters:\n  unknown:\n    value: test\n",
    "parameters:\n  clusterResourceName: personal-cluster\n",
])
def test_given_invalid_config_when_prepared_then_no_build_is_created(
    sample: Path, config: str,
) -> None:
    # Arrange
    (sample / ".local/config.yaml").write_text(config, encoding="utf-8")

    # Act / Assert
    with pytest.raises((ValueError, yaml.YAMLError)):
        prepare_bundle(sample)
    assert sorted(path.name for path in (sample / ".local").iterdir()) == ["config.yaml"]


def test_given_personal_chart_files_when_prepared_then_they_are_not_packaged(sample: Path) -> None:
    # Arrange
    chart = sample / "chart"
    (chart / ".local").mkdir()
    (chart / ".local/config.yaml").write_text("private: example\n", encoding="utf-8")
    (chart / ".env").write_text("PRIVATE=example\n", encoding="utf-8")
    (sample / ".local/config.yaml").write_text("{}", encoding="utf-8")

    # Act
    build = prepare_bundle(sample)

    # Assert
    assert sorted(path.name for path in (build / "bundle/chart").iterdir()) == [
        "Chart.yaml", "values.yaml",
    ]


def test_given_previous_build_when_prepared_again_then_outputs_are_independent(sample: Path) -> None:
    # Arrange
    config = sample / ".local/config.yaml"
    config.write_text("values:\n  replicaCount: 2\n", encoding="utf-8")
    first = prepare_bundle(sample)
    (first / "bundle/stale.txt").write_text("old output\n", encoding="utf-8")
    config.write_text("values:\n  replicaCount: 3\n", encoding="utf-8")

    # Act
    second = prepare_bundle(sample)

    # Assert
    assert first != second
    assert not (second / "bundle/stale.txt").exists()
    assert yaml.safe_load((first / "bundle/chart/values.yaml").read_text())["replicaCount"] == 2
    assert yaml.safe_load((second / "bundle/chart/values.yaml").read_text())["replicaCount"] == 3
