#!/usr/bin/env python3
"""Deterministic documentation checks.

No network, no external packages. Fails loudly instead of printing warnings, so
CI catches drift between the landing page, the deployment files and the code.

Checks
------
1. Every relative Markdown link and image in README.md, docs/** and assets/**
   resolves.
2. Every ``#fragment`` link resolves to a heading in its target document.
3. The Portainer stack embedded in README.md is byte-identical to
   ``deploy/portainer/stack.yml`` (guarded by marker comments).
4. No stale project identity survives outside the files that are allowed to keep
   historical names (UPSTREAM.md, the acceptance transcript).
5. Every variable in ``.env.example`` is one the runtime or the entrypoint
   actually reads.
6. SVG artwork parses, has a viewBox and accessible text, references no external
   resource and contains no script; the social preview is exactly 1280x640.
"""

from __future__ import annotations

import re
import struct
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
ASSETS = ROOT / "assets"
PORTAINER = ROOT / "deploy" / "portainer" / "stack.yml"
ENV_EXAMPLE = ROOT / ".env.example"
ENVCFG = ROOT / "src" / "cond" / "envcfg.py"

PORTRAINER_START = "<!-- portainer-stack:start -->"
PORTRAINER_END = "<!-- portainer-stack:end -->"

# Files that may legitimately contain the pre-rename repository name.
HISTORICAL = {
    "UPSTREAM.md",
    "docs/development/acceptance-server3.md",
}

# This file necessarily contains the patterns it searches for.
SELF = {"tools/check_docs.py"}

LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
EXTERNAL = ("http://", "https://", "mailto:", "#")


def markdown_files() -> list[Path]:
    files = [README, ASSETS / "README.md"]
    files.extend(sorted((ROOT / "docs").rglob("*.md")))
    return [path for path in files if path.is_file()]


def slugify(heading: str) -> str:
    """Approximate GitHub's heading anchor rules."""
    text = re.sub(r"<[^>]+>", "", heading)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = text.strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return re.sub(r"\s+", "-", text).strip("-")


def headings(path: Path) -> set[str]:
    found: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^#{1,6}\s+(.*?)\s*#*\s*$", line)
        if match:
            found.add(slugify(match.group(1)))
    return found


def check_links(errors: list[str]) -> None:
    for path in markdown_files():
        text = path.read_text(encoding="utf-8")
        for match in LINK_RE.finditer(text):
            target = match.group(1).strip("<>")
            if target.startswith(EXTERNAL):
                continue
            target = target.split("#", 1)[0]
            if not target:
                continue
            candidates = [
                (path.parent / target).resolve(),
                (ROOT / target.lstrip("/")).resolve(),
            ]
            if not any(candidate.exists() for candidate in candidates):
                errors.append(f"{path.relative_to(ROOT)}: broken relative link {target!r}")


def check_anchors(errors: list[str]) -> None:
    cache: dict[Path, set[str]] = {}
    for path in markdown_files():
        text = path.read_text(encoding="utf-8")
        for match in LINK_RE.finditer(text):
            target = match.group(1).strip("<>")
            if "#" not in target or target.startswith(("http://", "https://", "mailto:")):
                continue
            location, fragment = target.split("#", 1)
            fragment = unquote(fragment)
            if not fragment:
                continue
            if location:
                candidates = [
                    (path.parent / location).resolve(),
                    (ROOT / location.lstrip("/")).resolve(),
                ]
                destination = next((candidate for candidate in candidates if candidate.is_file()), None)
                if destination is None:
                    continue  # check_links reports it
            else:
                destination = path
            if destination not in cache:
                cache[destination] = headings(destination)
            if fragment not in cache[destination]:
                errors.append(
                    f"{path.relative_to(ROOT)}: anchor #{fragment} does not exist in "
                    f"{destination.relative_to(ROOT)}"
                )


def check_assets(errors: list[str]) -> None:
    namespace = "{http://www.w3.org/2000/svg}"
    svgs = sorted(ASSETS.glob("*.svg"))
    if not svgs:
        errors.append("assets/: no SVG artwork found")
    for path in svgs:
        relative = path.relative_to(ROOT)
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError as error:
            errors.append(f"{relative}: invalid SVG ({error})")
            continue
        if not root.tag.endswith("svg"):
            errors.append(f"{relative}: root element is not <svg>")
        if not root.get("viewBox"):
            errors.append(f"{relative}: missing viewBox")
        if root.find(f".//{namespace}script") is not None:
            errors.append(f"{relative}: contains a script element")
        for element in root.iter():
            for attribute, value in element.attrib.items():
                if attribute.endswith("href") and str(value).startswith(("http://", "https://")):
                    errors.append(f"{relative}: references an external resource")
        accessible = (
            root.find(f".//{namespace}title") is not None
            or root.get("aria-label")
            or root.get("aria-labelledby")
        )
        if not accessible:
            errors.append(f"{relative}: no title or aria label")

    png = ASSETS / "social-preview.png"
    if not png.is_file():
        errors.append("assets/social-preview.png is missing (GitHub social preview)")
        return
    header = png.read_bytes()[:24]
    if header[:8] != b"\x89PNG\r\n\x1a\n":
        errors.append("assets/social-preview.png is not a PNG")
        return
    width, height = struct.unpack(">II", header[16:24])
    if (width, height) != (1280, 640):
        errors.append(f"assets/social-preview.png is {width}x{height}, expected 1280x640")


def check_portainer_embed(errors: list[str]) -> None:
    if not README.is_file():
        errors.append("README.md is missing")
        return
    text = README.read_text(encoding="utf-8")
    if PORTRAINER_START not in text or PORTRAINER_END not in text:
        errors.append("README.md: missing Portainer stack markers")
        return
    block = text.split(PORTRAINER_START, 1)[1].split(PORTRAINER_END, 1)[0]
    # Strip the surrounding code fence and one leading/trailing newline.
    fenced = block.strip()
    if fenced.startswith("```"):
        fenced = fenced.split("\n", 1)[1]
    if fenced.endswith("```"):
        fenced = fenced.rsplit("\n", 1)[0]
    embedded = fenced.strip() + "\n"
    canonical = PORTAINER.read_text(encoding="utf-8")
    if embedded != canonical:
        errors.append(
            "README.md Portainer block differs from deploy/portainer/stack.yml "
            "(edit the file, then copy it between the markers)"
        )


def check_identity(errors: list[str]) -> None:
    patterns = [
        (re.compile(r"github\.com/porkmagus/docker-conanexileslegacy"), "old repository URL"),
        (re.compile(r"refs/heads/master\b"), "old default branch"),
        (re.compile(r"branches:\s*\[[^\]]*\bmaster\b"), "CI branch filter on master"),
    ]
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file() or ".git" in path.parts:
            continue
        if path.suffix not in {".md", ".yml", ".yaml", ".py", ".sh", ".toml", ".example", ".txt"}:
            continue
        relative = path.relative_to(ROOT).as_posix()
        if relative in HISTORICAL or relative in SELF:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for pattern, label in patterns:
            if pattern.search(text):
                errors.append(f"{relative}: stale {label}")


def known_variables() -> set[str]:
    source = ENVCFG.read_text(encoding="utf-8")
    known = set(
        re.findall(
            r'reader\.(?:integer|number|text|password|flag|optional_flag|optional_integer)\(\s*"([A-Z0-9_]+)"',
            source,
        )
    )
    known |= {
        "MOD_IDS",
        "MOD_COLLECTION_ID",
        "CONANEXILES_INSTANCENAME",
        "SKIP_OWNERSHIP_FIX",
        "CONAND_ROOT",
        "CONAND_WINE",
        "CONAND_BACKUPS",
        "CONAND_RUN",
        "CONAND_STEAMCMD_BIN",
        "CONAND_WINE_BIN",
        "CONAND_XVFB_BIN",
        "COMPOSE_PROJECT_NAME",
        "CONAND_VERSION",
        "CONAND_REVISION",
        "CONAND_CREATED",
        "PINGER_PORT",
        # Read through a raw membership check or the AWS provider chain.
        "BACKUP_REMOTE_QUEUE_REASONS",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_PROFILE",
        "AWS_SHARED_CREDENTIALS_FILE",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AWS_ROLE_ARN",
        "CONAND_AGE_BIN",
    }
    return known


def check_env_example(errors: list[str]) -> None:
    known = known_variables()
    for number, line in enumerate(ENV_EXAMPLE.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name = stripped.split("=", 1)[0].strip()
        if name and name not in known:
            errors.append(f".env.example:{number}: {name} is not read by the runtime")


def main() -> int:
    errors: list[str] = []
    check_links(errors)
    check_anchors(errors)
    check_portainer_embed(errors)
    check_identity(errors)
    check_env_example(errors)
    check_assets(errors)
    if errors:
        print("documentation checks failed:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("documentation checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
