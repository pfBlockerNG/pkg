"""A site-only render keeps every served edition (pfBlockerNG/pfBlockerNG#4503).

End to end, with the real gen_landing.py and the real scripts/render-pkg-site.sh: a publish
renders the site with its handoff's route matrix (publish-pkg-repo.sh's
render_site_into_commit: gen_landing.py, then ``git add -A -- docs``), and a later site-only
render (render-site.yml) passes the hand-kept compatibility matrix as ROUTE_MATRIX. The
editions come from the served catalogue folders, so neither render may drop one.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from tests.test_gen_landing import _write_pkg

_ROOT = Path(__file__).resolve().parent.parent
_GEN_LANDING = _ROOT / "scripts" / "gen_landing.py"
_RENDER = _ROOT / "scripts" / "render-pkg-site.sh"
_COMPAT = _ROOT / "publication" / "compatibility-route-matrix.json"
_BASE = "https://pkg.pfblockerng.com"

# A unified-line handoff row, the shape ingest.yml takes from the handoff's route_matrix.
_PUBLISH_ROUTE_MATRIX = [
    {
        "pfsense_version": "26.10",
        "channel": "pfSense",
        "freebsd_version": "16.0-RELEASE",
        "freebsd_major": "16",
        "php_version": "8.5",
        "py_flavor": "py311",
        "variant": "pfSense",
        "status": "active",
        "ci": True,
        "extra_pkgs": [],
    }
]


def _git_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("GIT_") and k not in ("GITHUB_ACTIONS", "PFB_BOT_SIGNING_KEY_FILE")
    }
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
    return env


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=_git_env()
    ).stdout


def _route_rows_for_gen_landing(route_matrix: list[dict]) -> list[dict]:
    """publish-pkg-repo.sh's own jq transform, ROUTE rows -> gen_landing.py --matrix rows."""
    return [
        {
            "abi": f"FreeBSD:{row['freebsd_major']}:*",
            "pfsense_version": row["pfsense_version"],
            "variant": row["variant"],
            "php_version": row["php_version"],
            "py_flavor": row["py_flavor"],
            "role": row.get("role"),
        }
        for row in route_matrix
    ]


def test_site_only_render_keeps_the_editions_of_the_last_publish(tmp_path: Path) -> None:
    remote = tmp_path / "remote.git"
    repo = tmp_path / "pkg-repo"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True, env=_git_env())
    subprocess.run(["git", "clone", "-q", str(remote), str(repo)], check=True, env=_git_env(), capture_output=True)
    _git(repo, "checkout", "-q", "-b", "main")
    ident = ("-c", "user.name=pub", "-c", "user.email=pub@example.com", "-c", "commit.gpgsign=false")

    docs = repo / "docs"
    _write_pkg(docs / "stable" / "ce-2.8" / "pfBlockerNG-devel-3.3.16.pkg", annotations={}, version="3.3.16")
    _write_pkg(
        docs / "edge" / "pfsense-26.10" / "pfBlockerNG-devel-4.0.0.b7.pkg",
        annotations={},
        version="4.0.0.b7",
        abi="FreeBSD:16:*",
    )

    # The publish: render with the handoff's matrix, stage all of docs/, push.
    publish_matrix = tmp_path / "publish-matrix.json"
    publish_matrix.write_text(json.dumps(_route_rows_for_gen_landing(_PUBLISH_ROUTE_MATRIX)))
    subprocess.run(
        ["python3", str(_GEN_LANDING), str(docs), _BASE, "--site-tree", str(_ROOT / "pkg-site"),
         "--matrix", str(publish_matrix)],
        check=True, capture_output=True, text=True,
    )
    assert "<h4>pfSense</h4>" in (docs / "index.html").read_text()
    _git(repo, "add", "-A", "--", "docs")
    _git(repo, *ident, "commit", "-q", "-m", "publish")
    _git(repo, "push", "-q", "origin", "main")

    # The site-only render, exactly as render-site.yml runs it.
    env = _git_env()
    env.update(
        PFB_SRC=str(_ROOT),
        PKG_REPO=str(repo),
        BASE_URL=_BASE,
        SOURCE_RUN_ID="1:1",
        ROUTE_MATRIX=json.dumps(json.loads(_COMPAT.read_text()), separators=(",", ":")),
    )
    result = subprocess.run(["sh", str(_RENDER)], check=False, capture_output=True, text=True, env=env)
    assert result.returncode == 0, result.stdout + result.stderr

    landing = _git(repo, "show", "origin/main:docs/index.html")
    assert "<h4>pfSense</h4>" in landing  # served from pfsense-26.10, absent from the compatibility matrix
    assert "<h4>pfSense CE</h4>" in landing
