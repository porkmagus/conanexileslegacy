"""KeyValues parsing: the thing that decides whether the Legacy branch exists."""

from __future__ import annotations

import pytest

from cond import kv
from cond.steam import extract_block

APP_INFO = '''
Redirecting stderr to '/opt/steamcmd/logs/stderr.txt'
[  0%] Checking for available updates...
[----] Verifying installation...
Steam Console Client (c) Valve Corporation - version 1700000000
-- type 'quit' to exit --
"443030"
{
\t"common"
\t{
\t\t"name"\t\t"Conan Exiles Dedicated Server"
\t\t"type"\t\t"Tool"
\t}
\t"depots"
\t{
\t\t"branches"
\t\t{
\t\t\t"public"
\t\t\t{
\t\t\t\t"buildid"\t\t"24383534"
\t\t\t\t"timeupdated"\t\t"1764000000"
\t\t\t}
\t\t\t"conan-exiles-legacy"
\t\t\t{
\t\t\t\t"buildid"\t\t"1234567"
\t\t\t\t"timeupdated"\t\t"1700000000"
\t\t\t\t"description"\t\t"UE4 legacy build"
\t\t\t}
\t\t}
\t\t"baselanguages"\t\t"english"
\t}
}
Unloading Steam API...OK
'''

MANIFEST = '''"AppState"
{
\t"appid"\t\t"443030"
\t"Universe"\t\t"1"
\t"installdir"\t\t"ConanSandbox"
\t"buildid"\t\t"1234567"
\t"StateFlags"\t\t"4"
\t"UserConfig"
\t{
\t\t"language"\t\t"english"
\t}
}
'''


def test_extract_block_ignores_surrounding_noise():
    block = extract_block(APP_INFO, "443030")
    assert block is not None
    assert block.startswith('"443030"')
    assert block.rstrip().endswith("}")


def test_parse_and_find_legacy_buildid():
    document = kv.parse(extract_block(APP_INFO, "443030") or "")
    assert kv.branch_buildid(document, "conan-exiles-legacy") == "1234567"
    assert kv.branch_buildid(document, "public") == "24383534"


def test_missing_branch_is_an_error_not_a_fallback():
    document = kv.parse(extract_block(APP_INFO, "443030") or "")
    with pytest.raises(kv.KVError):
        kv.branch_buildid(document, "conan-exiles-enhanced")


def test_malformed_buildid_is_rejected():
    document = kv.parse('"app" { "depots" { "branches" { "conan-exiles-legacy" { "buildid" "not-a-number" } } } }')
    with pytest.raises(kv.KVError):
        kv.branch_buildid(document, "conan-exiles-legacy")


def test_empty_branch_block_is_rejected():
    document = kv.parse('"app" { "depots" { "branches" { "conan-exiles-legacy" { } } } }')
    with pytest.raises(kv.KVError):
        kv.branch_buildid(document, "conan-exiles-legacy")


def test_no_branches_table_is_rejected():
    document = kv.parse('"app" { "common" { "name" "x" } }')
    with pytest.raises(kv.KVError, match="branches"):
        kv.branch_buildid(document, "conan-exiles-legacy")


def test_malformed_document_raises():
    with pytest.raises(kv.KVError):
        kv.parse('"AppState" { "appid" "443030"')
    with pytest.raises(kv.KVError):
        kv.parse('"AppState" }')


def test_app_manifest_reads_buildid_and_ignores_extra_sections():
    document = kv.parse(MANIFEST)
    state = kv.app_manifest("443030", document)
    assert state["buildid"] == "1234567"
    assert state["UserConfig"] == {"language": "english"}


def test_comments_and_escaped_quotes():
    document = kv.parse('// leading comment\n"key" "va\\"lue"\n"other" "x"')
    assert document == {"key": 'va"lue', "other": "x"}


def test_duplicate_keys_last_wins():
    document = kv.parse('"a" "1"\n"a" "2"')
    assert document["a"] == "2"


def test_lookup_returns_default_on_missing_path():
    document = kv.parse('"a" { "b" "c" }')
    assert kv.lookup(document, "a", "b") == "c"
    assert kv.lookup(document, "a", "missing", default="fallback") == "fallback"
