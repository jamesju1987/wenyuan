"""本地开发入口。独立目录与端口，跳过旧数据接管。仅供样例使用。"""
import os
import sys
from pathlib import Path


def run():
    project = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(project))
    from app import config

    base = project / ".dev"
    config.DATA_DIR = base / "data"
    config.SETTINGS_FILE = config.DATA_DIR / "settings.json"
    config.DB_FILE = config.DATA_DIR / "guidang.db"
    config.DEFAULTS["archive_root"] = str(base / "示例归档库")
    config.DEFAULTS["watch_enabled"] = False
    config.adopt_previous_data = lambda: ""
    os.environ["GUIDANG_PORT"] = os.environ.get("WENYUAN_DEV_PORT", "8791")
    from app import main

    print("开发版仅供样例测试，文件保存在 .dev/ 。请勿添加真实来源或更改为正式库路径。")
    main.run()


if __name__ == "__main__":
    run()
