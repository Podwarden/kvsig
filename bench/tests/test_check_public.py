import shutil
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).parent.parent / "scripts" / "check_public.sh"


def _run(tmp_path, text):
    root = tmp_path / "bench"
    (root / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPT, root / "scripts" / "check_public.sh")
    (root / "notes.txt").write_text(text)
    return subprocess.run(
        ["bash", str(root / "scripts" / "check_public.sh")], capture_output=True, text=True
    )


def test_rejects_an_openrouter_key(tmp_path):
    key = "sk-or-v1-" + "0123456789abcdef" * 4  # built here so this file holds no key
    assert _run(tmp_path, f"key={key}\n").returncode == 1


def test_accepts_the_tests_fake_key_and_clean_text(tmp_path):
    assert _run(tmp_path, "SECRET = 'sk-or-SECRET-KEY-VALUE'\n").returncode == 0
    assert _run(tmp_path / "b", "nothing private\n").returncode == 0
