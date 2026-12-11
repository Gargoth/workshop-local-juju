import json
import os
from pathlib import Path

import pytest

from workshop_local_juju.stage_charm import stage_and_deploy_charm


@pytest.mark.parametrize(("exists", "exit_code"), [(False, 0), (True, 0), (False, 23)])
def test_staging_runs_juju_and_cleans_only_temporary_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exists: bool, exit_code: int
) -> None:
    """Deploy or refresh sees the staged charm and cleanup preserves siblings and failures."""
    # Arrange
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("APP_EXISTS", "1" if exists else "0")
    monkeypatch.setenv("JUJU_EXIT", str(exit_code))
    juju = tmp_path / "juju"
    juju.write_text(
        """#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
if args[0] == "status":
    print(json.dumps({"applications": {"app": {}} if os.environ["APP_EXISTS"] == "1" else {}}))
else:
    path = args[args.index("--path") + 1] if args[0] == "refresh" else args[1]
    call = {"args": args, "contents": pathlib.Path(path).read_text()}
    pathlib.Path(os.environ["HOME"], "call.json").write_text(json.dumps(call))
    sys.exit(int(os.environ["JUJU_EXIT"]))
""",
        encoding="utf-8",
    )
    juju.chmod(0o755)
    charm = tmp_path / "my charm.charm"
    charm.write_text("charm contents", encoding="utf-8")
    sibling = tmp_path / "demo-charm.keep"
    sibling.write_text("preserve", encoding="utf-8")

    # Act
    result = stage_and_deploy_charm(
        charm_path=charm,
        app_name="app",
        model="test:model",
        resources=["image=repo/image:tag"],
        units=2,
        prefix="demo",
    )

    # Assert
    assert result == exit_code
    call = json.loads((tmp_path / "call.json").read_text(encoding="utf-8"))
    args = call["args"]
    assert call["contents"] == "charm contents"
    assert args[0] == ("refresh" if exists else "deploy")
    staged = Path(args[args.index("--path") + 1] if exists else args[1])
    assert staged.name == "my charm.charm" and staged.parent.parent == tmp_path
    assert not staged.parent.exists()
    assert args[args.index("--resource") + 1] == "image=repo/image:tag"
    if exists:
        assert "--num-units" not in args
    else:
        assert args[args.index("--num-units") + 1] == "2"
    assert sibling.read_text(encoding="utf-8") == "preserve"
