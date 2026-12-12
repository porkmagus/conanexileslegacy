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


def test_base_label_check_requires_in_stage_redeclaration() -> None:
    # A global ARG is only in scope for FROM until it is redeclared inside the
    # stage; without the redeclaration the label silently expands to empty.
    check = _load("check_base_labels")
    digest = "sha256:" + "a" * 64
    text = (
        f"ARG UBUNTU_IMAGE=ubuntu:26.04@{digest}\n"
        "ARG BASE_NAME=ubuntu:26.04\n"
        f"ARG BASE_DIGEST={digest}\n"
        "FROM ubuntu:26.04 AS runtime\n"
        'LABEL org.opencontainers.image.base.name="docker.io/library/${BASE_NAME}" \\\n'
        '      org.opencontainers.image.base.digest="${BASE_DIGEST}"\n'
    )
    problems = check.verify(text)
    assert sum("redeclared" in problem for problem in problems) == 2


def test_inner_inventory_parses_rows_without_docker() -> None:
    inventory = _load("image_inventory")
    rows = (
        "os\tUbuntu 26.04.1 LTS\t26.04\n"
        "python\tPython 3.14.4\n"
        "wine\twine-10.0\n"
        "age\t1.2.1\n"
        "pkg\twine\t10.0~repack-12ubuntu1\tamd64\t1024\n"
        "pkg\tbroken\t1.0\tamd64\tnot-a-number\n"
        "du\t/opt/conand/venv\t2500\n"
        "absent\t/root/.cache\n"
        "venv\tboto3\t1.44.23\n"
    )
    original = inventory._docker
    inventory._docker = lambda args, *, stdin=None: rows  # type: ignore[assignment]
    try:
        result = inventory.inner_inventory("ignored-image")
    finally:
        inventory._docker = original  # type: ignore[assignment]
    assert result["os"] == "Ubuntu 26.04.1 LTS"
    assert result["version_id"] == "26.04"
    assert result["wine"] == "wine-10.0"
    assert result["packages"][0]["name"] == "wine"
    assert result["packages"][1]["installed_kb"] == 0
    assert result["du"] == {"/opt/conand/venv": 2500 * 1024}
    assert result["absent"] == ["/root/.cache"]
    assert result["venv"] == [{"name": "boto3", "version": "1.44.23"}]


def test_layer_rows_use_the_same_size_parser() -> None:
    inventory = _load("image_inventory")
    history = "2.6GB\tRUN apt-get install\n0B\tCMD [\"serve\"]\n"
    original = inventory._docker
    inventory._docker = lambda args, *, stdin=None: history  # type: ignore[assignment]
    try:
        rows = inventory.layer_rows("ignored-image")
    finally:
        inventory._docker = original  # type: ignore[assignment]
    assert [row["size_bytes"] for row in rows] == [2_600_000_000, 0]
    assert rows[0]["created_by"] == "RUN apt-get install"
