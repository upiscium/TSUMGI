"""Validate the v0.5.2 GA tier while preserving historical release evidence."""
import re
import hashlib
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROJECT_VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
# Only the v0.5.2 GA is accepted for the current source: a metadata-only promotion of v0.5.2-rc.1.
# A GA promotion must be reviewed separately before adding stable metadata.
EXPECTED_NIX_VERSION_BY_PYTHON = {
    "0.5.2": "0.5.2",
}
assert PROJECT_VERSION in EXPECTED_NIX_VERSION_BY_PYTHON, PROJECT_VERSION
CURRENT_NIX_VERSION = EXPECTED_NIX_VERSION_BY_PYTHON[PROJECT_VERSION]

# Only exact, real, quoted Nix attribute assignments count. A substring such
# as 0.2.0pre2 or an extra comment must never satisfy the exact RC identity.
EXPECTED_NIX_PRODUCT_ATTRIBUTES = {
    "nix/package.nix": [("version", CURRENT_NIX_VERSION)],
    "nix/integration-package.nix": [("version", CURRENT_NIX_VERSION)],
    "nix/control-support.nix": [
        ("version", CURRENT_NIX_VERSION),
        ("name", f"tsumgi-control-support-{CURRENT_NIX_VERSION}"),
    ],
    "nix/worker-support.nix": [
        ("name", f"tsumgi-worker-support-{CURRENT_NIX_VERSION}"),
    ],
    "nix/installer-support.nix": [
        ("version", CURRENT_NIX_VERSION),
        ("name", f"tsumgi-installer-support-base-{CURRENT_NIX_VERSION}"),
        ("name", f"tsumgi-installer-support-{CURRENT_NIX_VERSION}"),
    ],
}


def _nix_code_mask(source: str) -> bytearray:
    """Mark code positions, ignoring comments and both Nix string syntaxes."""
    mask = bytearray(b"\x01") * len(source)
    i = 0
    while i < len(source):
        start = i
        if source.startswith("''", i):
            i += 2
            while i < len(source):
                if source.startswith("''$" + "{", i):
                    i += 4
                elif source.startswith("''" + "'", i):
                    i += 3
                elif source.startswith("''", i):
                    i += 2
                    break
                else:
                    i += 1
            else:
                raise AssertionError("unterminated Nix indented string")
        elif source[i] == '"':
            i += 1
            while i < len(source):
                if source[i] == "\\":
                    i += 2
                elif source[i] == '"':
                    i += 1
                    break
                else:
                    i += 1
            else:
                raise AssertionError("unterminated Nix quoted string")
        elif source.startswith("/*", i):
            depth = 1
            i += 2
            while depth:
                if i >= len(source):
                    raise AssertionError("unterminated Nix block comment")
                if source.startswith("/*", i):
                    depth += 1
                    i += 2
                elif source.startswith("*/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
        elif source[i] == "#":
            newline = source.find("\n", i)
            i = len(source) if newline < 0 else newline
        else:
            i += 1
            continue
        mask[start:i] = b"\x00" * (i-start)
    return mask


def _assert_current_nix_product_attributes(path: str, data: str) -> None:
    # Exact assignments must occur in active Nix code. A block comment, a
    # quoted literal or an indented shell string cannot supply a fake version.
    mask = _nix_code_mask(data)
    actual = [
        (match.group(1), match.group(2))
        for match in re.finditer(
            r'^[ \t]*(name|version)[ \t]*=[ \t]*"([^"\n]*)"[ \t]*;',
            data, flags=re.MULTILINE,
        )
        if mask[match.start(1)]
    ]
    expected = EXPECTED_NIX_PRODUCT_ATTRIBUTES[path]
    assert actual == expected, (path, actual, expected)


def test_rc_candidate_product_versions_align_across_python_and_nix() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project["name"] == "tsumgi"
    assert project["version"] == "0.5.2"
    assert project["version"] == PROJECT_VERSION
    assert re.fullmatch(r"0\.5\.2", project["version"])
    for path in EXPECTED_NIX_PRODUCT_ATTRIBUTES:
        _assert_current_nix_product_attributes(path, (ROOT / path).read_text())
    assert (ROOT / "src/tsumgi").is_dir()
    assert 'version = "0.6.0-dev-' in (ROOT / "nix/decision-llama-cuda.nix").read_text()


def test_ga_candidate_product_versions_reject_incorrect_full_attributes() -> None:
    for path, assignments in EXPECTED_NIX_PRODUCT_ATTRIBUTES.items():
        data = (ROOT / path).read_text()
        for key, value in assignments:
            original = f'{key} = "{value}";'
            assert original in data
            invalid = data.replace(original, f'{key} = "{value}pre2";', 1)
            invalid += f'\n# version = "{CURRENT_NIX_VERSION}";\n'
            try:
                _assert_current_nix_product_attributes(path, invalid)
            except AssertionError:
                pass
            else:
                raise AssertionError((path, key, value, "wrong attribute was accepted"))


def test_ga_candidate_product_versions_ignore_comments_for_missing_declarations() -> None:
    for path, assignments in EXPECTED_NIX_PRODUCT_ATTRIBUTES.items():
        data = (ROOT / path).read_text()
        key, value = assignments[0]
        original = f'{key} = "{value}";'
        assert original in data
        commented = data.replace(original, f'# {original}', 1)
        try:
            _assert_current_nix_product_attributes(path, commented)
        except AssertionError:
            pass
        else:
            raise AssertionError((path, "commented-out declaration was accepted"))


def test_ga_candidate_product_versions_ignore_nested_block_comment_decoys() -> None:
    fake = (
        f'/* outer\n  /* inner */\n  version = "{CURRENT_NIX_VERSION}";\n*/\n'
        f'  version = "{CURRENT_NIX_VERSION}pre2";\n'
    )
    mask = _nix_code_mask(fake)
    assert not mask[fake.index(f'version = "{CURRENT_NIX_VERSION}"')]
    try:
        _assert_current_nix_product_attributes("nix/package.nix", fake)
    except AssertionError:
        pass
    else:
        raise AssertionError("block comment incorrectly satisfied GA identity")


def test_ga_candidate_product_versions_ignore_indented_shell_decoys() -> None:
    fake = (
        "installPhase = ''\n"
        '  cp migrations/*.sql /tmp/example\n'
        f'  version = "{CURRENT_NIX_VERSION}";\n'
        "'';\n"
        f'  version = "{CURRENT_NIX_VERSION}pre2";\n'
    )
    assert not _nix_code_mask(fake)[fake.index(f'version = "{CURRENT_NIX_VERSION}"')]
    try:
        _assert_current_nix_product_attributes("nix/package.nix", fake)
    except AssertionError:
        pass
    else:
        raise AssertionError("indented string incorrectly satisfied GA identity")


def test_historical_v011_ga_release_notes_remain_intact() -> None:
    """Published v0.1.1 GA notes remain valid historical evidence."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    doc = (ROOT / "docs/releases/v0.1.1.md").read_text()
    # Frozen, public historical GA source notes are independent of current RC.
    assert hashlib.sha256((ROOT / "docs/releases/v0.1.1.md").read_bytes()).hexdigest() == (
        "448f945c655aa3b5d6280d2bd4f8d3b8c4c152ddcaa7e7f191d292656eff175c"
    )
    assert project["version"] == PROJECT_VERSION
    tick = chr(96)
    assert "| Intended GitHub tag | " + tick + "v0.1.1" + tick in doc
    assert "| Python distribution | " + tick + "astrumweaver==0.1.1" + tick + " |" in doc
    assert (
        "| Nix Control, Worker, Installer and integration packages | "
        + tick + "0.1.1" + tick + " |"
    ) in doc
    identity_table = doc.split("## Identity, scope and version compatibility", 1)[1].split("## Opt-in",1)[0]
    assert "0.1.1rc1" not in identity_table
    assert "0.1.1pre1" not in identity_table
    assert "does not establish publication" in doc
    assert "does not include unmerged upstream-Qwen3.8 packaging [#158]" in doc.replace("**", "")
    assert "000–005 are unchanged" in doc
    assert "4 of 5" in doc


def test_v012_rc_and_ga_notes_remain_intact_as_historical_releases() -> None:
    rc = (ROOT / "docs/releases/v0.1.2-rc.1.md").read_text()
    ga = (ROOT / "docs/releases/v0.1.2.md").read_text()
    assert "v0.1.2-rc.1" in rc
    assert "astrumweaver==0.1.2rc1" in rc
    assert "0.1.2pre1" in rc
    assert "v0.1.2" in ga
    assert ("astrumweaver==0.1.2" + chr(96)) in ga
    assert "Nix" in ga and "0.1.2" in ga
    for note in (rc, ga):
        assert "PR #158" in note and "PR #166" in note and "PR #169" in note
        assert "#168" in note and "#149" in note
        assert "does not establish publication" in note
        assert "Stored Completions" in note
        assert "no" in note.lower() and "Control" in note


def test_published_v011_rc_notes_remain_a_distinct_historical_artifact() -> None:
    rc = (ROOT / "docs/releases/v0.1.1-rc.1.md").read_text()
    assert "TSUMGI v0.1.1-rc.1" in rc
    assert "astrumweaver==0.1.1rc1" in rc
    assert "0.1.1pre1" in rc
    assert "f49c0f9dd2f494b45c0d4a76c24eab80157832c7" in rc
    # Exact historical RC file hash is published in the RC provenance manifest.
    assert hashlib.sha256((ROOT / "docs/releases/v0.1.1-rc.1.md").read_bytes()).hexdigest() == (
        "f4dfd051aad2815a01982b85ddcaa2f381c8a0d4c6790e6c1d747ed0b2d46afc"
    ), "Published v0.1.1-rc.1 historical release note has changed"


def test_historical_rc_evidence_is_preserved_and_not_live_status() -> None:
    notes = (ROOT / "docs/releases/v0.1.0-rc.1.md").read_text()
    checklist = (ROOT / "docs/rc-qualification-v0.1.0-rc.1.md").read_text()
    for phrase in ("Historical", "v0.1.0-rc.1", "0.1.0rc1", "0.1.0pre1",
                   "UNKNOWN_COMMIT", "PostgreSQL 17", "UTF8", "OBSERVED_ONLY",
                   "astrumweaver", "#79", "#124", "UNPUBLISHED"):
        assert phrase in notes, phrase
    assert "was published" in notes
    assert "was publicly released" in checklist
    assert "NO TAG" in checklist and "NO PRODUCTION" in checklist

def test_ga_release_notes_constrain_claims_and_publication() -> None:
    notes = (ROOT / "docs/releases/v0.1.0.md").read_text()
    gate = (ROOT / "docs/ga-qualification-v0.1.0.md").read_text()
    readme = (ROOT / "README.md").read_text()
    readiness = (ROOT / "docs/release-readiness.md").read_text()
    for phrase in (
        "v0.1.0", "does not establish publication", "astrumweaver==0.1.0",
        "PostgreSQL 17", "UTF8", "UNKNOWN_COMMIT", "OBSERVED_ONLY",
        "#120", "#124", "#149", "#150", "#151", "trusted",
        "feature", "SHA-256",
    ):
        assert phrase.lower() in notes.lower(), phrase
    for phrase in (
        "FEATURE FROZEN", "NOT CREATED", "main", "PostgreSQL 17",
        "SHA256SUMS", "v0.1.0", "#80", "#124", "Accept",
    ):
        # The human approval is explicit in prose, not a magic GitHub action.
        if phrase == "Accept":
            assert "explicit human approval" in gate
        else:
            assert phrase in gate, phrase
    assert "Feature Freeze" in readiness
    assert "v0.1.0-rc.1 was" not in readme  # README links to published RC, avoids stale preparation.
    # README must reflect the current published stable line and next
    # maintenance release instead of claiming v0.1.0 is still current.
    assert "releases/tag/v0.3.0)" in readme
    assert "> **Prior prereleases:**" in readme
    assert "v0.1.2" in readme
    assert "v0.1.0.md" in readme and "ga-qualification-v0.1.0.md" in readme

def test_ga_scope_does_not_imply_release_or_site_authorization() -> None:
    gate = (ROOT / "docs/ga-qualification-v0.1.0.md").read_text()
    notes = (ROOT / "docs/releases/v0.1.0.md").read_text()
    assert "not a new technical PASS" in gate.replace("**", "")
    assert "not newly demonstrated as a full technical PASS" in notes
    assert "site-specific" in gate
    assert "No" in notes
    assert "does not establish publication" in notes


def test_v013_ga_notes_and_rc_history_remain_historical_releases() -> None:
    ga = (ROOT / "docs/releases/v0.1.3.md").read_text()
    rc2 = (ROOT / "docs/releases/v0.1.3-rc.2.md").read_text()
    rc1 = (ROOT / "docs/releases/v0.1.3-rc.1.md").read_text()
    readme = (ROOT / "README.md").read_text()
    assert "v0.1.3" in ga and "astrumweaver==0.1.3" in ga
    assert "| Nix Control, Worker, Installer and Integration | `0.1.3` |" in ga
    assert "0b25f1561ea51b3cf09eb0fb57a6e7a1c13710e6" in ga
    assert "v0.1.3-rc.2" in ga and "v0.1.3-rc.1" in ga
    assert "v0.1.2" in ga and "#209" in ga and "#214" in ga
    assert "migrations" in ga and "fail-closed" in ga
    assert "does not" in ga and "Worker" in ga and "SHA256SUMS" in ga
    assert "opt-in" in ga.lower() and "not" in ga.lower()
    assert "v0.1.3-rc.2" in rc2 and "astrumweaver==0.1.3rc2" in rc2
    assert "0.1.3pre2" in rc2 and "v0.1.3-rc.1" in rc1
    assert "releases/tag/v0.1.3)" in readme
    assert "docs/releases/v0.1.3.md" in readme
    assert "docs/releases/v0.1.3-rc.2.md" in readme
    frozen_docs = {
        "docs/releases/v0.1.2-rc.1.md": "812990112fa73e0a2c6bc7928409398e5e9d56344f54869ca66756679854e6d3",
        "docs/releases/v0.1.2.md": "75eea6f44b5b691a5d4d6478411cf8fc83393ee8e7fb171e9e02a52bc3c1ab5b",
        "docs/releases/v0.1.3-rc.1.md": "2341640d9848c523a0ffdf7ed7136df906c18368c3d26b7c2fb707b9e1dfe0cf",
        "docs/releases/v0.1.3-rc.2.md": "bf884ffe46edab399ccaa2f54d8089b005ded6ad78fefa8d6c8bf1820b2f3775",
        "docs/releases/v0.1.3.md": "4830378533124f2fe29263b321bf9db42ffd348a80b1e48a58b927536af213f4",
        "docs/releases/v0.2.0-rc.1.md": "e41861fae2bf631f70681aa4956490db8994d732fda076bb6f4c78730d4abf92",
        "docs/releases/v0.2.0-rc.2.md": "26cbf9e98c4166fbab32977b8ccc018d32272134708531d29ee8f19c1d4a35b7",
        "docs/releases/v0.2.1.md": "afcaa9136e2bc94b7b639f1fe4711d08a871b38442a291ea8c507df49fc70463",
        "docs/releases/v0.3.0-rc.1.md": "46e6900fc7fb1d28cc8949c90fb9b3fd8a30b11501747908b81fc840a6adabdc",
        "docs/releases/v0.3.0-rc.2.md": "59614d24c52efa334a143f787034f666420bf6a75c21c2b2c36ca8402a04e9a5",
        "docs/releases/v0.3.0-rc.3.md": "0e39061890f381c269011242bc7c7c28a9410ddd825f66cbaa4a0a0e46502765",
        "docs/releases/v0.2.0.md": "91a34b6e28686b4f0d98f57483a95849640a85d070c7c173fe4b307e96578fe5",
        "docs/releases/v0.3.0.md": "1bf4292e9b34a3056551ac64ed4c89eed7a4b7e1a7c844477d907d75f96fd63b",
        "docs/releases/v0.4.0-rc.1.md": "83ae50beec0522b99c3a6a37c37597a0dfcd379ba6f3f2729d3959fdb578f2d7",
        "docs/releases/v0.4.0-rc.2.md": "b3cd935ee275a518bbe5a1625ac776972e7e7d8cb5fbc80305d45cebace5a775",
        "docs/releases/v0.4.0.md": "3aa81ec70414176c757fff0e59186074737c3326e16298a0cce462b327a7d44d",
        "docs/releases/v0.4.1-rc.1.md": "982a52a1364ef8d28abdc335aecf438e212a111dab92ef1bfa1c235375346694",
        "docs/releases/v0.4.1.md": "71130246ad5d1d7af19126cdddd8d92bd98f39d98a83e0185645dd631e7f8973",
        "docs/releases/v0.4.2-rc.1.md": "25f1508f53ea9f17ae2d34762138d7be8c8e44eab5838e07c8eaa50873cd7bf1",
        "docs/releases/v0.4.2.md": "3112c084f80498446091a7d6dbf69cf15380459e43b63330d96e9f18d9da0f71",
        "docs/releases/v0.4.3-rc.1.md": "f9c03a22599646728995f172cf0c019a3b9b17812ba8da53e2f6c097affcacf0",
        "docs/releases/v0.4.3.md": "7c170d5c1e36ec97378c7fd45ff9998b8c10dcd1131033f9069314ff8634878b",
        "docs/releases/v0.4.4-rc.1.md": "dd7520458e24d6f50a96dc4dd196b53b1c9d9a7a58a68332851cbcc29a193306",
        "docs/releases/v0.4.4.md": "f5a0f38fb842028942df7a8d99a87ace0b08acad495f2fd0e0322112c1330ded",
        "docs/releases/v0.4.5-rc.1.md": "c06796df0d7f1d1c8b7816489fea517e6df75d023d93d2cb2c18b1006d5debac",
        "docs/releases/v0.4.5.md": "49c11edf1c325e4c9243c779ccdc862ce57c4d50670d50e4d00252476744e638",
        "docs/releases/v0.5.0-rc.1.md": "0020c0485c736ec002fa3a11cc8cf0cb576fca5e79b44fb5e1afaff445993ba4",
        "docs/releases/v0.5.0.md": "2c0a10887398a71f34e999ad6362ae9a4c77278cc1ea88db212e64a426fc72ae",
        "docs/releases/v0.5.1-rc.1.md": "0cf4161a44ac520f7a7233605914c46444e5d01f184467cd32ea05836fe2a418",
        "docs/releases/v0.5.1.md": "3af448cab08e1603db2ee268f897a782e5c22749c9aada3d107b92d84e21dff6",
        "docs/releases/v0.5.2-rc.1.md": "a3618abee4f6a950a3c5b4d5a222745141a72d5f415a7dfc93694439eca0502a",
    }
    for path, digest in frozen_docs.items():
        assert hashlib.sha256((ROOT / path).read_bytes()).hexdigest() == digest, path


def test_v020_rc1_notes_remain_a_historical_candidate() -> None:
    rc = (ROOT / "docs/releases/v0.2.0-rc.1.md").read_text()
    readme = (ROOT / "README.md").read_text()
    assert "| Git tag | `v0.2.0-rc.1`" in rc
    assert "`astrumweaver==0.2.0rc1`" in rc
    assert "`0.2.0pre1`" in rc
    assert "Published `v0.1.3`" in rc
    # The breaking Bonsai removal and the unchanged migrations are stated.
    assert "bonsai2-pq2" in rc and "PR #265" in rc
    assert "`000`–`005` are unchanged since v0.1.3" in " ".join(rc.split())
    for pr in ("#261", "#266", "#267", "#268", "#269", "#270"):
        assert pr in rc, pr
    assert "No audio engine is qualified" in " ".join(rc.split())
    assert "does not update running services" in rc
    assert "SHA256SUMS" in rc
    assert "docs/releases/v0.2.0-rc.1.md" in readme


def test_v020_rc2_notes_remain_a_historical_candidate() -> None:
    rc = (ROOT / "docs/releases/v0.2.0-rc.2.md").read_text()
    readme = (ROOT / "README.md").read_text()
    flat = " ".join(rc.split())
    assert "| Git tag | `v0.2.0-rc.2`" in rc
    assert "`astrumweaver==0.2.0rc2`" in rc
    assert "`0.2.0pre2`" in rc
    assert "Published `v0.1.3`" in rc and "Published `v0.2.0-rc.1`" in rc
    assert "92f023d0c2746150845d43e5d097bd1c9549e83c" in rc
    # rc.1's breaking Bonsai removal still applies to this candidate.
    assert "bonsai2-pq2" in rc and "PR #265" in rc
    for pr in ("#272", "#273", "#274"):
        assert pr in rc, pr
    assert "`000`–`005` are unchanged since v0.1.3" in flat
    assert "No audio engine is qualified" in flat
    assert "does not update running services" in rc
    assert "`admission_wait_seconds` is off unless configured" in rc
    assert "SHA256SUMS" in rc
    assert "docs/releases/v0.2.0-rc.2.md" in readme


def test_v020_ga_notes_remain_a_historical_release() -> None:
    ga = (ROOT / "docs/releases/v0.2.0.md").read_text()
    readme = (ROOT / "README.md").read_text()
    flat = " ".join(ga.split())
    assert "| Intended Git tag | `v0.2.0`" in ga
    assert "`astrumweaver==0.2.0`" in ga
    assert "| Nix Control, Worker, Installer and Integration | `0.2.0` |" in ga
    assert "Published `v0.1.3`" in ga
    assert "`v0.2.0-rc.1` and `v0.2.0-rc.2`" in ga
    # GA is a metadata-only promotion of the exact published rc.2 source.
    assert "94434a652f76ba088d1e85f58b76c7ab8e4ae05d" in ga
    assert "version-and-release-metadata-only" in ga
    assert "bonsai2-pq2" in ga and "#265" in ga
    for pr in ("#266", "#268", "#269", "#270", "#272", "#273", "#274"):
        assert pr in ga, pr
    assert "`000`–`005` are unchanged since v0.1.3" in flat
    assert "No audio engine is qualified" in flat
    assert "does not update running services" in flat
    assert "SHA256SUMS" in ga
    assert "docs/releases/v0.2.0.md" in readme


def test_v021_notes_remain_a_historical_release() -> None:
    notes = (ROOT / "docs/releases/v0.2.1.md").read_text()
    readme = (ROOT / "README.md").read_text()
    flat = " ".join(notes.split())
    assert "| Intended Git tag | `v0.2.1`" in notes
    assert "`astrumweaver==0.2.1`" in notes
    assert "| Nix Control, Worker, Installer and Integration | `0.2.1` |" in notes
    assert "Published `v0.2.0`" in notes
    assert "8e6633668c33d0058279f11613a8dcf8a1b40593" in notes
    assert "PR #277" in notes and "psycopg-pool" in notes
    # Upgrades from v0.1.x still take v0.2.0's breaking change.
    assert "bonsai2-pq2" in notes and "#265" in notes
    assert "`000`–`005` are unchanged since v0.1.3" in flat
    assert "No audio engine is qualified" in flat
    assert "does not update running services" in flat
    assert "SHA256SUMS" in notes
    assert "releases/tag/v0.2.1)" in readme
    assert "docs/releases/v0.2.1.md" in readme


def test_v030_rc1_notes_remain_a_historical_candidate() -> None:
    rc = (ROOT / "docs/releases/v0.3.0-rc.1.md").read_text()
    readme = (ROOT / "README.md").read_text()
    flat = " ".join(rc.split())
    assert "| Git tag | `v0.3.0-rc.1`" in rc
    assert "`tsumgi==0.3.0rc1`" in rc and "`0.3.0pre1`" in rc
    assert "Published `v0.2.1`" in rc
    # The rename and its breaking names are stated, with the way to move a host.
    for name in ("services.tsumgi", "TSUMGI_*", "x_tsumgi", "tsumgi-decisions-v1", "tsumgi_revision"):
        assert name in rc, name
    assert "tsumgi-migrate-host" in rc and "tsumgi-repin-decision" in rc
    assert "docs/releases/v0.3.0-rc.1.md" in readme  # kept as history
    # Honest about what was and was not exercised.
    assert "has not yet been cut over in production" in flat
    assert "No audio engine is qualified" in flat
    assert "Epoch preparation has no release path yet" in flat
    assert "does not update running services" in flat
    assert "006_audio_epoch_fences.sql" in rc and "007_audio_epoch_preparations.sql" in rc
    assert "refuses a database that is not at `007`" in flat
    assert "SHA256SUMS" in rc


def test_v030_rc2_notes_remain_a_historical_candidate() -> None:
    rc = (ROOT / "docs/releases/v0.3.0-rc.2.md").read_text()
    readme = (ROOT / "README.md").read_text()
    assert "| Git tag | `v0.3.0-rc.2`" in rc
    assert "`tsumgi==0.3.0rc2`" in rc and "`0.3.0pre2`" in rc
    assert "cp: missing destination file operand" in rc
    assert "docs/releases/v0.3.0-rc.2.md" in readme  # kept as history


def test_v030_rc3_notes_remain_a_historical_candidate() -> None:
    rc = (ROOT / "docs/releases/v0.3.0-rc.3.md").read_text()
    readme = (ROOT / "README.md").read_text()
    assert "| Git tag | `v0.3.0-rc.3`" in rc
    assert "`tsumgi==0.3.0rc3`" in rc and "`0.3.0pre3`" in rc
    assert "PR #300" in rc and "tsumgi-llama-decision-cuda-sm" in rc
    assert "docs/releases/v0.3.0-rc.3.md" in readme  # kept as history


def test_v030_ga_notes_remain_a_historical_release() -> None:
    ga = (ROOT / "docs/releases/v0.3.0.md").read_text()
    readme = (ROOT / "README.md").read_text()
    flat = " ".join(ga.split())
    assert "| Git tag | `v0.3.0` " in ga
    assert "`tsumgi==0.3.0`" in ga
    assert "| Nix Control, Worker, Installer and Integration | `0.3.0` |" in ga
    assert "Published `v0.2.1`" in ga
    assert "`v0.3.0-rc.2` and `v0.3.0-rc.3`" in ga
    # GA is a metadata-only promotion of the published rc.3 source.
    assert "bd83e5d" in ga and "version-and-release-metadata-only" in ga
    # The breaking changes and the tools are still stated.
    for name in ("services.tsumgi", "TSUMGI_*", "x_tsumgi", "tsumgi-decisions-v1", "tsumgi_revision"):
        assert name in ga, name
    assert "tsumgi-migrate-host" in ga and "tsumgi-repin-decision" in ga
    assert "No audio engine is qualified" in flat
    assert "Epoch preparation has no release path yet" in flat
    assert "does not update running services" in flat or "does **not** upgrade" in ga
    assert "refuses a database that is not at `007`" in flat
    assert "SHA256SUMS" in ga
    assert "releases/tag/v0.3.0)" in readme
    assert "docs/releases/v0.3.0.md" in readme and "docs/host-migration.md" in readme


def test_v040_rc2_notes_remain_a_historical_candidate() -> None:
    rc = (ROOT / "docs/releases/v0.4.0-rc.2.md").read_text()
    readme = (ROOT / "README.md").read_text()
    assert "| Git tag | `v0.4.0-rc.2`" in rc
    assert "`tsumgi==0.4.0rc2`" in rc and "`0.4.0pre2`" in rc
    assert "PR #329" in rc and "/nix/store" in rc
    assert "docs/releases/v0.4.0-rc.2.md" in readme  # kept as history


def test_v040_ga_notes_remain_a_historical_release() -> None:
    ga = (ROOT / "docs/releases/v0.4.0.md").read_text()
    readme = (ROOT / "README.md").read_text()
    flat = " ".join(ga.split())
    assert "| Git tag | `v0.4.0` " in ga
    assert "`tsumgi==0.4.0`" in ga
    assert "| Nix Control, Worker, Installer and Integration | `0.4.0` |" in ga
    assert "Published `v0.3.0`" in ga
    assert "229c66d" in ga and "version-and-release-metadata-only" in flat
    assert "apply `008` before starting this Control" in flat
    assert "No audio engine is qualified" in flat
    assert "SHA256SUMS" in ga
    assert "releases/tag/v0.4.0)" in readme
    assert "docs/releases/v0.4.0.md" in readme


def test_v041_rc_notes_remain_a_historical_candidate() -> None:
    rc = (ROOT / "docs/releases/v0.4.1-rc.1.md").read_text()
    readme = (ROOT / "README.md").read_text()
    assert "| Git tag | `v0.4.1-rc.1`" in rc
    assert "`tsumgi==0.4.1rc1`" in rc and "`0.4.1pre1`" in rc
    assert "#310" in rc and "recovery_window_seconds" in rc
    assert "docs/releases/v0.4.1-rc.1.md" in readme  # kept as history


def test_v041_ga_notes_remain_a_historical_release() -> None:
    ga = (ROOT / "docs/releases/v0.4.1.md").read_text()
    readme = (ROOT / "README.md").read_text()
    flat = " ".join(ga.split())
    assert "| Git tag | `v0.4.1` " in ga
    assert "`tsumgi==0.4.1`" in ga
    assert "| Nix Control, Worker, Installer and Integration | `0.4.1` |" in ga
    assert "Published `v0.4.0`" in ga
    assert "d1efdb0" in ga and "version-and-release-metadata-only" in flat
    assert "No audio engine is qualified" in flat
    assert "SHA256SUMS" in ga
    assert "releases/tag/v0.4.1)" in readme
    assert "docs/releases/v0.4.1.md" in readme


def test_v042_rc_notes_remain_a_historical_candidate() -> None:
    rc = (ROOT / "docs/releases/v0.4.2-rc.1.md").read_text()
    readme = (ROOT / "README.md").read_text()
    assert "| Git tag | `v0.4.2-rc.1`" in rc
    assert "`tsumgi==0.4.2rc1`" in rc and "`0.4.2pre1`" in rc
    for name in ("#309", "#318", "#308", "queue_depth", "input_chars"):
        assert name in rc, name
    assert "docs/releases/v0.4.2-rc.1.md" in readme  # kept as history


def test_v042_ga_notes_remain_a_historical_release() -> None:
    ga = (ROOT / "docs/releases/v0.4.2.md").read_text()
    readme = (ROOT / "README.md").read_text()
    flat = " ".join(ga.split())
    assert "| Git tag | `v0.4.2` " in ga
    assert "`tsumgi==0.4.2`" in ga
    assert "| Nix Control, Worker, Installer and Integration | `0.4.2` |" in ga
    assert "Published `v0.4.1`" in ga
    assert "78d7c85" in ga and "version-and-release-metadata-only" in flat
    assert "No audio engine is qualified" in flat
    assert "SHA256SUMS" in ga
    assert "releases/tag/v0.4.2)" in readme
    assert "docs/releases/v0.4.2.md" in readme


def test_v043_rc_notes_remain_a_historical_candidate() -> None:
    rc = (ROOT / "docs/releases/v0.4.3-rc.1.md").read_text()
    readme = (ROOT / "README.md").read_text()
    assert "| Git tag | `v0.4.3-rc.1`" in rc
    assert "`tsumgi==0.4.3rc1`" in rc and "`0.4.3pre1`" in rc
    for name in ("#53", "client_auth", "TSUMGI_AUDIO_CLIENT_TOKEN"):
        assert name in rc, name
    assert "docs/releases/v0.4.3-rc.1.md" in readme  # kept as history


def test_v043_ga_notes_remain_a_historical_release() -> None:
    ga = (ROOT / "docs/releases/v0.4.3.md").read_text()
    readme = (ROOT / "README.md").read_text()
    flat = " ".join(ga.split())
    assert "| Git tag | `v0.4.3` " in ga
    assert "`tsumgi==0.4.3`" in ga
    assert "| Nix Control, Worker, Installer and Integration | `0.4.3` |" in ga
    assert "Published `v0.4.2`" in ga
    assert "5f4cc83" in ga and "version-and-release-metadata-only" in flat
    assert "No audio engine is qualified" in flat
    assert "SHA256SUMS" in ga
    assert "releases/tag/v0.4.3)" in readme
    assert "docs/releases/v0.4.3.md" in readme


def test_v044_rc_notes_remain_a_historical_candidate() -> None:
    rc = (ROOT / "docs/releases/v0.4.4-rc.1.md").read_text()
    readme = (ROOT / "README.md").read_text()
    assert "| Git tag | `v0.4.4-rc.1`" in rc
    assert "`tsumgi==0.4.4rc1`" in rc and "`0.4.4pre1`" in rc
    for name in ("#342", "https://", "loopback", "control_url"):
        assert name in rc, name
    assert "docs/releases/v0.4.4-rc.1.md" in readme  # kept as history


def test_v044_ga_notes_remain_a_historical_release() -> None:
    ga = (ROOT / "docs/releases/v0.4.4.md").read_text()
    readme = (ROOT / "README.md").read_text()
    flat = " ".join(ga.split())
    assert "| Git tag | `v0.4.4` " in ga
    assert "`tsumgi==0.4.4`" in ga
    assert "| Nix Control, Worker, Installer and Integration | `0.4.4` |" in ga
    assert "Published `v0.4.3`" in ga
    assert "d6d9cc6" in ga and "version-and-release-metadata-only" in flat
    assert "No audio engine is qualified" in flat
    assert "SHA256SUMS" in ga
    assert "releases/tag/v0.4.4)" in readme
    assert "docs/releases/v0.4.4.md" in readme


def test_v045_rc_notes_remain_a_historical_candidate() -> None:
    rc = (ROOT / "docs/releases/v0.4.5-rc.1.md").read_text()
    readme = (ROOT / "README.md").read_text()
    assert "| Git tag | `v0.4.5-rc.1`" in rc
    assert "`tsumgi==0.4.5rc1`" in rc and "`0.4.5pre1`" in rc
    for name in ("#345", "symlink", "stylebert_bootstrap_failed"):
        assert name in rc, name
    assert "docs/releases/v0.4.5-rc.1.md" in readme  # kept as history


def test_v045_ga_notes_remain_a_historical_release() -> None:
    ga = (ROOT / "docs/releases/v0.4.5.md").read_text()
    readme = (ROOT / "README.md").read_text()
    flat = " ".join(ga.split())
    assert "| Git tag | `v0.4.5` " in ga
    assert "`tsumgi==0.4.5`" in ga
    assert "| Nix Control, Worker, Installer and Integration | `0.4.5` |" in ga
    assert "Published `v0.4.4`" in ga
    assert "bffc03d" in ga and "version-and-release-metadata-only" in flat
    assert "No audio engine is qualified" in flat
    assert "SHA256SUMS" in ga
    assert "releases/tag/v0.4.5)" in readme
    assert "docs/releases/v0.4.5.md" in readme


def test_v050_rc_notes_remain_a_historical_candidate() -> None:
    rc = (ROOT / "docs/releases/v0.5.0-rc.1.md").read_text()
    readme = (ROOT / "README.md").read_text()
    assert "| Git tag | `v0.5.0-rc.1`" in rc
    assert "`tsumgi==0.5.0rc1`" in rc and "`0.5.0pre1`" in rc
    for name in ("#348", "gpu_budget_mb", "gpu_parent_id", "009_worker_gpu_shares.sql"):
        assert name in rc, name
    assert "docs/releases/v0.5.0-rc.1.md" in readme  # kept as history


def test_v050_ga_notes_remain_a_historical_release() -> None:
    ga = (ROOT / "docs/releases/v0.5.0.md").read_text()
    readme = (ROOT / "README.md").read_text()
    flat = " ".join(ga.split())
    assert "| Git tag | `v0.5.0` " in ga
    assert "`tsumgi==0.5.0`" in ga
    assert "| Nix Control, Worker, Installer and Integration | `0.5.0` |" in ga
    assert "91d7c1e" in ga and "version-and-release-metadata-only" in flat
    for name in ("#348", "gpu_budget_mb", "gpu_parent_id", "009_worker_gpu_shares.sql"):
        assert name in ga, name
    assert "apply `009` before starting this Control" in flat
    assert "SHA256SUMS" in ga
    assert "releases/tag/v0.5.0)" in readme
    assert "docs/releases/v0.5.0.md" in readme


def test_v051_rc_notes_remain_a_historical_candidate() -> None:
    rc = (ROOT / "docs/releases/v0.5.1-rc.1.md").read_text()
    readme = (ROOT / "README.md").read_text()
    assert "| Git tag | `v0.5.1-rc.1`" in rc
    assert "`tsumgi==0.5.1rc1`" in rc and "`0.5.1pre1`" in rc
    for name in ("#351", "#310", "recycle_after_jobs"):
        assert name in rc, name
    assert "docs/releases/v0.5.1-rc.1.md" in readme  # kept as history


def test_v051_ga_notes_remain_a_historical_release() -> None:
    ga = (ROOT / "docs/releases/v0.5.1.md").read_text()
    readme = (ROOT / "README.md").read_text()
    flat = " ".join(ga.split())
    assert "| Git tag | `v0.5.1` " in ga
    assert "`tsumgi==0.5.1`" in ga
    assert "| Nix Control, Worker, Installer and Integration | `0.5.1` |" in ga
    assert "26aff56" in ga and "version-and-release-metadata-only" in flat
    for name in ("#351", "#310", "recycle_after_jobs"):
        assert name in ga, name
    assert "SHA256SUMS" in ga
    assert "releases/tag/v0.5.1)" in readme
    assert "docs/releases/v0.5.1.md" in readme


def test_v052_rc_notes_remain_a_historical_candidate() -> None:
    rc = (ROOT / "docs/releases/v0.5.2-rc.1.md").read_text()
    readme = (ROOT / "README.md").read_text()
    assert "| Git tag | `v0.5.2-rc.1`" in rc
    assert "`tsumgi==0.5.2rc1`" in rc and "`0.5.2pre1`" in rc
    for name in ("#355", "-standby", "recycle_after_jobs"):
        assert name in rc, name
    assert "docs/releases/v0.5.2-rc.1.md" in readme  # kept as history


def test_v052_ga_notes_match_metadata_and_promote_rc1_unchanged() -> None:
    ga = (ROOT / "docs/releases/v0.5.2.md").read_text()
    readme = (ROOT / "README.md").read_text()
    flat = " ".join(ga.split())
    assert PROJECT_VERSION == "0.5.2" and CURRENT_NIX_VERSION == "0.5.2"
    assert "| Git tag | `v0.5.2` " in ga
    assert "`tsumgi==0.5.2`" in ga
    assert "| Nix Control, Worker, Installer and Integration | `0.5.2` |" in ga
    assert "Published `v0.5.1`" in ga
    assert "7f46cdc" in ga and "version-and-release-metadata-only" in flat
    for name in ("#355", "#354", "-standby", "recycle_after_jobs"):
        assert name in ga, name
    assert "The JVNV serving identity changes" in flat
    assert "No audio engine is qualified" in flat
    assert "does not update any running service" in flat
    assert "SHA256SUMS" in ga
    assert "> **Published stable release:** [v0.5.2]" in readme
    assert "docs/releases/v0.5.2.md" in readme
