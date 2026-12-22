"""Tests for scripts/publish_release.py — issue #2146 step R2 (tagged-release
publisher CLI): parse tagged intake, verify every downloaded .pkg asset against the
pinned ROUTE matrix (publish_catalogues.verify_asset/verify_run — S1, gated), then
assemble every (channel, varver) target this run's canonical assets cover
(catalogue_assembly.prune_retained/regenerate_catalogue/verify_multi_destination_identity
— S3, gated). No git — this module never shells out; the workflow owns commit/push.

No ledger — "already published" is read straight off the files already on disk, so
these tests exercise the tree as the source of truth: run publish_release.run() twice
with the same assets and assert nothing changes the second time, run it with a new
tag and assert the new version replaces the old one (one version per catalogue, #3390), etc.

Fixture .pkg archives mirror tests/test_publish_catalogues.py's _wrap_canonical_pkg /
_wrap_dependency_pkg (full validate_project_pkg-shaped canonical archives, minimal
dependency archives) and _record (a genuine, build_input_digest-bound record) —
duplicated here rather than imported, matching this repo's existing per-file fixture
convention (test_catalogue_assembly.py does the same rather than cross-importing
test_publish_catalogues.py's private helpers).
"""

from __future__ import annotations
import copy

import hashlib
import io
import itertools
import json
import re
import shutil
import sys
import tarfile
import tempfile
import unittest
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import cast
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import catalogue_assembly as ca
import catalogue_engine
import catalogue_fixtures as tbrp
import gen_landing as gl
import pfb_pkg
import publish_catalogues as pc
import publish_release as pr
import tagged_release_handoff as trh

_REPO = pc.EXPECTED_SOURCE_REPOSITORY
_DEPENDENCY_BUILDER = {
    "python": "3.11.15",
    "pip": "26.2.1",
    "setuptools": "75.6.0",
    "wheel": "0.45.1",
    "zstandard": "0.25.0",
    "uv": "0.12.6",
    "uv_lock_sha256": "2d9aa34742bd0a43e69c8cc1216e23130145369b7ac32a5603e5eb42094d00d9",
}
_LIVE_HANDOFF_FIXTURE = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "tagged-release-handoff-v4.0.0.a1.json"
)
_LIVE_TAG = "v4.0.0.a1"
_LIVE_SOURCE_SHA = "1b4de7de972947b2113584a7caab9f6d61e14ce1"
_LIVE_PORTS_SHA = "dda1c42793ba8f6b78cf5472ca6db25f7a0a13c2"
_LIVE_EPOCH = 1787775131
_DEP_ORIGIN = "textproc/py-charset-normalizer"

# --------------------------------------------------------------------------- #
# The closed ROUTE matrix this ticket's coverage matrix names: ce-2.8 (FreeBSD 15,
# carries the one extra_pkgs dependency), plus-26.03 + plus-26.07 (both FreeBSD 16,
# no dependency) — plus one route-only row (a later-major frozen catalogue with no
# build this run) used only by the dependency-target-resolution rejection test.
# --------------------------------------------------------------------------- #

ROW_CE: dict[str, object] = {
    "pfsense_version": "2.8",
    "channel": "CE",
    "freebsd_version": "15.0-RELEASE",
    "freebsd_major": "15",
    "php_version": "8.3",
    "py_flavor": "py311",
    "variant": "CE",
    "status": "active",
    "extra_pkgs": ["textproc/py-charset-normalizer"],
}

ROW_CE_PATCH: dict[str, object] = {
    **ROW_CE,
    "pfsense_version": "2.8.1",
    "extra_pkgs": [],
}

ROW_PLUS_03: dict[str, object] = {
    "pfsense_version": "26.03",
    "channel": "Plus",
    "freebsd_version": "16.0-RELEASE",
    "freebsd_major": "16",
    "php_version": "8.3",
    "py_flavor": "py311",
    "variant": "Plus",
    "status": "active",
    "extra_pkgs": [],
}

ROW_PLUS_07: dict[str, object] = {**ROW_PLUS_03, "pfsense_version": "26.07"}

# Twin dest tests declare textproc/py-twin themselves (issue #2403). Own lists —
# never mutate ROW_PLUS_03["extra_pkgs"] at import.
ROW_PLUS_03_TWIN: dict[str, object] = {
    **ROW_PLUS_03,
    "extra_pkgs": ["textproc/py-twin"],
}
ROW_PLUS_07_TWIN: dict[str, object] = {
    **ROW_PLUS_07,
    "extra_pkgs": ["textproc/py-twin"],
}

# Same-major dest scope (issue #2403): Plus shares CE's FreeBSD major, extra_pkgs=[].
ROW_PLUS_SAME_MAJOR: dict[str, object] = {
    **ROW_PLUS_03,
    "freebsd_version": "15.0-RELEASE",
    "freebsd_major": "15",
    "extra_pkgs": [],
}

ROW_CE_NO_EXTRA: dict[str, object] = {**ROW_CE, "extra_pkgs": []}

ROW_ROUTE_ONLY_17: dict[str, object] = {
    "pfsense_version": "17.0",
    "channel": "CE",
    "freebsd_version": "17.0-RELEASE",
    "freebsd_major": "17",
    "php_version": "8.3",
    "py_flavor": "py311",
    "variant": "CE",
    "status": "active",
    "extra_pkgs": [],
    "role": "route-only",
}

# A route-only row on FreeBSD 16 — lets a dependency's ABI clear axis 9 (S1's own
# "ABI matches SOME ROUTE row" check) via a row OTHER than the one its own suffix
# names, isolating publish_release's own suffix-row ABI cross-check (issue #2468).
ROW_ROUTE_ONLY_16: dict[str, object] = {
    "pfsense_version": "99.0",
    "channel": "CE",
    "freebsd_version": "16.0-RELEASE",
    "freebsd_major": "16",
    "php_version": "8.3",
    "py_flavor": "py311",
    "variant": "CE",
    "status": "active",
    "extra_pkgs": [],
    "role": "route-only",
}

_THREE_ROWS = (ROW_CE, ROW_PLUS_03, ROW_PLUS_07)


# --------------------------------------------------------------------------- #
# Fixture builders — genuine records (build_input_digest via the engine), and
# pure-Python zstd-tar .pkg archives (mirrors test_publish_catalogues.py).
# --------------------------------------------------------------------------- #

_TAG_FOR_CHANNEL = {"stable": "v4.0.0", "testing": "v4.0.1.b1", "edge": "v4.0.0.b1"}
_pkg_counter = itertools.count()


def _record(
    *,
    channel: str = "edge",
    row: dict[str, object] | None = None,
    source_sha: str = "a" * 40,
    canonical_package_version: str | None = None,
    release_line: str | None = None,
    source_tag: str | None = None,
    freebsd_ports_sha: str = "b" * 40,
    source_date_epoch: int = 0,
    dependency_builder: Mapping[str, str] = _DEPENDENCY_BUILDER,
) -> dict:
    row = row or ROW_CE
    major_minor = ".".join(cast(str, row["pfsense_version"]).split(".")[:2])
    tag = source_tag or _TAG_FOR_CHANNEL[channel]
    info = pfb_pkg.parse_release_tag(tag, channel)
    native = (
        pfb_pkg.CANONICAL_EMITTED_IDENTITY
        if channel == "stable"
        else f"{pfb_pkg.CANONICAL_EMITTED_IDENTITY}-{channel}"
    )
    record = {
        "schema": 1,
        "channel": channel,
        "release_line": info.release_line if release_line is None else release_line,
        "classification": info.stage,
        "source_tag": tag,
        "source_sha": source_sha,
        "canonical_package_version": canonical_package_version or info.pkg_version,
        "native_recipe_identity": native,
        "emitted_identity": pfb_pkg.CANONICAL_EMITTED_IDENTITY,
        "matrix_row": row,
        "freebsd_ports_sha": freebsd_ports_sha,
        "route": f"{channel}/{cast(str, row['variant']).lower()}-{major_minor}",
        "source_date_epoch": source_date_epoch,
        "dependency_builder": dict(dependency_builder),
        "build_input_digest": "",
    }
    record["build_input_digest"] = pfb_pkg.build_input_digest(record)
    return record


def _write_tar_pkg(path: Path, members: list[tuple[str, bytes, int, int]]) -> None:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tf:
        for name, data, mode, mtime in members:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = mode
            info.mtime = mtime
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "wheel"
            tf.addfile(info, io.BytesIO(data))
    path.write_bytes(
        pfb_pkg.zstd_compress(raw.getvalue(), pfb_pkg.PkgError, "zstd unavailable")
    )


def _read_catalogue_member(path: Path, member_name: str) -> bytes:
    raw = pfb_pkg.zstd_decompress(path.read_bytes())
    with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
        member = tf.extractfile(member_name)
        if member is None:
            raise AssertionError(f"{path.name}: missing {member_name}")
        return member.read()


def _write_catalogue_archive(
    path: Path,
    member_name: str,
    payload: bytes,
    *,
    extra_members: Sequence[tuple[str, bytes]] = (),
) -> None:
    _write_tar_pkg(
        path,
        [
            (name, data, 0o644, 0)
            for name, data in ((member_name, payload), *extra_members)
        ],
    )


def _packagesite_rows(catalogue_dir: Path) -> list[dict[str, object]]:
    payload = _read_catalogue_member(
        catalogue_dir / "packagesite.pkg", "packagesite.yaml"
    )
    return [json.loads(line) for line in payload.splitlines()]


def _data_rows(catalogue_dir: Path) -> list[dict[str, object]]:
    payload = _read_catalogue_member(catalogue_dir / "data.pkg", "data")
    data = json.loads(payload)
    if not isinstance(data, dict) or not isinstance(data.get("packages"), list):
        raise TypeError("data.pkg does not carry a packages array")
    return cast(list[dict[str, object]], data["packages"])


def _write_packagesite_rows(
    catalogue_dir: Path,
    rows: Sequence[dict[str, object]],
    *,
    member_name: str = "packagesite.yaml",
    extra_members: Sequence[tuple[str, bytes]] = (),
) -> None:
    payload = b"".join(
        json.dumps(row, separators=(",", ":")).encode("utf-8") + b"\n" for row in rows
    )
    _write_catalogue_archive(
        catalogue_dir / "packagesite.pkg",
        member_name,
        payload,
        extra_members=extra_members,
    )


def _wrap_canonical_pkg(
    directory: Path, record: dict, *, local_name: str
) -> tuple[Path, str]:
    """A full, validate_project_pkg-shaped canonical .pkg carrying ``record`` as its
    pfb_build_record annotation. Returns (path, sha256 of the bytes)."""
    row = record["matrix_row"]
    version = record["canonical_package_version"]
    epoch = record["source_date_epoch"]
    major = row["freebsd_major"]

    payload = {
        pfb_pkg._INFO_PATH: (
            f"<pfsensepkgs><package><name>pfBlockerNG</name><version>{version}</version></package></pfsensepkgs>"
        ).encode(),
        "/usr/local/pkg/pfblockerng/pfb_stub.py": b"print('ok')\n",
    }
    common = {
        "name": pfb_pkg.CANONICAL_EMITTED_IDENTITY,
        "origin": "net/pfSense-pkg-pfBlockerNG",
        "version": version,
        "abi": f"FreeBSD:{major}:*",
        "arch": f"freebsd:{major}:*",
        "prefix": "/usr/local",
        "annotations": {
            pfb_pkg.PFB_BUILD_RECORD_KEY: json.dumps(
                record, separators=(",", ":"), sort_keys=True
            )
        },
    }
    php_dep = "php" + row["php_version"].replace(".", "")
    python_dep = "python" + row["py_flavor"][2:]
    deps = {
        php_dep: {"origin": f"lang/{php_dep}", "version": "1.0"},
        python_dep: {"origin": f"lang/{python_dep}", "version": "1.0"},
    }
    # Real canonical manifests list the route row's extra packages as dependencies
    # (e.g. the nightly 3.4.7 build lists py311-charset-normalizer), named
    # ``<py_flavor>-<port name>``.
    for origin in row["extra_pkgs"]:
        portname = origin.split("/", 1)[1].removeprefix("py-")
        deps[f"{row['py_flavor']}-{portname}"] = {"origin": origin, "version": "3.4.0"}
    files = {
        name: {
            "sum": "1$" + hashlib.sha256(data).hexdigest(),
            "perm": "0644",
            "mtime": epoch,
            "size": len(data),
        }
        for name, data in payload.items()
    }
    full = {
        **common,
        "deps": deps,
        "files": files,
        "scripts": {
            "install": "#!/bin/sh\n/usr/local/bin/php -f /etc/rc.packages pfSense-pkg-pfBlockerNG ${2}\n",
            "deinstall": "#!/bin/sh\n/usr/local/bin/php -f /etc/rc.packages pfSense-pkg-pfBlockerNG ${2}\n",
        },
    }
    compact = {**common, "deps": deps}

    members = [
        (
            "+COMPACT_MANIFEST",
            json.dumps(compact, separators=(",", ":")).encode(),
            0o644,
            0,
        ),
        ("+MANIFEST", json.dumps(full, separators=(",", ":")).encode(), 0o644, 0),
    ]
    members.extend((name, data, 0o644, epoch) for name, data in payload.items())
    path = directory / local_name
    _write_tar_pkg(path, members)
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


def _wrap_dependency_pkg(
    directory: Path,
    *,
    name: str = "py311-charset-normalizer",
    version: str = "3.4.0",
    abi: str = "FreeBSD:15:*",
    local_name: str,
    origin: str | None = None,
    payload: dict[str, bytes] | None = None,
    source_date_epoch: int = 0,
    freebsd_ports_sha: str = "b" * 40,
    toolchain: Mapping[str, str] = _DEPENDENCY_BUILDER,
    distfile: str | None = None,
    distfile_sha256: str = "d" * 64,
    distfile_size: int = 1,
) -> tuple[Path, str]:
    match = re.fullmatch(r"py([0-9]+)-(.+)", name)
    if match is None:
        py_digits, portname = "311", name
    else:
        py_digits, portname = match.groups()
    py_flavor = f"py{py_digits}"
    major = abi.split(":")[1]
    origin = origin or f"textproc/py-{portname}"
    distfile = distfile or f"{portname}-{version}.tar.gz"
    record = {
        "schema": 1,
        "freebsd_ports_sha": freebsd_ports_sha,
        "port_origin": origin,
        "port_version": version,
        "distfile": distfile,
        "distfile_sha256": distfile_sha256,
        "distfile_size": distfile_size,
        "py_flavor": py_flavor,
        "freebsd_major": major,
        "abi": abi,
        "source_date_epoch": source_date_epoch,
        "toolchain": dict(toolchain),
    }
    annotation = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    raw_payload = payload or {
        f"/usr/local/lib/python{py_digits[0]}.{py_digits[1:]}/site-packages/{portname}/__init__.py": b""
    }
    package_payload = {
        path if path.startswith("/") else f"/usr/local/share/{portname}/{path}": data
        for path, data in raw_payload.items()
    }
    files = {
        path: {
            "sum": "1$" + hashlib.sha256(data).hexdigest(),
            "uname": "root",
            "gname": "wheel",
            "perm": "0644",
            "fflags": 0,
            "mtime": source_date_epoch,
            "size": len(data),
        }
        for path, data in package_payload.items()
    }
    common = {
        "name": name,
        "origin": origin,
        "version": version,
        "comment": f"{portname} test fixture",
        "maintainer": "tests@example.invalid",
        "www": "https://example.invalid/",
        "abi": abi,
        "arch": f"freebsd:{major}:*",
        "prefix": "/usr/local",
        "flatsize": sum(map(len, package_payload.values())),
        "licenselogic": "single",
        "licenses": ["MIT"],
        "desc": f"{portname} dependency fixture",
        "categories": ["textproc", "python"],
        "deps": {
            f"python{py_digits}": {
                "origin": f"lang/python{py_digits}",
                "version": "1.0",
            }
        },
        "annotations": {"pfb_dep_build_record": annotation},
    }
    compact = common
    full = {**common, "files": files}
    members = [
        (
            "+COMPACT_MANIFEST",
            json.dumps(compact, separators=(",", ":")).encode(),
            0o644,
            0,
        ),
        ("+MANIFEST", json.dumps(full, separators=(",", ":")).encode(), 0o644, 0),
    ]
    members.extend(
        (member, data, 0o644, source_date_epoch)
        for member, data in package_payload.items()
    )
    path = directory / local_name
    _write_tar_pkg(path, members)
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


def _canonical_declared_name(record: dict) -> str:
    row = record["matrix_row"]
    version = record["canonical_package_version"]
    return f"{pfb_pkg.CANONICAL_EMITTED_IDENTITY}-{version}-{row['variant']}-{row['pfsense_version']}.pkg"


def _dependency_declared_name(*, name: str, version: str, row: dict) -> str:
    return f"{name}-{version}-{row['variant']}-{row['pfsense_version']}.pkg"


# Hand-built VerifiedAssets for the unit-level _build_targets rows: no archive on
# disk, so each gate can be isolated from everything verify_asset/verify_run would
# otherwise reject first.
def _canonical_verified_asset(row: dict[str, object]) -> pc.VerifiedAsset:
    record = _record(channel="edge", row=row, source_tag="v4.0.0.b1")
    return pc.VerifiedAsset(
        asset_class="canonical",
        declared_name=_canonical_declared_name(record),
        canonical_name=f"{pfb_pkg.CANONICAL_EMITTED_IDENTITY}-{record['canonical_package_version']}.pkg",
        work_path=Path("canonical.pkg"),
        sha256="a" * 64,
        manifest={},
        record=record,
    )


def _dependency_verified_asset(
    *,
    abi: str,
    release_suffix: tuple[str, str] | None,
    name: str = "py311-charset-normalizer",
    version: str = "3.4.0",
) -> pc.VerifiedAsset:
    return pc.VerifiedAsset(
        asset_class="dependency",
        declared_name=f"{name}-{version}.pkg",
        canonical_name=f"{name}-{version}.pkg",
        work_path=Path(f"{name}-{version}.pkg"),
        sha256="b" * 64,
        manifest={
            "name": name,
            "version": version,
            "abi": abi,
            "origin": f"textproc/{name}",
        },
        release_suffix=release_suffix,
    )


def _run_result(
    *, canonical: pc.VerifiedAsset, dependency: pc.VerifiedAsset
) -> pc.RunResult:
    return pc.RunResult(
        intake=pc.parse_intake(_REPO, "1", "v4.0.0.b1", '["edge"]', "10:1"),
        canonical_assets=(canonical,),
        dependency_assets=(dependency,),
    )


def _populate_assets_dir(
    assets_dir: Path,
    *,
    channel: str = "edge",
    rows: Sequence[dict[str, object]] = (ROW_CE,),
    source_tag: str | None = None,
    canonical_package_version: str | None = None,
    include_dependency: bool = True,
    preserve_declared_extras: bool = False,
    dep_version: str = "3.4.0",
    dep_row: dict | None = None,
) -> dict[str, str]:
    """Write one canonical .pkg per row (+ one dependency .pkg, keyed to ``dep_row``
    or the first CE row) straight into ``assets_dir`` under their real declared
    Release-asset names, plus the digests.json sidecar. Returns the digests dict."""
    assets_dir.mkdir(parents=True, exist_ok=True)
    digests: dict[str, str] = {}
    for row in rows:
        record_row = (
            row
            if include_dependency or preserve_declared_extras
            else {**row, "extra_pkgs": []}
        )
        record = _record(
            channel=channel,
            row=record_row,
            source_tag=source_tag,
            canonical_package_version=canonical_package_version,
        )
        declared = _canonical_declared_name(record)
        _path, digest = _wrap_canonical_pkg(assets_dir, record, local_name=declared)
        digests[declared] = digest
    if include_dependency:
        row = dep_row or next(r for r in rows if r["variant"] == "CE")
        declared = _dependency_declared_name(
            name="py311-charset-normalizer", version=dep_version, row=row
        )
        _path, digest = _wrap_dependency_pkg(
            assets_dir,
            version=dep_version,
            abi=f"FreeBSD:{row['freebsd_major']}:*",
            local_name=declared,
        )
        digests[declared] = digest
    (assets_dir / pr._DIGESTS_FILENAME).write_text(
        json.dumps(digests), encoding="utf-8"
    )
    return digests


def _write_handoff(
    path: Path,
    *,
    rows: Sequence[dict[str, object]],
    tag: str,
    source_sha: str = "a" * 40,
    ports_sha: str = "b" * 40,
) -> Path:
    dependency_packages: dict[str, dict[str, dict[str, object]]] = {}
    for row in rows:
        origins = cast(list[str], row["extra_pkgs"])
        if not origins:
            continue
        suffix = f"-{row['variant']}-{row['pfsense_version']}.pkg"
        dependency_packages[suffix] = {}
        for origin in origins:
            portname = origin.split("/", 1)[1]
            if portname.startswith("py-"):
                portname = portname[3:]
            package_name = f"{row['py_flavor']}-{portname}"
            version = "1.0.0" if portname == "twin" else "3.4.0"
            for package in path.parent.glob(f"*{suffix}"):
                compact = pfb_pkg.read_compact_manifest(package)
                if compact.get("name") == package_name and compact.get("origin") == origin:
                    version = cast(str, compact["version"])
                    break
            distfile = f"{portname}-{version}.tar.gz"
            dependency_packages[suffix][origin] = {
                "portname": portname,
                "port_version": version,
                "distfile": distfile,
                "distfile_sha256": "d" * 64,
                "distfile_size": 1,
                "package_name": package_name,
                "package_version": version,
                "filename": f"{package_name}-{version}{suffix}",
                "freebsd_ports_sha": ports_sha,
                "source_date_epoch": 0,
                "toolchain": dict(_DEPENDENCY_BUILDER),
                "abi": f"FreeBSD:{row['freebsd_major']}:*",
                "freebsd_major": row["freebsd_major"],
                "py_flavor": row["py_flavor"],
            }
    payload = {
        "schema": 1,
        "kind": "tagged-release-handoff",
        "release_tag": tag,
        "source_sha": source_sha,
        "ci_metadata_sha": "c" * 40,
        "ports_sha": ports_sha,
        "source_date_epoch": 0,
        "dependency_builder": dict(_DEPENDENCY_BUILDER),
        "route_matrix": list(rows),
        "dependency_packages": dependency_packages,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _honest_dependency_free_rows(
    rows: Sequence[dict[str, object]], assets_dir: Path
) -> list[dict[str, object]]:
    package_names = {path.name for path in assets_dir.glob("*.pkg")}
    adjusted_rows: list[dict[str, object]] = []
    for raw_row in rows:
        row = dict(raw_row)
        suffix = f"-{row['variant']}-{row['pfsense_version']}.pkg"
        if row.get("extra_pkgs") and not any(
            name.endswith(suffix) and not name.startswith("pfSense-pkg-")
            for name in package_names
        ):
            row["extra_pkgs"] = []
        adjusted_rows.append(row)
    return adjusted_rows


def _run(
    *,
    pkg_repo: Path,
    assets_dir: Path,
    rows: Sequence[dict[str, object]],
    channel: str = "edge",
    destinations: str = '["edge"]',
    tag: str,
    release_id: str = "1",
    source_run_id: str = "10:1",
    source_sha: str = "a" * 40,
    sign_key: Path | None = None,
    notes_file: Path | None = None,
) -> pr.PublishReport:
    rows = _honest_dependency_free_rows(rows, assets_dir)
    handoff = _write_handoff(
        assets_dir / "pfblockerng-release-handoff.json",
        rows=rows,
        tag=tag,
        source_sha=source_sha,
    )
    return pr.run(
        source_repository=_REPO,
        release_id=release_id,
        release_tag=tag,
        source_sha=source_sha,
        destinations=destinations,
        source_run_id=source_run_id,
        assets_dir=assets_dir,
        pkg_repo=pkg_repo,
        handoff_file=handoff,
        sign_key=sign_key,
        notes_file=notes_file,
    )


def _refresh_digests(assets_dir: Path) -> None:
    digests = {
        package.name: hashlib.sha256(package.read_bytes()).hexdigest()
        for package in sorted(assets_dir.glob("*.pkg"))
    }
    (assets_dir / pr._DIGESTS_FILENAME).write_text(json.dumps(digests), encoding="utf-8")


def _dependency_bound_assets(assets_dir: Path) -> tuple[Path, tuple[Path, ...]]:
    handoff = json.loads(_LIVE_HANDOFF_FIXTURE.read_text(encoding="utf-8"))
    assets_dir.mkdir(parents=True, exist_ok=True)
    packages: list[Path] = []
    for handoff_row in handoff["route_matrix"]:
        row = dict(handoff_row)
        row.pop("ci", None)
        record = _record(
            channel="edge",
            row=row,
            source_sha=_LIVE_SOURCE_SHA,
            source_tag=_LIVE_TAG,
            freebsd_ports_sha=_LIVE_PORTS_SHA,
            source_date_epoch=_LIVE_EPOCH,
            dependency_builder=_DEPENDENCY_BUILDER,
        )
        declared = _canonical_declared_name(record)
        package, _digest = _wrap_canonical_pkg(
            assets_dir, record, local_name=declared
        )
        packages.append(package)
    for suffix, origins in handoff["dependency_packages"].items():
        for origin, identity in origins.items():
            package, _digest = _wrap_dependency_pkg(
                assets_dir,
                name=identity["package_name"],
                version=identity["package_version"],
                abi=identity["abi"],
                local_name=identity["filename"],
                origin=origin,
                source_date_epoch=identity["source_date_epoch"],
                freebsd_ports_sha=identity["freebsd_ports_sha"],
                toolchain=identity["toolchain"],
                distfile=identity["distfile"],
                distfile_sha256=identity["distfile_sha256"],
                distfile_size=identity["distfile_size"],
            )
            if not package.name.endswith(suffix):
                raise AssertionError(f"{package.name} does not end in {suffix}")
            packages.append(package)
    _refresh_digests(assets_dir)
    handoff_path = assets_dir / "pfblockerng-release-handoff.json"
    handoff_path.write_bytes(_LIVE_HANDOFF_FIXTURE.read_bytes())
    return handoff_path, tuple(packages)


def _rewrite_pkg(
    path: Path,
    mutate: Callable[
        [
            dict[str, object],
            dict[str, object],
            dict[str, bytes],
            dict[str, tarfile.TarInfo],
        ],
        None,
    ],
) -> None:
    raw = pfb_pkg.zstd_decompress(path.read_bytes())
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tf:
        members = [copy.copy(member) for member in tf.getmembers()]
        data = {}
        for member in tf.getmembers():
            extracted = tf.extractfile(member)
            if extracted is None:
                raise AssertionError(f"cannot read {member.name}")
            data[member.name] = extracted.read()
    compact = cast(dict[str, object], json.loads(data["+COMPACT_MANIFEST"]))
    full = cast(dict[str, object], json.loads(data["+MANIFEST"]))
    payload = {name: value for name, value in data.items() if not name.startswith("+")}
    member_info = {member.name: member for member in members}
    before = (
        copy.deepcopy(compact),
        copy.deepcopy(full),
        dict(payload),
        {name: (member.name, member.mode, member.mtime) for name, member in member_info.items()},
    )
    mutate(compact, full, payload, member_info)
    after = (
        compact,
        full,
        payload,
        {name: (member.name, member.mode, member.mtime) for name, member in member_info.items()},
    )
    if after == before:
        raise AssertionError("hostile package mutation was vacuous")
    data["+COMPACT_MANIFEST"] = json.dumps(compact, separators=(",", ":")).encode()
    data["+MANIFEST"] = json.dumps(full, separators=(",", ":")).encode()
    for name in tuple(data):
        if not name.startswith("+") and name not in payload:
            del data[name]
    data.update(payload)
    raw_out = io.BytesIO()
    with tarfile.open(fileobj=raw_out, mode="w") as tf:
        for original in members:
            member = member_info[original.name]
            if member.name not in data:
                continue
            body = data[member.name]
            member.size = len(body)
            tf.addfile(member, io.BytesIO(body))
        for name in payload:
            if name in member_info:
                continue
            info = tarfile.TarInfo(name)
            info.size = len(payload[name])
            info.mode = 0o644
            info.mtime = _LIVE_EPOCH
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "wheel"
            tf.addfile(info, io.BytesIO(payload[name]))
    path.write_bytes(
        pfb_pkg.zstd_compress(raw_out.getvalue(), pfb_pkg.PkgError, "zstd unavailable")
    )


def _rewrite_canonical_record(
    path: Path, mutate: Callable[[dict[str, object]], None]
) -> None:
    def rewrite(
        compact: dict[str, object],
        full: dict[str, object],
        _payload: dict[str, bytes],
        _member_info: dict[str, tarfile.TarInfo],
    ) -> None:
        annotations = cast(dict[str, str], compact["annotations"])
        record = cast(dict[str, object], json.loads(annotations[pfb_pkg.PFB_BUILD_RECORD_KEY]))
        mutate(record)
        record["build_input_digest"] = pfb_pkg.build_input_digest(record)
        annotation = json.dumps(record, sort_keys=True, separators=(",", ":"))
        cast(dict[str, str], compact["annotations"])[pfb_pkg.PFB_BUILD_RECORD_KEY] = annotation
        cast(dict[str, str], full["annotations"])[pfb_pkg.PFB_BUILD_RECORD_KEY] = annotation

    _rewrite_pkg(path, rewrite)


def _tree_snapshot(root: Path) -> tuple[tuple[object, ...], ...]:
    if not root.exists():
        return ()
    result: list[tuple[object, ...]] = []
    for path in sorted((root, *root.rglob("*"))):
        relative = "." if path == root else path.relative_to(root).as_posix()
        stat = path.lstat()
        if path.is_symlink():
            result.append((relative, "symlink", path.readlink().as_posix(), stat.st_mode))
        elif path.is_dir():
            result.append((relative, "dir", stat.st_mode, stat.st_mtime_ns))
        else:
            result.append(
                (relative, "file", path.read_bytes(), stat.st_mode, stat.st_mtime_ns)
            )
    return tuple(result)


class _TempDirTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="pub-release-test-")
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.pkg_repo = self.tmp / "pkg-repo"
        self._assets_counter = itertools.count()

    def new_assets_dir(self) -> Path:
        return self.tmp / f"assets-{next(self._assets_counter)}"



# --------------------------------------------------------------------------- #
# Issue #2733 — exact live dependency-bound tagged handoff and hostile matrix.
# --------------------------------------------------------------------------- #


class DependencyBoundHandoffTests(_TempDirTestCase):
    def _run_exact(
        self, assets_dir: Path, handoff: Path, pkg_repo: Path
    ) -> pr.PublishReport:
        return pr.run(
            source_repository=_REPO,
            release_id="2335",
            release_tag=_LIVE_TAG,
            source_sha=_LIVE_SOURCE_SHA,
            destinations='["edge"]',
            source_run_id="2335:1",
            assets_dir=assets_dir,
            pkg_repo=pkg_repo,
            handoff_file=handoff,
        )

    def _hostile(
        self,
        label: str,
        mutate: Callable[[Path, dict[str, Path]], None],
        axis: str,
    ) -> str:
        assets_dir = self.new_assets_dir()
        handoff, package_paths = _dependency_bound_assets(assets_dir)
        packages = {package.name: package for package in package_paths}
        pkg_repo = self.tmp / f"{assets_dir.name}-pkg-repo"
        sentinel = pkg_repo / "sentinel" / "keep.bin"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_bytes(b"do not mutate")
        input_before = _tree_snapshot(assets_dir)
        mutate(handoff, packages)
        _refresh_digests(assets_dir)
        self.assertNotEqual(
            _tree_snapshot(assets_dir), input_before, f"{label}: mutation was vacuous"
        )
        fixture_before = _tree_snapshot(pkg_repo)
        with self.assertRaises(
            (trh.HandoffError, pfb_pkg.PkgError, pc.PublishError, pr.PublishReleaseError),
            msg=label,
        ) as ctx:
            self._run_exact(assets_dir, handoff, pkg_repo)
        self.assertIn(axis.lower(), str(ctx.exception).lower(), label)
        self.assertEqual(_tree_snapshot(pkg_repo), fixture_before, label)
        return str(ctx.exception)

    @staticmethod
    def _edit_handoff(
        handoff: Path, mutate: Callable[[dict[str, object]], None]
    ) -> None:
        payload = cast(dict[str, object], json.loads(handoff.read_text(encoding="utf-8")))
        mutate(payload)
        handoff.write_text(
            json.dumps(payload, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )

    @staticmethod
    def _dependency(packages: Mapping[str, Path], suffix: str = "-CE-2.8.pkg") -> Path:
        matches = [path for name, path in packages.items() if name.endswith(suffix) and not name.startswith("pfSense-pkg-")]
        if len(matches) != 1:
            raise AssertionError(f"expected one dependency for {suffix}: {matches}")
        return matches[0]

    @staticmethod
    def _canonical(packages: Mapping[str, Path], suffix: str = "-CE-2.8.pkg") -> Path:
        matches = [path for name, path in packages.items() if name.endswith(suffix) and name.startswith("pfSense-pkg-")]
        if len(matches) != 1:
            raise AssertionError(f"expected one canonical for {suffix}: {matches}")
        return matches[0]

    @staticmethod
    def _edit_annotation(
        package: Path,
        mutate: Callable[[str], str],
    ) -> None:
        def rewrite(
            compact: dict[str, object],
            full: dict[str, object],
            _payload: dict[str, bytes],
            _member_info: dict[str, tarfile.TarInfo],
        ) -> None:
            annotations = cast(dict[str, str], compact["annotations"])
            changed = mutate(annotations["pfb_dep_build_record"])
            cast(dict[str, str], compact["annotations"])[
                "pfb_dep_build_record"
            ] = changed
            cast(dict[str, str], full["annotations"])[
                "pfb_dep_build_record"
            ] = changed

        _rewrite_pkg(package, rewrite)

    def test_live_four_row_stage_then_exact_replay_is_noop(self) -> None:
        fixture = _LIVE_HANDOFF_FIXTURE.read_bytes()
        self.assertEqual(len(fixture), 3046)
        self.assertEqual(
            hashlib.sha256(fixture).hexdigest(),
            "bb8f0d3e82abe64a8a063cfa16c4eefd8983731afa7b99bfbc147211cbed0c6c",
        )
        assets_dir = self.new_assets_dir()
        handoff, packages = _dependency_bound_assets(assets_dir)
        self.assertEqual(len(packages), 6)

        first = self._run_exact(assets_dir, handoff, self.pkg_repo)
        self.assertFalse(first.noop)
        self.assertEqual(
            first.touched,
            (
                ("edge", "ce-2.8"),
                ("edge", "ce-2.9"),
                ("edge", "plus-26.03"),
                ("edge", "plus-26.07"),
            ),
        )
        self.assertFalse(any((self.pkg_repo / "docs" / channel).exists() for channel in ("stable", "testing", "nightly")))
        before = _tree_snapshot(self.pkg_repo)

        second = self._run_exact(assets_dir, handoff, self.pkg_repo)
        self.assertTrue(second.noop)
        self.assertEqual(second.touched, ())
        self.assertEqual(
            second.describe(),
            ["NOOP: every destination already matches this run's verified assets"],
        )
        self.assertEqual(_tree_snapshot(self.pkg_repo), before)

    def test_hostile_01_top_level_exact_fields_and_types(self) -> None:
        json_cases: list[
            tuple[str, Callable[[dict[str, object]], None], str]
        ] = [
            ("added-field", lambda value: value.__setitem__("extra", 1), "unexpected fields"),
            ("missing-epoch", lambda value: value.pop("source_date_epoch"), "unexpected fields"),
            ("missing-builder", lambda value: value.pop("dependency_builder"), "unexpected fields"),
            ("missing-packages", lambda value: value.pop("dependency_packages"), "unexpected fields"),
            ("bool-epoch", lambda value: value.__setitem__("source_date_epoch", True), "source_date_epoch"),
            ("array-builder", lambda value: value.__setitem__("dependency_builder", []), "dependency_builder"),
            ("array-packages", lambda value: value.__setitem__("dependency_packages", []), "dependency_packages"),
        ]
        for label, change, axis in json_cases:
            with self.subTest(label=label):
                self._hostile(
                    label,
                    lambda handoff, _packages, change=change: self._edit_handoff(handoff, change),
                    axis,
                )

        def duplicate_key(handoff: Path, _packages: dict[str, Path]) -> None:
            raw = handoff.read_text(encoding="utf-8")
            handoff.write_text('{"schema":1,' + raw[1:], encoding="utf-8")

        self._hostile("duplicate-top-level-key", duplicate_key, "duplicate")

    def test_hostile_02_epoch_binding_and_member_time(self) -> None:
        self._hostile(
            "negative-epoch",
            lambda handoff, _packages: self._edit_handoff(
                handoff, lambda value: value.__setitem__("source_date_epoch", -1)
            ),
            "source_date_epoch",
        )

        def canonical_epoch(_handoff: Path, packages: dict[str, Path]) -> None:
            package = self._canonical(packages)

            def rewrite(
                compact: dict[str, object],
                full: dict[str, object],
                _payload: dict[str, bytes],
                members: dict[str, tarfile.TarInfo],
            ) -> None:
                annotations = cast(dict[str, str], compact["annotations"])
                record = cast(dict[str, object], json.loads(annotations[pfb_pkg.PFB_BUILD_RECORD_KEY]))
                record["source_date_epoch"] = _LIVE_EPOCH + 1
                record["build_input_digest"] = pfb_pkg.build_input_digest(record)
                annotation = json.dumps(record, sort_keys=True, separators=(",", ":"))
                cast(dict[str, str], compact["annotations"])[pfb_pkg.PFB_BUILD_RECORD_KEY] = annotation
                cast(dict[str, str], full["annotations"])[pfb_pkg.PFB_BUILD_RECORD_KEY] = annotation
                for path, entry in cast(dict[str, dict[str, object]], full["files"]).items():
                    entry["mtime"] = _LIVE_EPOCH + 1
                    members[path].mtime = _LIVE_EPOCH + 1

            _rewrite_pkg(package, rewrite)

        self._hostile("canonical-record-epoch", canonical_epoch, "source_date_epoch")

        def dependency_record_epoch(_handoff: Path, packages: dict[str, Path]) -> None:
            package = self._dependency(packages)

            def change(raw: str) -> str:
                record = cast(dict[str, object], json.loads(raw))
                record["source_date_epoch"] = _LIVE_EPOCH + 1
                return json.dumps(record, sort_keys=True, separators=(",", ":"))

            self._edit_annotation(package, change)

        self._hostile(
            "dependency-record-epoch", dependency_record_epoch, "source_date_epoch"
        )

        def dependency_member_epoch(_handoff: Path, packages: dict[str, Path]) -> None:
            package = self._dependency(packages)

            def rewrite(
                _compact: dict[str, object],
                full: dict[str, object],
                _payload: dict[str, bytes],
                members: dict[str, tarfile.TarInfo],
            ) -> None:
                path = next(iter(cast(dict[str, object], full["files"])))
                members[path].mtime = _LIVE_EPOCH + 1

            _rewrite_pkg(package, rewrite)

        self._hostile(
            "dependency-member-epoch", dependency_member_epoch, "metadata"
        )

    def test_hostile_03_toolchain_shape_and_binding(self) -> None:
        def builder_change(change: Callable[[dict[str, object]], None]) -> Callable[[Path, dict[str, Path]], None]:
            def mutate(handoff: Path, _packages: dict[str, Path]) -> None:
                self._edit_handoff(
                    handoff,
                    lambda value: change(cast(dict[str, object], value["dependency_builder"])),
                )

            return mutate

        cases = [
            ("missing-key", builder_change(lambda value: value.pop("pip")), "dependency_builder"),
            ("extra-key", builder_change(lambda value: value.__setitem__("extra", "1.0")), "dependency_builder"),
            ("bad-version", builder_change(lambda value: value.__setitem__("pip", "latest")), "pip"),
            ("bad-lock", builder_change(lambda value: value.__setitem__("uv_lock_sha256", "A" * 64)), "uv_lock_sha256"),
        ]
        for label, mutate, axis in cases:
            with self.subTest(label=label):
                self._hostile(label, mutate, axis)

        self._hostile(
            "canonical-builder-binding",
            lambda _handoff, packages: _rewrite_canonical_record(
                self._canonical(packages),
                lambda record: cast(dict[str, str], record["dependency_builder"]).__setitem__("pip", "26.2.2"),
            ),
            "dependency_builder",
        )

        def dependency_toolchain(_handoff: Path, packages: dict[str, Path]) -> None:
            def change(raw: str) -> str:
                record = cast(dict[str, object], json.loads(raw))
                cast(dict[str, str], record["toolchain"])["pip"] = "26.2.2"
                return json.dumps(record, sort_keys=True, separators=(",", ":"))

            self._edit_annotation(self._dependency(packages), change)

        self._hostile(
            "dependency-toolchain-binding", dependency_toolchain, "toolchain"
        )

    def test_hostile_04_dependency_identity_exactness(self) -> None:
        def identity_change(change: Callable[[dict[str, object]], None]) -> Callable[[Path, dict[str, Path]], None]:
            def mutate(handoff: Path, _packages: dict[str, Path]) -> None:
                def apply(value: dict[str, object]) -> None:
                    identities = cast(dict[str, object], value["dependency_packages"])
                    origins = cast(dict[str, object], identities["-CE-2.8.pkg"])
                    change(cast(dict[str, object], origins[_DEP_ORIGIN]))

                self._edit_handoff(handoff, apply)

            return mutate

        cases = [
            ("missing-identity-field", identity_change(lambda value: value.pop("portname")), "exact fields"),
            ("extra-identity-field", identity_change(lambda value: value.__setitem__("extra", 1)), "exact fields"),
            ("package-name", identity_change(lambda value: value.__setitem__("package_name", "py311-other")), "package_name"),
            ("filename", identity_change(lambda value: value.__setitem__("filename", "other.pkg")), "filename"),
            ("freebsd-major", identity_change(lambda value: value.__setitem__("freebsd_major", "16")), "freebsd_major"),
            ("py-flavor", identity_change(lambda value: value.__setitem__("py_flavor", "py312")), "py_flavor"),
            ("ports", identity_change(lambda value: value.__setitem__("freebsd_ports_sha", "e" * 40)), "freebsd_ports_sha"),
            ("epoch", identity_change(lambda value: value.__setitem__("source_date_epoch", _LIVE_EPOCH + 1)), "source_date_epoch"),
        ]
        for label, mutate, axis in cases:
            with self.subTest(label=label):
                self._hostile(label, mutate, axis)

        def packages_change(change: Callable[[dict[str, object]], None]) -> Callable[[Path, dict[str, Path]], None]:
            return lambda handoff, _packages: self._edit_handoff(
                handoff,
                lambda value: change(cast(dict[str, object], value["dependency_packages"])),
            )

        set_cases = [
            ("missing-suffix", packages_change(lambda value: value.pop("-CE-2.8.pkg")), "suffixes"),
            ("extra-suffix", packages_change(lambda value: value.__setitem__("-CE-99.pkg", {})), "suffixes"),
            (
                "missing-origin",
                packages_change(
                    lambda value: cast(dict[str, object], value["-CE-2.8.pkg"]).pop(_DEP_ORIGIN)
                ),
                "origins",
            ),
            (
                "extra-origin",
                packages_change(
                    lambda value: cast(dict[str, object], value["-CE-2.8.pkg"]).__setitem__("textproc/py-other", {})
                ),
                "origins",
            ),
        ]
        for label, mutate, axis in set_cases:
            with self.subTest(label=label):
                self._hostile(label, mutate, axis)

    def test_hostile_05_dependency_annotation_and_provenance(self) -> None:
        def annotations_change(
            change: Callable[[dict[str, object]], None]
        ) -> Callable[[Path, dict[str, Path]], None]:
            def mutate(_handoff: Path, packages: dict[str, Path]) -> None:
                def rewrite(
                    compact: dict[str, object],
                    full: dict[str, object],
                    _payload: dict[str, bytes],
                    _members: dict[str, tarfile.TarInfo],
                ) -> None:
                    change(cast(dict[str, object], compact["annotations"]))
                    change(cast(dict[str, object], full["annotations"]))

                _rewrite_pkg(self._dependency(packages), rewrite)

            return mutate

        for label, mutate in (
            (
                "missing-annotation",
                annotations_change(lambda value: value.pop("pfb_dep_build_record")),
            ),
            (
                "extra-annotation",
                annotations_change(lambda value: value.__setitem__("extra", "value")),
            ),
        ):
            with self.subTest(label=label):
                self._hostile(label, mutate, "annotation")

        self._hostile(
            "duplicate-annotation-json-key",
            lambda _handoff, packages: self._edit_annotation(
                self._dependency(packages),
                lambda raw: '{"schema":1,' + raw[1:],
            ),
            "duplicate",
        )
        self._hostile(
            "noncanonical-annotation-json",
            lambda _handoff, packages: self._edit_annotation(
                self._dependency(packages),
                lambda raw: json.dumps(json.loads(raw), sort_keys=True, indent=1),
            ),
            "canonical",
        )

        def record_change(
            change: Callable[[dict[str, object]], None]
        ) -> Callable[[Path, dict[str, Path]], None]:
            def mutate(_handoff: Path, packages: dict[str, Path]) -> None:
                def update(raw: str) -> str:
                    record = cast(dict[str, object], json.loads(raw))
                    change(record)
                    return json.dumps(record, sort_keys=True, separators=(",", ":"))

                self._edit_annotation(self._dependency(packages), update)

            return mutate

        record_cases = [
            ("missing-record-field", record_change(lambda value: value.pop("distfile")), "exact fields"),
            ("extra-record-field", record_change(lambda value: value.__setitem__("extra", 1)), "exact fields"),
            ("wrong-schema-type", record_change(lambda value: value.__setitem__("schema", True)), "schema"),
            ("distfile-drift", record_change(lambda value: value.__setitem__("distfile", "other-3.4.4.tar.gz")), "distfile"),
            ("dist-sha-drift", record_change(lambda value: value.__setitem__("distfile_sha256", "e" * 64)), "distfile_sha256"),
            ("dist-size-drift", record_change(lambda value: value.__setitem__("distfile_size", 129419)), "distfile_size"),
            ("port-version-drift", record_change(lambda value: value.__setitem__("port_version", "3.4.5")), "port_version"),
        ]
        for label, mutate, axis in record_cases:
            with self.subTest(label=label):
                self._hostile(label, mutate, axis)

    def test_hostile_06_manifest_shapes_and_inventory(self) -> None:
        def manifest_change(
            change: Callable[
                [
                    dict[str, object],
                    dict[str, object],
                    dict[str, bytes],
                    dict[str, tarfile.TarInfo],
                ],
                None,
            ]
        ) -> Callable[[Path, dict[str, Path]], None]:
            return lambda _handoff, packages: _rewrite_pkg(
                self._dependency(packages), change
            )

        cases = [
            (
                "compact-extra",
                manifest_change(lambda compact, _full, _payload, _members: compact.__setitem__("extra", 1)),
                "compact",
            ),
            (
                "compact-missing",
                manifest_change(lambda compact, _full, _payload, _members: compact.pop("comment")),
                "compact",
            ),
            (
                "full-extra",
                manifest_change(lambda _compact, full, _payload, _members: full.__setitem__("extra", 1)),
                "full",
            ),
            (
                "full-missing",
                manifest_change(lambda _compact, full, _payload, _members: full.pop("comment")),
                "full",
            ),
            (
                "compact-full-mismatch",
                manifest_change(lambda compact, _full, _payload, _members: compact.__setitem__("comment", "changed")),
                "mismatch",
            ),
            (
                "payload-inventory-mismatch",
                manifest_change(
                    lambda _compact, full, _payload, _members: cast(
                        dict[str, object], full["files"]
                    ).pop(next(iter(cast(dict[str, object], full["files"]))))
                ),
                "inventory",
            ),
        ]
        for label, mutate, axis in cases:
            with self.subTest(label=label):
                self._hostile(label, mutate, axis)

    def test_hostile_07_payload_checksums(self) -> None:
        def checksum_change(value: str) -> Callable[[Path, dict[str, Path]], None]:
            def mutate(_handoff: Path, packages: dict[str, Path]) -> None:
                def rewrite(
                    _compact: dict[str, object],
                    full: dict[str, object],
                    _payload: dict[str, bytes],
                    _members: dict[str, tarfile.TarInfo],
                ) -> None:
                    files = cast(dict[str, dict[str, object]], full["files"])
                    files[next(iter(files))]["sum"] = value

                _rewrite_pkg(self._dependency(packages), rewrite)

            return mutate

        self._hostile("malformed-payload-sum", checksum_change("bad"), "checksum")
        self._hostile(
            "valid-shaped-wrong-payload-sum",
            checksum_change("1$" + "e" * 64),
            "checksum mismatch",
        )

        def data_mismatch(_handoff: Path, packages: dict[str, Path]) -> None:
            def rewrite(
                _compact: dict[str, object],
                _full: dict[str, object],
                payload: dict[str, bytes],
                _members: dict[str, tarfile.TarInfo],
            ) -> None:
                path = next(iter(payload))
                payload[path] += b"changed"

            _rewrite_pkg(self._dependency(packages), rewrite)

        self._hostile("payload-data-mismatch", data_mismatch, "checksum mismatch")

    def test_hostile_08_abi_and_arch_binding(self) -> None:
        def manifest_field(field: str, value: object) -> Callable[[Path, dict[str, Path]], None]:
            def mutate(_handoff: Path, packages: dict[str, Path]) -> None:
                def rewrite(
                    compact: dict[str, object],
                    full: dict[str, object],
                    _payload: dict[str, bytes],
                    _members: dict[str, tarfile.TarInfo],
                ) -> None:
                    compact[field] = value
                    full[field] = value

                _rewrite_pkg(self._dependency(packages), rewrite)

            return mutate

        for label, mutate in (
            ("manifest-abi", manifest_field("abi", "FreeBSD:16:*")),
            ("manifest-arch", manifest_field("arch", "freebsd:16:*")),
        ):
            with self.subTest(label=label):
                self._hostile(label, mutate, "ABI/arch")

        def record_abi(_handoff: Path, packages: dict[str, Path]) -> None:
            def change(raw: str) -> str:
                record = cast(dict[str, object], json.loads(raw))
                record["abi"] = "FreeBSD:16:*"
                return json.dumps(record, sort_keys=True, separators=(",", ":"))

            self._edit_annotation(self._dependency(packages), change)

        self._hostile("record-abi", record_abi, "abi")

    def test_hostile_09_origin_binding(self) -> None:
        def manifest_origin(_handoff: Path, packages: dict[str, Path]) -> None:
            def rewrite(
                compact: dict[str, object],
                full: dict[str, object],
                _payload: dict[str, bytes],
                _members: dict[str, tarfile.TarInfo],
            ) -> None:
                compact["origin"] = "textproc/py-other"
                full["origin"] = "textproc/py-other"

            _rewrite_pkg(self._dependency(packages), rewrite)

        self._hostile("manifest-origin", manifest_origin, "origin")

        def record_origin(_handoff: Path, packages: dict[str, Path]) -> None:
            def change(raw: str) -> str:
                record = cast(dict[str, object], json.loads(raw))
                record["port_origin"] = "textproc/py-other"
                return json.dumps(record, sort_keys=True, separators=(",", ":"))

            self._edit_annotation(self._dependency(packages), change)

        self._hostile("record-origin", record_origin, "unrequested")

    def test_hostile_10_name_and_version_binding(self) -> None:
        def manifest_field(field: str, value: str) -> Callable[[Path, dict[str, Path]], None]:
            def mutate(_handoff: Path, packages: dict[str, Path]) -> None:
                def rewrite(
                    compact: dict[str, object],
                    full: dict[str, object],
                    _payload: dict[str, bytes],
                    _members: dict[str, tarfile.TarInfo],
                ) -> None:
                    compact[field] = value
                    full[field] = value

                _rewrite_pkg(self._dependency(packages), rewrite)

            return mutate

        self._hostile(
            "manifest-name",
            manifest_field("name", "py311-other"),
            "name",
        )
        self._hostile(
            "manifest-version",
            manifest_field("version", "3.4.5"),
            "version",
        )

        def record_version(_handoff: Path, packages: dict[str, Path]) -> None:
            def change(raw: str) -> str:
                record = cast(dict[str, object], json.loads(raw))
                record["port_version"] = "3.4.5"
                return json.dumps(record, sort_keys=True, separators=(",", ":"))

            self._edit_annotation(self._dependency(packages), change)

        self._hostile("record-version", record_version, "port_version")

    def test_hostile_11_filename_suffix_and_duplicate_route_assets(self) -> None:
        def rename_dependency(_handoff: Path, packages: dict[str, Path]) -> None:
            package = self._dependency(packages)
            package.rename(package.with_name(package.name.replace("-CE-2.8.pkg", "-CE-99.pkg")))

        self._hostile("renamed-dependency-suffix", rename_dependency, "route row")

        def rename_canonical(_handoff: Path, packages: dict[str, Path]) -> None:
            package = self._canonical(packages)
            package.rename(package.with_name(package.name.replace("-CE-2.8.pkg", "-CE-99.pkg")))

        self._hostile("canonical-suffix-mismatch", rename_canonical, "route")

        def duplicate_dependency(_handoff: Path, packages: dict[str, Path]) -> None:
            package = self._dependency(packages)
            duplicate = package.with_name(package.name.replace("-CE-2.8.pkg", "-copy-CE-2.8.pkg"))
            duplicate.write_bytes(package.read_bytes())

        self._hostile("duplicate-dependency-route-asset", duplicate_dependency, "filename")

        def duplicate_canonical(_handoff: Path, packages: dict[str, Path]) -> None:
            package = self._canonical(packages)
            duplicate = package.with_name(package.name.replace("-CE-2.8.pkg", "-copy-CE-2.8.pkg"))
            duplicate.write_bytes(package.read_bytes())

        self._hostile("duplicate-canonical-route-asset", duplicate_canonical, "filename")

    def test_hostile_12_route_assignment_and_coverage(self) -> None:
        def assign_other_route(_handoff: Path, packages: dict[str, Path]) -> None:
            source = self._dependency(packages, "-CE-2.8.pkg")
            destination = self._dependency(packages, "-CE-2.9.pkg")
            destination.unlink()
            source.rename(source.with_name(source.name.replace("-CE-2.8.pkg", "-CE-2.9.pkg")))

        self._hostile("dependency-other-route", assign_other_route, "route")

        self._hostile(
            "missing-dependency",
            lambda _handoff, packages: self._dependency(packages).unlink(),
            "missing dependency",
        )

        def unrequested_dependency(_handoff: Path, packages: dict[str, Path]) -> None:
            directory = next(iter(packages.values())).parent
            _wrap_dependency_pkg(
                directory,
                name="py311-unrequested",
                version="1.0.0",
                abi="FreeBSD:16:*",
                local_name="py311-unrequested-1.0.0-Plus-26.03.pkg",
                origin="textproc/py-unrequested",
                source_date_epoch=_LIVE_EPOCH,
                freebsd_ports_sha=_LIVE_PORTS_SHA,
            )

        self._hostile("unrequested-dependency", unrequested_dependency, "matches no varver")

        def row_identity(handoff: Path, _packages: dict[str, Path]) -> None:
            def change(value: dict[str, object]) -> None:
                rows = cast(list[dict[str, object]], value["route_matrix"])
                rows[0]["php_version"] = "8.4"

            self._edit_handoff(handoff, change)

        self._hostile("route-row-identity-drift", row_identity, "matrix_row")

        def extra_pkgs(handoff: Path, _packages: dict[str, Path]) -> None:
            def change(value: dict[str, object]) -> None:
                rows = cast(list[dict[str, object]], value["route_matrix"])
                cast(list[str], rows[0]["extra_pkgs"]).append("textproc/py-other")

            self._edit_handoff(handoff, change)

        self._hostile("route-extra-pkgs-drift", extra_pkgs, "origins")

        self._hostile(
            "four-row-missing-canonical",
            lambda _handoff, packages: self._canonical(packages, "-Plus-26.03.pkg").unlink(),
            "with no asset",
        )

        def extra_route_row(handoff: Path, _packages: dict[str, Path]) -> None:
            def change(value: dict[str, object]) -> None:
                rows = cast(list[dict[str, object]], value["route_matrix"])
                row = copy.deepcopy(rows[1])
                row["pfsense_version"] = "26.09"
                rows.append(row)

            self._edit_handoff(handoff, change)

        self._hostile("four-row-extra-route-coverage", extra_route_row, "with no asset")

        def missing_route_row(handoff: Path, _packages: dict[str, Path]) -> None:
            def change(value: dict[str, object]) -> None:
                rows = cast(list[dict[str, object]], value["route_matrix"])
                rows.pop(2)

            self._edit_handoff(handoff, change)

        self._hostile(
            "four-row-extra-canonical-coverage",
            missing_route_row,
            "not a build-role",
        )

    def test_hostile_13_json_encoding_size_and_unicode_origin(self) -> None:
        self._hostile(
            "invalid-utf8",
            lambda handoff, _packages: handoff.write_bytes(b"\xff"),
            "UTF-8",
        )
        self._hostile(
            "malformed-json",
            lambda handoff, _packages: handoff.write_text("{", encoding="utf-8"),
            "valid JSON",
        )

        def oversized(handoff: Path, _packages: dict[str, Path]) -> None:
            self._edit_handoff(
                handoff, lambda value: value.__setitem__("oversized", "x" * 1_100_000)
            )

        self._hostile("oversized-json", oversized, "unexpected fields")

        def unicode_origin(handoff: Path, _packages: dict[str, Path]) -> None:
            def change(value: dict[str, object]) -> None:
                rows = cast(list[dict[str, object]], value["route_matrix"])
                cast(list[str], rows[0]["extra_pkgs"])[0] = "textproc/py-café"

            self._edit_handoff(handoff, change)

        self._hostile("unicode-origin", unicode_origin, "safe origins")

# --------------------------------------------------------------------------- #
# Digest sidecar + asset discovery.
# --------------------------------------------------------------------------- #


class DigestSidecarTests(_TempDirTestCase):
    def test_missing_digests_file_rejected(self) -> None:
        assets_dir = self.new_assets_dir()
        assets_dir.mkdir()
        with self.assertRaises(pr.PublishReleaseError) as ctx:
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE,),
                tag="v4.0.0.b1",
            )
        self.assertIn("cannot read", str(ctx.exception))

    def test_malformed_json_rejected(self) -> None:
        assets_dir = self.new_assets_dir()
        assets_dir.mkdir()
        (assets_dir / pr._DIGESTS_FILENAME).write_text("not json", encoding="utf-8")
        with self.assertRaises(pr.PublishReleaseError) as ctx:
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE,),
                tag="v4.0.0.b1",
            )
        self.assertIn("not valid JSON", str(ctx.exception))

    def test_non_object_digests_rejected(self) -> None:
        assets_dir = self.new_assets_dir()
        assets_dir.mkdir()
        (assets_dir / pr._DIGESTS_FILENAME).write_text("[]", encoding="utf-8")
        with self.assertRaises(pr.PublishReleaseError) as ctx:
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE,),
                tag="v4.0.0.b1",
            )
        self.assertIn("non-empty JSON object", str(ctx.exception))

    def test_bad_sha_shape_rejected(self) -> None:
        assets_dir = self.new_assets_dir()
        assets_dir.mkdir()
        (assets_dir / pr._DIGESTS_FILENAME).write_text(
            json.dumps({"a.pkg": "not-a-sha"}), encoding="utf-8"
        )
        with self.assertRaises(pr.PublishReleaseError) as ctx:
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE,),
                tag="v4.0.0.b1",
            )
        self.assertIn("64 lowercase hex", str(ctx.exception))

    def test_corrupt_asset_rejected_against_external_sidecar_digest(self) -> None:
        assets_dir = self.new_assets_dir()
        recorded = _populate_assets_dir(
            assets_dir,
            rows=(ROW_CE,),
            source_tag="v4.0.0.b1",
            include_dependency=False,
        )
        asset = next(assets_dir.glob("*.pkg"))
        expected = recorded[asset.name]
        corrupted = bytearray(asset.read_bytes())
        corrupted[len(corrupted) // 2] ^= 1
        asset.write_bytes(corrupted)
        self.assertNotEqual(hashlib.sha256(corrupted).hexdigest(), expected)

        with self.assertRaises(pc.AssetVerificationError) as ctx:
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE,),
                tag="v4.0.0.b1",
            )

        self.assertIn("sha256 mismatch", str(ctx.exception))


class AssetDiscoveryTests(_TempDirTestCase):
    def test_no_assets_at_all_rejected(self) -> None:
        assets_dir = self.new_assets_dir()
        assets_dir.mkdir()
        (assets_dir / pr._DIGESTS_FILENAME).write_text(
            json.dumps({"phantom.pkg": "0" * 64}), encoding="utf-8"
        )
        with self.assertRaises(pr.PublishReleaseError) as ctx:
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE,),
                tag="v4.0.0.b1",
            )
        self.assertIn("no .pkg assets found", str(ctx.exception))

    def test_asset_missing_digest_entry_rejected(self) -> None:
        assets_dir = self.new_assets_dir()
        digests = _populate_assets_dir(
            assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1", include_dependency=False
        )
        # Add a second .pkg with no corresponding digests.json entry.
        stray_record = _record(channel="edge", row=ROW_PLUS_03, source_tag="v4.0.0.b1")
        _wrap_canonical_pkg(assets_dir, stray_record, local_name="stray.pkg")
        with self.assertRaises(pr.PublishReleaseError) as ctx:
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE, ROW_PLUS_03),
                tag="v4.0.0.b1",
            )
        self.assertIn("no digests.json entry", str(ctx.exception))
        self.assertIn("stray.pkg", str(ctx.exception))
        self.assertTrue(digests)  # sanity: the fixture actually wrote something

    def test_digest_entry_missing_file_rejected(self) -> None:
        assets_dir = self.new_assets_dir()
        digests = _populate_assets_dir(
            assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1", include_dependency=False
        )
        digests["ghost.pkg"] = "0" * 64
        (assets_dir / pr._DIGESTS_FILENAME).write_text(
            json.dumps(digests), encoding="utf-8"
        )
        with self.assertRaises(pr.PublishReleaseError) as ctx:
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE,),
                tag="v4.0.0.b1",
            )
        self.assertIn("no matching asset file", str(ctx.exception))
        self.assertIn("ghost.pkg", str(ctx.exception))


# --------------------------------------------------------------------------- #
# Intake / tagged-handoff wiring rejections.


class IntakeAndHandoffTests(_TempDirTestCase):
    def test_nightly_intake_rejected(self) -> None:
        assets_dir = self.new_assets_dir()
        assets_dir.mkdir()
        (assets_dir / pr._DIGESTS_FILENAME).write_text(
            json.dumps({"x.pkg": "0" * 64}), encoding="utf-8"
        )
        with self.assertRaises(pr.PublishReleaseError) as ctx:
            pr.run(
                source_repository=_REPO,
                release_id="",
                release_tag="",
                source_sha="",
                destinations='["nightly"]',
                source_run_id="10:1",
                assets_dir=assets_dir,
                pkg_repo=self.pkg_repo,
                handoff_file=assets_dir / "missing-handoff.json",
            )
        self.assertIn("only handles tagged intake", str(ctx.exception))

    def test_destination_outside_closed_five_rejected(self) -> None:
        assets_dir = self.new_assets_dir()
        with self.assertRaises(pc.IntakeError):
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE,),
                destinations='["stable","edge"]',
                tag="v4.0.0",
            )

    def test_handoff_not_json_rejected(self) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1", include_dependency=False
        )
        handoff = assets_dir / "pfblockerng-release-handoff.json"
        handoff.write_text("not json", encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            pr.run(
                source_repository=_REPO,
                release_id="1",
                release_tag="v4.0.0.b1",
                source_sha="a" * 40,
                destinations='["edge"]',
                source_run_id="10:1",
                assets_dir=assets_dir,
                pkg_repo=self.pkg_repo,
                handoff_file=handoff,
            )
        self.assertIn("valid JSON", str(ctx.exception))

    def test_handoff_invalid_utf8_is_handoff_error(self) -> None:
        handoff = self.tmp / "pfblockerng-release-handoff.json"
        handoff.write_bytes(b"\xff")
        with self.assertRaises(trh.HandoffError) as ctx:
            trh.load_handoff(
                handoff,
                expected_release_tag="v4.0.0.b1",
                expected_source_sha="a" * 40,
            )
        self.assertIn("not valid UTF-8", str(ctx.exception))

    def test_handoff_route_matrix_empty_array_rejected(self) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1", include_dependency=False
        )
        handoff = _write_handoff(
            assets_dir / "pfblockerng-release-handoff.json",
            rows=(ROW_CE,),
            tag="v4.0.0.b1",
        )
        payload = json.loads(handoff.read_text(encoding="utf-8"))
        payload["route_matrix"] = []
        handoff.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            pr.run(
                source_repository=_REPO,
                release_id="1",
                release_tag="v4.0.0.b1",
                source_sha="a" * 40,
                destinations='["edge"]',
                source_run_id="10:1",
                assets_dir=assets_dir,
                pkg_repo=self.pkg_repo,
                handoff_file=handoff,
            )
        self.assertIn("route_matrix must be a non-empty JSON array", str(ctx.exception))

    def _null_builder_handoff(self, rows: Sequence[dict[str, object]]) -> Path:
        handoff = _write_handoff(
            self.tmp / "pfblockerng-release-handoff.json", rows=rows, tag="v4.0.0.b1"
        )
        payload = json.loads(handoff.read_text(encoding="utf-8"))
        payload["dependency_builder"] = None
        handoff.write_text(json.dumps(payload), encoding="utf-8")
        return handoff

    def test_handoff_null_builder_without_extra_packages_accepted(self) -> None:
        validated = trh.load_handoff(
            self._null_builder_handoff((ROW_CE_NO_EXTRA,)),
            expected_release_tag="v4.0.0.b1",
            expected_source_sha="a" * 40,
        )
        self.assertIsNone(validated["dependency_builder"])

    def test_handoff_null_builder_with_extra_packages_rejected(self) -> None:
        with self.assertRaises(trh.HandoffError) as ctx:
            trh.load_handoff(
                self._null_builder_handoff((ROW_CE,)),
                expected_release_tag="v4.0.0.b1",
                expected_source_sha="a" * 40,
            )
        self.assertIn(
            "dependency_builder is required when route_matrix contains extra packages",
            str(ctx.exception),
        )

    def test_handoff_null_builder_with_mixed_extra_packages_rejected(self) -> None:
        with self.assertRaises(trh.HandoffError) as ctx:
            trh.load_handoff(
                self._null_builder_handoff((ROW_CE_NO_EXTRA, ROW_PLUS_03_TWIN)),
                expected_release_tag="v4.0.0.b1",
                expected_source_sha="a" * 40,
            )
        self.assertIn(
            "dependency_builder is required when route_matrix contains extra packages",
            str(ctx.exception),
        )

    def test_handoff_malformed_builder_without_extra_packages_rejected(self) -> None:
        handoff = _write_handoff(
            self.tmp / "pfblockerng-release-handoff.json",
            rows=(ROW_CE_NO_EXTRA,),
            tag="v4.0.0.b1",
        )
        payload = json.loads(handoff.read_text(encoding="utf-8"))
        payload["dependency_builder"] = {**_DEPENDENCY_BUILDER, "wheel": "not-a-version"}
        handoff.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(trh.HandoffError) as ctx:
            trh.load_handoff(
                handoff, expected_release_tag="v4.0.0.b1", expected_source_sha="a" * 40
            )
        self.assertIn("dependency_builder", str(ctx.exception))

    def test_handoff_valid_builder_without_extra_packages_accepted(self) -> None:
        validated = trh.load_handoff(
            _write_handoff(
                self.tmp / "pfblockerng-release-handoff.json",
                rows=(ROW_CE_NO_EXTRA,),
                tag="v4.0.0.b1",
            ),
            expected_release_tag="v4.0.0.b1",
            expected_source_sha="a" * 40,
        )
        self.assertEqual(validated["dependency_builder"], _DEPENDENCY_BUILDER)

    def _builderless_record(self, row: dict[str, object]) -> dict[str, object]:
        record = _record(row=row)
        record.pop("dependency_builder")
        record["build_input_digest"] = pfb_pkg.build_input_digest(record)
        return record

    def test_null_builder_handoff_binds_builderless_empty_extras_records(self) -> None:
        handoff = trh.load_handoff(
            self._null_builder_handoff((ROW_CE_NO_EXTRA,)),
            expected_release_tag="v4.0.0.b1",
            expected_source_sha="a" * 40,
        )
        trh.validate_build_records(
            handoff, [self._builderless_record(ROW_CE_NO_EXTRA)]
        )

    def test_null_builder_handoff_rejects_builderless_nonempty_extras_record(self) -> None:
        handoff = trh.load_handoff(
            self._null_builder_handoff((ROW_CE_NO_EXTRA,)),
            expected_release_tag="v4.0.0.b1",
            expected_source_sha="a" * 40,
        )
        with self.assertRaises(trh.BuildRecordIdentityError) as ctx:
            trh.validate_build_records(
                handoff, [self._builderless_record(ROW_CE)]
            )
        self.assertEqual(ctx.exception.field, "dependency_builder")

    def test_null_builder_handoff_rejects_builder_record_mismatch(self) -> None:
        handoff = trh.load_handoff(
            self._null_builder_handoff((ROW_CE_NO_EXTRA,)),
            expected_release_tag="v4.0.0.b1",
            expected_source_sha="a" * 40,
        )
        with self.assertRaises(trh.BuildRecordIdentityError) as ctx:
            trh.validate_build_records(handoff, [_record(row=ROW_CE_NO_EXTRA)])
        self.assertEqual(ctx.exception.field, "dependency_builder")

    def test_published_release_without_handoff_uses_pkg_compatibility_matrix(
        self,
    ) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir,
            rows=(ROW_CE_NO_EXTRA,),
            source_tag="v4.0.0.b1",
            include_dependency=False,
        )
        compatibility = self.tmp / "compatibility-route-matrix.json"
        compatibility.write_text(json.dumps([ROW_CE_NO_EXTRA]), encoding="utf-8")

        report = pr.run(
            source_repository=_REPO,
            release_id="1",
            release_tag="v4.0.0.b1",
            source_sha="a" * 40,
            destinations='["edge"]',
            source_run_id="10:1",
            assets_dir=assets_dir,
            pkg_repo=self.pkg_repo,
            handoff_file=None,
            compatibility_route_matrix_file=compatibility,
        )

        self.assertEqual(report.touched, (("edge", "ce-2.8"),))

    def test_published_release_without_handoff_enforces_cli_source_sha(self) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir,
            rows=(ROW_CE_NO_EXTRA,),
            source_tag="v4.0.0.b1",
            include_dependency=False,
        )
        compatibility = self.tmp / "compatibility-route-matrix.json"
        compatibility.write_text(json.dumps([ROW_CE_NO_EXTRA]), encoding="utf-8")

        with self.assertRaises(pr.DestinationConflictError) as ctx:
            pr.run(
                source_repository=_REPO,
                release_id="1",
                release_tag="v4.0.0.b1",
                source_sha="c" * 40,
                destinations='["edge"]',
                source_run_id="10:1",
                assets_dir=assets_dir,
                pkg_repo=self.pkg_repo,
                handoff_file=None,
                compatibility_route_matrix_file=compatibility,
            )

        self.assertIn("source_sha", str(ctx.exception))
        self.assertFalse(self.pkg_repo.exists())

    def test_published_release_without_handoff_rejects_empty_compatibility_matrix(
        self,
    ) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1", include_dependency=False
        )
        compatibility = self.tmp / "compatibility-route-matrix.json"
        compatibility.write_text("[]\n", encoding="utf-8")

        with self.assertRaises(trh.HandoffError) as ctx:
            pr.run(
                source_repository=_REPO,
                release_id="1",
                release_tag="v4.0.0.b1",
                source_sha="a" * 40,
                destinations='["edge"]',
                source_run_id="10:1",
                assets_dir=assets_dir,
                pkg_repo=self.pkg_repo,
                handoff_file=None,
                compatibility_route_matrix_file=compatibility,
            )

        self.assertIn("route_matrix must be a non-empty JSON array", str(ctx.exception))
        self.assertFalse(self.pkg_repo.exists())

    def test_published_release_without_handoff_rejects_mixed_ports_shas(self) -> None:
        assets_dir = self.new_assets_dir()
        assets_dir.mkdir()
        records = [
            _record(row=ROW_CE, source_tag="v4.0.0.b1"),
            _record(row=ROW_PLUS_03, source_tag="v4.0.0.b1"),
        ]
        records[1]["freebsd_ports_sha"] = "d" * 40
        records[1]["build_input_digest"] = pfb_pkg.build_input_digest(records[1])
        digests: dict[str, str] = {}
        for record in records:
            name = _canonical_declared_name(record)
            _path, digest = _wrap_canonical_pkg(assets_dir, record, local_name=name)
            digests[name] = digest
        (assets_dir / pr._DIGESTS_FILENAME).write_text(
            json.dumps(digests), encoding="utf-8"
        )
        compatibility = self.tmp / "compatibility-route-matrix.json"
        compatibility.write_text(json.dumps([ROW_CE, ROW_PLUS_03]), encoding="utf-8")

        with self.assertRaises(pr.PublishReleaseError) as ctx:
            pr.run(
                source_repository=_REPO,
                release_id="1",
                release_tag="v4.0.0.b1",
                source_sha="a" * 40,
                destinations='["edge"]',
                source_run_id="10:1",
                assets_dir=assets_dir,
                pkg_repo=self.pkg_repo,
                handoff_file=None,
                compatibility_route_matrix_file=compatibility,
            )

        self.assertIn("freebsd_ports_sha", str(ctx.exception))
        self.assertFalse(self.pkg_repo.exists())


# --------------------------------------------------------------------------- #
# Rejections the coverage matrix names, proven to propagate through run().
# --------------------------------------------------------------------------- #


class RejectionPropagationTests(_TempDirTestCase):
    def test_record_source_tag_disagrees_with_release_tag_rejected(self) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1", include_dependency=False
        )
        with self.assertRaises(pc.AssetVerificationError) as ctx:
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE,),
                tag="v4.0.0.b2",
            )
        self.assertIn("source_tag", str(ctx.exception))

    def test_missing_route_build_row_rejected(self) -> None:
        """An asset set missing a ROUTE build row: the pinned matrix names TWO build
        rows, this run only carries a canonical asset for one of them."""
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1", include_dependency=False
        )
        with self.assertRaises(pc.RunVerificationError) as ctx:
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE, ROW_PLUS_03),
                tag="v4.0.0.b1",
            )
        self.assertIn("with no asset", str(ctx.exception))

    def test_extra_asset_matching_no_row_rejected(self) -> None:
        """An asset whose own matrix_row is absent from the pinned ROUTE matrix."""
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1", include_dependency=False
        )
        with self.assertRaises(pc.RunVerificationError) as ctx:
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_PLUS_03, ROW_PLUS_07),
                tag="v4.0.0.b1",
            )
        self.assertIn("not a build-role ROUTE row", str(ctx.exception))

    def test_handoff_ports_identity_disagrees_with_build_record_before_publish(
        self,
    ) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir,
            rows=(ROW_CE_NO_EXTRA,),
            source_tag="v4.0.0.b1",
            include_dependency=False,
        )
        handoff = _write_handoff(
            assets_dir / "pfblockerng-release-handoff.json",
            rows=(ROW_CE_NO_EXTRA,),
            tag="v4.0.0.b1",
            ports_sha="d" * 40,
        )

        with self.assertRaises(ValueError) as ctx:
            pr.run(
                source_repository=_REPO,
                release_id="1",
                release_tag="v4.0.0.b1",
                source_sha="a" * 40,
                destinations='["edge"]',
                source_run_id="10:1",
                assets_dir=assets_dir,
                pkg_repo=self.pkg_repo,
                handoff_file=handoff,
            )

        self.assertIn("freebsd_ports_sha", str(ctx.exception))
        self.assertFalse(self.pkg_repo.exists())


# --------------------------------------------------------------------------- #
# publish_release.py's OWN target-resolution rejections (beyond S1's checks).
# --------------------------------------------------------------------------- #


class TargetResolutionTests(_TempDirTestCase):
    def test_dependency_matches_no_run_target_rejected(self) -> None:
        """Axis 9 (verify_run) only requires a dependency's ABI to match SOME ROUTE
        row (build or route-only) in the pinned matrix — not necessarily one this
        run actually built. A dependency whose ABI matches only the route-only
        FreeBSD-17 row (no canonical asset this run targets) passes S1 but must be
        rejected by publish_release's OWN target-fan-in, since there is no
        (channel, varver) directory it could land in."""
        assets_dir = self.new_assets_dir()
        digests = _populate_assets_dir(
            assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1", include_dependency=False
        )
        declared = "py311-orphan-1.0.0-CE-17.0.pkg"
        _path, digest = _wrap_dependency_pkg(
            assets_dir,
            name="py311-orphan",
            version="1.0.0",
            abi="FreeBSD:17:*",
            local_name=declared,
        )
        digests[declared] = digest
        (assets_dir / pr._DIGESTS_FILENAME).write_text(
            json.dumps(digests), encoding="utf-8"
        )

        with self.assertRaises(pr.PublishReleaseError) as ctx:
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE, ROW_ROUTE_ONLY_17),
                tag="v4.0.0.b1",
            )
        self.assertIn("matches no varver targeted", str(ctx.exception))

    def test_duplicate_varver_from_two_route_rows_rejected(self) -> None:
        """Two distinct ROUTE rows (pfsense_version 2.8 vs 2.8.1, both CE) that
        collapse to the SAME varver directory (catalog_name_from_version strips the
        patch component) — each legitimately gets its own canonical asset per S1
        (different (variant, pfsense_version) keys), but publish_release cannot
        place both under the one ce-2.8 directory without an explicit, loud
        rejection instead of silently letting the second overwrite the first."""
        assets_dir = self.new_assets_dir()
        assets_dir.mkdir()
        digests: dict[str, str] = {}
        for row in (ROW_CE_NO_EXTRA, ROW_CE_PATCH):
            record = _record(channel="edge", row=row, source_tag="v4.0.0.b1")
            declared = _canonical_declared_name(record)
            _path, digest = _wrap_canonical_pkg(assets_dir, record, local_name=declared)
            digests[declared] = digest
        (assets_dir / pr._DIGESTS_FILENAME).write_text(
            json.dumps(digests), encoding="utf-8"
        )

        with self.assertRaises(pr.PublishReleaseError) as ctx:
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE_NO_EXTRA, ROW_CE_PATCH),
                tag="v4.0.0.b1",
            )
        self.assertIn("same varver", str(ctx.exception))

    def test_same_dependency_renamed_per_row_with_identical_bytes_publishes(
        self,
    ) -> None:
        """The byte-identical twin of DependencyPlaceIfMissingTests's own
        same-major/different-bytes case: ONE artifact attached under two per-row
        declared names (byte-identical) also publishes into every matching varver —
        per-suffix routing (issue #2468) sends each to its own row's varver either
        way; this pins the identical-bytes case never regresses alongside it."""
        assets_dir = self.new_assets_dir()
        digests = _populate_assets_dir(
            assets_dir,
            rows=(ROW_PLUS_03_TWIN, ROW_PLUS_07_TWIN),
            source_tag="v4.0.0.b1",
            include_dependency=False,
            preserve_declared_extras=True,
        )
        for row in (ROW_PLUS_03_TWIN, ROW_PLUS_07_TWIN):
            declared = _dependency_declared_name(
                name="py311-twin", version="1.0.0", row=row
            )
            _path, digest = _wrap_dependency_pkg(
                assets_dir,
                name="py311-twin",
                version="1.0.0",
                abi="FreeBSD:16:*",
                local_name=declared,
            )
            digests[declared] = digest
        (assets_dir / pr._DIGESTS_FILENAME).write_text(
            json.dumps(digests), encoding="utf-8"
        )

        report = _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=(ROW_PLUS_03_TWIN, ROW_PLUS_07_TWIN),
            tag="v4.0.0.b1",
        )
        self.assertFalse(report.noop)
        for varver in ("plus-26.03", "plus-26.07"):
            self.assertTrue(
                (
                    self.pkg_repo / "docs/edge" / varver / "py311-twin-1.0.0.pkg"
                ).is_file(),
                f"dependency missing from {varver}",
            )

    def test_canonical_asset_without_record_rejected(self) -> None:
        """A canonical VerifiedAsset with no record (never produced by verify_asset
        itself, but a convention nothing at the type level enforces — see
        publish_catalogues._canonical_record's own docstring) must raise the SAME
        named RunVerificationError that accessor raises, not a bare TypeError from
        an un-narrowed ``asset.record["matrix_row"]`` subscript."""
        asset = pc.VerifiedAsset(
            asset_class="canonical",
            declared_name="recordless.pkg",
            canonical_name="recordless.pkg",
            work_path=Path("recordless.pkg"),
            sha256="0" * 64,
            manifest={},
            record=None,
        )
        run_result = pc.RunResult(
            intake=pc.parse_intake(_REPO, "1", "v4.0.0.b1", '["edge"]', "10:1"),
            canonical_assets=(asset,),
            dependency_assets=(),
        )
        with self.assertRaises(pc.RunVerificationError) as ctx:
            pr._build_targets(run_result)
        self.assertIn("expected a canonical asset with a record", str(ctx.exception))


class DestinationConflictTests(_TempDirTestCase):
    def test_same_name_version_different_bytes_rejected(self) -> None:
        """Issue #2146's contract: same name/version with different bytes, source,
        or provenance fails closed instead of silently overwriting the published
        artifact. Re-publishing the identical tag+version with a different
        source_sha yields the SAME canonical filename but different .pkg bytes."""
        assets_dir_1 = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir_1,
            rows=(ROW_CE,),
            source_tag="v4.0.0.b1",
            include_dependency=False,
        )
        first = _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir_1,
            rows=(ROW_CE,),
            tag="v4.0.0.b1",
        )
        self.assertEqual(first.touched, (("edge", "ce-2.8"),))
        catalogue_dir = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        published = catalogue_dir / "pfSense-pkg-pfBlockerNG-4.0.0.b1.pkg"
        original_bytes = published.read_bytes()

        assets_dir_2 = self.new_assets_dir()
        assets_dir_2.mkdir(parents=True)
        divergent_record = _record(
            channel="edge",
            row=ROW_CE_NO_EXTRA,
            source_tag="v4.0.0.b1",
            source_sha="c" * 40,
        )
        declared = _canonical_declared_name(divergent_record)
        _path, digest = _wrap_canonical_pkg(
            assets_dir_2, divergent_record, local_name=declared
        )
        (assets_dir_2 / pr._DIGESTS_FILENAME).write_text(
            json.dumps({declared: digest}), encoding="utf-8"
        )

        with self.assertRaises(pr.DestinationConflictError) as ctx:
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir_2,
                rows=(ROW_CE_NO_EXTRA,),
                tag="v4.0.0.b1",
            )
        message = str(ctx.exception)
        self.assertIn(str(published), message)
        self.assertIn("pfSense-pkg-pfBlockerNG-4.0.0.b1.pkg", message)
        self.assertEqual(published.read_bytes(), original_bytes)  # never overwritten


# --------------------------------------------------------------------------- #
# issue #2468 — dependency .pkg identity = filename: place-if-missing, never
# byte-compared or overwritten. Canonical packages keep the strict conflict check.
# --------------------------------------------------------------------------- #


class DependencyPlaceIfMissingTests(_TempDirTestCase):
    def test_stale_destination_dependency_bytes_untouched_canonical_published(
        self,
    ) -> None:
        """RED CANARY (issue #2468): a destination already holding a byte-different
        same-name dependency .pkg (e.g. left over from an older release) must never
        block this run — the dependency's filename IS its identity; publishers place
        it only when missing and never compare or overwrite it. The canonical
        package still publishes normally alongside the untouched stale dependency."""
        assets_dir = self.new_assets_dir()
        digests = _populate_assets_dir(
            assets_dir,
            rows=(ROW_CE,),
            source_tag="v4.0.0.b1",
            include_dependency=False,
            preserve_declared_extras=True,
        )
        declared = _dependency_declared_name(
            name="py311-charset-normalizer", version="3.4.0", row=ROW_CE
        )
        _path, digest = _wrap_dependency_pkg(
            assets_dir,
            version="3.4.0",
            abi="FreeBSD:15:*",
            local_name=declared,
            payload={"filler.bin": b"incoming-build"},
        )
        digests[declared] = digest
        (assets_dir / pr._DIGESTS_FILENAME).write_text(
            json.dumps(digests), encoding="utf-8"
        )

        catalogue_dir = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        stale_dir = self.tmp / "stale-dep-seed"
        stale_dir.mkdir()
        stale_path, _stale_digest = _wrap_dependency_pkg(
            stale_dir,
            version="3.4.0",
            abi="FreeBSD:15:*",
            local_name="py311-charset-normalizer-3.4.0.pkg",
            payload={"filler.bin": b"stale-build-from-an-older-release"},
        )
        stale_bytes = stale_path.read_bytes()
        catalogue_dir.mkdir(parents=True)
        (catalogue_dir / "py311-charset-normalizer-3.4.0.pkg").write_bytes(stale_bytes)

        report = _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=(ROW_CE,),
            tag="v4.0.0.b1",
        )

        self.assertFalse(report.noop)
        self.assertTrue(
            (catalogue_dir / "pfSense-pkg-pfBlockerNG-4.0.0.b1.pkg").is_file()
        )
        self.assertEqual(
            (catalogue_dir / "py311-charset-normalizer-3.4.0.pkg").read_bytes(),
            stale_bytes,
        )

    def test_two_same_major_rows_each_own_dep_asset_lands_only_in_own_varver(
        self,
    ) -> None:
        """Two same-major rows (plus-26.03 + plus-26.07, both FreeBSD 16) each carry
        their OWN byte-different dep asset under the identical canonical name
        (py311-twin-1.0.0.pkg). Per-suffix routing (issue #2468) sends each asset to
        the varver of its OWN -<Variant>-<pfsense_version> suffix only — never by
        same-major ABI match against every declaring row — so the two never collide
        and the run succeeds, each varver holding only its own row's bytes."""
        assets_dir = self.new_assets_dir()
        digests = _populate_assets_dir(
            assets_dir,
            rows=(ROW_PLUS_03_TWIN, ROW_PLUS_07_TWIN),
            source_tag="v4.0.0.b1",
            include_dependency=False,
            preserve_declared_extras=True,
        )
        twin_bytes: dict[str, bytes] = {}
        for row, filler in (
            (ROW_PLUS_03_TWIN, b"built-by-leg-one"),
            (ROW_PLUS_07_TWIN, b"built-by-leg-two"),
        ):
            declared = _dependency_declared_name(
                name="py311-twin", version="1.0.0", row=row
            )
            path, digest = _wrap_dependency_pkg(
                assets_dir,
                name="py311-twin",
                version="1.0.0",
                abi="FreeBSD:16:*",
                local_name=declared,
                payload={"filler.bin": filler},
            )
            digests[declared] = digest
            twin_bytes[str(row["pfsense_version"])] = path.read_bytes()
        (assets_dir / pr._DIGESTS_FILENAME).write_text(
            json.dumps(digests), encoding="utf-8"
        )

        report = _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=(ROW_PLUS_03_TWIN, ROW_PLUS_07_TWIN),
            tag="v4.0.0.b1",
        )

        self.assertFalse(report.noop)
        for row in (ROW_PLUS_03_TWIN, ROW_PLUS_07_TWIN):
            row_varver = catalogue_engine.catalog_name_from_version(
                row["pfsense_version"], row["variant"]
            )
            dep_path = (
                self.pkg_repo / "docs" / "edge" / row_varver / "py311-twin-1.0.0.pkg"
            )
            self.assertTrue(dep_path.is_file(), row_varver)
            self.assertEqual(
                dep_path.read_bytes(),
                twin_bytes[str(row["pfsense_version"])],
                row_varver,
            )

    def test_dependency_abi_mismatching_its_suffix_row_major_rejected(self) -> None:
        """A dependency asset whose OWN suffix names a valid canonical target row,
        but whose manifest ABI does not match that row's FreeBSD major, is rejected
        — per-suffix routing never falls back to matching a DIFFERENT row by ABI.
        ROW_ROUTE_ONLY_16 lets the ABI clear axis 9 (S1's own "matches SOME ROUTE
        row" check) so this test isolates publish_release's own suffix-row check."""
        assets_dir = self.new_assets_dir()
        digests = _populate_assets_dir(
            assets_dir,
            rows=(ROW_CE,),
            source_tag="v4.0.0.b1",
            include_dependency=False,
            preserve_declared_extras=True,
        )
        declared = _dependency_declared_name(
            name="py311-charset-normalizer", version="3.4.0", row=ROW_CE
        )
        _path, digest = _wrap_dependency_pkg(
            assets_dir,
            version="3.4.0",
            abi="FreeBSD:16:*",  # ROW_CE (its suffix row) is FreeBSD 15 — deliberate mismatch.
            local_name=declared,
        )
        digests[declared] = digest
        (assets_dir / pr._DIGESTS_FILENAME).write_text(
            json.dumps(digests), encoding="utf-8"
        )

        with self.assertRaises(pr.PublishReleaseError) as ctx:
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE, ROW_ROUTE_ONLY_16),
                tag="v4.0.0.b1",
            )
        self.assertIn("matches no varver targeted", str(ctx.exception))

    def test_asset_map_two_deps_same_canonical_name_rejected(self) -> None:
        """Unit test on _asset_map directly (issue #2468 coverage row 6): two
        dependency VerifiedAssets that resolve to the SAME canonical name always
        conflict — no byte-compare-then-tolerate branch, no file reads. Two assets
        with the SAME suffix cannot reach this from one tagged run (they would be
        one on-disk filename), but two differing suffixes whose varvers collapse
        together (2.8 vs 2.8.1), a nightly handoff, or direct API use all can."""
        canonical = pc.VerifiedAsset(
            asset_class="canonical",
            declared_name="pfSense-pkg-pfBlockerNG-4.0.0.b1-CE-2.8.pkg",
            canonical_name="pfSense-pkg-pfBlockerNG-4.0.0.b1.pkg",
            work_path=Path("pfSense-pkg-pfBlockerNG-4.0.0.b1.pkg"),
            sha256="a" * 64,
            manifest={},
            record={"matrix_row": ROW_CE},
        )
        dep_one = pc.VerifiedAsset(
            asset_class="dependency",
            declared_name="py311-twin-1.0.0-CE-2.8.pkg",
            canonical_name="py311-twin-1.0.0.pkg",
            work_path=Path("dep-one.pkg"),
            sha256="b" * 64,
            manifest={},
            release_suffix=("CE", "2.8"),
        )
        dep_two = pc.VerifiedAsset(
            asset_class="dependency",
            declared_name="py311-twin-1.0.0-CE-2.8-again.pkg",
            canonical_name="py311-twin-1.0.0.pkg",
            work_path=Path("dep-two.pkg"),
            sha256="c" * 64,
            manifest={},
            release_suffix=("CE", "2.8"),
        )
        target = pr._Target(
            row=ROW_CE, canonical=canonical, dependencies=[dep_one, dep_two]
        )

        with self.assertRaises(pr.DestinationConflictError) as ctx:
            pr._asset_map(target)
        message = str(ctx.exception)
        self.assertIn(dep_one.declared_name, message)
        self.assertIn(dep_two.declared_name, message)
        self.assertIn(dep_one.sha256, message)
        self.assertIn(dep_two.sha256, message)

        # The reject is unconditional: identical bytes are a duplicate too, not a
        # tolerated dedupe (the branch this issue removed).
        twin = pc.VerifiedAsset(**{**vars(dep_two), "sha256": dep_one.sha256})
        with self.assertRaises(pr.DestinationConflictError):
            pr._asset_map(
                pr._Target(
                    row=ROW_CE, canonical=canonical, dependencies=[dep_one, twin]
                )
            )

    def test_dependency_without_release_suffix_rejected(self) -> None:
        """_build_targets routes by suffix alone, so a dependency VerifiedAsset that
        carries none has no target to resolve and must be rejected rather than
        silently dropped (verify_asset always populates it on the tagged path; this
        pins the module's own guard for any other caller)."""
        canonical = _canonical_verified_asset(ROW_CE)
        dep = _dependency_verified_asset(abi="FreeBSD:15:*", release_suffix=None)
        with self.assertRaises(pr.PublishReleaseError) as ctx:
            pr._build_targets(_run_result(canonical=canonical, dependency=dep))
        self.assertIn("matches no varver targeted", str(ctx.exception))

    def test_dependency_abi_mismatch_rejected_by_build_targets_itself(self) -> None:
        """The ABI gate inside _build_targets, isolated: the suffix names a real
        canonical target that declares the origin, and only the manifest ABI is
        wrong — so nothing downstream can produce this rejection for us."""
        canonical = _canonical_verified_asset(ROW_CE)
        dep = _dependency_verified_asset(
            abi="FreeBSD:16:*", release_suffix=("CE", "2.8")
        )
        with self.assertRaises(pr.PublishReleaseError) as ctx:
            pr._build_targets(_run_result(canonical=canonical, dependency=dep))
        self.assertIn("matches no varver targeted", str(ctx.exception))

    def test_multi_channel_fanout_dep_differs_at_one_channel_no_identity_violation(
        self,
    ) -> None:
        """issue #2468 coverage row 13: canonical is identical across a multi-channel
        fan-out (verify_multi_destination_identity still enforces THAT), but a
        dependency that already differs at ONE destination channel — because it was
        placed there by an earlier run and this run's dep is missing at the OTHER
        channel — must never trip the identity check. Dependencies are excluded
        from source_index: fan-out byte identity is a canonical-package invariant."""
        assets_dir = self.new_assets_dir()
        digests = _populate_assets_dir(
            assets_dir,
            channel="testing",
            rows=(ROW_CE,),
            source_tag="v4.0.1.b1",
            include_dependency=False,
            preserve_declared_extras=True,
        )
        declared = _dependency_declared_name(
            name="py311-charset-normalizer", version="3.4.0", row=ROW_CE
        )
        _path, digest = _wrap_dependency_pkg(
            assets_dir,
            version="3.4.0",
            abi="FreeBSD:15:*",
            local_name=declared,
            payload={"filler.bin": b"this-runs-build"},
        )
        digests[declared] = digest
        (assets_dir / pr._DIGESTS_FILENAME).write_text(
            json.dumps(digests), encoding="utf-8"
        )

        testing_dir = self.pkg_repo / "docs" / "testing" / "ce-2.8"
        testing_dir.mkdir(parents=True)
        stale_dir = self.tmp / "stale-dep-seed"
        stale_dir.mkdir()
        stale_path, _stale_digest = _wrap_dependency_pkg(
            stale_dir,
            version="3.4.0",
            abi="FreeBSD:15:*",
            local_name="py311-charset-normalizer-3.4.0.pkg",
            payload={"filler.bin": b"an-earlier-runs-build"},
        )
        stale_bytes = stale_path.read_bytes()
        (testing_dir / "py311-charset-normalizer-3.4.0.pkg").write_bytes(stale_bytes)

        report = _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=(ROW_CE,),
            channel="testing",
            destinations='["testing","edge"]',
            tag="v4.0.1.b1",
        )

        self.assertEqual(
            set(report.touched), {("testing", "ce-2.8"), ("edge", "ce-2.8")}
        )
        testing_pkg = testing_dir / "pfSense-pkg-pfBlockerNG-4.0.1.b1.pkg"
        edge_dir = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        edge_pkg = edge_dir / "pfSense-pkg-pfBlockerNG-4.0.1.b1.pkg"
        self.assertEqual(
            testing_pkg.read_bytes(), edge_pkg.read_bytes()
        )  # canonical still identical

        testing_dep = testing_dir / "py311-charset-normalizer-3.4.0.pkg"
        edge_dep = edge_dir / "py311-charset-normalizer-3.4.0.pkg"
        self.assertEqual(
            testing_dep.read_bytes(), stale_bytes
        )  # untouched, already present
        self.assertTrue(edge_dep.is_file())
        self.assertNotEqual(
            edge_dep.read_bytes(), stale_bytes
        )  # placed fresh, missing before

    def test_undeclared_same_name_leftover_replaced_by_this_runs_dependency(
        self,
    ) -> None:
        """A destination holding a same-name dependency whose origin the row no longer
        declares (the port moved category, issue #2403) must end ONE run advertising
        the dependency this run actually verified. Place-if-missing skips a name
        already on disk and eviction unlinks that undeclared leftover, so the two
        together may never leave the catalogue with the extra silently absent."""
        dest = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        dest.mkdir(parents=True)
        _wrap_dependency_pkg(
            dest,
            version="3.4.0",
            abi="FreeBSD:15:*",
            local_name=_CHARSET_PKG,
            origin="www/py-charset-normalizer",
            payload={"filler.bin": b"leftover-from-the-other-category"},
        )

        assets_dir = self.new_assets_dir()
        _populate_assets_dir(assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1")
        report = _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=(ROW_CE,),
            tag="v4.0.0.b1",
        )

        self.assertEqual(report.touched, (("edge", "ce-2.8"),))
        published = dest / _CHARSET_PKG
        self.assertTrue(
            published.is_file(),
            "this run's verified dependency is missing from the catalogue",
        )
        self.assertEqual(
            pfb_pkg.read_compact_manifest(published)["origin"],
            _DEP_ORIGIN,
        )
        self.assertIn(_CHARSET_NAME, _packagesite_names(dest))


# --------------------------------------------------------------------------- #
# Basic publish flow — coverage matrix: varvers, dependency scoping, channels.
# --------------------------------------------------------------------------- #


class BasicPublishFlowTests(_TempDirTestCase):
    def test_first_publish_single_varver_with_dependency(self) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1")
        report = _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=(ROW_CE,),
            tag="v4.0.0.b1",
        )

        self.assertEqual(report.touched, (("edge", "ce-2.8"),))
        self.assertFalse(report.noop)
        catalogue_dir = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        self.assertTrue(
            (catalogue_dir / "pfSense-pkg-pfBlockerNG-4.0.0.b1.pkg").is_file()
        )
        self.assertTrue(
            (catalogue_dir / "py311-charset-normalizer-3.4.0.pkg").is_file()
        )
        self.assertTrue((catalogue_dir / "meta.conf").is_file())
        self.assertTrue((catalogue_dir / "data.pkg").is_file())
        self.assertTrue((catalogue_dir / "packagesite.pkg").is_file())

    def test_first_publish_three_varvers_dependency_only_in_ce(self) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(assets_dir, rows=_THREE_ROWS, source_tag="v4.0.0.b1")
        report = _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=_THREE_ROWS,
            tag="v4.0.0.b1",
        )

        self.assertEqual(
            set(report.touched),
            {("edge", "ce-2.8"), ("edge", "plus-26.03"), ("edge", "plus-26.07")},
        )
        docs = self.pkg_repo / "docs" / "edge"
        self.assertTrue(
            (docs / "ce-2.8" / "py311-charset-normalizer-3.4.0.pkg").is_file()
        )
        self.assertFalse(
            (docs / "plus-26.03" / "py311-charset-normalizer-3.4.0.pkg").exists()
        )
        self.assertFalse(
            (docs / "plus-26.07" / "py311-charset-normalizer-3.4.0.pkg").exists()
        )
        for varver in ("ce-2.8", "plus-26.03", "plus-26.07"):
            self.assertTrue((docs / varver / "data.pkg").is_file())

    def test_multi_channel_fanout_same_bytes_both_channels(self) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir,
            channel="testing",
            rows=(ROW_CE,),
            source_tag="v4.0.1.b1",
            include_dependency=False,
        )
        report = _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=(ROW_CE,),
            channel="testing",
            destinations='["testing","edge"]',
            tag="v4.0.1.b1",
        )
        self.assertEqual(
            set(report.touched), {("testing", "ce-2.8"), ("edge", "ce-2.8")}
        )
        testing_pkg = (
            self.pkg_repo
            / "docs"
            / "testing"
            / "ce-2.8"
            / "pfSense-pkg-pfBlockerNG-4.0.1.b1.pkg"
        )
        edge_pkg = (
            self.pkg_repo
            / "docs"
            / "edge"
            / "ce-2.8"
            / "pfSense-pkg-pfBlockerNG-4.0.1.b1.pkg"
        )
        self.assertTrue(testing_pkg.is_file())
        self.assertTrue(edge_pkg.is_file())
        self.assertEqual(testing_pkg.read_bytes(), edge_pkg.read_bytes())


class ArchitectureCatalogueTests(_TempDirTestCase):
    """pfBlockerNG/pfBlockerNG#4322 and pfBlockerNG/pfBlockerNG#4831: every tagged catalogue gets an empty <channel>/<varver>/<arch>/ beside it.

    Tagged packages are NO_ARCH and served by the arch-less catalogue. A box that also lists its architecture's
    catalogue must find a complete, signed, empty one there, never a second copy of every package.
    """

    def _publish(self, tag: str) -> pr.PublishReport:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(assets_dir, rows=(ROW_CE,), source_tag=tag)
        notes = self.tmp / "notes.md"
        notes.write_text("- a change\n", encoding="utf-8")
        return _run(pkg_repo=self.pkg_repo, assets_dir=assets_dir, rows=(ROW_CE,), tag=tag, notes_file=notes)

    def _assert_empty_architectures(self, catalogue_dir: Path) -> None:
        for arch in ("amd64", "aarch64"):
            leaf = catalogue_dir / arch
            self.assertEqual(sorted(p.name for p in leaf.iterdir() if p.name != "notes.json"),
                             ["data.pkg", "meta", "meta.conf", "packagesite.pkg"], arch)
            self.assertEqual((leaf / "meta.conf").read_text(), catalogue_engine.META_CONF, arch)
            self.assertEqual(_packagesite_rows(leaf), [], arch)
            self.assertEqual(_data_rows(leaf), [], arch)
            notes = catalogue_dir / "notes.json"
            self.assertEqual((leaf / "notes.json").is_file(), notes.is_file(), arch)
            if notes.is_file():
                self.assertEqual((leaf / "notes.json").read_bytes(), notes.read_bytes(), arch)

    def test_publish_gives_each_architecture_an_empty_catalogue(self) -> None:
        report = self._publish("v4.0.0.b1")

        self.assertEqual(report.touched, (("edge", "ce-2.8"),))
        self._assert_empty_architectures(self.pkg_repo / "docs" / "edge" / "ce-2.8")

    def test_a_new_version_leaves_each_architecture_empty(self) -> None:
        self._publish("v4.0.0.b1")
        self._publish("v4.0.0.b2")

        catalogue_dir = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        self.assertFalse((catalogue_dir / "amd64" / "pfSense-pkg-pfBlockerNG-4.0.0.b1.pkg").exists())
        self._assert_empty_architectures(catalogue_dir)

    def test_a_missing_architecture_catalogue_is_restored_empty_by_an_identical_republish(self) -> None:
        self._publish("v4.0.0.b1")
        catalogue_dir = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        shutil.rmtree(catalogue_dir / "aarch64")

        report = self._publish("v4.0.0.b1")

        self.assertFalse(report.noop)
        self._assert_empty_architectures(catalogue_dir)

    def test_a_catalogue_outside_the_runs_destinations_is_left_alone(self) -> None:
        # The staged live gate rejects a touched catalogue whose channel is not a destination
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(assets_dir, channel="stable", rows=(ROW_CE,), source_tag="v3.3.10")
        _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=(ROW_CE,),
            channel="stable",
            destinations='["stable","testing"]',
            tag="v3.3.10",
        )
        older = [self.pkg_repo / "docs" / channel / "ce-2.8" for channel in ("stable", "testing")]
        for catalogue_dir in older:
            for arch in ("amd64", "aarch64"):
                shutil.rmtree(catalogue_dir / arch)  # published before the mirror existed

        report = self._publish("v4.0.0.b1")

        self.assertEqual(report.touched, (("edge", "ce-2.8"),))
        for catalogue_dir in older:
            self.assertFalse((catalogue_dir / "amd64").exists(), catalogue_dir)

    def test_rebuilding_the_catalogue_leaves_identical_architecture_catalogues_untouched(self) -> None:
        # A re-signed leaf would defeat the publisher's signature-only filter
        self._publish("v4.0.0.b1")
        catalogue_dir = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        leaf = _tree_snapshot(catalogue_dir / "amd64")
        (catalogue_dir / "packagesite.pkg").write_bytes(b"damaged")

        report = self._publish("v4.0.0.b1")

        self.assertEqual(report.touched, (("edge", "ce-2.8"),))
        self.assertEqual(_tree_snapshot(catalogue_dir / "amd64"), leaf)

    def test_a_damaged_architecture_catalogue_is_repaired_by_an_identical_republish(self) -> None:
        catalogue_dir = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        canonical = "pfSense-pkg-pfBlockerNG-4.0.0.b1.pkg"
        damages = {
            "parent package copied in": lambda leaf: shutil.copy2(leaf.parent / canonical, leaf / canonical),
            "stale packagesite": lambda leaf: (leaf / "packagesite.pkg").write_bytes(b"stale"),
            "missing notes": lambda leaf: (leaf / "notes.json").unlink(),
            "different notes": lambda leaf: (leaf / "notes.json").write_bytes(b'{"bogus":1}'),
            "extra package": lambda leaf: (leaf / "other-1.0.pkg").write_bytes(b"extra"),
        }
        for label, damage in damages.items():
            with self.subTest(label):
                self._publish("v4.0.0.b1")
                damage(catalogue_dir / "aarch64")

                report = self._publish("v4.0.0.b1")

                self.assertFalse(report.noop)
                self._assert_empty_architectures(catalogue_dir)

    def test_an_unsigned_architecture_catalogue_is_signed_by_a_signed_republish(self) -> None:
        self._publish("v4.0.0.b1")
        key = tbrp._gen_key(self.tmp / "repo.key")
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1")

        notes = self.tmp / "notes.md"
        report = _run(
            pkg_repo=self.pkg_repo, assets_dir=assets_dir, rows=(ROW_CE,), tag="v4.0.0.b1", sign_key=key, notes_file=notes
        )

        self.assertFalse(report.noop)
        expected = pr._expected_public_member(key)
        for arch in ("amd64", "aarch64"):
            leaf = self.pkg_repo / "docs" / "edge" / "ce-2.8" / arch
            self.assertTrue(pr._catalogue_carries_key(leaf, expected), arch)

    def test_a_symlinked_notes_file_in_an_architecture_catalogue_is_not_written_through(self) -> None:
        self._publish("v4.0.0.b1")
        leaf = self.pkg_repo / "docs" / "edge" / "ce-2.8" / "amd64"
        outside = self.tmp / "outside.json"
        same = (leaf / "notes.json").read_bytes()  # a link to identical bytes still is not a published file
        outside.write_bytes(same)
        (leaf / "notes.json").unlink()
        (leaf / "notes.json").symlink_to(outside)

        self._publish("v4.0.0.b1")

        self.assertEqual(outside.read_bytes(), same)
        self.assertFalse((leaf / "notes.json").is_symlink())

    def test_a_symlinked_notes_file_in_the_catalogue_is_not_copied_into_its_architectures(self) -> None:
        self._publish("v4.0.0.b1")
        catalogue_dir = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        outside = self.tmp / "outside.json"
        outside.write_bytes(b"outside the site")
        (catalogue_dir / "notes.json").unlink()
        (catalogue_dir / "notes.json").symlink_to(outside)
        shutil.rmtree(catalogue_dir / "amd64")

        self._publish("v4.0.0.b1")

        self.assertTrue(
            pr._catalogue_descriptor_complete(catalogue_dir / "amd64", root=self.pkg_repo / "docs", empty=True)
        )
        for arch in ("amd64", "aarch64"):
            self.assertFalse((catalogue_dir / arch / "notes.json").exists(), arch)
        self.assertTrue(self._publish("v4.0.0.b1").noop)

    def test_a_catalogued_package_in_an_architecture_catalogue_is_removed(self) -> None:
        # The live sites' architecture catalogues still list every package (pfBlockerNG/pfBlockerNG#4831)
        self._publish("v4.0.0.b1")
        catalogue_dir = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        leaf = catalogue_dir / "aarch64"
        notes = (leaf / "notes.json").read_bytes()
        tbrp.make_pkg(leaf / "py311-charset-normalizer-3.4.0.pkg", name="py311-charset-normalizer", version="3.4.0")
        packages = sorted(path for path in leaf.glob("*.pkg") if path.name not in catalogue_engine._CATALOG_PKG_FILES)
        catalogue_engine.emit_catalog(leaf, packages, root=self.pkg_repo / "docs")
        (leaf / "notes.json").write_bytes(notes)

        self._publish("v4.0.0.b1")

        self._assert_empty_architectures(catalogue_dir)

    def test_a_stale_destination_this_run_rebuilds_gets_empty_architectures_too(self) -> None:
        self._publish("v4.0.0.b2")
        catalogue_dir = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        for arch in ("amd64", "aarch64"):
            shutil.rmtree(catalogue_dir / arch)
        key = tbrp._gen_key(self.tmp / "repo.key")
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1")

        report = _run(pkg_repo=self.pkg_repo, assets_dir=assets_dir, rows=(ROW_CE,), tag="v4.0.0.b1", sign_key=key)

        self.assertEqual(report.skipped[0][:2], ("edge", "ce-2.8"))
        self.assertEqual(report.touched, (("edge", "ce-2.8"),))
        self._assert_empty_architectures(catalogue_dir)

    def test_an_empty_catalogue_is_complete_only_where_it_is_asked_for(self) -> None:
        self._publish("v4.0.0.b1")
        leaf = self.pkg_repo / "docs" / "edge" / "ce-2.8" / "amd64"

        self.assertFalse(pr._catalogue_descriptor_complete(leaf, root=self.pkg_repo / "docs"))
        self.assertTrue(pr._catalogue_descriptor_complete(leaf, root=self.pkg_repo / "docs", empty=True))

    def test_an_identical_republish_with_empty_architecture_catalogues_is_a_noop(self) -> None:
        self._publish("v4.0.0.b1")

        self.assertTrue(self._publish("v4.0.0.b1").noop)


# --------------------------------------------------------------------------- #
# Outcomes: exact republish (no-op), new version added, retention eviction.
# --------------------------------------------------------------------------- #


class OutcomeTests(_TempDirTestCase):
    def test_exact_republish_is_noop(self) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1")
        first = _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=(ROW_CE,),
            tag="v4.0.0.b1",
        )
        self.assertTrue(first.touched)
        catalogue_dir = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        before = _tree_snapshot(catalogue_dir)  # the architecture catalogues inside it too

        second_assets_dir = self.new_assets_dir()
        _populate_assets_dir(second_assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1")
        second = _run(
            pkg_repo=self.pkg_repo,
            assets_dir=second_assets_dir,
            rows=(ROW_CE,),
            tag="v4.0.0.b1",
        )
        self.assertEqual(second.touched, ())
        self.assertTrue(second.noop)
        self.assertEqual(
            second.describe(),
            ["NOOP: every destination already matches this run's verified assets"],
        )
        after = _tree_snapshot(catalogue_dir)  # the architecture catalogues inside it too
        self.assertEqual(after, before)

    def test_same_bytes_repair_stale_packagesite(self) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1", include_dependency=False
        )
        _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=(ROW_CE,),
            tag="v4.0.0.b1",
        )
        catalogue_dir = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        stale = _packagesite_rows(catalogue_dir)
        stale[0]["version"] = "3.3.0"
        stale[0]["path"] = "pfSense-pkg-pfBlockerNG-3.3.0.pkg"
        stale[0]["repopath"] = "pfSense-pkg-pfBlockerNG-3.3.0.pkg"
        _write_packagesite_rows(catalogue_dir, stale)

        retry_assets = self.new_assets_dir()
        _populate_assets_dir(
            retry_assets,
            rows=(ROW_CE,),
            source_tag="v4.0.0.b1",
            include_dependency=False,
        )
        report = _run(
            pkg_repo=self.pkg_repo,
            assets_dir=retry_assets,
            rows=(ROW_CE,),
            tag="v4.0.0.b1",
        )

        self.assertEqual(report.touched, (("edge", "ce-2.8"),))
        self.assertEqual(
            {
                (row["name"], row["version"], row["path"], row["repopath"])
                for row in _packagesite_rows(catalogue_dir)
            },
            {
                (
                    "pfSense-pkg-pfBlockerNG",
                    "4.0.0.b1",
                    "pfSense-pkg-pfBlockerNG-4.0.0.b1.pkg",
                    "pfSense-pkg-pfBlockerNG-4.0.0.b1.pkg",
                )
            },
        )

    def test_second_publish_repairs_hostile_or_mismatched_descriptors(
        self,
    ) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1", include_dependency=False
        )
        first = _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=(ROW_CE,),
            tag="v4.0.0.b1",
        )
        self.assertEqual(first.touched, (("edge", "ce-2.8"),))
        site_root = self.pkg_repo / "docs"
        catalogue_dir = site_root / "edge" / "ce-2.8"
        pristine = {path.name: path.read_bytes() for path in catalogue_dir.iterdir() if path.is_file()}
        row = _packagesite_rows(catalogue_dir)[0]
        valid_row_json = json.dumps(row, separators=(",", ":")).encode()
        valid_packagesite_payload = valid_row_json + b"\n"
        valid_data_payload = _read_catalogue_member(catalogue_dir / "data.pkg", "data")
        valid_data = json.loads(valid_data_payload)
        name_field = f'"name":{json.dumps(row["name"])}'.encode()
        duplicate_key_json = (
            valid_row_json.replace(name_field, name_field + b"," + name_field, 1)
            + b"\n"
        )

        def restore() -> None:
            for path in catalogue_dir.iterdir():
                if path.is_dir() and not path.is_symlink():
                    continue  # an architecture catalogue
                if path.is_symlink() or path.name not in pristine:
                    path.unlink()
            for name, data in pristine.items():
                (catalogue_dir / name).write_bytes(data)

        def assert_repaired() -> None:
            retry_assets = self.new_assets_dir()
            _populate_assets_dir(
                retry_assets,
                rows=(ROW_CE,),
                source_tag="v4.0.0.b1",
                include_dependency=False,
            )
            report = _run(
                pkg_repo=self.pkg_repo,
                assets_dir=retry_assets,
                rows=(ROW_CE,),
                tag="v4.0.0.b1",
            )
            self.assertEqual(report.touched, (("edge", "ce-2.8"),))
            self.assertTrue(
                pr._catalogue_descriptor_complete(catalogue_dir, root=site_root)
            )
            packagesite_rows = _packagesite_rows(catalogue_dir)
            data_rows = _data_rows(catalogue_dir)
            self.assertEqual(data_rows, packagesite_rows)
            payloads = {
                path.name: path
                for path in catalogue_dir.glob("*.pkg")
                if path.name not in catalogue_engine._CATALOG_PKG_FILES
            }
            self.assertEqual(
                {item["repopath"] for item in packagesite_rows}, set(payloads)
            )
            for item in packagesite_rows:
                name = cast(str, item["repopath"])
                path = payloads[name]
                package_bytes = path.read_bytes()
                manifest = pfb_pkg.read_compact_manifest(path)
                self.assertEqual(item["path"], name)
                self.assertEqual(item["pkgsize"], len(package_bytes))
                self.assertEqual(
                    item["sum"], catalogue_engine.pkg_checksum(package_bytes)
                )
                self.assertEqual(
                    set(item), set(manifest) | {"sum", "path", "repopath", "pkgsize"}
                )
                for key, value in manifest.items():
                    self.assertEqual(item[key], value, key)

        for name in ("meta", "meta.conf"):
            with self.subTest(case=f"invalid {name}"):
                restore()
                (catalogue_dir / name).write_text("invalid", encoding="utf-8")
                self.assertFalse(
                    pr._catalogue_descriptor_complete(catalogue_dir, root=site_root)
                )
                assert_repaired()

        archive_cases = (
            ("truncated archive", None, b"truncated", ()),
            ("invalid UTF-8", "packagesite.yaml", b"\xff\n", ()),
            (
                "hostile member path",
                "../packagesite.yaml",
                valid_packagesite_payload,
                (),
            ),
            (
                "unexpected archive member",
                "packagesite.yaml",
                valid_packagesite_payload,
                (("unexpected", b"x"),),
            ),
            (
                "duplicate archive member",
                "packagesite.yaml",
                valid_packagesite_payload,
                (("packagesite.yaml", valid_packagesite_payload),),
            ),
            (
                "duplicate JSON key",
                "packagesite.yaml",
                duplicate_key_json,
                (),
            ),
        )
        for label, member_name, payload, extra_members in archive_cases:
            with self.subTest(case=label):
                restore()
                if member_name is None:
                    (catalogue_dir / "packagesite.pkg").write_bytes(payload)
                else:
                    _write_catalogue_archive(
                        catalogue_dir / "packagesite.pkg",
                        member_name,
                        payload,
                        extra_members=extra_members,
                    )
                self.assertFalse(
                    pr._catalogue_descriptor_complete(catalogue_dir, root=site_root)
                )
                assert_repaired()

        with self.subTest(case="raw tar framing"):
            restore()
            (catalogue_dir / "packagesite.pkg").write_bytes(
                pfb_pkg.zstd_decompress(pristine["packagesite.pkg"])
            )
            self.assertFalse(
                pr._catalogue_descriptor_complete(catalogue_dir, root=site_root)
            )
            assert_repaired()

        with self.subTest(case="non-regular symlink archive member"):
            restore()
            raw = io.BytesIO()
            with tarfile.open(fileobj=raw, mode="w") as archive:
                member = tarfile.TarInfo("packagesite.yaml")
                member.type = tarfile.SYMTYPE
                member.linkname = "elsewhere"
                archive.addfile(member)
            (catalogue_dir / "packagesite.pkg").write_bytes(
                pfb_pkg.zstd_compress(
                    raw.getvalue(), pfb_pkg.PkgError, "zstd unavailable"
                )
            )
            self.assertFalse(
                pr._catalogue_descriptor_complete(catalogue_dir, root=site_root)
            )
            assert_repaired()

        row_cases = (
            ("missing payload", ()),
            ("duplicate row", (row, row)),
            (
                "conflicting duplicate identity",
                (row, {**row, "path": "other.pkg", "repopath": "other.pkg"}),
            ),
            (
                "missing name",
                ({key: value for key, value in row.items() if key != "name"},),
            ),
            (
                "missing version",
                ({key: value for key, value in row.items() if key != "version"},),
            ),
            (
                "missing repopath",
                ({key: value for key, value in row.items() if key != "repopath"},),
            ),
            ("non-string identity", ({**row, "version": 400},)),
            ("wrong name", ({**row, "name": "other"},)),
            ("wrong version", ({**row, "version": "3.3.0"},)),
            ("path/repopath mismatch", ({**row, "path": "other.pkg"},)),
            ("NaN", ({**row, "pkgsize": float("nan")},)),
            ("Infinity", ({**row, "pkgsize": float("inf")},)),
            ("negative Infinity", ({**row, "pkgsize": float("-inf")},)),
            ("wrong finite pkgsize", ({**row, "pkgsize": 1},)),
            (
                "equal-valued float pkgsize",
                ({**row, "pkgsize": float(cast(int, row["pkgsize"]))},),
            ),
            ("wrong checksum", ({**row, "sum": "1$" + "0" * 64},)),
            ("wrong manifest field", ({**row, "origin": "security/not-this-port"},)),
            (
                "hostile package path",
                ({**row, "path": "../payload.pkg", "repopath": "../payload.pkg"},),
            ),
            (
                "unexpected payload",
                ({**row, "path": "other.pkg", "repopath": "other.pkg"},),
            ),
        )
        for label, rows in row_cases:
            with self.subTest(case=label):
                restore()
                _write_packagesite_rows(catalogue_dir, rows)
                self.assertFalse(
                    pr._catalogue_descriptor_complete(catalogue_dir, root=site_root)
                )
                assert_repaired()

        with self.subTest(case="unexpected valid on-disk payload"):
            restore()
            extra, _digest = _wrap_dependency_pkg(
                catalogue_dir,
                name="extra",
                version="1.0",
                abi="FreeBSD:15:*",
                local_name="extra-1.0.pkg",
            )
            self.assertEqual(pfb_pkg.read_compact_manifest(extra)["name"], "extra")
            self.assertFalse(
                pr._catalogue_descriptor_complete(catalogue_dir, root=site_root)
            )
            assert_repaired()
            self.assertFalse(extra.exists())

        with self.subTest(case="malformed on-disk payload"):
            restore()
            (catalogue_dir / "malformed.pkg").write_bytes(b"not a package")
            self.assertFalse(
                pr._catalogue_descriptor_complete(catalogue_dir, root=site_root)
            )

        data_duplicate_key = valid_data_payload.replace(
            b'"groups":[]', b'"groups":[],"groups":[]', 1
        )
        data_row_cases = (
            ("wrong data finite pkgsize", {**row, "pkgsize": 1}),
            ("wrong data checksum", {**row, "sum": "1$" + "0" * 64}),
            (
                "wrong data manifest field",
                {**row, "origin": "security/not-this-port"},
            ),
            (
                "equal-valued data float pkgsize",
                {**row, "pkgsize": float(cast(int, row["pkgsize"]))},
            ),
            ("data NaN", {**row, "pkgsize": float("nan")}),
            ("data Infinity", {**row, "pkgsize": float("inf")}),
        )
        data_cases = [
            ("invalid data archive", None, b"truncated"),
            ("invalid data UTF-8", "data", b"\xff"),
            ("invalid data JSON", "data", b"{"),
            ("hostile data member", "../data", valid_data_payload),
            ("duplicate data JSON key", "data", data_duplicate_key),
            (
                "mismatched data packages",
                "data",
                json.dumps(
                    {"groups": [], "expired_packages": [], "packages": []},
                    separators=(",", ":"),
                ).encode(),
            ),
        ]
        data_cases.extend(
            (
                label,
                "data",
                json.dumps(
                    {**valid_data, "packages": [bad_row]},
                    separators=(",", ":"),
                ).encode(),
            )
            for label, bad_row in data_row_cases
        )
        for label, member_name, payload in data_cases:
            with self.subTest(case=label):
                restore()
                if member_name is None:
                    (catalogue_dir / "data.pkg").write_bytes(payload)
                else:
                    _write_catalogue_archive(
                        catalogue_dir / "data.pkg", member_name, payload
                    )
                self.assertFalse(
                    pr._catalogue_descriptor_complete(catalogue_dir, root=site_root)
                )
                assert_repaired()

    def test_same_bytes_repair_malformed_data_descriptor(self) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1", include_dependency=False
        )
        _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=(ROW_CE,),
            tag="v4.0.0.b1",
        )
        site_root = self.pkg_repo / "docs"
        catalogue_dir = site_root / "edge" / "ce-2.8"
        (catalogue_dir / "data.pkg").write_bytes(b"truncated")

        retry_assets = self.new_assets_dir()
        _populate_assets_dir(
            retry_assets,
            rows=(ROW_CE,),
            source_tag="v4.0.0.b1",
            include_dependency=False,
        )
        report = _run(
            pkg_repo=self.pkg_repo,
            assets_dir=retry_assets,
            rows=(ROW_CE,),
            tag="v4.0.0.b1",
        )

        self.assertEqual(report.touched, (("edge", "ce-2.8"),))
        self.assertTrue(
            pr._catalogue_descriptor_complete(catalogue_dir, root=site_root)
        )

    def test_symlinked_destination_is_rejected_before_mutation(self) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1", include_dependency=False
        )
        outside = self.tmp / "outside"
        outside.mkdir()
        sentinel = outside / "sentinel.pkg"
        sentinel.write_bytes(b"outside must remain untouched")
        destination = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        destination.parent.mkdir(parents=True)
        destination.symlink_to(outside, target_is_directory=True)
        before = {path.name: path.read_bytes() for path in outside.iterdir()}

        with self.assertRaises(pr.PublishReleaseError):
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE,),
                tag="v4.0.0.b1",
            )

        self.assertEqual(
            {path.name: path.read_bytes() for path in outside.iterdir()}, before
        )

    def test_dangling_package_symlink_is_rejected_before_copy(self) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1", include_dependency=False
        )
        outside = self.tmp / "outside-payload"
        outside.mkdir()
        escaped = outside / "escaped.pkg"
        destination = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        destination.mkdir(parents=True)
        payload = destination / "pfSense-pkg-pfBlockerNG-4.0.0.b1.pkg"
        payload.symlink_to(escaped)
        before = {
            path.relative_to(outside): path.read_bytes()
            for path in outside.rglob("*")
            if path.is_file()
        }

        with self.assertRaises(pr.PublishReleaseError):
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE,),
                tag="v4.0.0.b1",
            )

        self.assertEqual(
            {
                path.relative_to(outside): path.read_bytes()
                for path in outside.rglob("*")
                if path.is_file()
            },
            before,
        )

    def test_all_tagged_destinations_are_checked_before_any_mutation(self) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir,
            channel="testing",
            rows=(ROW_CE,),
            source_tag="v4.0.1.b1",
            include_dependency=False,
        )
        outside = self.tmp / "outside-later-destination"
        outside.mkdir()
        (outside / "sentinel.pkg").write_bytes(b"outside must remain byte-identical")
        unsafe = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        unsafe.parent.mkdir(parents=True)
        unsafe.symlink_to(outside, target_is_directory=True)
        safe = self.pkg_repo / "docs" / "testing" / "ce-2.8"
        outside_before = {
            path.relative_to(outside): path.read_bytes()
            for path in outside.rglob("*")
            if path.is_file()
        }

        with self.assertRaises(pr.PublishReleaseError):
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE,),
                channel="testing",
                destinations='["testing","edge"]',
                tag="v4.0.1.b1",
            )

        self.assertFalse(safe.exists())
        self.assertEqual(
            {
                path.relative_to(outside): path.read_bytes()
                for path in outside.rglob("*")
                if path.is_file()
            },
            outside_before,
        )

    def test_symlinked_catalogue_root_is_rejected_before_mutation(self) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1", include_dependency=False
        )
        outside = self.tmp / "outside-root"
        outside.mkdir()
        sentinel = outside / "sentinel.pkg"
        sentinel.write_bytes(b"outside root must remain untouched")
        self.pkg_repo.mkdir()
        (self.pkg_repo / "docs").symlink_to(outside, target_is_directory=True)
        before = {path.name: path.read_bytes() for path in outside.iterdir()}

        with self.assertRaises(pr.PublishReleaseError):
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE,),
                tag="v4.0.0.b1",
            )

        self.assertEqual(
            {path.name: path.read_bytes() for path in outside.iterdir()}, before
        )

    def test_incomplete_descriptor_regenerated_on_identical_rerun(self) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1", include_dependency=False
        )
        _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=(ROW_CE,),
            tag="v4.0.0.b1",
        )
        catalogue_dir = self.pkg_repo / "docs" / "edge" / "ce-2.8"

        for descriptor in ("meta", "meta.conf", "data.pkg", "packagesite.pkg"):
            with self.subTest(descriptor=descriptor):
                (catalogue_dir / descriptor).unlink()
                retry_assets = self.new_assets_dir()
                _populate_assets_dir(
                    retry_assets,
                    rows=(ROW_CE,),
                    source_tag="v4.0.0.b1",
                    include_dependency=False,
                )
                report = _run(
                    pkg_repo=self.pkg_repo,
                    assets_dir=retry_assets,
                    rows=(ROW_CE,),
                    tag="v4.0.0.b1",
                )
                self.assertEqual(report.touched, (("edge", "ce-2.8"),))
                self.assertTrue((catalogue_dir / descriptor).is_file())

    def test_incomplete_descriptor_with_divergent_bytes_still_fails_closed(
        self,
    ) -> None:
        """The B1 fail-closed check runs BEFORE the descriptor-completeness repair:
        a missing packagesite.pkg never waives the different-bytes rejection."""
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1", include_dependency=False
        )
        _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=(ROW_CE,),
            tag="v4.0.0.b1",
        )
        catalogue_dir = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        (catalogue_dir / "packagesite.pkg").unlink()

        divergent_assets_dir = self.new_assets_dir()
        divergent_assets_dir.mkdir(parents=True)
        divergent_record = _record(
            channel="edge",
            row=ROW_CE_NO_EXTRA,
            source_tag="v4.0.0.b1",
            source_sha="d" * 40,
        )
        declared = _canonical_declared_name(divergent_record)
        _path, digest = _wrap_canonical_pkg(
            divergent_assets_dir, divergent_record, local_name=declared
        )
        (divergent_assets_dir / pr._DIGESTS_FILENAME).write_text(
            json.dumps({declared: digest}), encoding="utf-8"
        )

        with self.assertRaises(pr.DestinationConflictError):
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=divergent_assets_dir,
                rows=(ROW_CE_NO_EXTRA,),
                tag="v4.0.0.b1",
            )

    def test_each_new_version_replaces_the_older_one(self) -> None:
        # pfBlockerNG/pfBlockerNG#3390: a tagged catalogue lists ONE canonical version.
        for tag in ("v4.0.0.b1", "v4.0.0.b2", "v4.0.0.b3"):
            assets_dir = self.new_assets_dir()
            _populate_assets_dir(
                assets_dir,
                rows=(ROW_CE,),
                source_tag=tag,
                include_dependency=False,
            )
            report = _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE,),
                tag=tag,
            )
            self.assertEqual(report.touched, (("edge", "ce-2.8"),), tag)

        catalogue_dir = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        self.assertEqual(
            sorted(p.name for p in catalogue_dir.glob("pfSense-pkg-pfBlockerNG-*.pkg")),
            ["pfSense-pkg-pfBlockerNG-4.0.0.b3.pkg"],
        )


# --------------------------------------------------------------------------- #
# Containment (issue #2398, narrowed by #3390): a faster catalogue never keeps a
# second, older version because a slower channel serves it. Nightly is outside
# this reconciliation.
# --------------------------------------------------------------------------- #


class ContainmentBackfillPublishTests(_TempDirTestCase):
    def _seed_canonical(self, channel: str, varver: str, record: dict) -> Path:
        """Drop one already-canonical .pkg into docs/<channel>/<varver>/."""
        dest_dir = self.pkg_repo / "docs" / channel / varver
        dest_dir.mkdir(parents=True, exist_ok=True)
        name = f"{pfb_pkg.CANONICAL_EMITTED_IDENTITY}-{record['canonical_package_version']}.pkg"
        scratch = self.tmp / f"seed-{next(self._assets_counter)}"
        scratch.mkdir()
        src, _digest = _wrap_canonical_pkg(scratch, record, local_name=name)
        dest = dest_dir / name
        dest.write_bytes(src.read_bytes())
        return dest

    def test_older_testing_version_is_not_copied_onto_edge(self) -> None:
        # testing/ce-2.8 has 3.2.10, edge/ce-2.8 does not. A newer testing+edge
        # publish used to copy 3.2.10 onto edge; a catalogue lists one version
        # (#3390), so both list the new build alone.
        self._seed_canonical(
            "testing",
            "ce-2.8",
            _record(channel="stable", row=ROW_CE, source_tag="v3.2.10"),
        )

        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir,
            channel="testing",
            rows=(ROW_CE,),
            source_tag="v3.2.16.a1",
            include_dependency=False,
        )
        report = _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=(ROW_CE,),
            channel="testing",
            destinations='["testing","edge"]',
            tag="v3.2.16.a1",
        )

        self.assertEqual(
            set(report.touched), {("testing", "ce-2.8"), ("edge", "ce-2.8")}
        )
        for channel in ("testing", "edge"):
            catalogue_dir = self.pkg_repo / "docs" / channel / "ce-2.8"
            self.assertEqual(
                sorted(
                    p.name
                    for p in catalogue_dir.glob("pfSense-pkg-pfBlockerNG-*.pkg")
                ),
                ["pfSense-pkg-pfBlockerNG-3.2.16.a1.pkg"],
                channel,
            )

    def test_nightly_catalogue_not_healed_by_tagged_publish(self) -> None:
        # publish_release rejects nightly dests (kind!=tagged). This case pins
        # that a tagged dest list does not walk an existing nightly tree.
        # backfill(channel="nightly") is catalogue_assembly's pin
        # (test_nightly_destination_copies_nothing). Mixing nightly into
        # tagged dests is IntakeError (test below).
        self._seed_canonical(
            "testing",
            "ce-2.8",
            _record(channel="stable", row=ROW_CE, source_tag="v3.2.10"),
        )
        nightly_dir = self.pkg_repo / "docs" / "nightly" / "ce-2.8"
        nightly_dir.mkdir(parents=True)

        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir,
            channel="testing",
            rows=(ROW_CE,),
            source_tag="v3.2.16.a1",
            include_dependency=False,
        )
        _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=(ROW_CE,),
            channel="testing",
            destinations='["testing","edge"]',
            tag="v3.2.16.a1",
        )

        self.assertEqual(list(nightly_dir.iterdir()), [])
        self.assertFalse((nightly_dir / "pfSense-pkg-pfBlockerNG-3.2.10.pkg").exists())
        self.assertFalse(
            (nightly_dir / "pfSense-pkg-pfBlockerNG-3.2.16.a1.pkg").exists()
        )

    def test_tagged_destinations_cannot_include_nightly(self) -> None:
        assets_dir = self.new_assets_dir()
        assets_dir.mkdir()
        (assets_dir / pr._DIGESTS_FILENAME).write_text(
            json.dumps({"x.pkg": "0" * 64}), encoding="utf-8"
        )
        with self.assertRaises(pc.IntakeError) as ctx:
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE,),
                channel="testing",
                destinations='["testing","edge","nightly"]',
                tag="v3.2.16.a1",
            )
        self.assertIn("nightly must not be combined", str(ctx.exception))


class SingleVersionCataloguePublishTests(_TempDirTestCase):
    """pfBlockerNG/pfBlockerNG#3390: pkg installs the FIRST candidate a repository
    lists, so every tagged catalogue lists exactly one canonical version -- the
    newest eligible for its channel (a stable build is eligible for stable, testing
    and edge; a testing build for testing and edge; an edge build for edge)."""

    _ALL = '["stable","testing","edge"]'
    _CHANNELS = ("stable", "testing", "edge")

    def _catalogue(self, channel: str) -> Path:
        return self.pkg_repo / "docs" / channel / "ce-2.8"

    def _publish(
        self,
        tag: str,
        channel: str,
        destinations: str,
        *,
        rows: Sequence[dict[str, object]] = (ROW_CE_NO_EXTRA,),
        include_dependency: bool = False,
    ) -> pr.PublishReport:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir,
            channel=channel,
            rows=rows,
            source_tag=tag,
            include_dependency=include_dependency,
        )
        return _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=rows,
            channel=channel,
            destinations=destinations,
            tag=tag,
        )

    def _seed(self, channel: str, tag: str, tag_channel: str) -> Path:
        """Drop one already-canonical .pkg (no descriptors) into the channel's catalogue."""
        record = _record(channel=tag_channel, row=ROW_CE_NO_EXTRA, source_tag=tag)
        name = f"{pfb_pkg.CANONICAL_EMITTED_IDENTITY}-{record['canonical_package_version']}.pkg"
        scratch = self.tmp / f"seed-{next(self._assets_counter)}"
        scratch.mkdir()
        src, _digest = _wrap_canonical_pkg(scratch, record, local_name=name)
        dest_dir = self._catalogue(channel)
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / name
        dest.write_bytes(src.read_bytes())
        return dest

    def _listed(self, channel: str) -> dict[str, list[str]]:
        """Canonical versions in both descriptors (what pkg reads) and on disk."""
        catalogue_dir = self._catalogue(channel)
        name = pfb_pkg.CANONICAL_EMITTED_IDENTITY
        return {
            "packagesite": sorted(
                str(row["version"])
                for row in _packagesite_rows(catalogue_dir)
                if row["name"] == name
            ),
            "data": sorted(
                str(row["version"])
                for row in _data_rows(catalogue_dir)
                if row["name"] == name
            ),
            "files": sorted(
                p.name.removeprefix(f"{name}-").removesuffix(".pkg")
                for p in catalogue_dir.glob(f"{name}-*.pkg")
            ),
        }

    def _assert_lists_only(self, channel: str, version: str) -> None:
        self.assertEqual(
            self._listed(channel),
            {"packagesite": [version], "data": [version], "files": [version]},
            channel,
        )

    def test_stable_then_testing_then_edge_publish_each_keep_one_version(self) -> None:
        """Given an empty tree,
        When stable 3.3.10 goes to stable+testing+edge,
        Then every channel lists 3.3.10 only;
        When testing 3.3.11.a1 then goes to testing+edge,
        Then stable still lists 3.3.10 and testing+edge list 3.3.11.a1 only;
        When edge 3.4.0.a1 then goes to edge,
        Then only edge changes."""
        self._publish("v3.3.10", "stable", self._ALL)
        for channel in self._CHANNELS:
            self._assert_lists_only(channel, "3.3.10")

        report = self._publish("v3.3.11.a1", "testing", '["testing","edge"]')
        self.assertEqual(
            set(report.touched), {("testing", "ce-2.8"), ("edge", "ce-2.8")}
        )
        self._assert_lists_only("stable", "3.3.10")
        self._assert_lists_only("testing", "3.3.11.a1")
        self._assert_lists_only("edge", "3.3.11.a1")

        stable_before = _tree_snapshot(self._catalogue("stable"))
        testing_before = _tree_snapshot(self._catalogue("testing"))
        report = self._publish("v3.4.0.a1", "edge", '["edge"]')
        self.assertEqual(report.touched, (("edge", "ce-2.8"),))
        self.assertEqual(_tree_snapshot(self._catalogue("stable")), stable_before)
        self.assertEqual(_tree_snapshot(self._catalogue("testing")), testing_before)
        self._assert_lists_only("edge", "3.4.0.a1")

    def test_publish_heals_catalogues_that_still_carry_their_history(self) -> None:
        """Given the live shape (3.3.3 ... 3.3.9 on every channel, 3.3.10.a1 on
        testing and edge), when stable 3.3.10 is published, then every catalogue
        lists 3.3.10 only and keeps the dependency 3.3.10 needs."""
        for tag in ("v3.3.3", "v3.3.4", "v3.3.7", "v3.3.8", "v3.3.9"):
            for channel in self._CHANNELS:
                self._seed(channel, tag, "stable")
        for channel in ("testing", "edge"):
            self._seed(channel, "v3.3.10.a1", "testing")

        report = self._publish(
            "v3.3.10",
            "stable",
            self._ALL,
            rows=(ROW_CE,),
            include_dependency=True,
        )

        self.assertEqual(
            set(report.touched), {(channel, "ce-2.8") for channel in self._CHANNELS}
        )
        for channel in self._CHANNELS:
            self._assert_lists_only(channel, "3.3.10")
            self.assertTrue((self._catalogue(channel) / _CHARSET_PKG).is_file(), channel)
            self.assertIn(_CHARSET_NAME, _packagesite_names(self._catalogue(channel)))

    def test_republishing_the_current_version_heals_a_multi_version_catalogue(
        self,
    ) -> None:
        """Given testing lists 3.3.9 and 3.3.10.a1 in a complete catalogue,
        When 3.3.10.a1 is republished unchanged,
        Then testing is rewritten to list 3.3.10.a1 only."""
        self._publish("v3.3.10.a1", "testing", '["testing"]')
        self._seed("testing", "v3.3.9", "stable")
        ca.regenerate_catalogue(self.pkg_repo / "docs", "testing", "ce-2.8")
        self.assertEqual(self._listed("testing")["packagesite"], ["3.3.10.a1", "3.3.9"])

        report = self._publish("v3.3.10.a1", "testing", '["testing"]')

        self.assertEqual(report.touched, (("testing", "ce-2.8"),))
        self._assert_lists_only("testing", "3.3.10.a1")

    def test_build_older_than_the_catalogues_newest_leaves_it_alone(self) -> None:
        """Given edge lists 3.4.0.a1 and the dependency its row declares,
        When testing 3.3.11.a1 is published to testing+edge,
        Then testing lists it, and edge is untouched: still 3.4.0.a1, dependency kept."""
        self._publish(
            "v3.4.0.a1", "edge", '["edge"]', rows=(ROW_CE,), include_dependency=True
        )
        edge_before = _tree_snapshot(self._catalogue("edge"))
        self.assertTrue((self._catalogue("edge") / _CHARSET_PKG).is_file())

        report = self._publish("v3.3.11.a1", "testing", '["testing","edge"]')

        self.assertEqual(report.touched, (("testing", "ce-2.8"),))
        self.assertEqual(_tree_snapshot(self._catalogue("edge")), edge_before)
        self._assert_lists_only("edge", "3.4.0.a1")
        self._assert_lists_only("testing", "3.3.11.a1")

    def test_stable_build_older_than_edge_updates_stable_and_testing_only(self) -> None:
        """Given stable and testing list 3.3.10 and edge lists 4.0.0.a1 with its dependency,
        When stable 3.3.11 is published to stable+testing+edge,
        Then stable and testing list 3.3.11, and edge is untouched: still 4.0.0.a1."""
        self._publish("v3.3.10", "stable", self._ALL)
        self._publish(
            "v4.0.0.a1", "edge", '["edge"]', rows=(ROW_CE,), include_dependency=True
        )
        edge_before = _tree_snapshot(self._catalogue("edge"))
        self.assertTrue((self._catalogue("edge") / _CHARSET_PKG).is_file())

        report = self._publish("v3.3.11", "stable", self._ALL)

        self.assertEqual(
            set(report.touched), {("stable", "ce-2.8"), ("testing", "ce-2.8")}
        )
        self.assertEqual(report.skipped, (("edge", "ce-2.8", "3.3.11", "4.0.0.a1"),))
        self.assertEqual(_tree_snapshot(self._catalogue("edge")), edge_before)
        self._assert_lists_only("edge", "4.0.0.a1")
        self._assert_lists_only("stable", "3.3.11")
        self._assert_lists_only("testing", "3.3.11")

    def test_older_build_lifts_a_lagging_edge_to_the_newest_eligible_version(
        self,
    ) -> None:
        """Given stable and testing serve 3.2.10 but edge still lists 3.2.8,
        When the older testing build 3.2.9.b1 is published to testing+edge,
        Then no catalogue lists 3.2.9.b1 and edge lists stable's 3.2.10, byte for byte."""
        stable = self._seed("stable", "v3.2.10", "stable")
        self._seed("testing", "v3.2.10", "stable")
        self._seed("edge", "v3.2.8", "stable")

        self._publish("v3.2.9.b1", "testing", '["testing","edge"]')

        for channel in ("testing", "edge"):
            self._assert_lists_only(channel, "3.2.10")
        edge_pkg = self._catalogue("edge") / stable.name
        self.assertEqual(edge_pkg.read_bytes(), stable.read_bytes())

    def test_older_build_gives_a_missing_catalogue_the_newest_eligible_version(
        self,
    ) -> None:
        """Given only stable serves 3.2.10 (no testing or edge catalogue),
        When the older testing build 3.2.9.b1 is published to testing+edge,
        Then both new catalogues list stable's 3.2.10, never 3.2.9.b1."""
        self._seed("stable", "v3.2.10", "stable")

        self._publish("v3.2.9.b1", "testing", '["testing","edge"]')

        for channel in ("testing", "edge"):
            self._assert_lists_only(channel, "3.2.10")

    def test_landing_links_only_files_that_still_exist(self) -> None:
        """Given stable 3.3.9 was published and then replaced by 3.3.10,
        When the landing page is rendered from the tree,
        Then it links the 3.3.10 package of each channel only, and every link resolves."""
        self._publish("v3.3.9", "stable", self._ALL)
        self._publish("v3.3.10", "stable", self._ALL)
        docs = self.pkg_repo / "docs"

        pkgs = gl.collect_packages(str(docs), pfb_pkg.read_compact_manifest)
        links = re.findall(r'href="\./([^"]+\.pkg)"', gl._packages_html(pkgs, None))

        self.assertEqual(
            sorted(links),
            sorted(
                f"{channel}/ce-2.8/pfSense-pkg-pfBlockerNG-3.3.10.pkg"
                for channel in self._CHANNELS
            ),
        )
        for link in links:
            self.assertTrue((docs / link).is_file(), link)

    def _assert_carries_dependency(self, channel: str) -> None:
        """The dependency the build declares is on disk and in both descriptors."""
        catalogue_dir = self._catalogue(channel)
        self.assertTrue((catalogue_dir / _CHARSET_PKG).is_file(), channel)
        self.assertIn(_CHARSET_NAME, _packagesite_names(catalogue_dir), channel)
        self.assertIn(
            _CHARSET_NAME, {str(row["name"]) for row in _data_rows(catalogue_dir)}, channel
        )

    def test_older_build_lifting_a_lagging_edge_brings_the_dependency_along(
        self,
    ) -> None:
        """Given stable 3.2.10 went to stable+testing with its dependency (edge has none),
        When the older testing build 3.2.9.b1 is published to testing+edge,
        Then edge lists stable's 3.2.10 AND the dependency that build declares, on disk and
        in both descriptors, byte for byte as stable holds it; and the report names both
        skipped destinations while only edge is updated."""
        self._publish(
            "v3.2.10",
            "stable",
            '["stable","testing"]',
            rows=(ROW_CE,),
            include_dependency=True,
        )

        report = self._publish(
            "v3.2.9.b1",
            "testing",
            '["testing","edge"]',
            rows=(ROW_CE,),
            include_dependency=True,
        )

        for channel in self._CHANNELS[1:]:
            self._assert_lists_only(channel, "3.2.10")
            self._assert_carries_dependency(channel)
        self.assertEqual(
            (self._catalogue("edge") / _CHARSET_PKG).read_bytes(),
            (self._catalogue("stable") / _CHARSET_PKG).read_bytes(),
        )
        self.assertEqual(report.touched, (("edge", "ce-2.8"),))
        self.assertEqual(
            report.skipped,
            (
                ("testing", "ce-2.8", "3.2.9.b1", "3.2.10"),
                ("edge", "ce-2.8", "3.2.9.b1", "3.2.10"),
            ),
        )
        self.assertEqual(
            [line for line in report.describe() if line.startswith("updated ")],
            ["updated edge/ce-2.8"],
        )

    def test_lifting_a_newer_testing_build_onto_a_new_edge_brings_the_dependency_along(
        self,
    ) -> None:
        """Given testing serves 3.3.12.a1 with its dependency and edge does not exist,
        When the older prerelease 3.3.10.a1 is published to testing+edge,
        Then edge lists 3.3.12.a1 AND the dependency that build declares."""
        self._publish(
            "v3.3.12.a1",
            "testing",
            '["testing"]',
            rows=(ROW_CE,),
            include_dependency=True,
        )

        self._publish(
            "v3.3.10.a1",
            "testing",
            '["testing","edge"]',
            rows=(ROW_CE,),
            include_dependency=True,
        )

        for channel in ("testing", "edge"):
            self._assert_lists_only(channel, "3.3.12.a1")
            self._assert_carries_dependency(channel)

    def test_skipped_stale_publish_is_reported_and_is_not_a_noop(self) -> None:
        """Given every channel lists 3.3.10,
        When the older release 3.3.9 is published to all three,
        Then the tree is unchanged and the report names each skipped destination with the
        newer version that won, instead of claiming every destination already matches."""
        self._publish("v3.3.10", "stable", self._ALL)
        before = _tree_snapshot(self.pkg_repo)

        report = self._publish("v3.3.9", "stable", self._ALL)

        self.assertEqual(_tree_snapshot(self.pkg_repo), before)
        self.assertEqual(report.touched, ())
        self.assertEqual(
            report.skipped,
            tuple((channel, "ce-2.8", "3.3.9", "3.3.10") for channel in self._CHANNELS),
        )
        self.assertEqual(
            report.describe(),
            [
                f"skipped {channel}/ce-2.8: 3.3.9 is older than 3.3.10"
                for channel in self._CHANNELS
            ],
        )

    def test_stale_catalogue_holding_an_older_version_is_pruned_and_rewritten(
        self,
    ) -> None:
        """Given edge lists 3.4.0.a1 and 3.3.9 in a complete catalogue,
        When the older testing build 3.3.11.a1 is published to testing+edge,
        Then edge is rewritten to list 3.4.0.a1 only, and testing lists 3.3.11.a1."""
        self._publish("v3.4.0.a1", "edge", '["edge"]')
        self._seed("edge", "v3.3.9", "stable")
        ca.regenerate_catalogue(self.pkg_repo / "docs", "edge", "ce-2.8")
        self.assertEqual(self._listed("edge")["packagesite"], ["3.3.9", "3.4.0.a1"])

        report = self._publish("v3.3.11.a1", "testing", '["testing","edge"]')

        self.assertEqual(
            set(report.touched), {("testing", "ce-2.8"), ("edge", "ce-2.8")}
        )
        self._assert_lists_only("edge", "3.4.0.a1")
        self._assert_lists_only("testing", "3.3.11.a1")

    def test_stable_build_prunes_a_stale_version_from_a_newer_family_edge(
        self,
    ) -> None:
        """Given stable and testing list 3.3.10, and edge lists 4.0.0.a1 (with its
        dependency) next to a leftover 3.3.10,
        When stable 3.3.11 is published to stable+testing+edge,
        Then edge is rewritten to list 4.0.0.a1 only, keeps the 4.0.0.a1 build and
        its dependency byte for byte,
        and stable and testing list 3.3.11."""
        self._publish("v3.3.10", "stable", self._ALL)
        self._publish(
            "v4.0.0.a1", "edge", '["edge"]', rows=(ROW_CE,), include_dependency=True
        )
        kept = {
            name: (self._catalogue("edge") / name).read_bytes()
            for name in ("pfSense-pkg-pfBlockerNG-4.0.0.a1.pkg", _CHARSET_PKG)
        }
        self._seed("edge", "v3.3.10", "stable")
        ca.regenerate_catalogue(self.pkg_repo / "docs", "edge", "ce-2.8")
        self.assertEqual(self._listed("edge")["packagesite"], ["3.3.10", "4.0.0.a1"])

        report = self._publish("v3.3.11", "stable", self._ALL)

        self.assertEqual(
            set(report.touched), {(channel, "ce-2.8") for channel in self._CHANNELS}
        )
        self.assertEqual(report.skipped, (("edge", "ce-2.8", "3.3.11", "4.0.0.a1"),))
        self._assert_lists_only("edge", "4.0.0.a1")
        self._assert_carries_dependency("edge")
        for name, data in kept.items():
            self.assertEqual((self._catalogue("edge") / name).read_bytes(), data, name)
        self._assert_lists_only("stable", "3.3.11")
        self._assert_lists_only("testing", "3.3.11")


# --------------------------------------------------------------------------- #
# publish() must actually WIRE catalogue_assembly.verify_multi_destination_
# identity, not merely have access to a function that works in isolation
# (test_catalogue_assembly.py's own job, unaffected by whether anything here
# still calls it).
# --------------------------------------------------------------------------- #


class IdentityPostConditionTests(_TempDirTestCase):
    def test_multi_destination_divergence_aborts_publish(self) -> None:
        """Patches regenerate_catalogue to, after doing its real work, overwrite
        ONE of two fanned-out destinations (same canonical_name, same path shape)
        with a structurally valid but DIFFERENT record — same name/version, a
        different source_sha — simulating a genuine divergence the identity check
        exists to catch. run() must abort with the exact
        CatalogueAssemblyError the identity check itself raises."""
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir,
            channel="testing",
            rows=(ROW_CE,),
            source_tag="v4.0.1.b1",
            include_dependency=False,
        )
        divergent_dir = self.tmp / "divergent"
        divergent_dir.mkdir()
        divergent_record = _record(
            channel="testing", row=ROW_CE, source_tag="v4.0.1.b1", source_sha="b" * 40
        )
        divergent_path, _digest = _wrap_canonical_pkg(
            divergent_dir, divergent_record, local_name="divergent.pkg"
        )
        divergent_bytes = divergent_path.read_bytes()

        real_regenerate = pr.ca.regenerate_catalogue

        def corrupting_regenerate(
            site_root: str | Path,
            channel: str,
            varver: str,
            *,
            sign_key: Path | None = None,
        ) -> None:
            real_regenerate(site_root, channel, varver)
            if channel == "edge":
                target = (
                    Path(site_root)
                    / channel
                    / varver
                    / "pfSense-pkg-pfBlockerNG-4.0.1.b1.pkg"
                )
                target.write_bytes(divergent_bytes)

        with (
            mock.patch.object(
                pr.ca, "regenerate_catalogue", side_effect=corrupting_regenerate
            ),
            self.assertRaises(pr.ca.CatalogueAssemblyError) as ctx,
        ):
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets_dir,
                rows=(ROW_CE,),
                channel="testing",
                destinations='["testing","edge"]',
                tag="v4.0.1.b1",
            )
        self.assertIn("multi-destination identity violation", str(ctx.exception))


# --------------------------------------------------------------------------- #
# --sign-key threading (issue #2675 step 1): run()/main() must reach
# catalogue_assembly.regenerate_catalogue with the caller's key, or with none at
# all when omitted. The signed wire format itself is test_catalogue_assembly.py's
# and test_catalogue_engine.py's own coverage — never re-derived here.
# --------------------------------------------------------------------------- #


class SignKeyThreadingTests(_TempDirTestCase):
    def _capture_sign_key(self) -> tuple[mock._patch, list[Path | None]]:
        seen: list[Path | None] = []
        real_regenerate = pr.ca.regenerate_catalogue

        def capturing_regenerate(
            site_root: str | Path,
            channel: str,
            varver: str,
            *,
            sign_key: Path | None = None,
        ) -> None:
            seen.append(sign_key)
            real_regenerate(site_root, channel, varver)

        return mock.patch.object(
            pr.ca, "regenerate_catalogue", side_effect=capturing_regenerate
        ), seen

    def test_main_sign_key_flag_reaches_regenerate_catalogue(self) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir,
            rows=(ROW_CE_NO_EXTRA,),
            source_tag="v4.0.0.b1",
            include_dependency=False,
        )
        handoff = _write_handoff(
            assets_dir / "pfblockerng-release-handoff.json",
            rows=(ROW_CE_NO_EXTRA,),
            tag="v4.0.0.b1",
        )
        # A REAL key: publish() derives its public half up front, so a placeholder
        # would abort the run before the threading this test is about.
        key = tbrp._gen_key(self.tmp / "repo.key")
        argv = [
            "--source-repository",
            _REPO,
            "--release-id",
            "1",
            "--release-tag",
            "v4.0.0.b1",
            "--destinations",
            '["edge"]',
            "--source-run-id",
            "10:1",
            "--assets-dir",
            str(assets_dir),
            "--pkg-repo",
            str(self.pkg_repo),
            "--source-sha",
            "a" * 40,
            "--handoff",
            str(handoff),
            "--sign-key",
            str(key),
        ]
        patcher, seen = self._capture_sign_key()
        with patcher:
            code = pr.main(argv)
        self.assertEqual(code, 0)
        self.assertEqual(seen, [key])

    def test_main_without_sign_key_flag_passes_none(self) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir,
            rows=(ROW_CE_NO_EXTRA,),
            source_tag="v4.0.0.b1",
            include_dependency=False,
        )
        handoff = _write_handoff(
            assets_dir / "pfblockerng-release-handoff.json",
            rows=(ROW_CE_NO_EXTRA,),
            tag="v4.0.0.b1",
        )
        argv = [
            "--source-repository",
            _REPO,
            "--release-id",
            "1",
            "--release-tag",
            "v4.0.0.b1",
            "--destinations",
            '["edge"]',
            "--source-run-id",
            "10:1",
            "--assets-dir",
            str(assets_dir),
            "--pkg-repo",
            str(self.pkg_repo),
            "--source-sha",
            "a" * 40,
            "--handoff",
            str(handoff),
        ]
        patcher, seen = self._capture_sign_key()
        with patcher:
            code = pr.main(argv)
        self.assertEqual(code, 0)
        self.assertEqual(seen, [None])


# --------------------------------------------------------------------------- #
# main() — CLI wrapper: argv wiring, exit codes, stdout/stderr shape.
# --------------------------------------------------------------------------- #


class MainCliTests(_TempDirTestCase):
    def test_main_success_prints_touched_and_returns_zero(self) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir,
            rows=(ROW_CE_NO_EXTRA,),
            source_tag="v4.0.0.b1",
            include_dependency=False,
        )
        handoff = _write_handoff(
            assets_dir / "pfblockerng-release-handoff.json",
            rows=(ROW_CE_NO_EXTRA,),
            tag="v4.0.0.b1",
        )
        argv = [
            "--source-repository",
            _REPO,
            "--release-id",
            "1",
            "--release-tag",
            "v4.0.0.b1",
            "--destinations",
            '["edge"]',
            "--source-run-id",
            "10:1",
            "--assets-dir",
            str(assets_dir),
            "--pkg-repo",
            str(self.pkg_repo),
            "--source-sha",
            "a" * 40,
            "--handoff",
            str(handoff),
        ]
        with (
            mock.patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            code = pr.main(argv)
        self.assertEqual(code, 0)
        self.assertIn("updated edge/ce-2.8", out.getvalue())

    def test_main_failure_prints_error_and_returns_one(self) -> None:
        assets_dir = self.new_assets_dir()
        assets_dir.mkdir()
        handoff = _write_handoff(
            assets_dir / "pfblockerng-release-handoff.json",
            rows=(ROW_CE,),
            tag="v4.0.0.b1",
        )
        argv = [
            "--source-repository",
            _REPO,
            "--release-id",
            "1",
            "--release-tag",
            "v4.0.0.b1",
            "--destinations",
            '["edge"]',
            "--source-run-id",
            "10:1",
            "--assets-dir",
            str(assets_dir),
            "--pkg-repo",
            str(self.pkg_repo),
            "--source-sha",
            "a" * 40,
            "--handoff",
            str(handoff),
        ]
        with (
            mock.patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            code = pr.main(argv)
        self.assertEqual(code, 1)
        self.assertIn("::error::", err.getvalue())


# --------------------------------------------------------------------------- #
# pfBlockerNG/pfBlockerNG#3816 — notes.json: the Release body's top-level bullets,
# written next to packagesite.pkg after each touched catalogue is rebuilt.
# --------------------------------------------------------------------------- #

_RELEASE_BODY = "\r\n".join(
    [
        "## Bug Fixes",
        "",
        "- Fix one",
        "- Fix two with `code`",
        "  - nested detail",
        "",
        "## Features",
        "",
        "* Feature three",
        "- Feature four",
        "- Feature five",
        "- Feature six",
        "- Feature seven",
        "",
        "**Full changelog:** [`v3.3.13` \u2192 `v3.3.14`](https://x/compare)",
    ]
)
_RELEASE_NOTES = (
    b'{"items":["Fix one","Fix two with code","Feature three","Feature four",'
    b'"Feature five"],"link":{"kind":"release","tag":"v3.3.14"},"schema":1,'
    b'"total":7,"version":"3.3.14"}\n'
)


class UpdateNotesPublishTests(_TempDirTestCase):
    TAG = "v3.3.14"

    def _write_notes(self, body: str) -> Path:
        path = self.tmp / f"release-notes-{next(self._assets_counter)}.md"
        path.write_bytes(body.encode("utf-8"))
        return path

    def _publish(
        self,
        notes_file: Path | None,
        *,
        tag: str = TAG,
        channel: str = "stable",
        destinations: str = '["stable","testing"]',
        sign_key: Path | None = None,
    ) -> pr.PublishReport:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir,
            channel=channel,
            rows=(ROW_CE_NO_EXTRA,),
            source_tag=tag,
            include_dependency=False,
        )
        return _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=(ROW_CE_NO_EXTRA,),
            channel=channel,
            destinations=destinations,
            tag=tag,
            notes_file=notes_file,
            sign_key=sign_key,
        )

    def _catalogue(self, channel: str) -> Path:
        return self.pkg_repo / "docs" / channel / "ce-2.8"

    def _listed_versions(self, channel: str) -> list[str]:
        return sorted(
            str(row["version"])
            for row in _packagesite_rows(self._catalogue(channel))
            if row["name"] == pfb_pkg.CANONICAL_EMITTED_IDENTITY
        )

    def test_every_touched_target_gets_release_notes_matching_its_version(
        self,
    ) -> None:
        report = self._publish(self._write_notes(_RELEASE_BODY))

        self.assertEqual(
            set(report.touched), {("stable", "ce-2.8"), ("testing", "ce-2.8")}
        )
        for channel in ("stable", "testing"):
            self.assertEqual(self._listed_versions(channel), ["3.3.14"], channel)
            self.assertEqual(
                (self._catalogue(channel) / "notes.json").read_bytes(),
                _RELEASE_NOTES,
                channel,
            )

    def test_identical_republish_is_noop_and_keeps_notes_byte_identical(self) -> None:
        notes = self._write_notes(_RELEASE_BODY)
        self._publish(notes)
        before = {
            c: (
                (self._catalogue(c) / "notes.json").read_bytes(),
                (self._catalogue(c) / "notes.json").stat().st_mtime_ns,
            )
            for c in ("stable", "testing")
        }

        report = self._publish(notes)

        self.assertTrue(report.noop)
        for channel in ("stable", "testing"):
            notes_path = self._catalogue(channel) / "notes.json"
            self.assertEqual(
                (notes_path.read_bytes(), notes_path.stat().st_mtime_ns),
                before[channel],
                channel,
            )

    def test_resigned_republish_without_a_notes_file_keeps_the_notes_in_place(
        self,
    ) -> None:
        self._publish(self._write_notes(_RELEASE_BODY))
        key = tbrp._gen_key(self.tmp / "repo.key")

        # First signing rebuilds both catalogues; this run carries no release body.
        report = self._publish(None, sign_key=key)

        self.assertEqual(
            set(report.touched), {("stable", "ce-2.8"), ("testing", "ce-2.8")}
        )
        for channel in ("stable", "testing"):
            self.assertEqual(
                (self._catalogue(channel) / "notes.json").read_bytes(),
                _RELEASE_NOTES,
                channel,
            )

    def test_notes_file_with_invalid_utf8_still_publishes_from_the_decodable_text(
        self,
    ) -> None:
        raw = b"- Good one\n- Bad \xff\xfe byte\n- \xff\xfe\n- Third\n"
        notes_file = self.tmp / "invalid-utf8.md"
        notes_file.write_bytes(raw)

        report = self._publish(notes_file)

        self.assertEqual(
            set(report.touched), {("stable", "ce-2.8"), ("testing", "ce-2.8")}
        )
        for channel in ("stable", "testing"):
            self.assertEqual(self._listed_versions(channel), ["3.3.14"], channel)
            # undecodable bytes drop out of an item; an item with nothing else is dropped
            self.assertEqual(
                (self._catalogue(channel) / "notes.json").read_bytes(),
                b'{"items":["Good one","Bad byte","Third"],'
                b'"link":{"kind":"release","tag":"v3.3.14"},"schema":1,'
                b'"total":3,"version":"3.3.14"}\n',
                channel,
            )

    def test_missing_unreadable_or_bulletless_notes_publish_without_notes_json(
        self,
    ) -> None:
        cases = {
            "no notes file": None,
            "file does not exist": self.tmp / "absent.md",
            "unreadable (a directory)": self.tmp,
            "empty body": self._write_notes(""),
            "headings and prose only": self._write_notes(
                "## Bug Fixes\n\nJust a paragraph.\n\n**Full changelog:** x\n"
            ),
            "only blank and nested bullets": self._write_notes(
                "- \n-   \n  - nested only\n"
            ),
        }
        for label, notes_file in cases.items():
            with self.subTest(label):
                self.pkg_repo = self.tmp / f"repo-{label.replace(' ', '-')}"

                report = self._publish(notes_file)

                self.assertEqual(
                    set(report.touched),
                    {("stable", "ce-2.8"), ("testing", "ce-2.8")},
                )
                for channel in ("stable", "testing"):
                    self.assertEqual(
                        self._listed_versions(channel), ["3.3.14"], channel
                    )
                    self.assertFalse(
                        (self._catalogue(channel) / "notes.json").exists(),
                        f"{label}/{channel}",
                    )

    def test_target_backfilled_with_a_newer_slower_channel_build_gets_no_notes(
        self,
    ) -> None:
        # stable already carries 3.4.0, newer than the testing build being published:
        # testing/ce-2.8 ends up listing the backfilled 3.4.0, which these notes
        # (written for 3.3.15.a1) do not describe — and a leftover notes.json from an
        # earlier testing build must not outlive the rebuild either.
        stable_dir = self._catalogue("stable")
        stable_dir.mkdir(parents=True)
        newer = _record(channel="stable", row=ROW_CE_NO_EXTRA, source_tag="v3.4.0")
        name = f"{pfb_pkg.CANONICAL_EMITTED_IDENTITY}-{newer['canonical_package_version']}.pkg"
        scratch = self.tmp / "seed-scratch"
        scratch.mkdir()
        seeded, _digest = _wrap_canonical_pkg(scratch, newer, local_name=name)
        (stable_dir / name).write_bytes(seeded.read_bytes())
        testing_dir = self._catalogue("testing")
        testing_dir.mkdir(parents=True)
        (testing_dir / "notes.json").write_bytes(b'{"stale":true}\n')

        report = self._publish(
            self._write_notes(_RELEASE_BODY),
            tag="v3.3.15.a1",
            channel="testing",
            destinations='["testing"]',
        )

        self.assertEqual(report.touched, (("testing", "ce-2.8"),))
        self.assertEqual(self._listed_versions("testing"), ["3.4.0"])
        self.assertFalse((testing_dir / "notes.json").exists())

    def test_main_forwards_notes_file_to_the_publication(self) -> None:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir,
            channel="stable",
            rows=(ROW_CE_NO_EXTRA,),
            source_tag=self.TAG,
            include_dependency=False,
        )
        handoff = _write_handoff(
            assets_dir / "pfblockerng-release-handoff.json",
            rows=(ROW_CE_NO_EXTRA,),
            tag=self.TAG,
        )
        argv = [
            "--source-repository",
            _REPO,
            "--release-id",
            "1",
            "--release-tag",
            self.TAG,
            "--destinations",
            '["stable","testing"]',
            "--source-run-id",
            "10:1",
            "--assets-dir",
            str(assets_dir),
            "--pkg-repo",
            str(self.pkg_repo),
            "--source-sha",
            "a" * 40,
            "--handoff",
            str(handoff),
            "--notes-file",
            str(self._write_notes(_RELEASE_BODY)),
        ]
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            code = pr.main(argv)

        self.assertEqual(code, 0)
        self.assertIn("updated stable/ce-2.8", out.getvalue())
        self.assertIn("updated testing/ce-2.8", out.getvalue())
        for channel in ("stable", "testing"):
            self.assertEqual(
                (self._catalogue(channel) / "notes.json").read_bytes(),
                _RELEASE_NOTES,
                channel,
            )



def _packagesite_names(catalogue_dir: Path) -> set[str]:
    """Manifest `name` of every member in the dest's packagesite.pkg."""
    catalog = catalogue_dir / "packagesite.pkg"
    data = pfb_pkg.zstd_decompress(catalog.read_bytes())
    with tarfile.open(fileobj=io.BytesIO(data)) as tf:
        member = tf.extractfile("packagesite.yaml")
        assert member is not None
        raw = member.read().decode()
    return {json.loads(line)["name"] for line in raw.splitlines() if line}


_CHARSET_PKG = "py311-charset-normalizer-3.4.0.pkg"
_CHARSET_NAME = "py311-charset-normalizer"


class ExtraPkgsEvictionTests(_TempDirTestCase):
    """issue #2402: undeclared dest leftovers are unlinked before regenerate."""

    def _plant_charset(self, dest_dir: Path, *, major: str) -> None:
        dest_dir.mkdir(parents=True, exist_ok=True)
        _wrap_dependency_pkg(
            dest_dir,
            name=_CHARSET_NAME,
            version="3.4.0",
            abi=f"FreeBSD:{major}:*",
            local_name=_CHARSET_PKG,
        )

    def test_stale_plus_extra_evicted_on_new_canonical(self) -> None:
        assets_1 = self.new_assets_dir()
        _populate_assets_dir(
            assets_1,
            rows=(ROW_PLUS_03,),
            source_tag="v4.0.0.b1",
            include_dependency=False,
        )
        _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_1,
            rows=(ROW_PLUS_03,),
            tag="v4.0.0.b1",
        )
        dest = self.pkg_repo / "docs" / "edge" / "plus-26.03"
        self._plant_charset(dest, major="16")
        self.assertTrue((dest / _CHARSET_PKG).is_file())

        assets_2 = self.new_assets_dir()
        _populate_assets_dir(
            assets_2,
            rows=(ROW_PLUS_03,),
            source_tag="v4.0.0.b2",
            include_dependency=False,
        )
        report = _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_2,
            rows=(ROW_PLUS_03,),
            tag="v4.0.0.b2",
        )
        self.assertFalse(report.noop)
        self.assertFalse((dest / _CHARSET_PKG).exists())
        self.assertTrue((dest / "pfSense-pkg-pfBlockerNG-4.0.0.b2.pkg").is_file())
        self.assertNotIn(_CHARSET_NAME, _packagesite_names(dest))

    def test_stale_plus_extra_evicted_on_exact_republish(self) -> None:
        assets = self.new_assets_dir()
        _populate_assets_dir(
            assets,
            rows=(ROW_PLUS_03,),
            source_tag="v4.0.0.b1",
            include_dependency=False,
        )
        first = _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets,
            rows=(ROW_PLUS_03,),
            tag="v4.0.0.b1",
        )
        self.assertFalse(first.noop)
        dest = self.pkg_repo / "docs" / "edge" / "plus-26.03"
        self._plant_charset(dest, major="16")

        second_assets = self.new_assets_dir()
        _populate_assets_dir(
            second_assets,
            rows=(ROW_PLUS_03,),
            source_tag="v4.0.0.b1",
            include_dependency=False,
        )
        second = _run(
            pkg_repo=self.pkg_repo,
            assets_dir=second_assets,
            rows=(ROW_PLUS_03,),
            tag="v4.0.0.b1",
        )
        self.assertFalse(second.noop)
        self.assertFalse((dest / _CHARSET_PKG).exists())
        self.assertNotIn(_CHARSET_NAME, _packagesite_names(dest))

    def test_declared_ce_extra_kept_on_new_canonical(self) -> None:
        assets_1 = self.new_assets_dir()
        _populate_assets_dir(assets_1, rows=(ROW_CE,), source_tag="v4.0.0.b1")
        _run(
            pkg_repo=self.pkg_repo, assets_dir=assets_1, rows=(ROW_CE,), tag="v4.0.0.b1"
        )
        dest = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        self.assertTrue((dest / _CHARSET_PKG).is_file())

        assets_2 = self.new_assets_dir()
        _populate_assets_dir(
            assets_2, rows=(ROW_CE,), source_tag="v4.0.0.b2"
        )
        _run(
            pkg_repo=self.pkg_repo, assets_dir=assets_2, rows=(ROW_CE,), tag="v4.0.0.b2"
        )
        self.assertTrue((dest / _CHARSET_PKG).is_file())
        self.assertIn(_CHARSET_NAME, _packagesite_names(dest))

    def test_undeclared_ce_extra_evicted_when_row_drops_extra_pkgs(self) -> None:
        assets_1 = self.new_assets_dir()
        _populate_assets_dir(assets_1, rows=(ROW_CE,), source_tag="v4.0.0.b1")
        _run(
            pkg_repo=self.pkg_repo, assets_dir=assets_1, rows=(ROW_CE,), tag="v4.0.0.b1"
        )
        dest = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        self.assertTrue((dest / _CHARSET_PKG).is_file())

        assets_2 = self.new_assets_dir()
        _populate_assets_dir(
            assets_2,
            rows=(ROW_CE_NO_EXTRA,),
            source_tag="v4.0.0.b2",
            include_dependency=False,
        )
        _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_2,
            rows=(ROW_CE_NO_EXTRA,),
            tag="v4.0.0.b2",
        )
        self.assertFalse((dest / _CHARSET_PKG).exists())
        self.assertNotIn(_CHARSET_NAME, _packagesite_names(dest))

    def test_untargeted_dest_extra_left_in_place(self) -> None:
        assets = self.new_assets_dir()
        _populate_assets_dir(
            assets,
            rows=(ROW_PLUS_03,),
            source_tag="v4.0.0.b1",
            include_dependency=False,
        )
        _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets,
            rows=(ROW_PLUS_03,),
            tag="v4.0.0.b1",
        )
        other = self.pkg_repo / "docs" / "testing" / "plus-26.03"
        self._plant_charset(other, major="16")
        second_assets = self.new_assets_dir()
        _populate_assets_dir(
            second_assets,
            rows=(ROW_PLUS_03,),
            source_tag="v4.0.0.b2",
            include_dependency=False,
        )
        _run(
            pkg_repo=self.pkg_repo,
            assets_dir=second_assets,
            rows=(ROW_PLUS_03,),
            tag="v4.0.0.b2",
        )
        self.assertTrue((other / _CHARSET_PKG).is_file())


class SameMajorDestScopeTests(_TempDirTestCase):
    """issue #2403: same-major CE extra must not land on Plus extra_pkgs=[]."""

    def test_same_major_dep_not_published_to_row_with_empty_extra_pkgs(self) -> None:
        rows = (ROW_CE, ROW_PLUS_SAME_MAJOR)
        assets = self.new_assets_dir()
        _populate_assets_dir(assets, channel="stable", rows=rows, source_tag="v4.0.0")
        captured: dict[str, set[str]] = {}
        orig = pr._drop_assets

        def _spy(dest_dir: Path, asset_map: dict) -> bool:
            captured[f"{dest_dir.parent.name}/{dest_dir.name}"] = set(asset_map)
            return orig(dest_dir, asset_map)

        with mock.patch.object(pr, "_drop_assets", side_effect=_spy):
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets,
                rows=rows,
                channel="stable",
                tag="v4.0.0",
                destinations='["stable", "testing", "edge"]',
            )

        extra = _CHARSET_PKG
        for channel in ("stable", "testing", "edge"):
            self.assertIn(extra, captured[f"{channel}/ce-2.8"], channel)
            self.assertNotIn(extra, captured[f"{channel}/plus-26.03"], channel)
            ce_dir = self.pkg_repo / "docs" / channel / "ce-2.8"
            plus_dir = self.pkg_repo / "docs" / channel / "plus-26.03"
            self.assertTrue((ce_dir / extra).is_file(), channel)
            self.assertFalse((plus_dir / extra).exists(), channel)
            self.assertIn(_CHARSET_NAME, _packagesite_names(ce_dir))
            self.assertNotIn(_CHARSET_NAME, _packagesite_names(plus_dir))

    def test_undeclared_twin_dep_against_empty_plus_extra_pkgs_rejected(self) -> None:
        """No import-time mutation: Plus extra_pkgs=[] does not accept py311-twin."""
        assets = self.new_assets_dir()
        digests = _populate_assets_dir(
            assets,
            rows=(ROW_PLUS_03, ROW_PLUS_07),
            source_tag="v4.0.0.b1",
            include_dependency=False,
        )
        for row in (ROW_PLUS_03, ROW_PLUS_07):
            declared = _dependency_declared_name(
                name="py311-twin", version="1.0.0", row=row
            )
            _path, digest = _wrap_dependency_pkg(
                assets,
                name="py311-twin",
                version="1.0.0",
                abi="FreeBSD:16:*",
                local_name=declared,
            )
            digests[declared] = digest
        (assets / pr._DIGESTS_FILENAME).write_text(
            json.dumps(digests), encoding="utf-8"
        )
        with self.assertRaises(pr.PublishReleaseError) as ctx:
            _run(
                pkg_repo=self.pkg_repo,
                assets_dir=assets,
                rows=(ROW_PLUS_03, ROW_PLUS_07),
                tag="v4.0.0.b1",
            )
        self.assertIn("matches no varver targeted", str(ctx.exception))
        for varver in ("plus-26.03", "plus-26.07"):
            self.assertFalse(
                (self.pkg_repo / "docs/edge" / varver / "py311-twin-1.0.0.pkg").exists()
            )


class ResignUnsignedCatalogueTests(_TempDirTestCase):
    """A republish must re-sign a catalogue whose signature does not match the key.

    `publish()` regenerates a destination only when something about it changed, and
    an unchanged package set changes nothing — so without a signature-state test in
    that decision, every catalogue published before signing existed would stay
    unsigned for ever, and a box that upgrades onto such a varver would meet an
    unsigned catalogue with a signature-requiring conf (issue #2675).
    """

    def _publish(self, key: Path | None = None) -> pr.PublishReport:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir, rows=(ROW_CE,), source_tag="v4.0.0.b1", include_dependency=False
        )
        return _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=(ROW_CE,),
            tag="v4.0.0.b1",
            sign_key=key,
        )

    def test_republish_with_a_key_signs_a_catalogue_that_has_no_signature(self) -> None:
        self.assertEqual(self._publish().touched, (("edge", "ce-2.8"),))
        catalogue_dir = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        self.assertEqual(tbrp._sig_members(catalogue_dir / "packagesite.pkg"), {})

        key = tbrp._gen_key(self.tmp / "repo.key")
        self.assertEqual(self._publish(key).touched, (("edge", "ce-2.8"),))
        self.assertEqual(
            sorted(tbrp._sig_members(catalogue_dir / "packagesite.pkg")),
            ["packagesite.yaml.pub", "packagesite.yaml.sig"],
        )
        self.assertEqual(
            sorted(tbrp._sig_members(catalogue_dir / "data.pkg")),
            ["data.pub", "data.sig"],
        )

    def test_republish_with_the_same_key_is_a_noop(self) -> None:
        key = tbrp._gen_key(self.tmp / "repo.key")
        self.assertEqual(self._publish(key).touched, (("edge", "ce-2.8"),))
        self.assertEqual(self._publish(key).touched, ())

    def test_republish_repairs_a_corrupt_catalogue_signature(self) -> None:
        key = tbrp._gen_key(self.tmp / "repo.key")
        self.assertEqual(self._publish(key).touched, (("edge", "ce-2.8"),))
        site_root = self.pkg_repo / "docs"
        catalogue_dir = site_root / "edge" / "ce-2.8"
        archive = catalogue_dir / "packagesite.pkg"
        signature_members = tbrp._sig_members(archive)
        _write_catalogue_archive(
            archive,
            "packagesite.yaml",
            _read_catalogue_member(archive, "packagesite.yaml"),
            extra_members=(
                (
                    "packagesite.yaml.sig",
                    catalogue_engine.PKGSIGN_ECDSA_HEAD + b"corrupt",
                ),
                ("packagesite.yaml.pub", signature_members["packagesite.yaml.pub"]),
            ),
        )

        self.assertEqual(self._publish(key).touched, (("edge", "ce-2.8"),))
        self.assertTrue(
            pr._catalogue_descriptor_complete(catalogue_dir, root=site_root)
        )

    def _publish_two_destinations(self, key: Path) -> pr.PublishReport:
        assets_dir = self.new_assets_dir()
        _populate_assets_dir(
            assets_dir,
            channel="testing",
            rows=(ROW_CE,),
            source_tag="v4.0.1.b1",
            include_dependency=False,
        )
        return _run(
            pkg_repo=self.pkg_repo,
            assets_dir=assets_dir,
            rows=(ROW_CE,),
            channel="testing",
            destinations='["testing","edge"]',
            tag="v4.0.1.b1",
            sign_key=key,
        )

    def test_the_signing_keys_public_half_is_derived_once_per_publish(self) -> None:
        """`signing_public_der` runs two openssl subprocesses and raises on a key pkg
        cannot verify, so deriving it inside the per-destination loop pays that per
        destination and makes a bad key fail at whichever destination sort order reaches
        first — after earlier destinations have already been healed and rewritten."""
        key = tbrp._gen_key(self.tmp / "repo.key")
        self.assertEqual(
            set(self._publish_two_destinations(key).touched),
            {("testing", "ce-2.8"), ("edge", "ce-2.8")},
        )

        brp = catalogue_engine
        calls: list[Path] = []
        real_der = brp.signing_public_der

        def counting_der(path: Path) -> bytes:
            calls.append(path)
            return real_der(path)

        # Nothing moved, so both destinations reach the signature gate — the only
        # place the public half is needed, and where the per-destination form
        # derived it twice.
        with mock.patch.object(brp, "signing_public_der", side_effect=counting_der):
            self.assertEqual(self._publish_two_destinations(key).touched, ())
        self.assertEqual(calls, [key])

    def test_republish_after_key_rotation_resigns_with_the_new_key(self) -> None:
        catalogue_dir = self.pkg_repo / "docs" / "edge" / "ce-2.8"
        self._publish(tbrp._gen_key(self.tmp / "old.key"))
        first_pub = tbrp._sig_members(catalogue_dir / "packagesite.pkg")[
            "packagesite.yaml.pub"
        ]

        self.assertEqual(
            self._publish(tbrp._gen_key(self.tmp / "new.key")).touched,
            (("edge", "ce-2.8"),),
        )
        second_pub = tbrp._sig_members(catalogue_dir / "packagesite.pkg")[
            "packagesite.yaml.pub"
        ]
        self.assertNotEqual(first_pub, second_pub)
        for leaf in (catalogue_dir / "amd64", catalogue_dir / "aarch64"):
            self.assertEqual(
                tbrp._sig_members(leaf / "packagesite.pkg")["packagesite.yaml.pub"],
                second_pub,
                leaf.name,
            )


if __name__ == "__main__":
    unittest.main()
