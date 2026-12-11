import json
import os
from pathlib import Path

import pytest

from workshop_local_juju.stage_charm import stage_and_deploy_charm
from workshop_local_juju.state import LocalJujuError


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


@pytest.mark.parametrize("bad_prefix", ["../escape", "sub/dir", ""])
def test_stage_charm_rejects_unsafe_prefix(tmp_path: Path, bad_prefix: str) -> None:
    """Unsafe staging prefixes cannot create or delete directories outside $HOME."""
    with pytest.raises(LocalJujuError, match="Invalid staging prefix"):
        stage_and_deploy_charm(
            charm_path=tmp_path / "a.charm",
            app_name="app",
            model="m",
            resources=[],
            prefix=bad_prefix,
        )


def test_stage_charm_surfaces_status_stderr_and_handles_null_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Failed juju status prints stderr while preserving exit code, and null JSON deploys."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    charm = tmp_path / "a.charm"
    charm.write_text("x", encoding="utf-8")
    juju = tmp_path / "juju"
    juju.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "if sys.argv[1] == 'status':\n"
        "    if os.environ['MODE'] == 'fail':\n"
        "        print('model not found', file=sys.stderr)\n"
        "        sys.exit(2)\n"
        "    print('null')\n",
        encoding="utf-8",
    )
    juju.chmod(0o755)

    monkeypatch.setenv("MODE", "fail")
    assert stage_and_deploy_charm(charm_path=charm, app_name="app", model="m", resources=[]) == 2
    assert "model not found" in capsys.readouterr().err

    monkeypatch.setenv("MODE", "null")
    assert stage_and_deploy_charm(charm_path=charm, app_name="app", model="m", resources=[]) == 0
