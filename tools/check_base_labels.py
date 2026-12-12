#!/usr/bin/env python3
"""Keep the Dockerfile's base reference and its OCI labels in agreement.

Docker cannot derive ``BASE_NAME``/``BASE_DIGEST`` from ``UBUNTU_IMAGE``, so the
three are separate arguments. Dependabot bumps the ``FROM`` reference, and a
forgotten label would make every published image misdescribe its base. This check
turns that into a CI failure instead of a quiet lie.

    tools/check_base_labels.py src/Dockerfile
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

_ARG_RE = re.compile(r"^ARG\s+(UBUNTU_IMAGE|BASE_NAME|BASE_DIGEST)=(.*)$")
_LABEL_RE = re.compile(r'org\.opencontainers\.image\.base\.(name|digest)="([^"]*)"')


def parse(text: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for line in text.splitlines():
        match = _ARG_RE.match(line.strip())
        if match:
            found[match.group(1)] = match.group(2).strip().strip('"')
        label = _LABEL_RE.search(line)
        if label:
            found[f"label_{label.group(1)}"] = label.group(2)
    return found


def verify(text: str) -> list[str]:
    """Return the problems found in ``text``; empty means consistent."""
    values = parse(text)
    problems: list[str] = []
    reference = values.get("UBUNTU_IMAGE")
    if not reference:
        return ["no ARG UBUNTU_IMAGE line found"]
    name, _, digest = reference.partition("@")
    if not digest.startswith("sha256:"):
        problems.append(f"UBUNTU_IMAGE is not pinned by digest: {reference!r}")
    for key, expected in (("BASE_NAME", name), ("BASE_DIGEST", digest)):
        actual = values.get(key)
        if actual is None:
            problems.append(f"no ARG {key} line found")
        elif actual != expected:
            problems.append(f"{key}={actual!r} does not match UBUNTU_IMAGE ({expected!r})")
    label_name = values.get("label_name")
    if label_name is None:
        problems.append("no org.opencontainers.image.base.name label found")
    elif "${BASE_NAME}" in label_name:
        if not label_name.endswith("${BASE_NAME}"):
            problems.append(f"base.name label {label_name!r} does not end with ${{BASE_NAME}}")
    elif label_name.rsplit("/", 1)[-1] != name:
        problems.append(f"base.name label {label_name!r} does not end with {name!r}")
    label_digest = values.get("label_digest")
    if label_digest is None:
        problems.append("no org.opencontainers.image.base.digest label found")
    elif label_digest != "${BASE_DIGEST}" and label_digest != digest:
        problems.append(f"base.digest label {label_digest!r} is neither ${{BASE_DIGEST}} nor {digest!r}")
    # A global ARG is only in scope for FROM until it is redeclared inside the
    # stage; without the redeclaration the label expands to an empty string.
    last_from = text.rfind("\nFROM ")
    if last_from != -1:
        for key in ("ARG BASE_NAME", "ARG BASE_DIGEST"):
            if text.rfind(key) < last_from:
                problems.append(f"{key} must be redeclared inside the final stage or the label will be empty")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check Dockerfile base reference against its OCI labels")
    parser.add_argument("dockerfile", nargs="?", default="src/Dockerfile", type=Path)
    args = parser.parse_args(argv)
    problems = verify(args.dockerfile.read_text(encoding="utf-8"))
    if problems:
        print("base label check failed:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    print("base reference and OCI labels agree")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
