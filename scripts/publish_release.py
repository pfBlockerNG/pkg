"""Tagged-release publisher — CLI entry point (issue #2146 step R2).

Wires the already-gated S1/S3 pieces into a working publisher: parse the tagged-run
intake, verify every downloaded ``.pkg`` asset (``publish_catalogues.verify_asset`` /
``verify_run``), then for each destination channel x each varver this run's canonical
assets target, drop the verified assets into ``<pkg>/docs/<channel>/<varver>/``, prune
per retention, and regenerate that catalogue (``catalogue_assembly.prune_retained`` /
``regenerate_catalogue``) — finally checking the byte/checksum/provenance identity of
any asset fanned out to more than one destination
(``catalogue_assembly.verify_multi_destination_identity``).

Never edits ``publish_catalogues.py`` / ``catalogue_assembly.py`` (both gated) — this
module only calls their public contracts. Never runs git: the caller (the release
workflow) owns staging exactly the touched directories, committing, and pushing —
this module only reports which ``(channel, varver)`` directories it touched.

Dependency identity (issue #2468): a dependency ``.pkg``'s identity is its filename
alone (``<name>-<version>.pkg``, e.g. ``py311-charset-normalizer-3.4.0.pkg``) — a
tagged Release asset's ``-<Variant>-<pfsense_version>`` suffix (``VerifiedAsset.
release_suffix``) routes it to the varver of ITS OWN suffix row (``_build_targets``:
that row must be one of this run's own canonical targets, must declare the dep's
origin in ``extra_pkgs``, and its ABI must match — never by ABI-matching every
same-major declaring row). A dependency already present at a destination is left
exactly as-is — never read, never byte-compared, never overwritten — and one missing
is copied in (``_drop_assets``). The canonical package keeps the strict rule below.
Because a dependency is place-if-missing, it never feeds the multi-destination
identity check (``_asset_map``/``publish``'s ``source_index``) — fan-out byte
identity stays a canonical-package invariant only; a dep already differing at one
destination but freshly placed at another is expected, not a divergence.

One version per catalogue (pfBlockerNG/pfBlockerNG#3390): pkg installs the first
candidate a repository lists, not the newest, so each stable/testing/edge catalogue
keeps only the newest version eligible for it (its own or a slower channel's). A
destination already holding a newer eligible build skips this run's older one, and the
report says so (``PublishReport.skipped``) rather than claiming a NOOP. A build lifted
onto a destination from a slower channel brings the dependency packages it declares. A
catalogue found holding more than one version is pruned to one even on an otherwise
unchanged republish.

No-op behaviour: a ``(channel, varver)`` target whose canonical asset is already
present, byte-identical, at the destination (dependency assets are irrelevant to this
check — see above) AND whose ``meta``/``meta.conf``/``data.pkg``/``packagesite.pkg``
descriptor content exactly describes every on-disk payload package is left untouched
entirely — no copy, no regenerate. There is no ledger; "already published"
is read straight off the files already on disk. An incomplete, unreadable, stale, or
mismatched descriptor is regenerated even when the ``.pkg`` payload is unchanged. A
CANONICAL file sharing an incoming asset's canonical name but carrying DIFFERENT
bytes is never overwritten: same name/version with different bytes, source, or
provenance raises ``DestinationConflictError`` instead.

Nightly intake is not handled here: ``run()`` accepts only ``kind == "tagged"`` intake
and fails closed otherwise.

Asset checksums: ``verify_asset`` requires an independently-sourced ``expected_sha256``
per asset (never recomputed from the same download it is meant to check). This CLI
reads that from a ``digests.json`` sidecar inside ``--assets-dir`` — ``{"<filename>":
"<sha256 hex>", ...}`` — that the caller (the release workflow) is expected to populate
from the GitHub Releases API's own per-asset ``digest`` field before downloading.

Update notes (pfBlockerNG/pfBlockerNG#3816): ``--notes-file`` names the Release body
(Markdown). Each touched catalogue that ends up serving this run's build gets a
``notes.json`` with the body's top-level bullets (``update_notes``), written AFTER the
rebuild. No file, no readable body, or no bullets writes none; a ``notes.json`` that
still describes the catalogue's newest version survives the rebuild
(``catalogue_assembly.regenerate_catalogue``), any other is dropped.

All verification code is imported from this pkg checkout.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

# Direct execution already places scripts/ on sys.path; the explicit insert also
# supports focused tests importing this module.
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import catalogue_assembly as ca
import catalogue_engine
import catalogue_sig_only as cso
import pfb_pkg
import publish_catalogues as pc
import tagged_release_handoff as trh
import update_notes

_SITE_SUBDIR = "docs"
_DIGESTS_FILENAME = "digests.json"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_PY_FLAVOR_ORIGIN = re.compile(r"^(py)(?:\d+)?-")
_DESCRIPTOR_ERRORS = (
    *cso._READ_ERRORS,
    pfb_pkg.PkgError,
    RecursionError,
    UnicodeDecodeError,
    TypeError,
)


class PublishReleaseError(Exception):
    """A digest-sidecar, target-resolution, or CLI-level failure this module itself
    detected. Local engine and catalogue errors propagate without rewrapping."""


class DestinationConflictError(PublishReleaseError):
    """An existing destination file shares its canonical name with an incoming
    asset but carries different bytes — same name/version, different source or
    provenance. A distinct subclass (rather than a generic PublishReleaseError)
    so an operator can tell "the catalogue already holds a different build of
    this exact version" apart from a digest-sidecar or target-resolution
    failure by exception type alone."""


def _load_digests(assets_dir: Path) -> dict[str, str]:
    path = assets_dir / _DIGESTS_FILENAME
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise PublishReleaseError(f"cannot read {path}: {exc}") from exc
    try:
        parsed = _strict_json(raw)
    except (UnicodeError, ValueError) as exc:
        raise PublishReleaseError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict) or not parsed:
        raise PublishReleaseError(
            f"{path} must be a non-empty JSON object of {{filename: sha256-hex}}"
        )
    for name, value in parsed.items():
        if (
            not isinstance(name, str)
            or not isinstance(value, str)
            or not _SHA256_RE.fullmatch(value)
        ):
            raise PublishReleaseError(
                f"{path}: entry {name!r} must map to 64 lowercase hex characters"
            )
    return parsed


def _discover_assets(
    assets_dir: Path, digests: Mapping[str, str]
) -> tuple[tuple[str, Path], ...]:
    found = sorted(p for p in assets_dir.glob("*.pkg") if p.is_file())
    found_names = {p.name for p in found}
    if not found_names:
        raise PublishReleaseError(f"no .pkg assets found under {assets_dir}")
    missing_digest = sorted(found_names - set(digests))
    if missing_digest:
        raise PublishReleaseError(
            f"asset(s) with no {_DIGESTS_FILENAME} entry: {missing_digest}"
        )
    missing_file = sorted(set(digests) - found_names)
    if missing_file:
        raise PublishReleaseError(
            f"{_DIGESTS_FILENAME} entries with no matching asset file: {missing_file}"
        )
    return tuple((p.name, p) for p in found)


def _verify_all_assets(
    intake: pc.Intake,
    assets: Sequence[tuple[str, Path]],
    digests: Mapping[str, str],
    work_dir: Path,
) -> list[pc.VerifiedAsset]:
    verified: list[pc.VerifiedAsset] = []
    for index, (name, path) in enumerate(assets):
        try:
            verified.append(
                pc.verify_asset(
                    path,
                    name,
                    intake=intake,
                    expected_sha256=digests[name],
                    work_dir=work_dir / f"asset-{index}",
                )
            )
        except (pc.PublishError, pfb_pkg.PkgError) as exc:
            if any(
                phrase in str(exc).lower()
                for phrase in ("release-asset suffix", "canonical identity")
            ):
                raise pc.AssetVerificationError(
                    f"{exc}; route row filename could not be resolved"
                ) from exc
            raise
    return verified


@dataclass
class _Target:
    row: Mapping[str, object]
    canonical: pc.VerifiedAsset
    dependencies: list[pc.VerifiedAsset] = field(default_factory=list)


def _origin_key(value: object) -> tuple[str, str] | None:
    """(category, unflavored last) for a port origin.

    extra_pkgs lists port origins (textproc/py-charset-normalizer). Some
    manifests and test fixtures use the flavored package origin
    (textproc/py311-charset-normalizer). Those name the same extra.
    Category is part of the identity: www/py-foo is not textproc/py-foo
    (issue #2403).
    """
    if not isinstance(value, str) or "/" not in value:
        return None
    category, last = value.rsplit("/", 1)
    if not category or not last:
        return None
    stripped = _PY_FLAVOR_ORIGIN.sub("", last, count=1)
    return (category, stripped or last)


def _row_declares_origin(row: Mapping[str, object], origin: object) -> bool:
    """True iff this ROUTE/BUILD row lists ``origin`` in extra_pkgs."""
    extras = row.get("extra_pkgs")
    if not isinstance(extras, list):
        return False
    if origin in extras:
        return True
    key = _origin_key(origin)
    if key is None:
        return False
    return any(_origin_key(extra) == key for extra in extras)


def _row_declares_dep(row: Mapping[str, object], dep: pc.VerifiedAsset) -> bool:
    """True iff this ROUTE/BUILD row lists the dependency's origin in extra_pkgs."""
    return _row_declares_origin(row, dep.manifest.get("origin"))


def _build_targets(run_result: pc.RunResult) -> dict[str, _Target]:
    brp = catalogue_engine
    targets: dict[str, _Target] = {}
    for asset in run_result.canonical_assets:
        row = pc._canonical_record(asset)["matrix_row"]
        varver = brp.catalog_name_from_version(row["pfsense_version"], row["variant"])
        if varver in targets:
            raise PublishReleaseError(
                f"two canonical assets resolve to the same varver {varver!r}: "
                f"{targets[varver].canonical.declared_name!r} and {asset.declared_name!r}"
            )
        targets[varver] = _Target(row=row, canonical=asset)

    for dep in run_result.dependency_assets:
        # issue #2468: routes to the varver of the dep's OWN suffix row only — never
        # by ABI-match against every same-major declaring row. That row must be a
        # canonical target of this run, declare the dep's origin, and match ABI.
        reject = PublishReleaseError(
            f"dependency asset {dep.declared_name!r} matches no varver targeted "
            "by this run's own canonical assets (per-suffix route/filename, "
            "ABI/arch, and origin/extra_pkgs declaration)"
        )
        if dep.release_suffix is None:
            raise reject
        variant, pfsense_version = dep.release_suffix
        varver = brp.catalog_name_from_version(pfsense_version, variant)
        target = targets.get(varver)
        if target is None:
            raise reject
        if not brp._pkg_matches_abi(
            dep.manifest, f"FreeBSD:{target.row['freebsd_major']}:*"
        ):
            raise reject
        if not _row_declares_dep(target.row, dep):
            raise reject
        target.dependencies.append(dep)

    return targets


def _asset_map(target: _Target) -> dict[str, pc.VerifiedAsset]:
    mapping: dict[str, pc.VerifiedAsset] = {
        target.canonical.canonical_name: target.canonical
    }
    for dep in target.dependencies:
        existing = mapping.get(dep.canonical_name)
        if existing is not None:
            # issue #2468: two assets resolving to one canonical name always conflict
            # — no byte-compare-then-tolerate branch; dependency identity is the
            # filename alone, and per-suffix routing should make this unreachable.
            raise DestinationConflictError(
                f"{dep.canonical_name}: two verified assets share this canonical name — "
                f"{existing.declared_name!r} (sha256={existing.sha256}) and "
                f"{dep.declared_name!r} (sha256={dep.sha256})"
            )
        mapping[dep.canonical_name] = dep
    return mapping


def _files_identical(a: Path, b: Path) -> bool:
    if a.stat().st_size != b.stat().st_size:
        return False
    return a.read_bytes() == b.read_bytes()


def _evict_undeclared_deps(dest_dir: Path, *, row: Mapping[str, object]) -> bool:
    """Unlink non-catalog, non-canonical .pkg files this dest row does not declare.

    issue #2402: prune_retained only drops superseded versions of a dependency a
    kept build declares, so a stray extra already on an undeclaring dest would
    survive attach and be re-indexed.
    Scoped to this dest directory only. A declared leftover is kept even when
    this run did not re-attach it.
    """
    if not dest_dir.is_dir():
        return False
    brp = catalogue_engine
    evicted = False
    for path in sorted(dest_dir.glob("*.pkg")):
        if not path.is_file() or path.name in brp._CATALOG_PKG_FILES:
            continue
        manifest = pfb_pkg.read_compact_manifest(path)
        if manifest.get("name") == pfb_pkg.CANONICAL_EMITTED_IDENTITY:
            continue
        if _row_declares_origin(row, manifest.get("origin")):
            continue
        path.unlink()
        evicted = True
    return evicted


def _drop_assets(dest_dir: Path, asset_map: Mapping[str, pc.VerifiedAsset]) -> bool:
    dest_dir.mkdir(parents=True, exist_ok=True)
    changed = False
    for name, asset in asset_map.items():
        dest = dest_dir / name
        src = asset.work_path
        if dest.is_symlink() or (dest.exists() and not dest.is_file()):
            raise PublishReleaseError(
                f"package destination is not a regular file: {dest}"
            )
        if dest.is_file():
            if asset.asset_class == "dependency":
                # issue #2468: a dependency .pkg's identity IS its filename — place
                # it only when missing, never byte-compare or overwrite an existing one.
                continue
            if _files_identical(dest, src):
                continue
            raise DestinationConflictError(
                f"{dest}: already publishes a different build of {name} — "
                f"existing sha256={hashlib.sha256(dest.read_bytes()).hexdigest()}, "
                f"incoming sha256={hashlib.sha256(src.read_bytes()).hexdigest()}"
            )
        shutil.copy2(src, dest)
        changed = True
    return changed


def _strict_json(raw: bytes) -> object:
    def reject_constant(value: str) -> object:
        raise ValueError(f"invalid JSON constant {value}")

    return json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=pfb_pkg._reject_duplicate_json_keys,
        parse_constant=reject_constant,
    )


def _catalogue_archive_payload(path: Path, member_name: str) -> tuple[bytes, bool]:
    with path.open("rb") as descriptor:
        if descriptor.read(4) != pfb_pkg.ZSTD_MAGIC:
            raise ValueError(f"{path.name}: catalogue archive is not zstd-framed")
    members = cso._read_members(path)
    unsigned = {member_name}
    signed = {member_name, f"{member_name}.sig", f"{member_name}.pub"}
    names = set(members)
    if names not in (unsigned, signed):
        raise ValueError(f"{path.name}: invalid catalogue archive member set")
    if any(kind != tarfile.REGTYPE for kind, _content in members.values()):
        raise ValueError(f"{path.name}: catalogue members must be regular files")
    payload = members[member_name][1]
    is_signed = names == signed
    if is_signed and not catalogue_engine.catalogue_signature_valid(
        payload,
        members[f"{member_name}.sig"][1],
        members[f"{member_name}.pub"][1],
    ):
        raise ValueError(f"{path.name}: invalid catalogue signature")
    return payload, is_signed


def _catalogue_rows(
    rows: object,
) -> dict[tuple[str, str, str], str]:
    if not isinstance(rows, list) or not rows:
        raise ValueError("catalogue packages must be a non-empty array")
    normalized: dict[tuple[str, str, str], str] = {}
    name_versions: set[tuple[str, str]] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise TypeError("catalogue package row must be an object")
        name, version, path, repopath = (
            row.get("name"),
            row.get("version"),
            row.get("path"),
            row.get("repopath"),
        )
        if any(
            not isinstance(value, str) or not value
            for value in (name, version, path, repopath)
        ):
            raise ValueError(
                "catalogue name/version/path/repopath must be non-empty strings"
            )
        name = cast(str, name)
        version = cast(str, version)
        path = cast(str, path)
        repopath = cast(str, repopath)
        if path != repopath or Path(path).name != path:
            raise ValueError(
                "catalogue path/repopath must be the same package basename"
            )
        name_version = (name, version)
        if name_version in name_versions:
            raise ValueError("duplicate catalogue name/version")
        name_versions.add(name_version)
        normalized[(name, version, repopath)] = json.dumps(
            row,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    return normalized


def _catalogue_destination_safe(dest_dir: Path, *, root: Path) -> bool:
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        return False
    try:
        relative = dest_dir.relative_to(root)
    except ValueError:
        return False
    current = root
    for segment in relative.parts:
        current /= segment
        if current.is_symlink() or (current.exists() and not current.is_dir()):
            return False
    if dest_dir.is_dir() and any(
        path.is_symlink() or not path.is_file() for path in dest_dir.glob("*.pkg")
    ):
        return False
    return dest_dir.resolve().is_relative_to(root.resolve())


def _require_safe_catalogue_destination(dest_dir: Path, *, root: Path) -> None:
    if not _catalogue_destination_safe(dest_dir, root=root):
        raise PublishReleaseError(
            f"catalogue destination escapes or traverses a symlink: {dest_dir}"
        )


def _catalogue_descriptor_complete(dest_dir: Path, *, root: Path) -> bool:
    if not _catalogue_destination_safe(dest_dir, root=root) or not dest_dir.is_dir():
        return False
    descriptor_names = ("meta", "meta.conf", "data.pkg", "packagesite.pkg")
    descriptor_paths = tuple(dest_dir / name for name in descriptor_names)
    if any(path.is_symlink() or not path.is_file() for path in descriptor_paths):
        return False
    try:
        meta = catalogue_engine.META_CONF.encode()
        if any(
            (dest_dir / name).read_bytes() != meta for name in ("meta", "meta.conf")
        ):
            return False

        payload_rows: dict[tuple[str, str, str], dict[str, object]] = {}
        for path in sorted(dest_dir.glob("*.pkg")):
            if path.name in catalogue_engine._CATALOG_PKG_FILES:
                continue
            if path.is_symlink() or not path.is_file():
                return False
            manifest = pfb_pkg.read_compact_manifest(path)
            name, version = manifest.get("name"), manifest.get("version")
            if not isinstance(name, str) or not name:
                return False
            if not isinstance(version, str) or not version:
                return False
            if path.name != f"{name}-{version}.pkg":
                return False
            identity = (name, version, path.name)
            if identity in payload_rows:
                return False
            package_bytes = path.read_bytes()
            payload_rows[identity] = catalogue_engine.catalog_object(
                manifest,
                pkg_name=path.name,
                sum_=catalogue_engine.pkg_checksum(package_bytes),
                pkgsize=len(package_bytes),
            )
        if not payload_rows:
            return False
        expected_rows = _catalogue_rows(list(payload_rows.values()))

        packagesite_raw, packagesite_signed = _catalogue_archive_payload(
            dest_dir / "packagesite.pkg", "packagesite.yaml"
        )
        packagesite_rows = [
            _strict_json(line) for line in packagesite_raw.splitlines() if line
        ]
        if _catalogue_rows(packagesite_rows) != expected_rows:
            return False

        data_raw, data_signed = _catalogue_archive_payload(
            dest_dir / "data.pkg", "data"
        )
        if packagesite_signed != data_signed:
            return False
        data = _strict_json(data_raw)
        if not isinstance(data, dict):
            return False
        if set(data) != {"groups", "expired_packages", "packages"}:
            return False
        if data["groups"] != [] or data["expired_packages"] != []:
            return False
        return _catalogue_rows(data["packages"]) == expected_rows
    except _DESCRIPTOR_ERRORS:
        return False


def _expected_public_member(sign_key: Path | None) -> bytes | None:
    """The `.pub` member a catalogue signed with ``sign_key`` carries, or None when
    there is no key.

    Derived ONCE per publish, before any destination is touched: ``signing_public_der``
    runs two openssl subprocesses and raises on a key pkg could not verify, so deriving
    it per destination would both pay that per destination and turn a bad key into a
    failure whose timing depends on iteration order — after earlier destinations had
    already been healed and rewritten.
    """
    if sign_key is None:
        return None
    brp = catalogue_engine
    return brp.PKGSIGN_ECDSA_HEAD + brp.signing_public_der(sign_key)


def _catalogue_carries_key(dest_dir: Path, expected_public: bytes) -> bool:
    """True when every catalogue archive under ``dest_dir`` already embeds ``expected_public``.

    Nothing else in the `changed` decision can see a signature, and a destination
    whose package set has not moved is skipped — so a catalogue published before
    signing existed, or one still carrying a retired key, would never be
    re-signed, and a box landing on that varver would meet an unsigned catalogue
    with a signature-requiring conf (issue #2675). An unreadable archive answers
    False: republishing it is the recoverable direction.
    """
    brp = catalogue_engine
    return all(
        cso.public_key_members(dest_dir / name) == [expected_public]
        for name in brp._CATALOG_PKG_FILES
    )


@dataclass(frozen=True)
class PublishReport:
    touched: tuple[tuple[str, str], ...]
    # (channel, varver, incoming version, newer eligible version) per destination that
    # kept its newer build instead of taking this run's older one.
    skipped: tuple[tuple[str, str, str, str], ...] = ()

    @property
    def noop(self) -> bool:
        return not self.touched

    def describe(self) -> list[str]:
        lines = [f"updated {channel}/{varver}" for channel, varver in self.touched]
        lines += [
            f"skipped {channel}/{varver}: {incoming} is older than {eligible}"
            for channel, varver, incoming, eligible in self.skipped
        ]
        return lines or [
            "NOOP: every destination already matches this run's verified assets"
        ]


def publish(
    run_result: pc.RunResult,
    pkg_repo: str | Path,
    *,
    sign_key: Path | None = None,
    notes_body: str | None = None,
) -> PublishReport:
    intake = run_result.intake
    site_root = Path(pkg_repo) / _SITE_SUBDIR
    targets = _build_targets(run_result)

    for varver in sorted(targets):
        for channel in intake.destinations:
            _require_safe_catalogue_destination(
                site_root / channel / varver, root=site_root
            )

    notes_items = update_notes.release_items(notes_body or "")
    expected_public = _expected_public_member(sign_key)
    touched: list[tuple[str, str]] = []
    skipped: list[tuple[str, str, str, str]] = []
    source_index: dict[Path, list[tuple[str, str]]] = {}
    for varver in sorted(targets):
        target = targets[varver]
        asset_map = _asset_map(target)
        incoming = str(target.canonical.manifest["version"])
        incoming_key = pfb_pkg.pkg_version_sort_key(incoming)
        for channel in intake.destinations:
            dest_dir = site_root / channel / varver
            # A destination already past this build keeps the newer one: dropping this
            # older build would only be pruned again, and evicting against its
            # dependency row would strip the dependencies the kept build needs.
            eligible = ca.newest_eligible_version(site_root, channel, varver)
            stale = eligible is not None and incoming_key < pfb_pkg.pkg_version_sort_key(
                eligible
            )
            changed = False
            if stale:
                skipped.append((channel, varver, incoming, cast(str, eligible)))
                dest_dir.mkdir(parents=True, exist_ok=True)
            else:
                # Eviction runs FIRST: a dependency is placed only when its name is
                # missing, so an undeclared leftover under that same name has to go
                # before the drop, or the run would skip the incoming dependency and
                # then unlink the leftover — publishing a catalogue without the extra.
                changed = _evict_undeclared_deps(dest_dir, row=target.row)
                if _drop_assets(dest_dir, asset_map):
                    changed = True
            if not changed and not _catalogue_descriptor_complete(
                dest_dir, root=site_root
            ):
                changed = True
            if (
                not changed
                and expected_public is not None
                and not _catalogue_carries_key(dest_dir, expected_public)
            ):
                changed = True
            # Heal holes before prune: copy the newest canonical version a slower
            # tagged channel (never nightly) serves when this dest is behind it.
            copied = ca.backfill_from_slower_channels(site_root, channel, varver)
            if copied:
                changed = True
                for src, destinations in copied.items():
                    bucket = source_index.setdefault(src, [])
                    for dest in destinations:
                        if dest not in bucket:
                            bucket.append(dest)
            # issue #2468: only the canonical asset feeds the fan-out identity index —
            # a place-if-missing dependency skipped at one destination but placed
            # fresh at another would otherwise falsely trip verify_multi_destination_identity.
            # A skipped stale destination never received this build.
            if not stale:
                source_index.setdefault(
                    target.canonical.work_path.resolve(), []
                ).append((channel, varver))
            evicted = ca.prune_retained(site_root, channel, varver)
            if changed or evicted:
                ca.regenerate_catalogue(site_root, channel, varver, sign_key=sign_key)
                touched.append((channel, varver))
                # Fresh notes describe THIS build, so a destination that ended on
                # another one (a newer slower-channel build lifted in) gets none, and
                # the rebuild has already dropped any file left for a different version.
                notes = (
                    update_notes.render(
                        incoming,
                        notes_items,
                        len(notes_items),
                        {"kind": "release", "tag": intake.release_tag},
                    )
                    if ca.newest_eligible_version(site_root, channel, varver)
                    == incoming
                    else None
                )
                if notes is not None:
                    (dest_dir / update_notes.NOTES_FILENAME).write_bytes(notes)

    if source_index:
        ca.verify_multi_destination_identity(site_root, source_index)

    for channel, varver in _mirror_architecture_catalogues(
        site_root, set(touched), expected_public, sign_key
    ):
        if (channel, varver) not in touched:
            touched.append((channel, varver))

    return PublishReport(touched=tuple(touched), skipped=tuple(skipped))


def _mirror_architecture_catalogues(
    site_root: Path,
    rebuilt: set[tuple[str, str]],
    expected_public: bytes | None,
    sign_key: Path | None,
) -> list[tuple[str, str]]:
    """Mirror every tagged catalogue into ``<varver>/<arch>/`` (pfBlockerNG/pfBlockerNG#4322).

    The last 4.0 update points boxes at the per-architecture catalogues, so each one serves exactly what
    its arch-less parent serves. A leaf is rebuilt when its parent was, or when it is missing, differs,
    is incomplete, or lacks the signing key. Returns the parents whose leaves were rebuilt.
    """
    brp = catalogue_engine
    mirrored: list[tuple[str, str]] = []
    for channel in sorted(ca._KNOWN_CHANNELS - {"nightly"}):
        channel_dir = site_root / channel
        if not channel_dir.is_dir() or channel_dir.is_symlink():
            continue
        for parent in sorted(channel_dir.iterdir()):
            if parent.is_symlink() or not (parent / "meta.conf").is_file():
                continue
            own = {
                p.name: p
                for p in parent.glob("*.pkg")
                if p.is_file() and p.name not in brp._CATALOG_PKG_FILES
            }
            for arch in brp.ARCHITECTURES:
                leaf = parent / arch
                _require_safe_catalogue_destination(leaf, root=site_root)
                current = (
                    (channel, parent.name) not in rebuilt
                    and _catalogue_descriptor_complete(leaf, root=site_root)
                    and (expected_public is None or _catalogue_carries_key(leaf, expected_public))
                    and {p.name for p in leaf.glob("*.pkg") if p.name not in brp._CATALOG_PKG_FILES} == set(own)
                    and all(_files_identical(leaf / name, path) for name, path in own.items())
                )
                if current:
                    continue
                leaf.mkdir(exist_ok=True)
                for stale in leaf.glob("*.pkg"):
                    if stale.name not in own and stale.name not in brp._CATALOG_PKG_FILES:
                        stale.unlink()
                for name, path in own.items():
                    shutil.copy2(path, leaf / name)
                notes = parent / update_notes.NOTES_FILENAME
                if notes.is_file():
                    shutil.copy2(notes, leaf / update_notes.NOTES_FILENAME)
                ca.regenerate_catalogue(site_root, channel, f"{parent.name}/{arch}", sign_key=sign_key)
                if (channel, parent.name) not in mirrored:
                    mirrored.append((channel, parent.name))
    return mirrored


def _load_compatibility_route_matrix(
    path: str | Path | None,
) -> list[dict[str, object]]:
    if path is None:
        raise trh.HandoffError(
            "Release has no handoff and no pkg compatibility route matrix was provided"
        )
    path = Path(path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise trh.HandoffError(
            f"cannot read pkg compatibility route matrix {path}: {exc}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise trh.HandoffError(
            f"pkg compatibility route matrix is not valid JSON: {exc}"
        ) from exc
    return trh._route_matrix(raw)


def _read_notes_body(path: str | Path | None) -> str | None:
    if path is None:
        return None
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"::warning::update_notes: cannot read {path}: {exc}", file=sys.stderr)
        return None


def run(
    *,
    source_repository: str,
    release_id: str,
    release_tag: str,
    source_sha: str,
    destinations: str,
    source_run_id: str,
    assets_dir: str | Path,
    pkg_repo: str | Path,
    handoff_file: str | Path | None,
    compatibility_route_matrix_file: str | Path | None = None,
    sign_key: Path | None = None,
    notes_file: str | Path | None = None,
) -> PublishReport:
    intake = pc.parse_intake(
        source_repository, release_id, release_tag, destinations, source_run_id
    )
    if intake.kind != "tagged":
        raise PublishReleaseError(
            f"publish_release.py only handles tagged intake; got kind={intake.kind!r} — "
            "Nightly publishing is not implemented here"
        )

    handoff: Mapping[str, object] | None = None
    if handoff_file is not None:
        handoff = trh.load_handoff(
            handoff_file,
            expected_release_tag=release_tag,
            expected_source_sha=source_sha,
        )
        route_matrix_rows = cast(list[Mapping[str, object]], handoff["route_matrix"])
    else:
        route_matrix_rows = cast(
            list[Mapping[str, object]],
            _load_compatibility_route_matrix(compatibility_route_matrix_file),
        )

    assets_dir = Path(assets_dir)
    digests = _load_digests(assets_dir)
    assets = _discover_assets(assets_dir, digests)

    with tempfile.TemporaryDirectory(prefix="publish-release-verify-") as work_dir:
        verified_assets = _verify_all_assets(intake, assets, digests, Path(work_dir))
        run_result = pc.verify_run(intake, verified_assets, route_matrix_rows)
        records = [
            cast(Mapping[str, object], asset.record)
            for asset in run_result.canonical_assets
        ]
        try:
            if handoff is not None:
                trh.validate_build_records(handoff, records)
            else:
                expected_source_sha = trh._git_sha(source_sha, "expected source_sha")
                for index, record in enumerate(records):
                    if record.get("source_sha") != expected_source_sha:
                        raise trh.BuildRecordIdentityError(index, "source_sha")
                ports_shas = {record.get("freebsd_ports_sha") for record in records}
                if len(ports_shas) != 1:
                    raise PublishReleaseError(
                        "compatibility Release canonical records disagree on freebsd_ports_sha"
                    )
        except trh.BuildRecordIdentityError as exc:
            if exc.field == "source_sha":
                site_root = Path(pkg_repo) / _SITE_SUBDIR
                for varver, target in _build_targets(run_result).items():
                    for channel in intake.destinations:
                        existing = (
                            site_root
                            / channel
                            / varver
                            / target.canonical.canonical_name
                        )
                        if existing.is_file():
                            raise DestinationConflictError(
                                f"{existing}: {exc}"
                            ) from exc
                raise DestinationConflictError(str(exc)) from exc
            raise
        # Resolve targets before handoff validation so route errors win while
        # the catalogue is still untouched; publish() resolves them again.
        _build_targets(run_result)
        if handoff is not None:
            trh.validate_packages(handoff, [path for _name, path in assets])
        return publish(
            run_result,
            pkg_repo,
            sign_key=sign_key,
            notes_body=_read_notes_body(notes_file),
        )


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Verify a tagged release's .pkg assets and publish them into the "
            "pfBlockerNG/pkg catalogue tree (never runs git)."
        )
    )
    parser.add_argument("--source-repository", required=True)
    parser.add_argument("--release-id", required=True)
    parser.add_argument("--release-tag", required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--destinations", required=True, help="compact JSON array")
    parser.add_argument("--source-run-id", required=True)
    parser.add_argument(
        "--assets-dir",
        required=True,
        help="directory of downloaded .pkg assets + digests.json sidecar",
    )
    parser.add_argument(
        "--pkg-repo",
        required=True,
        help="the checked-out pfBlockerNG/pkg working tree (site is <pkg-repo>/docs)",
    )
    parser.add_argument(
        "--handoff", default="", help="build-time tagged release handoff JSON"
    )
    parser.add_argument(
        "--compatibility-route-matrix",
        default="",
        help="pkg-owned ROUTE matrix for immutable Releases published before handoffs existed",
    )
    parser.add_argument(
        "--sign-key",
        default="",
        dest="sign_key",
        help=(
            "ECDSA private key (PEM) to sign the regenerated catalogue with (issue #2675). "
            "Omitted = unsigned, today's behaviour."
        ),
    )
    parser.add_argument(
        "--notes-file",
        default="",
        help=(
            "the Release body (Markdown); its top-level bullets become each touched "
            "catalogue's notes.json (pfBlockerNG/pfBlockerNG#3816). Omitted or "
            "unreadable = no notes.json."
        ),
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)

    try:
        report = run(
            source_repository=args.source_repository,
            release_id=args.release_id,
            release_tag=args.release_tag,
            source_sha=args.source_sha,
            destinations=args.destinations,
            source_run_id=args.source_run_id,
            assets_dir=args.assets_dir,
            pkg_repo=args.pkg_repo,
            handoff_file=Path(args.handoff) if args.handoff else None,
            compatibility_route_matrix_file=(
                Path(args.compatibility_route_matrix)
                if args.compatibility_route_matrix
                else None
            ),
            sign_key=Path(args.sign_key) if args.sign_key else None,
            notes_file=Path(args.notes_file) if args.notes_file else None,
        )
    except (
        PublishReleaseError,
        trh.HandoffError,
        pc.PublishError,
        ca.CatalogueAssemblyError,
        pfb_pkg.PkgError,
        catalogue_engine.BuildRepoError,
    ) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1

    for line in report.describe():
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
