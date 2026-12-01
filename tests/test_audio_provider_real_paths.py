"""A Worker from the Nix package imports tsumgi through a symlink tree; trusted artifact paths must be real."""
import json
import os
from pathlib import Path
import subprocess
import sys

SRC = Path(__file__).resolve().parents[1] / "src"

PROBE = r"""
import json
from pathlib import Path
from tsumgi.runtime.providers import faster_whisper_manifest as fwm
from tsumgi.runtime.providers import faster_whisper_process as fwp
from tsumgi.runtime.providers import style_bert_vits2_manifest as sbm
import tsumgi
def real(path):
    path = Path(path)
    return str(path.resolve()) == str(path) and path.is_file()
print(json.dumps({
    "imported_through_link": "link" in str(Path(tsumgi.__file__)),
    "runner_real": real(sbm._RUNNER),
    "child_real": real(fwp._CHILD_PATH),
    "fw_code_real": all(real(fwm._HERE / name) for name in fwm._CODE),
}))
"""


def test_providers_use_real_paths_when_imported_through_a_symlinked_package(tmp_path):
    link = tmp_path / "link"
    link.mkdir()
    (link / "tsumgi").symlink_to(SRC / "tsumgi", target_is_directory=True)
    env = {**os.environ, "PYTHONPATH": str(link), "PYTHONDONTWRITEBYTECODE": "1"}
    result = subprocess.run([sys.executable, "-c", PROBE], capture_output=True, text=True, env=env, timeout=60)
    assert result.returncode == 0, result.stderr
    seen = json.loads(result.stdout.strip().splitlines()[-1])
    assert seen == {"imported_through_link": True, "runner_real": True, "child_real": True, "fw_code_real": True}


def test_the_serving_identity_does_not_depend_on_how_the_package_is_imported(tmp_path):
    """The pins are content hashes: the catalog generated from real paths stays valid."""
    probe = r"""
import json
from pathlib import Path
from tsumgi.runtime.providers import faster_whisper_manifest as fwm, style_bert_vits2_manifest as sbm
code = {n: sbm._code_pin(sbm._RUNNER.with_name(n)) for n in ("style_bert_vits2.py", "style_bert_vits2_managed.py",
        "style_bert_vits2_manifest.py", "jvnv_assets.py")}
print(json.dumps({"sbm": sbm._code_pin(sbm._RUNNER), "code": code,
                  "fw": {n: fwm._file_digest(fwm._HERE / n, 1024**2) for n in fwm._CODE}}, sort_keys=True))
"""
    link = tmp_path / "link"
    link.mkdir()
    (link / "tsumgi").symlink_to(SRC / "tsumgi", target_is_directory=True)
    out = []
    for path in (str(SRC), str(link)):
        env = {**os.environ, "PYTHONPATH": path, "PYTHONDONTWRITEBYTECODE": "1"}
        result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, env=env, timeout=60)
        assert result.returncode == 0, result.stderr
        out.append(result.stdout.strip().splitlines()[-1])
    assert out[0] == out[1]
