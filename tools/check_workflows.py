#!/usr/bin/env python3
"""Structural checks for the GitHub Actions workflows.

These catch the mistakes that don't show up until a release run:

* untrusted workflow inputs interpolated into shell source,
* elevated permissions on the wrong workflow,
* a publish path that never asks for a reviewer,
* ``pull_request_target`` anywhere.
"""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

READ_ONLY = "read"
RELEASE_WORKFLOWS = {"release-candidate.yml", "promote.yml", "retag-latest.yml"}


def steps_of(workflow: dict) -> list[tuple[str, dict]]:
    found: list[tuple[str, dict]] = []
    for job_name, job in (workflow.get("jobs") or {}).items():
        for step in job.get("steps") or []:
            found.append((f"{job_name}/{step.get('name', step.get('uses', '?'))}", step))
    return found


def main() -> int:
    errors: list[str] = []
    files = sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml"))
    if not files:
        print("no workflows found", file=sys.stderr)
        return 1

    for path in files:
        name = path.name
        try:
            workflow = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as error:
            errors.append(f"{name}: invalid YAML: {error}")
            continue

        triggers = workflow.get("on") or workflow.get(True) or {}
        if isinstance(triggers, dict) and "pull_request_target" in triggers:
            errors.append(f"{name}: uses pull_request_target, which runs untrusted code with secrets")

        permissions = workflow.get("permissions")
        if permissions == "write-all":
            errors.append(f"{name}: top-level permissions is write-all")
        elif isinstance(permissions, dict) and permissions.get("contents") not in (READ_ONLY, None):
            errors.append(f"{name}: top-level contents permission is {permissions.get('contents')!r}, expected read")

        for job_name, job in (workflow.get("jobs") or {}).items():
            job_permissions = job.get("permissions") or {}
            # security-events: write is required by code scanning uploads and
            # grants no registry or repository write access; anything else is
            # treated as a release-only capability.
            writes = sorted(
                key
                for key, value in job_permissions.items()
                if value == "write" and key != "security-events"
            )
            if writes and name not in RELEASE_WORKFLOWS:
                errors.append(f"{name}/{job_name}: write permissions in a non-release workflow: {writes}")
            if name in RELEASE_WORKFLOWS and job_permissions.get("packages") == "write":
                environment = job.get("environment")
                environment_name = environment.get("name") if isinstance(environment, dict) else environment
                if environment_name != "release":
                    errors.append(f"{name}/{job_name}: publishes packages without the release environment gate")

        for step_name, step in steps_of(workflow):
            script = step.get("run")
            if not isinstance(script, str):
                continue
            for marker in ("${{ inputs.", "${{ github.event.inputs."):
                if marker in script:
                    errors.append(
                        f"{name}/{step_name}: interpolates untrusted input into shell ({marker}…); "
                        "pass it through env: instead"
                    )

    if errors:
        print("workflow checks failed:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print(f"workflow checks passed ({len(files)} files)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
