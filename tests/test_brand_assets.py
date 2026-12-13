"""The committed mark files are exactly what scripts/build_brand.py writes from one geometry."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_mark_files_match_the_build_script():
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "build_brand.py"), "--check"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_the_check_reports_a_hand_edited_file(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import build_brand
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    monkeypatch.setattr(build_brand, "BRAND", tmp_path)
    monkeypatch.setattr(sys, "argv", ["build_brand.py"])
    assert build_brand.main() == 0
    (tmp_path / "redcell.svg").write_text("<svg/>")
    monkeypatch.setattr(sys, "argv", ["build_brand.py", "--check"])
    assert build_brand.main() == 1
