#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
# /// script
# requires-python = ">=3.11"
# dependencies = ["PyYAML>=6.0.2,<7"]
# ///
"""Stage personal CPA artifacts without editing shared defaults.

Run with ``uv run tools/prepare_local.py`` from the sample directory.
"""

from __future__ import annotations

from copy import deepcopy
import json
import logging
from pathlib import Path
import shutil
import sys
import tempfile

import yaml

LOGGER = logging.getLogger(__name__)
ARTIFACT_KEYS = ("helmChart", "clusterArmTemplate", "uiDefinition")
COPY_EXCLUDES = shutil.ignore_patterns(
    ".local", ".git", ".venv", "__pycache__", ".pytest_cache",
    ".env", ".env.*", "*.local.*", "*.swp", "*~",
)


def _mapping(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ValueError(f"{label} must be a mapping with string keys.")
    return value


def _read_yaml(path: Path) -> dict[str, object]:
    return _mapping(yaml.safe_load(path.read_text(encoding="utf-8")), str(path))


def _merge(
    defaults: dict[str, object], overrides: dict[str, object], label: str,
) -> dict[str, object]:
    merged = deepcopy(defaults)
    for key, value in overrides.items():
        path = f"{label}.{key}"
        original = defaults.get(key)
        if original == "DONOTMODIFY" and value != original:
            raise ValueError(f"{path} is populated by Marketplace; leave DONOTMODIFY intact.")
        if isinstance(original, dict):
            merged[key] = _merge(original, _mapping(value, path), path)
        else:
            merged[key] = deepcopy(value)
    return merged


def _artifact_path(sample: Path, value: object, label: str) -> Path:
    if not isinstance(value, str) or Path(value).is_absolute():
        raise ValueError(f"{label} must be a relative path inside the sample.")
    path = (sample / value).resolve()
    if not path.is_relative_to(sample.resolve()) or path == sample.resolve():
        raise ValueError(f"{label} must stay inside the sample.")
    if ".local" in path.relative_to(sample.resolve()).parts:
        raise ValueError(f"{label} must not reference personal .local files.")
    return path


def prepare_bundle(sample: Path) -> Path:
    """Merge local overrides into a fresh bundle and return its build directory.

    Inputs are read from ``.local/config.yaml``. Generated files remain under
    ``.local/``; source artifacts are never modified.
    """
    local = sample / ".local"
    config = _read_yaml(local / "config.yaml")
    unknown = config.keys() - {"manifest", "values", "parameters"}
    if unknown:
        raise ValueError(f"Unknown local configuration sections: {', '.join(sorted(unknown))}.")

    manifest = _read_yaml(sample / "manifest.yaml")
    manifest_overrides = _mapping(config.get("manifest", {}), "manifest")
    unsupported = manifest_overrides.keys() - (manifest.keys() - set(ARTIFACT_KEYS))
    if unsupported:
        raise ValueError(
            "Manifest overrides cannot add keys or change artifact paths: "
            f"{', '.join(sorted(unsupported))}."
        )
    merged_manifest = _merge(manifest, manifest_overrides, "manifest")
    artifacts = {
        key: _artifact_path(sample, manifest[key], key) for key in ARTIFACT_KEYS
    }
    chart = artifacts["helmChart"]
    merged_values = _merge(
        _read_yaml(chart / "values.yaml"),
        _mapping(config.get("values", {}), "values"),
        "values",
    )

    template = json.loads(artifacts["clusterArmTemplate"].read_text(encoding="utf-8"))
    parameters = _mapping(config.get("parameters", {}), "parameters")
    unknown_parameters = parameters.keys() - template["parameters"].keys()
    if unknown_parameters:
        raise ValueError(f"Unknown ARM parameters: {', '.join(sorted(unknown_parameters))}.")
    for name, entry in parameters.items():
        parameter = _mapping(entry, f"parameters.{name}")
        if set(parameter) not in ({"value"}, {"reference"}):
            raise ValueError(f"parameters.{name} must contain either value or reference.")
    parameter_json = json.dumps({
        "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#",
        "contentVersion": "1.0.0.0",
        "parameters": parameters,
    }, indent=2) + "\n"

    with tempfile.TemporaryDirectory(prefix=".prepare-", dir=local) as temporary:
        staging = Path(temporary)
        bundle = staging / "bundle"
        bundle.mkdir()
        for key, source in artifacts.items():
            target = bundle / source.relative_to(sample.resolve())
            target.parent.mkdir(parents=True, exist_ok=True)
            if key == "helmChart":
                shutil.copytree(source, target, ignore=COPY_EXCLUDES)
                (target / "values.yaml").write_text(
                    yaml.safe_dump(merged_values, sort_keys=False), encoding="utf-8",
                )
            else:
                shutil.copy2(source, target)
        (bundle / "manifest.yaml").write_text(
            yaml.safe_dump(merged_manifest, sort_keys=False), encoding="utf-8",
        )
        (staging / "parameters.json").write_text(parameter_json, encoding="utf-8")
        destination = local / staging.name.replace(".prepare-", "build-", 1)
        staging.rename(destination)
    return destination


def main() -> int:
    """Prepare a local build, reporting configuration and filesystem errors."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        build = prepare_bundle(Path(__file__).resolve().parents[1])
    except (ValueError, TypeError, KeyError, yaml.YAMLError) as error:
        LOGGER.error("Invalid local configuration: %s", error)
        return 2
    except OSError as error:
        LOGGER.error(
            "Could not prepare local bundle: %s. Create .local/config.yaml "
            "from local.example.yaml and check file permissions.", error,
        )
        return 1
    LOGGER.info("Prepared CPA bundle: %s", build / "bundle")
    LOGGER.info("Prepared ARM parameters: %s", build / "parameters.json")
    LOGGER.info("No deployment, publishing, or billing API calls were made.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
