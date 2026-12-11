#!/usr/bin/env python3
"""Deterministic documentation checks.

No network, no external packages. Fails loudly instead of printing warnings, so
CI catches drift between the landing page, the deployment files and the code.

Checks
------
1. Every relative Markdown link and image in README.md and docs/** resolves.
2. The Portainer stack embedded in README.md is byte-identical to
   ``deploy/portainer/stack.yml`` (guarded by marker comments).
3. No stale project identity survives outside the files that are allowed to keep
   historical names (UPSTREAM.md, the acceptance transcript).
4. Every variable in ``.env.example`` is one the runtime or the entrypoint
   actually reads.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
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
    files = [README]
    files.extend(sorted((ROOT / "docs").rglob("*.md")))
    return [path for path in files if path.is_file()]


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
    check_portainer_embed(errors)
    check_identity(errors)
    check_env_example(errors)
    if errors:
        print("documentation checks failed:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("documentation checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
