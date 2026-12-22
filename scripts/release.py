"""从已跟踪的运行文件构建文渊压缩包，不读取用户数据。"""
import hashlib
import re
import subprocess
import sys
import zipfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
INCLUDE = {"README.md", "升级说明.md", "scripts/setup.sh", "scripts/sendto.pyw", "scripts/tray.pyw",
           "requirements.txt", "requirements-archive.txt", "requirements-ocr.txt",
           "启动文渊.command", "设置开机自动运行.command", "取消开机自动运行.command", "启动文渊.bat"}


def build(output):
    version = re.search(r'__version__ = "([\d.]+)"', (BASE/"app/__init__.py").read_text("utf8"))[1]
    tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=BASE).decode("utf8").split("\0")
    paths = sorted(f for f in tracked if f in INCLUDE or
                   re.fullmatch(r"app/\w+\.py|static/[\w.-]+\.(?:css|js|svg|html|ico|png)", f))
    required = INCLUDE | {"app/crm.py", "app/crm_cleanup.py", "app/gemini.py", "app/catalog.py", "app/storage.py", "app/delivery.py", "app/main.py",
                          "app/__init__.py","static/app.js","static/index.html","static/style.css"}
    if required.difference(paths):
        raise ValueError(f"缺少发行文件 {required.difference(paths)}")
    output.mkdir(exist_ok=True, parents=True)
    package = output / f"Wenyuan-{version}.zip"
    with zipfile.ZipFile(package, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for name in paths:
            src = BASE / name
            if src.is_symlink() or BASE not in src.resolve().parents:
                raise ValueError(name)
            info = zipfile.ZipInfo("文渊/" + name, (2026, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (0o100755 if name.endswith((".command", ".sh")) else 0o100644) << 16
            z.writestr(info, src.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    with zipfile.ZipFile(package) as z:
        assert z.testzip() is None and len(z.namelist()) == len(paths)
        assert all(z.read("文渊/" + name) == (BASE / name).read_bytes() for name in paths)
        assert z.getinfo("文渊/启动文渊.command").external_attr >> 16 & 0o111
    print(package, len(paths), hashlib.sha256(package.read_bytes()).hexdigest())


if __name__ == "__main__":
    build(Path(sys.argv[1]).resolve())
