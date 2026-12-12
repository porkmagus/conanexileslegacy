"""SteamCMD streaming: progress parsing, failure markers, prompt cancellation."""

from __future__ import annotations

import io
import sys
from pathlib import Path

import pytest

from cond import WORKSHOP_APP_ID
from cond.errors import Interrupted, SteamError
from cond.log import Logger
from cond.progress import StartupProgress
from cond.steam import SteamClient, parse_event


def fake_steamcmd(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "steamcmd.sh"
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def build(paths, settings, log, tmp_path, body, *, reporter=None, should_stop=None) -> SteamClient:
    return SteamClient(
        settings,
        paths,
        log,
        binary=str(fake_steamcmd(tmp_path, body)),
        reporter=reporter,
        should_stop=should_stop,
    )


def make_pak(paths, item: int, name: str = "mod.pak") -> None:
    directory = paths.root / "steamapps" / "workshop" / "content" / str(WORKSHOP_APP_ID) / str(item)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_bytes(b"fake pak bytes")


# --------------------------------------------------------------------------
# line parsing
# --------------------------------------------------------------------------
def test_parse_event_reads_steamcmd_transfer_counters():
    event = parse_event(
        "Update state (0x61) downloading, progress: 12.34 (1234 / 10000)"
    )
    assert event is not None
    assert event.kind == "app-progress"
    assert event.percent == pytest.approx(12.34)
    assert event.bytes_done == 1234
    assert event.bytes_total == 10000


def test_parse_event_never_invents_a_percentage_without_a_denominator():
    event = parse_event("progress: 99.0 (5000 / 0)")
    assert event is not None
    assert event.percent is None
    assert event.bytes_done == 5000


def test_parse_event_recognises_items_and_completion():
    started = parse_event("Downloading item 901911361 ...")
    assert started is not None and started.item_id == 901911361
    done = parse_event('Success. Downloaded item 901911361 to "/steam/steamapps/workshop" (12 bytes)')
    assert done is not None and done.kind == "item-done" and done.item_id == 901911361
    finished = parse_event("Success! App '443030' fully installed.")
    assert finished is not None and finished.kind == "app-done"


def test_parse_event_ignores_noise():
    assert parse_event("") is None
    assert parse_event("Redirecting stderr to '/steam/logs/stderr.txt'") is None


# --------------------------------------------------------------------------
# streaming through SteamClient
# --------------------------------------------------------------------------
def test_workshop_download_reports_each_item_live(paths, make_settings, log, tmp_path):
    for item in (1001, 1002):
        make_pak(paths, item)
    stream = io.StringIO()
    reporter = StartupProgress(Logger("info", stream=stream))
    client = build(
        paths,
        make_settings(),
        log,
        tmp_path,
        "print('Downloading item 1001 ...', flush=True)\n"
        "print('Success. Downloaded item 1001 to \"/x\" (1 bytes)', flush=True)\n"
        "print('Downloading item 1002 ...', flush=True)\n"
        "print('Success. Downloaded item 1002 to \"/x\" (1 bytes)', flush=True)\n"
        "print(\"Success! App '440900' fully installed.\", flush=True)\n",
        reporter=reporter,
    )
    client.workshop_download((1001, 1002), paths.root)
    output = stream.getvalue()
    assert "[STEAM] batch running | 2 item(s) requested" in output
    assert "[WORKSHOP 1/2] Mod 1001 | downloading" in output
    assert "[WORKSHOP 1/2] Mod 1001 | downloaded" in output
    assert "[WORKSHOP 2/2] Mod 1002 | downloaded" in output


def test_workshop_download_reports_transfer_counters(paths, make_settings, log, tmp_path):
    make_pak(paths, 1001)
    stream = io.StringIO()
    reporter = StartupProgress(Logger("info", stream=stream))
    client = build(
        paths,
        make_settings(),
        log,
        tmp_path,
        "print('Update state (0x61) downloading, progress: 40.0 (400 / 1000)', flush=True)\n"
        "print('Success. Downloaded item 1001 to \"/x\" (1 bytes)', flush=True)\n",
        reporter=reporter,
    )
    client.workshop_download((1001,), paths.root)
    output = stream.getvalue()
    assert "[STEAM] 40.0% | 400B / 1000B" in output


def test_a_failure_marker_fails_even_mid_stream(paths, make_settings, log, tmp_path):
    client = build(
        paths,
        make_settings(),
        log,
        tmp_path,
        "print('Downloading item 1001 ...', flush=True)\n"
        "print(\"ERROR! Failed to install app '440900' (No subscription)\", flush=True)\n"
        "print('more output after the failure', flush=True)\n",
    )
    with pytest.raises(SteamError) as caught:
        client.workshop_download((1001,), paths.root)
    assert "No subscription" in caught.value.message


def test_a_nonzero_exit_is_reported_with_the_tail(paths, make_settings, log, tmp_path):
    client = build(
        paths,
        make_settings(),
        log,
        tmp_path,
        "import sys\nprint('line before the exit', flush=True)\nsys.exit(7)\n",
    )
    with pytest.raises(SteamError) as caught:
        client.workshop_download((1001,), paths.root)
    assert "exited with 7" in caught.value.message


def test_a_stop_request_interrupts_instead_of_failing(paths, make_settings, log, tmp_path):
    client = build(
        paths,
        make_settings(),
        log,
        tmp_path,
        "import time\nprint('started', flush=True)\ntime.sleep(60)\n",
        should_stop=lambda: True,
    )
    with pytest.raises(Interrupted):
        client.workshop_download((1001,), paths.root)


def test_transfer_progress_lines_are_rate_limited_by_the_reporter(paths, make_settings, log, tmp_path):
    make_pak(paths, 1001)
    stream = io.StringIO()
    reporter = StartupProgress(Logger("info", stream=stream))
    body = "".join(
        f"print('progress: {value}.0 ({value} / 1000)', flush=True)\n" for value in range(0, 100, 2)
    )
    client = build(paths, make_settings(), log, tmp_path, body + "print('Success. Downloaded item 1001 to \"/x\" (1 bytes)', flush=True)\n", reporter=reporter)
    client.workshop_download((1001,), paths.root)
    emitted = sum(1 for line in stream.getvalue().splitlines() if "[STEAM]" in line and "%" in line)
    # Fifty raw records must not become fifty log lines.
    assert 0 < emitted <= 11


# --------------------------------------------------------------------------
# app metadata keeps its hard contract
# --------------------------------------------------------------------------
APP_BLOCK = '''
"443030"
{
\t"common"
\t{
\t\t"name"\t\t"Conan Exiles"
\t}
\t"depots"
\t{
\t\t"branches"
\t\t{
\t\t\t"conan-exiles-legacy"
\t\t\t{
\t\t\t\t"buildid"\t\t"24269196"
\t\t\t\t"description"\t"Legacy"
\t\t\t}
\t\t\t"public"
\t\t\t{
\t\t\t\t"buildid"\t\t"99999999"
\t\t\t}
\t\t}
\t}
}
'''


def test_app_info_parses_the_streamed_metadata(paths, make_settings, log, tmp_path):
    body = "print('Redirecting stderr to ...', flush=True)\n"
    body += f"print({APP_BLOCK!r}, flush=True)\n"
    client = build(paths, make_settings(), log, tmp_path, body)
    info = client.app_info()
    assert info.available_build == "24269196"
    assert "conan-exiles-legacy" in info.branches


def test_truncated_app_info_fails_closed_instead_of_parsing_partial_metadata(
    paths, make_settings, log, tmp_path, monkeypatch
):
    import cond.steam as steam_module
    from cond.fsutil import StreamResult

    client = SteamClient(
        make_settings(),
        paths,
        log,
        binary=str(fake_steamcmd(tmp_path, "print('unused')\n")),
    )

    def truncated_stream(*_args, **_kwargs):
        return StreamResult(argv=[], returncode=0, captured=APP_BLOCK, truncated=True, lines=1)

    monkeypatch.setattr(steam_module, "run_command_stream", truncated_stream)
    with pytest.raises(SteamError) as caught:
        client.app_info()
    assert "truncated" in caught.value.message
