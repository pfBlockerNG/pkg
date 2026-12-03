from __future__ import annotations

import nightly_contract as nc
import pytest

_DIGEST = "0" * 64


@pytest.mark.parametrize("abi", ["FreeBSD:15:amd64", "FreeBSD:16:aarch64"])
def test_a_nightly_artifact_names_one_architecture(abi: str) -> None:
    artifact = {"abi": abi, "name": "pfSense-pkg-pfBlockerNG-1.pkg", "sha256": _DIGEST}
    assert nc.validate_artifacts([artifact]) == [artifact]


@pytest.mark.parametrize("abi", ["FreeBSD:15:*", "FreeBSD:15:i386", "FreeBSD::amd64"])
def test_a_nightly_artifact_without_a_known_architecture_is_rejected(abi: str) -> None:
    artifact = {"abi": abi, "name": "pfSense-pkg-pfBlockerNG-1.pkg", "sha256": _DIGEST}
    with pytest.raises(nc.ContractError, match="ABI"):
        nc.validate_artifacts([artifact])
