"""在临时工作区运行，绝不导入开发目录中的 app.main 或载入现有 data。"""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def run():
    base = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="wenyuan-check-") as folder:
        root = Path(folder).resolve()
        for d in ("app", "static"):
            shutil.copytree(base / d, root / "demo" / d, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copyfile(base / "tests" / "scenarios.py", root / "demo" / "scenarios.py")
        env = dict(os.environ, HOME=str(root), USERPROFILE=str(root), PYTHONPATH="",
                   GUIDANG_MARKER=str(root / "settings" / "文渊" / "data_dir.txt"))
        return subprocess.call([sys.executable, "-m", "scenarios", "-v", *sys.argv[1:]],
                               cwd=root / "demo", env=env, timeout=180)


if __name__ == "__main__":
    sys.exit(run())
