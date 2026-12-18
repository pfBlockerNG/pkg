"""The boot hook pkg serves (scripts/pfblockerng_repo_generate.sh) at reboot: no
PFB_BASE_URL, so it re-derives each existing conf from the conf's own url."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(_SCRIPTS))
import repo_conf  # noqa: E402

_CHANNELS = ("stable", "testing", "edge", "nightly")


def _boot(
    tmp_path: Path,
    channel: str,
    url: str,
    machine: str = "amd64",
    *,
    version: str = "2.8.1",
    label: str = "pfSense",
) -> Path:
    """Seed a repo config and run the installed hook as at boot."""
    (tmp_path / "version").write_text(version + "\n")
    (tmp_path / "product_label").write_text(label + "\n")
    conf = tmp_path / f"{channel}.conf"
    conf.write_text(repo_conf.render(url, channel))
    env = {k: v for k, v in os.environ.items() if k != "PFB_BASE_URL"}
    env.update(
        {f"PFB_{ch.upper()}_CONF": str(tmp_path / f"{ch}.conf") for ch in _CHANNELS},
        PFB_FINGERPRINT_DIR=str(tmp_path / "fingerprints"),
        PFB_PRODUCT_LABEL=str(tmp_path / "product_label"),
        PFB_VERSION_FILE=str(tmp_path / "version"),
        PFB_MACHINE=machine,
        # The hook's restore copy (pfBlockerNG/pfBlockerNG#4586), staged so a run never
        # writes the host's /usr/local/etc/rc.d.
        PFB_RESTORE_HOOK=str(tmp_path / "pfblockerng_repo_restore.sh"),
    )
    subprocess.run(
        ["sh", str(_SCRIPTS / "pfblockerng_repo_generate.sh"), "onestart"],
        env=env, stdin=subprocess.DEVNULL, capture_output=True, check=True,
    )
    return conf


@pytest.mark.parametrize("channel", _CHANNELS)
@pytest.mark.parametrize("base", ["http://pkg.pfblockerng.com", "https://fork.example"])
def test_hook_conf_is_byte_identical_to_repo_conf(tmp_path: Path, channel: str, base: str) -> None:
    """The landing page's snippet (repo_conf.render) is the conf the hook writes."""
    conf = _boot(tmp_path, channel, f"{base}/{channel}/ce-2.7")
    assert conf.read_text() == repo_conf.render(f"{base}/{channel}/ce-2.8/amd64", channel)


@pytest.mark.parametrize("channel", _CHANNELS)
def test_conf_lists_the_general_and_the_architecture_catalogue(channel: str) -> None:
    """pfBlockerNG/pfBlockerNG#4836: the packages are in one of them, the other is empty."""
    base = f"http://pkg.pfblockerng.com/{channel}/ce-2.8"
    both = repo_conf.render(f"{base}/amd64", channel)
    assert re.findall(r'^(\S+): \{\n  url: "([^"]+)"', both, re.M) == [
        (f"pfblockerng-{channel}", base),
        (f"pfblockerng-{channel}-arch", f"{base}/amd64"),
    ]
    assert both.startswith(repo_conf.render(base, channel)), "without an architecture, only the first"


@pytest.mark.parametrize("machine", ["amd64", "aarch64"])
def test_nightly_os_upgrade_keeps_base_and_arch(tmp_path: Path, machine: str) -> None:
    """pfBlockerNG/pfBlockerNG#4322: the arch leaf is stripped to recover the base."""
    conf = _boot(tmp_path, "nightly", f"https://fork.example/nightly/ce-2.7/{machine}", machine)
    assert f'url: "https://fork.example/nightly/ce-2.8/{machine}",' in conf.read_text()


def test_an_unknown_arch_lists_only_the_general_catalogue(tmp_path: Path) -> None:
    conf = _boot(tmp_path, "nightly", "https://fork.example/nightly/ce-2.7/amd64", machine="i386")
    assert conf.read_text() == repo_conf.render("https://fork.example/nightly/ce-2.8", "nightly")


@pytest.mark.parametrize(
    ("label", "prior"),
    [("Netgate pfSense", "ce-2.9"), ("Netgate pfSense Plus", "plus-26.07")],
)
@pytest.mark.parametrize("channel", _CHANNELS)
def test_unified_pfsense_uses_one_version_per_channel(
    tmp_path: Path, channel: str, label: str, prior: str
) -> None:
    base = f"https://fork.example/{channel}"
    arch = "/aarch64"
    target = f"{base}/pfsense-26.10{arch}"
    conf = _boot(tmp_path, channel, f"{base}/{prior}{arch}", "aarch64", version="26.10-BETA", label=label)
    assert conf.read_text() == repo_conf.render(target, channel)
    updated_target = f"{base}/pfsense-27.01{arch}"
    conf = _boot(tmp_path, channel, target, "aarch64", version="27.01-RELEASE", label=label)
    assert conf.read_text() == repo_conf.render(updated_target, channel)


def test_pre_unification_custom_pfsense_catalog_is_untouched(tmp_path: Path) -> None:
    url = "https://mirror.example/stable/pfsense-26.07"
    conf = _boot(tmp_path, "stable", url, version="26.07.2-RELEASE", label="Netgate pfSense Plus")
    assert conf.read_text() == repo_conf.render(url, "stable")


def test_every_run_writes_the_restore_copy(tmp_path: Path) -> None:
    """pfBlockerNG/pfBlockerNG#4586: the hook writes an executable, byte-identical copy
    of itself that no package owns, so the restore survives the package's replacement."""
    _boot(tmp_path, "stable", "http://pkg.pfblockerng.com/stable/ce-2.7")
    copy = tmp_path / "pfblockerng_repo_restore.sh"
    assert copy.read_bytes() == (_SCRIPTS / "pfblockerng_repo_generate.sh").read_bytes()
    assert copy.stat().st_mode & 0o777 == 0o755


def test_a_stale_restore_copy_is_replaced(tmp_path: Path) -> None:
    """pfBlockerNG/pfBlockerNG#4586: each package version rewrites the copy, so an
    executable copy left by an older version is replaced, never kept."""
    copy = tmp_path / "pfblockerng_repo_restore.sh"
    copy.write_text("#!/bin/sh\n# a restore copy from an older package\nexit 0\n")
    copy.chmod(0o755)
    _boot(tmp_path, "stable", "http://pkg.pfblockerng.com/stable/ce-2.7")
    assert copy.read_bytes() == (_SCRIPTS / "pfblockerng_repo_generate.sh").read_bytes()


def test_an_identical_restore_copy_that_cannot_run_is_made_executable(tmp_path: Path) -> None:
    """pfBlockerNG/pfBlockerNG#4586: rc.start_packages runs only executable scripts, so a
    copy with the right bytes but no execute bit is rewritten as 0755, never kept."""
    copy = tmp_path / "pfblockerng_repo_restore.sh"
    copy.write_bytes((_SCRIPTS / "pfblockerng_repo_generate.sh").read_bytes())
    copy.chmod(0o644)
    _boot(tmp_path, "stable", "http://pkg.pfblockerng.com/stable/ce-2.7")
    assert copy.stat().st_mode & 0o777 == 0o755
