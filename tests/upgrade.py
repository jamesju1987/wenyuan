"""用已知的 1.6.4、1.8.0、1.9.0 或 1.10.0 原包和本地构建的新版包，在一次性目录验证升级。"""
import hashlib
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

COMMON = '''
from pathlib import Path
import time
from app import main as m
from fastapi.testclient import TestClient
home = Path.home()
assert home.name.startswith("wenyuan-upgrade-")
client = TestClient(m.app, headers={"X-Guidang":"1"})
'''
SEED = COMMON + '''
assert m.__version__ == "OLD_VERSION"
m.config.update(dict(archive_root=str(home/"样例库"), watch_enabled=False, ocr_enabled=False))
if m.__version__ == "1.10.0":
    m.config.update({"crm_scope":"all"})
with client:
    r=client.post("/api/projects",json=dict(project_no="PRJ-2026-981", name="示例",customer_short="银杉"))
    assert r.status_code == 200,r.text
    for label, content in [("等保测评报告_草稿","第一稿"),("等保测评报告_正式","最终稿"),("临时材料","待确认")]:
        src=m.config.inbox()/("PRJ-2026-981_"+label+".txt")
        src.write_text("示例"*800+"旧版结尾"+content,encoding="utf8")
        m.pipeline.process(m.Task(path=str(src)))
    assert [j["status"] for j in client.get("/api/jobs").json()] == ["pending_review","archived","archived"]
    assert m.db.one("SELECT count(*) n FROM files WHERE state='superseded'")["n"]==1
'''
VERIFY = COMMON + '''
assert m.__version__ == "1.10.1"
with client:
    state=client.get("/api/state").json()
    assert Path(state["root"])==home/"样例库"
    assert Path(state["previous_data"])==home/"旧版"/"文渊"/"data"
    assert state["version"]=="1.10.1" and not state["ai"]["gemini_selected"]
    assert "Gemini Decision 2" in client.get("/static/app.js").text
    assert not client.get("/api/crm/sync").json()["auto"]
    assert client.get("/api/crm/sync").json()["scope"] == "mine"
    assert client.get("/").status_code == 200
    assert client.get("/api/projects").json()[0]["local_only"]==0
    jobs=client.get("/api/jobs").json()
    assert len(jobs)==3 and Path(jobs[0]["staged_path"]).read_text().endswith("待确认")
    until=time.monotonic()+10
    while time.monotonic()<until and m.index.status()["processed"]<2:
        time.sleep(.05)
    def find(q):
        return client.get("/api/search",params=dict(q=q,scope="body")).json()
    assert len(find("旧版结尾"))==2
    assert len(find("旧版结尾最终稿"))==1
    r=client.post(f"/api/jobs/{jobs[1]['id']}/undo")
    assert r.status_code==200,r.text
    assert len(find("旧版结尾"))==1
    assert m.db.one("SELECT status,current_version FROM documents")==dict(status="草稿",current_version="V0.1")
    assert Path(m.db.one("SELECT archive_path FROM files WHERE state='archived'")["archive_path"]).read_text().endswith("第一稿")
    assert Path(m.db.one("SELECT staged_path FROM jobs WHERE id=?",(jobs[1]["id"],))["staged_path"]).read_text().endswith("最终稿")
    assert m.db.one("PRAGMA integrity_check")=={"integrity_check":"ok"}
    print("OLD_VERSION → 1.10.1 旧项目、待复核、全文索引、历史版本、撤销和数据库完整性通过")
'''


def run(old, new):
    version = {
        "bbd3a7bf0f319e615ad22896a048f7cec9f7639c42f78017ca3cf464378ba407": "1.6.4",
        "c164b8291b209caf9c7fcb555c19537eba1c26404952d1df9e6e653078bdce6f": "1.10.0",
        "5b7596d6852ea4b903cfd37b1f2ce9796b77f330e8fd0aed1f792272cdadc1de": "1.9.0",
        "d30df7c882fd922acf5a66024ecc603471fbff6b3674a93b5f6b0f670e7740af": "1.8.0",
    }.get(hashlib.sha256(old.read_bytes()).hexdigest())
    if not version:
        raise ValueError("请提供已验证的 1.6.4、1.8.0、1.9.0 或 1.10.0 发行包")
    with tempfile.TemporaryDirectory(prefix="wenyuan-upgrade-") as tmp:
        root = Path(tmp).resolve()
        env = dict(os.environ, HOME=str(root), USERPROFILE=str(root), PYTHONPATH="",
                   GUIDANG_MARKER=str(root/"标记"/"文渊"/"data_dir.txt"))
        for pkg, name, code in [(old,"旧版",SEED),(new,"新版",VERIFY)]:
            with zipfile.ZipFile(pkg) as z:
                assert all(x.startswith("文渊/") and not set(Path(x).parts) & {"..","data",".venv",".dev","tests"} for x in z.namelist())
                z.extractall(root/name)
            subprocess.run([sys.executable, "-c", code.replace("OLD_VERSION", version)], cwd=root/name/"文渊", env=env, check=True, timeout=40)


if __name__ == "__main__":
    run(*map(Path,sys.argv[1:]))
