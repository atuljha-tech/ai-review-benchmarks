"""Verify starter AWS packaging and smoke test still pass."""

from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def test_aws_package_and_smoke(tmp_path: Path):
    template = tmp_path / "stack.json"
    subprocess.run(
        [sys.executable, str(ROOT / "aws" / "deploy.py"), "package", "--output", str(template)],
        check=True,
    )
    subprocess.run(
        [sys.executable, str(ROOT / "aws" / "deploy.py"), "smoke", "--template", str(template)],
        check=True,
    )
