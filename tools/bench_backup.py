#!/usr/bin/env python3
"""Profile the Python-side backup pipeline on synthetic fixtures.

Everything runs in a temp directory that is removed on exit. The numbers are
comparative only: run this on the deployment platform (linux amd64) before
drawing conclusions about the game server's CPU budget.

Stages
------
1. SQLite snapshot copy time (the WAL-safe backup API path).
2. SHA-256 throughput per fixture (the manifest/sidecar passes).
3. tar+gzip through the real ``BackupManager._write_archive`` at levels
   1/3/6/9 (wall time and output ratio per fixture class).
4. Repeated full-file passes on one archive: sidecar hash, ``verify()``,
   a single-pass streaming prototype, restore extraction as the runtime does
   it today (index scan + manifest read + extractall) and a streaming
   extraction prototype.
5. Memory (peak RSS checkpoints) and fsync cost.
6. Remote queue journal throughput and in-memory (fake S3) upload path.

Usage: python3 tools/bench_backup.py [--small-mb 32] [--big-mb 256]
       [--entropy-mb 512] [--sparse-gb 4]
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import resource
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import time
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cond.backup import BackupManager, _snapshot_sqlite  # noqa: E402
from cond.log import Logger  # noqa: E402

RESULTS: list[tuple[str, str]] = []


def report(label: str, value: str) -> None:
    RESULTS.append((label, value))
    print(f"{label:<58} {value}", flush=True)


def rss_mib() -> float:
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return usage / (1024 * 1024)  # macOS reports bytes


def make_sqlite(path: Path, target_mib: int) -> None:
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE world (id INTEGER PRIMARY KEY, value TEXT)")
    row = ("x" * 900,)
    done = 0
    while done < target_mib * 1024 * 1024:
        connection.executemany("INSERT INTO world (value) VALUES (?)", [row] * 2000)
        done += 2000 * 1000
    connection.commit()
    connection.close()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


class Tee:
    """Hash the raw bytes as the tar layer reads them. Counted exactly once.

    A private buffer keeps the many small tar/gzip reads from turning into
    many small file reads.
    """

    def __init__(self, handle, digest, buffer_size: int = 1 << 20) -> None:
        self.handle = handle
        self.digest = digest
        self.buffer_size = buffer_size
        self.buffer = b""

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            if self.buffer:
                out, self.buffer = self.buffer, b""
                return out
            chunk = self.handle.read()
            self.digest.update(chunk)
            return chunk
        while len(self.buffer) < size:
            chunk = self.handle.read(max(size - len(self.buffer), self.buffer_size))
            if not chunk:
                break
            self.digest.update(chunk)
            self.buffer += chunk
        out, self.buffer = self.buffer[:size], self.buffer[size:]
        return out


def stream_verify(archive: Path) -> str:
    """Single-pass verify prototype: hash + manifest + member sizes in one read."""
    digest = hashlib.sha256()
    sizes: dict[str, int] = {}
    manifest = None
    with open(archive, "rb") as raw:
        tee = Tee(raw, digest)
        with tarfile.open(fileobj=tee, mode="r|gz") as tar:
            for member in tar:
                if member.name == "manifest.json":
                    handle = tar.extractfile(member)
                    manifest = json.loads(handle.read().decode("utf-8"))
                elif member.isfile():
                    sizes[member.name] = member.size
        while raw.read(1 << 20):  # drain to EOF so the digest covers the file
            pass
    actual = digest.hexdigest()
    assert manifest is not None and actual
    for entry in manifest.get("files", []):
        assert sizes.get(str(entry["path"])) == int(entry["size"])
    return actual


def stream_extract(archive: Path, extraction: Path) -> None:
    """Single-pass extraction prototype: validate + extract + manifest in one read.

    ``tar.extract`` cannot be used in stream mode (it seeks back to the member
    header), so regular files are copied manually from the member stream.
    """
    found_manifest = False
    with tarfile.open(archive, "r|gz") as tar:
        for member in tar:
            name = member.name
            if name.startswith(("/", "\\")) or ".." in PurePosixPath(name).parts:
                raise RuntimeError(f"bad member {name}")
            if not (member.isfile() or member.isdir()):
                raise RuntimeError(f"bad type {name}")
            target = extraction / name
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            assert source is not None
            with open(target, "wb") as handle:
                shutil.copyfileobj(source, handle, 1 << 20)
            if name == "manifest.json":
                found_manifest = True
    assert found_manifest


def current_extract(archive: Path, extraction: Path) -> None:
    """What ``BackupManager._restore_locked`` does today (index scan, manifest, extractall)."""
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar.getmembers():  # _validate_members
            name = member.name
            if name.startswith(("/", "\\")) or ".." in PurePosixPath(name).parts:
                raise RuntimeError(f"bad member {name}")
            if not (member.isfile() or member.isdir()):
                raise RuntimeError(f"bad type {name}")
        tar.extractfile(tar.getmember("manifest.json")).read()  # _read_manifest
        tar.extractall(path=extraction, filter="data")


def timed(fn, *args, **kwargs) -> float:
    started = time.monotonic()
    fn(*args, **kwargs)
    return time.monotonic() - started


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--small-mb", type=int, default=32)
    parser.add_argument("--big-mb", type=int, default=256)
    parser.add_argument("--entropy-mb", type=int, default=512)
    parser.add_argument("--sparse-gb", type=int, default=4)
    args = parser.parse_args()

    work = Path(tempfile.mkdtemp(prefix="bench-cond-"))
    log = Logger("warn", stream=io.StringIO())
    try:
        fixtures: dict[str, Path] = {}
        t = time.monotonic()
        small = work / "small.db"
        make_sqlite(small, args.small_mb)
        big = work / "big.db"
        make_sqlite(big, args.big_mb)
        entropy = work / "entropy.db"
        with open(entropy, "wb") as handle:
            remaining = args.entropy_mb * 1024 * 1024
            while remaining:
                chunk = os.urandom(min(remaining, 1 << 22))
                handle.write(chunk)
                remaining -= len(chunk)
        sparse = work / "sparse.db"
        with open(sparse, "wb") as handle:
            handle.truncate(args.sparse_gb * (1 << 30))
        fixtures = {"small": small, "big": big, "entropy": entropy, "sparse": sparse}
        report("platform", f"{os.uname().sysname} {os.uname().machine} (comparative only)")
        report("fixture generation", f"{time.monotonic() - t:.1f}s")

        # 1. SQLite snapshot copy ------------------------------------------
        for name in ("small", "big"):
            target = work / f"snap-{name}.db"
            dt = timed(_snapshot_sqlite, fixtures[name], target)
            report(f"snapshot {name} ({fixtures[name].stat().st_size / 1e6:.0f}MB)", f"{dt:.2f}s")

        # 2. SHA-256 throughput -------------------------------------------
        for name, path in fixtures.items():
            dt = timed(sha256_file, path)
            size = path.stat().st_size
            report(f"sha256 {name} ({size / 1e6:.0f}MB)", f"{dt:.2f}s ({size / 1e6 / max(dt, 1e-9):.0f}MB/s)")

        # 3. tar+gzip levels on the real writer ---------------------------
        manager = BackupManager(SimpleNamespace(backup_compression_level=9), SimpleNamespace(), log)
        for name, path in fixtures.items():
            payload = work / f"payload-{name}"
            payload.mkdir()
            shutil.copyfile(path, payload / path.name)
            entry = {"path": path.name, "sha256": "0" * 64, "size": path.stat().st_size}
            manifest = {"schema": 1, "created_at": "2026-01-01T00:00:00Z", "reason": "bench", "files": [entry]}
            (payload / "manifest.json").write_text(json.dumps(manifest) + "\n")
            for level in (1, 3, 6, 9):
                target = work / f"{name}-l{level}.tar.gz"
                manager.settings.backup_compression_level = level
                dt = timed(manager._write_archive, payload, target)
                ratio = path.stat().st_size / max(target.stat().st_size, 1)
                report(
                    f"gzip -{level} {name} ({path.stat().st_size / 1e6:.0f}MB)",
                    f"{dt:.2f}s ratio {ratio:.2f}x",
                )

        # 4. Repeated passes on one real archive ---------------------------
        for archive_name in ("big-l9.tar.gz", "entropy-l9.tar.gz"):
            archive = work / archive_name
            digest = sha256_file(archive)
            archive.with_suffix(archive.suffix + ".sha256").write_text(f"{digest}  {archive.name}\n")
            size_mb = archive.stat().st_size / 1e6
            dt = timed(sha256_file, archive)
            report(f"pass: sidecar sha256 ({size_mb:.0f}MB archive)", f"{dt:.2f}s")

            settings = SimpleNamespace(backup_compression_level=9)
            mgr = BackupManager(settings, SimpleNamespace(), log)
            dt = timed(mgr.verify, archive)
            report(f"pass: verify() today ({size_mb:.0f}MB)", f"{dt:.2f}s")

            dt = timed(stream_verify, archive)
            report(f"pass: verify() streaming prototype ({size_mb:.0f}MB)", f"{dt:.2f}s")

            extraction = work / f"extract-1-{archive_name}"
            extraction.mkdir()
            dt = timed(current_extract, archive, extraction)
            report(f"pass: extraction today ({size_mb:.0f}MB)", f"{dt:.2f}s")
            shutil.rmtree(extraction)

            extraction = work / f"extract-2-{archive_name}"
            extraction.mkdir()
            dt = timed(stream_extract, archive, extraction)
            report(f"pass: extraction streaming prototype ({size_mb:.0f}MB)", f"{dt:.2f}s")
            shutil.rmtree(extraction)

        # 5. memory + fsync -----------------------------------------------
        report("peak RSS so far", f"{rss_mib():.0f}MiB")

        block = os.urandom(1 << 22)
        scratch = work / "fsync-probe.bin"
        with open(scratch, "wb") as handle:
            for _ in range(128):  # 512MB
                handle.write(block)
        started = time.monotonic()
        with open(scratch, "rb") as handle:
            os.fsync(os.open(scratch, os.O_RDONLY))
        plain = time.monotonic() - started
        with open(scratch, "wb") as handle:
            for _ in range(128):
                handle.write(block)
            handle.flush()
            started = time.monotonic()
            os.fsync(handle.fileno())
        report("fsync cost (512MB write)", f"{time.monotonic() - started:.2f}s (re-fsync {plain:.2f}s)")
        scratch.unlink()

        # 6. remote queue + fake-S3 upload path -----------------------------
        from cond.backup import ArchiveInfo
        from cond.remotequeue import RemoteQueue

        queue = RemoteQueue(work / "remote-queue.json", log, max_backlog=1000)
        payload = work / "queue-payload.tar.gz"
        payload.write_bytes(b"q" * 4096)
        digest = sha256_file(payload)
        started = time.monotonic()
        for index in range(50):
            info = ArchiveInfo(
                path=payload,
                reason="scheduled",
                created_at="2026-01-01T00:00:00Z",
                size=payload.stat().st_size,
                sha256=digest,
                build=None,
                files=1,
                backup_id=f"20260101T0000{index:02d}Z-{digest[:8]}",
            )
            op = queue.enqueue(info)
            queue.mark_running(op.op_id)
            queue.mark_uploaded(op.op_id, key="k", sha256=digest, size=4096, encryption=None)
        dt = time.monotonic() - started
        report("remote queue journal (50 x 3 fsync'd mutations)", f"{dt:.2f}s ({150 / max(dt, 1e-9):.0f} writes/s)")

        sys.path.insert(0, str(ROOT / "tests" / "unit"))
        from fake_s3 import FakeS3Client

        from cond.envcfg import RemoteSettings
        from cond.remote import S3Store

        client = FakeS3Client()
        store = S3Store(
            RemoteSettings(enabled=True, endpoint="https://x.test", bucket="b", prefix="p"),
            log,
            client=client,
        )
        upload = work / "upload.bin"
        with open(upload, "wb") as handle:
            for _ in range(32):  # 128MB, keeps the in-memory double bounded
                handle.write(block)
        dt = timed(
            store.put_file,
            "p/20260101T000000Z-00000000/upload.bin",
            upload,
            sha256=sha256_file(upload),
            backup_id="20260101T000000Z-00000000",
        )
        report("in-memory upload path (128MB, fake S3, no network)", f"{dt:.2f}s")
        report("peak RSS final", f"{rss_mib():.0f}MiB")
    finally:
        shutil.rmtree(work, ignore_errors=True)

    print("\n== summary ==")
    for label, value in RESULTS:
        print(f"{label}: {value}")


if __name__ == "__main__":
    main()
