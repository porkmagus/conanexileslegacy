"""The image-attribution and base-label tools: parsing and checks, no Docker."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"tools_{name}", ROOT / "tools" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_docker_size_parsing() -> None:
    inventory = _load("image_inventory")
    assert inventory.parse_size("0B") == 0
    assert inventory.parse_size("583kB") == 583_000
    assert inventory.parse_size("597MB") == 597_000_000
    assert inventory.parse_size("1.2GB") == 1_200_000_000
    assert inventory.parse_size("nonsense") == 0


def test_markdown_report_carries_the_evidence() -> None:
    inventory = _load("image_inventory")
    report = {
        "schema": 1,
        "label": "candidate",
        "image": "conanexileslegacy:ci",
        "size_bytes": 2_681_560_739,
        "layers_total_bytes": 2_681_000_000,
        "labels": {
            "org.opencontainers.image.base.name": "docker.io/library/ubuntu:26.04",
            "org.opencontainers.image.base.digest": "sha256:" + "a" * 64,
        },
        "os": "Ubuntu 26.04.1 LTS",
        "version_id": "26.04",
        "python": "Python 3.14.4",
        "wine": "wine-10.0",
        "age": "1.2.1",
        "layers": [{"size_bytes": 2_600_000_000, "created_by": "RUN apt-get install"}],
        "packages": [{"name": "wine", "version": "10.0", "arch": "all", "installed_kb": 1024}],
        "du": {"/usr/lib/wine": 2_000_000_000},
        "absent": ["/root/.cache"],
        "venv": [{"name": "boto3", "version": "1.44.23"}],
    }
    text = inventory.markdown(report)
    assert "candidate" in text
    assert "2681.6 MB" in text
    assert "Ubuntu 26.04.1 LTS" in text
    assert "boto3==1.44.23" in text
    assert "`/root/.cache` | absent" in text


def test_base_label_check_matches_and_detects_drift() -> None:
    check = _load("check_base_labels")
    digest = "sha256:" + "a" * 64
    good = (
        f"FROM ubuntu:26.04\n"
        f"ARG UBUNTU_IMAGE=ubuntu:26.04@{digest}\n"
        "ARG BASE_NAME=ubuntu:26.04\n"
        f"ARG BASE_DIGEST={digest}\n"
        "FROM ubuntu:26.04 AS runtime\n"
        "ARG BASE_NAME\n"
        "ARG BASE_DIGEST\n"
        'LABEL org.opencontainers.image.base.name="docker.io/library/${BASE_NAME}" \\\n'
        '      org.opencontainers.image.base.digest="${BASE_DIGEST}"\n'
    )
    assert check.verify(good) == []
    drifted = good.replace(f"ARG BASE_DIGEST={digest}", "ARG BASE_DIGEST=sha256:" + "b" * 64)
    assert check.verify(drifted)
    floating = good.replace(f"@{digest}", "")
    assert check.verify(floating)
