#!/usr/bin/env python3
"""Attribute an image's size to layers, packages and directories.

The point is to answer "why is this image bigger?" with data instead of a guess.
It reads three independent views:

* ``docker image inspect`` — the unpacked size and the OCI labels;
* ``docker history`` — one row per layer, in build order, with its unpacked size;
* a short script *inside* the image — OS/package inventory (``dpkg-query`` with
  ``Installed-Size``), the venv's installed distributions, and ``du`` of the
  directories that usually dominate.

Everything is emitted as one JSON document plus a markdown summary. Run it on the
same host for every image being compared, with the same Docker and BuildKit.

    tools/image_inventory.py --image conanexileslegacy:ci --json-out candidate.json
    tools/image_inventory.py --image conanexileslegacy:ci-control --label control
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

SCHEMA = 1
_SIZE_RE = re.compile(r"^\s*([0-9.]+)\s*([kMGTP]?B)\s*$")
_UNITS = {"B": 1, "kB": 1000, "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4, "PB": 1000**5}

# Directories worth measuring separately. Missing paths are reported as absent,
# not as zero: "not installed" and "installed but empty" are different answers.
WATCH_DIRS = (
    "/usr/lib/x86_64-linux-gnu/wine",
    "/usr/lib/i386-linux-gnu/wine",
    "/usr/lib/wine",
    "/usr/share/wine",
    "/opt/conand/venv",
    "/opt/steamcmd",
    "/usr/lib/python3.14",
    "/usr/lib/python3.13",
    "/usr/lib/python3.12",
    "/usr/share/locale",
    "/usr/share/doc",
    "/usr/share/man",
    "/var/lib/apt/lists",
    "/var/cache/apt",
    "/root/.cache",
    "/home/conan/.cache",
)

INNER_SCRIPT = r"""
set -u
. /etc/os-release
printf 'os\t%s\t%s\n' "$PRETTY_NAME" "$VERSION_ID"
printf 'python\t%s\n' "$(python3 -V 2>&1)"
printf 'wine\t%s\n' "$(wine --version 2>&1)"
printf 'age\t%s\n' "$(age --version 2>&1)"
dpkg-query -W -f='pkg\t${Package}\t${Version}\t${Architecture}\t${Installed-Size}\n' 2>/dev/null || true
for d in /usr/lib/x86_64-linux-gnu/wine /usr/lib/i386-linux-gnu/wine /usr/lib/wine /usr/share/wine \
         /opt/conand/venv /opt/steamcmd /usr/lib/python3.14 /usr/lib/python3.13 /usr/lib/python3.12 \
         /usr/share/locale /usr/share/doc /usr/share/man /var/lib/apt/lists /var/cache/apt \
         /root/.cache /home/conan/.cache; do
  if [ -e "$d" ]; then
    kb=$(du -sk "$d" 2>/dev/null | cut -f1)
    printf 'du\t%s\t%s\n' "$d" "${kb:-0}"
  else
    printf 'absent\t%s\n' "$d"
  fi
done
for info in /opt/conand/venv/lib/python*/site-packages/*.dist-info; do
  [ -d "$info" ] || continue
  base=$(basename "$info" .dist-info)
  name=${base%-*}
  version=${base##*-}
  printf 'venv\t%s\t%s\n' "$name" "$version"
done
"""


def parse_size(text: str) -> int:
    """Parse Docker's human size (``597MB``, ``1.2GB``, ``0B``) into bytes."""
    match = _SIZE_RE.match(text or "")
    if not match:
        return 0
    value, unit = float(match.group(1)), match.group(2)
    return int(value * _UNITS[unit])


def _docker(args: list[str], *, stdin: str | None = None) -> str:
    completed = subprocess.run(
        ["docker", *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise SystemExit(f"docker {' '.join(args)} failed: {completed.stderr.strip()[:400]}")
    return completed.stdout


def inspect_image(image: str) -> dict[str, object]:
    raw = _docker(["image", "inspect", image])
    data = json.loads(raw)[0]
    labels = data.get("Config", {}).get("Labels") or {}
    return {
        "image": image,
        "size_bytes": data.get("Size"),
        "labels": {key: labels[key] for key in sorted(labels)},
        "created": data.get("Created"),
    }


def layer_rows(image: str) -> list[dict[str, object]]:
    raw = _docker(["history", "--no-trunc", "--format", "{{.Size}}\t{{.CreatedBy}}", image])
    rows = []
    for line in raw.splitlines():
        size_text, _, command = line.partition("\t")
        rows.append({"size_bytes": parse_size(size_text), "created_by": command})
    return rows


def inner_inventory(image: str) -> dict[str, object]:
    raw = _docker(["run", "--rm", "-i", "--entrypoint", "bash", image, "-s"], stdin=INNER_SCRIPT)
    result: dict[str, object] = {"os": None, "version_id": None, "packages": [], "du": {}, "absent": [], "venv": []}
    for line in raw.splitlines():
        parts = line.split("\t")
        if not parts:
            continue
        kind = parts[0]
        if kind == "os" and len(parts) >= 3:
            result["os"], result["version_id"] = parts[1], parts[2]
        elif kind in {"python", "wine", "age"} and len(parts) >= 2:
            result[kind] = parts[1]
        elif kind == "pkg" and len(parts) >= 5:
            name, version, arch, installed_kb = parts[1], parts[2], parts[3], parts[4]
            try:
                kb = int(installed_kb)
            except ValueError:
                kb = 0
            result["packages"].append({"name": name, "version": version, "arch": arch, "installed_kb": kb})
        elif kind == "du" and len(parts) >= 3:
            try:
                result["du"][parts[1]] = int(parts[2]) * 1024
            except ValueError:
                result["du"][parts[1]] = 0
        elif kind == "absent" and len(parts) >= 2:
            result["absent"].append(parts[1])
        elif kind == "venv" and len(parts) >= 3:
            result["venv"].append({"name": parts[1], "version": parts[2]})
    result["packages"].sort(key=lambda item: -int(item["installed_kb"]))
    result["venv"].sort(key=lambda item: str(item["name"]))
    return result


def collect(image: str, label: str) -> dict[str, object]:
    info = inspect_image(image)
    layers = layer_rows(image)
    inner = inner_inventory(image)
    return {
        "schema": SCHEMA,
        "label": label,
        **info,
        "layers_total_bytes": sum(int(layer["size_bytes"]) for layer in layers),
        "layers": sorted(layers, key=lambda layer: -int(layer["size_bytes"])),
        **inner,
    }


def _mb(value: object) -> str:
    try:
        return f"{int(value) / 1000**2:.1f} MB"
    except (TypeError, ValueError):
        return "—"


def markdown(report: dict[str, object]) -> str:
    lines = [
        f"### {report['label']}",
        "",
        f"- image: `{report['image']}`",
        f"- unpacked size: **{_mb(report.get('size_bytes'))}** ({report.get('size_bytes')} bytes)",
        f"- layer total: {_mb(report.get('layers_total_bytes'))}",
        f"- base label: `{report.get('labels', {}).get('org.opencontainers.image.base.name', '—')}`",
        f"- base digest label: `{report.get('labels', {}).get('org.opencontainers.image.base.digest', '—')}`",
        f"- OS: {report.get('os')} ({report.get('version_id')})",
        f"- Python: `{report.get('python')}` · Wine: `{report.get('wine')}` · age: `{report.get('age')}`",
        "",
        "| layer (unpacked) | command |",
        "| --- | --- |",
    ]
    for layer in report["layers"]:
        command = str(layer["created_by"]).replace("|", "\\|")[:140]
        lines.append(f"| {_mb(layer['size_bytes'])} | `{command}` |")
    lines += ["", "| package | version | arch | installed |", "| --- | --- | --- | --- |"]
    for package in report["packages"][:25]:
        lines.append(
            f"| {package['name']} | {package['version']} | {package['arch']} | {_mb(int(package['installed_kb']) * 1024)} |"
        )
    lines += ["", "| directory | size |", "| --- | --- |"]
    for path, size in sorted(report["du"].items(), key=lambda item: -int(item[1])):
        lines.append(f"| `{path}` | {_mb(size)} |")
    for path in report["absent"]:
        lines.append(f"| `{path}` | absent |")
    if report["venv"]:
        lines += ["", "venv distributions: " + ", ".join(f"{item['name']}=={item['version']}" for item in report["venv"])]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Attribute an image's size to layers, packages and directories")
    parser.add_argument("--image", required=True)
    parser.add_argument("--label", default="image")
    parser.add_argument("--json-out", type=Path)
    parser.add_argument("--markdown-out", type=Path)
    parser.add_argument("--compare-to", type=Path, help="an earlier JSON report to subtract")
    args = parser.parse_args(argv)
    report = collect(args.image, args.label)
    body = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.json_out:
        args.json_out.write_text(body, encoding="utf-8")
    if args.markdown_out:
        text = markdown(report)
        if args.compare_to and args.compare_to.exists():
            previous = json.loads(args.compare_to.read_text(encoding="utf-8"))
            delta = int(report["size_bytes"]) - int(previous["size_bytes"])
            text = f"size delta vs {previous['label']}: {_mb(delta)} ({delta:+d} bytes)\n\n" + text
        args.markdown_out.write_text(text, encoding="utf-8")
    sys.stdout.write(markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
