from __future__ import annotations

import json
from pathlib import Path

import catalogue_engine as engine
import pfb_pkg
import pytest

from tests import catalogue_fixtures as fixtures


def test_emit_catalog_writes_installable_descriptors(tmp_path: Path) -> None:
    packages = tmp_path / "packages"
    packages.mkdir()
    source = packages / "demo-1.0_1.pkg"
    fixtures.make_pkg(source)
    output = tmp_path / "repo"

    assert engine.emit_catalog(output, [source], root=tmp_path) == 1
    assert (output / source.name).read_bytes() == source.read_bytes()
    assert (output / "meta").read_text() == (output / "meta.conf").read_text()
    manifest = pfb_pkg.zstd_decompress((output / "packagesite.pkg").read_bytes())
    assert b'"name":"demo"' in manifest


def test_emit_catalog_writes_an_empty_catalogue_only_when_asked(tmp_path: Path) -> None:
    output = tmp_path / "repo" / "amd64"

    with pytest.raises(engine.BuildRepoError, match="pool is empty"):
        engine.emit_catalog(output, [], root=tmp_path)
    assert engine.emit_catalog(output, [], root=tmp_path, allow_empty=True) == 0
    assert sorted(p.name for p in output.iterdir()) == ["data.pkg", "meta", "meta.conf", "packagesite.pkg"]


def test_emit_catalog_replaces_its_own_files_and_keeps_subfolders(tmp_path: Path) -> None:
    """A rebuild of <channel>/<varver> must not delete the per-architecture catalogues inside it."""
    packages = tmp_path / "packages"
    packages.mkdir()
    old, new = packages / "demo-1.0_1.pkg", packages / "demo-1.0_2.pkg"
    fixtures.make_pkg(old)
    fixtures.make_pkg(new, version="1.0_2")
    output = tmp_path / "repo"
    engine.emit_catalog(output, [old], root=tmp_path)
    leaf = output / "amd64"
    engine.emit_catalog(leaf, [old], root=tmp_path)

    engine.emit_catalog(output, [new], root=tmp_path)

    assert not (output / old.name).exists()
    assert (output / new.name).is_file()
    assert (leaf / old.name).read_bytes() == old.read_bytes()
    assert (leaf / "packagesite.pkg").is_file()


def test_emit_catalog_unlinks_a_symlinked_entry_and_removes_a_stray_folder(tmp_path: Path) -> None:
    source = tmp_path / "demo-1.0_1.pkg"
    fixtures.make_pkg(source)
    output, outside = tmp_path / "repo", tmp_path / "outside"
    (outside / "keep").mkdir(parents=True)
    engine.emit_catalog(output, [source], root=tmp_path)
    (output / "linked").symlink_to(outside, target_is_directory=True)
    (output / "stray").mkdir()

    engine.emit_catalog(output, [source], root=tmp_path)

    assert not (output / "linked").exists() and not (output / "stray").exists()
    assert (outside / "keep").is_dir()


def test_emit_catalog_serves_one_architecture_in_its_folder(tmp_path: Path) -> None:
    """A per-architecture catalogue (<channel>/<varver>/<arch>/) holds that CPU's packages (pfBlockerNG/pfBlockerNG#4322)."""
    compiled = tmp_path / "demo-1.0_1.pkg"
    fixtures.make_pkg(compiled, abi="FreeBSD:15:aarch64")

    assert engine.emit_catalog(tmp_path / "repo" / "aarch64", [compiled], root=tmp_path) == 1


@pytest.mark.parametrize(
    "abis",
    [("FreeBSD:15:amd64", "FreeBSD:15:*"), ("FreeBSD:15:amd64", "FreeBSD:16:amd64"), ("FreeBSD:15:*", "FreeBSD:16:*")],
)
def test_emit_catalog_rejects_mixed_abis(tmp_path: Path, abis: tuple[str, str]) -> None:
    paths = [tmp_path / "demo-1.0_1.pkg", tmp_path / "dep-2.0.pkg"]
    fixtures.make_pkg(paths[0], abi=abis[0])
    fixtures.make_pkg(paths[1], name="dep", version="2.0", abi=abis[1])

    with pytest.raises(engine.BuildRepoError, match="mixed ABIs"):
        engine.emit_catalog(tmp_path / "repo" / "amd64", paths, root=tmp_path)


def test_emit_catalog_rejects_a_cpu_outside_the_architectures(tmp_path: Path) -> None:
    source = tmp_path / "demo-1.0_1.pkg"
    fixtures.make_pkg(source, abi="FreeBSD:15:sparc64")

    with pytest.raises(engine.BuildRepoError, match="neither CPU-wildcarded"):
        engine.emit_catalog(tmp_path / "repo" / "sparc64", [source], root=tmp_path)


@pytest.mark.parametrize("dest", ["repo", "repo/aarch64", "repo/sparc64"])
def test_emit_catalog_takes_a_concrete_abi_only_in_its_own_architecture_folder(tmp_path: Path, dest: str) -> None:
    source = tmp_path / "demo-1.0_1.pkg"
    fixtures.make_pkg(source, abi="FreeBSD:15:amd64")

    with pytest.raises(engine.BuildRepoError, match="architecture"):
        engine.emit_catalog(tmp_path / dest, [source], root=tmp_path)


def test_validate_catalogue_name_rejects_traversal() -> None:
    with pytest.raises(engine.BuildRepoError, match="catalog"):
        engine._validate_catalog_name("../escape")


def test_signed_catalogue_carries_verifiable_public_key_and_signature(
    tmp_path: Path,
) -> None:
    packages = tmp_path / "packages"
    packages.mkdir()
    package = packages / "demo-1.0_1.pkg"
    fixtures.make_pkg(package)
    key = fixtures._gen_key(tmp_path / "repo.key")
    output = tmp_path / "repo"
    engine.emit_catalog(output, [package], root=tmp_path, sign_key=key)
    members = fixtures._sig_members(output / "packagesite.pkg")
    public = members["packagesite.yaml.pub"][len(engine.PKGSIGN_ECDSA_HEAD) :]
    signature = members["packagesite.yaml.sig"][len(engine.PKGSIGN_ECDSA_HEAD) :]
    message = fixtures._pkg_signed_message(
        fixtures._read_member(output / "packagesite.pkg", "packagesite.yaml")
    )
    assert fixtures._openssl_verify(message, signature, public, tmp_path)


def test_catalog_object_preserves_manifest_and_repo_fields() -> None:
    manifest = {"name": "demo", "version": "1.0", "abi": "FreeBSD:15:*", "flatsize": 3}
    obj = engine.catalog_object(
        manifest, pkg_name="demo-1.0.pkg", sum_="2$sum", pkgsize=7
    )
    assert json.loads(json.dumps(obj)) == {
        "name": "demo",
        "version": "1.0",
        "abi": "FreeBSD:15:*",
        "sum": "2$sum",
        "flatsize": 3,
        "path": "demo-1.0.pkg",
        "repopath": "demo-1.0.pkg",
        "pkgsize": 7,
    }


def test_catalog_object_derived_fields_override_untrusted_manifest_values() -> None:
    manifest = {
        "name": "demo",
        "version": "1.0",
        "sum": "attacker",
        "path": "../../outside.pkg",
        "repopath": "../../outside.pkg",
        "pkgsize": 999,
    }
    obj = engine.catalog_object(
        manifest, pkg_name="demo-1.0.pkg", sum_="2$trusted", pkgsize=7
    )
    assert {name: obj[name] for name in ("sum", "path", "repopath", "pkgsize")} == {
        "sum": "2$trusted",
        "path": "demo-1.0.pkg",
        "repopath": "demo-1.0.pkg",
        "pkgsize": 7,
    }
