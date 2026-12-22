"""仅由 tests/run.py 在一次性临时目录内启动。"""
import hashlib
import io
import time
import unittest
import zipfile
from pathlib import Path

if __name__ != "__main__" or Path(__file__).resolve().parent.parent != Path.home().resolve() or not Path.home().name.startswith("wenyuan-check-"):
    raise RuntimeError("请执行 .venv/bin/python tests/run.py")

from fastapi.testclient import TestClient
from app import config
config.update({"archive_root": str(Path.home() / "库"), "watch_enabled": False,
               "ocr_enabled": False, "history_enabled": False, "learn_enabled": False})
from app import main as m

def bundle(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, content in files.items():
            z.writestr(name, content)
    return buf.getvalue()


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(m.app, headers={"X-Guidang": "1"})
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def api(self, path, method="GET", **kwargs):
        r = self.client.request(method, "/api/" + path, **kwargs)
        self.assertEqual(r.status_code, 200, r.text[:400])
        return r.json()

    def post(self, path, **body):
        return self.api(path, "POST", json=body)

    def project(self, no):
        return self.post("projects", project_no=no, name="示例项目"+no,
                         customer_short="演示"+no[-3:], customer_full="演示公司"+no)

    def idle(self):
        deadline = time.monotonic() + 15
        while m.pipeline.queue_size() or m.db.one("SELECT id FROM jobs WHERE status='processing'"):
            self.assertLess(time.monotonic(), deadline, "归档队列超时")
            time.sleep(.03)

    def upload(self, name, data, expected, **fields):
        before = m.db.one("SELECT COALESCE(MAX(id),0) n FROM jobs")["n"]
        self.assertEqual(self.api("upload", "POST", files={"files": (name, data)}, data=fields)["accepted"], 1)
        self.idle()
        job = next(j for j in self.api("jobs") if j["id"] > before and j["original_name"] == name)
        self.assertEqual(job["status"], expected, job)
        return job


class Flow(Base):
    def test_home(self):
        html = self.client.get("/").text
        self.assertEqual(html.count('data-route="'), 6)
        self.assertEqual(self.api("state")["version"], m.__version__)
        self.assertEqual(len([t for t in self.api("standards")["types"] if t["builtin"]]), 31)
        self.assertFalse(self.api("state")["ai"]["deepseek"])

    def test_import(self):
        csv = "项目编号,客户名称,项目名称\nCRM-001,纸鸢公司,样例\nCRM-002,,漏填\n".encode()
        for key in ("created", "updated"):
            row = self.api("projects/import", "POST", files={"file": ("清单.csv", csv)})
            self.assertEqual((row[key], len(row["errors"])), (1, 1))

    def test_versions_and_undo(self):
        self.project("PRJ-2026-101")
        name = "PRJ-2026-101_等保测评报告.txt"
        a = self.upload(name, b"version-one", "archived")
        b = self.upload(name, b"version-two", "archived")
        self.assertEqual([a["result"]["version"], b["result"]["version"]], ["V1.0", "V1.1"])
        self.assertEqual(len(self.api("search", params={"q":"PRJ-2026-101"})), 2)
        self.post(f"jobs/{b['id']}/undo")
        self.assertEqual(Path(a["staged_path"]).read_bytes(), b"version-one")
        self.assertEqual((config.review_dir()/name).read_bytes(), b"version-two")

    def test_review_rule(self):
        p = self.project("PRJ-2026-102")
        j = self.upload("蓝鹭资料.txt", b"unknown-material", "unmatched")
        body = dict(project_id=p["id"], doc_type="RPT-DJ", title="蓝鹭报告")
        preview = self.post("preview-name", **body, ext=".txt")
        r = self.post(f"jobs/{j['id']}/confirm", **body, remember="蓝鹭")
        self.assertEqual(r["job"]["result"]["name"], preview["name"])
        j2 = self.upload("蓝鹭等保测评报告.txt", b"rule-trigger", "archived")
        self.assertEqual(j2["suggestion"]["project_id"], p["id"])

    def test_duplicate(self):
        self.project("PRJ-2026-103")
        content = b"same-content"
        self.upload("PRJ-2026-103_会议纪要.txt", content, "archived")
        j = self.upload("副本.txt", content, "duplicate")
        self.post(f"jobs/{j['id']}/dismiss")
        self.assertEqual(Path(j["staged_path"]).read_bytes(), content)

    def test_whole_and_package(self):
        p = self.project("PRJ-2026-104")
        raw = bundle({"PRJ-2026-104_等保测评报告.txt":"演示内容"})
        j = self.upload("资料.zip", raw, "archived")
        self.assertEqual(Path(j["staged_path"]).read_bytes(), raw)
        self.assertEqual(j["suggestion"]["doc_type"], "RPT-DJ")
        package = self.post(f"projects/{p['id']}/package")
        with zipfile.ZipFile(package["path"]) as z:
            manifest = z.read(next(n for n in z.namelist() if n.endswith("文件清单.csv")))
            self.assertIn(hashlib.sha256(raw).hexdigest().encode(), manifest)

    def test_unpack(self):
        p = self.project("PRJ-2026-105")
        raw = bundle({"会议纪要.txt":"甲", "项目周报.txt":"乙"})
        self.post("settings", archive_mode="unpack")
        try:
            j = self.upload("示例合集.zip", raw, "unpacked", project_id=p["id"])
            self.assertEqual(j["result"]["count"], 2)
            self.assertEqual(Path(j["staged_path"]).read_bytes(), raw)
            children = [x for x in self.api("jobs") if x["batch_id"] == "zip:"+str(j["id"])]
            self.assertEqual([x["status"] for x in children], ["archived"]*2)
        finally:
            self.post("settings", archive_mode="whole")

    def test_source(self):
        src = Path.home() / "模拟来源.txt"
        src.write_text("无项目信息的副本")
        source = {"id":"demo", "name":"测试目录"}
        m.source_watcher.import_file(src, source)
        self.idle()
        self.assertTrue(src.is_file())
        self.assertIsNone(m.source_watcher.import_file(src, source))
        job = self.api("jobs")[0]
        self.assertEqual(job["status"], "ignored")
        self.post(f"jobs/{job['id']}/reimport")
        self.idle()
        self.assertEqual(self.api("jobs")[0]["status"], "unmatched")
        self.assertEqual(src.read_text(), "无项目信息的副本")

    def test_type(self):
        p = self.project("PRJ-2026-106")
        self.post("types", code="KO-SXD", name="服务生效单", stage="02_项目启动")
        j = self.upload("服务生效单.txt", b"new-kind", "archived", project_id=p["id"])
        self.assertEqual(j["suggestion"]["doc_type"], "KO-SXD")
        self.assertEqual(self.client.delete("/api/types/KO-SXD").status_code, 400)
        self.api("types/KO-SXD", "PUT", json={"enabled":False})

    def test_pending(self):
        p = self.project("PRJ-2026-107")
        j = self.upload("无类型材料.txt", b"pending-fixture", "pending_review", project_id=p["id"])
        new = config.review_dir() / "PRJ-2026-107_会议纪要.txt"
        Path(j["staged_path"]).rename(new)
        self.post(f"jobs/{j['id']}/rerun")
        self.idle()
        self.assertEqual(self.api("jobs")[0]["status"], "archived")


    def test_inbox(self):
        self.project("PRJ-2026-108")
        src = config.inbox() / "批次" / "PRJ-2026-108_会议纪要.txt"
        src.parent.mkdir()
        src.write_text("收件箱批次")
        self.assertGreaterEqual(self.post("scan")["found"], 1)
        m.watcher._flush()
        self.idle()
        self.assertFalse(src.exists())
        self.assertEqual(self.api("jobs")[0]["status"], "archived")

    def test_learning(self):
        p = self.project("PRJ-2026-109")
        self.post("settings", learn_enabled=True)
        try:
            for n in (1, 2):
                j = self.upload(f"青柠门户-{n}.txt", f"sample {n}".encode(), "unmatched")
                self.post(f"jobs/{j['id']}/confirm", project_id=p["id"], doc_type="PM-WR")
            r = m.db.one("SELECT * FROM rules WHERE source='auto' AND project_id=?", (p["id"],))
            self.assertIsNotNone(r)
            self.assertIn(r["pattern"], "青柠门户")
            self.api(f"rules/{r['id']}", "PUT", json={"enabled":False})
            self.api(f"rules/{r['id']}", "DELETE")
        finally:
            self.post("settings", learn_enabled=False)

    def test_merge(self):
        keep = self.project("PRJ-2026-110")
        other = self.project("PRJ-2026-111")
        j = self.upload("PRJ-2026-111_会议纪要.txt", b"merge", "archived")
        result = self.post("tidy/merge", groups=[{"target":keep["customer_id"], "customers":[other["customer_id"]]}])
        self.assertEqual((result["customers"], result["error_count"]), (1, 0))
        f = m.db.one("SELECT * FROM files WHERE job_id=?", (j["id"],))
        self.assertEqual(Path(f["archive_path"]).read_bytes(), b"merge")
        self.assertIn(keep["customer_dir"], Path(f["archive_path"]).parts)

    def test_docx(self):
        from docx import Document
        from app import extract
        f = Path.home()/"样例.docx"
        doc = Document()
        doc.add_paragraph("示例文档标题")
        doc.save(f)
        self.assertIn("示例文档标题", extract.extract(f)["text"])

    def test_xlsx(self):
        from openpyxl import Workbook
        wb = Workbook()
        wb.active.append(["项目编号", "客户名称", "项目名称"])
        wb.active.append(["XLS-2026-112", "虚构公司", "虚构项目"])
        buf = io.BytesIO()
        wb.save(buf)
        r = self.api("projects/import", "POST", files={"file":("项目.xlsx",buf.getvalue())})
        self.assertEqual(r["created"], 1)

    def test_series(self):
        self.project("PRJ-2026-113")
        for content in (b"weekly1", b"weekly2"):
            j = self.upload("PRJ-2026-113_项目周报.txt", content, "archived")
            self.assertEqual(j["result"]["replaced"], "")
        self.assertEqual(len(self.api("search", params={"q":"PRJ-2026-113"})), 2)

    def test_ai_fallback(self):
        from unittest.mock import patch
        self.project("PRJ-2026-114")
        with patch.object(m.ai,"deepseek_analyze",side_effect=m.ai.AIError("模拟离线")) as model:
            self.post("settings", deepseek_enabled=True, deepseek_api_key="fake-for-test")
            try:
                job = self.upload("PRJ-2026-114_会议纪要.txt", b"mock-fallback", "archived")
                model.assert_called_once()
                self.assertTrue(any("模拟离线" in msg for msg in job["suggestion"]["errors"]))
            finally:
                self.post("settings", deepseek_enabled=False, deepseek_api_key="")


class Optional(Base):
    def test_ocr(self):
        self.assertTrue(self.post("settings/test/ocr")["ok"])

    def test_7z(self):
        import py7zr
        self.project("PRJ-2026-115")
        buf = io.BytesIO()
        with py7zr.SevenZipFile(buf, "w") as z:
            z.writestr(b"dummy 7zip", "PRJ-2026-115_会议纪要.txt")
        j = self.upload("资料.7z", buf.getvalue(), "archived")
        self.assertEqual(Path(j["staged_path"]).read_bytes(), buf.getvalue())

    def test_aes_zip(self):
        import pyzipper
        buf = io.BytesIO()
        with pyzipper.AESZipFile(buf, "w", encryption=pyzipper.WZ_AES) as z:
            z.setpassword(b"demo")
            z.writestr("示例.txt", b"test")
        j = self.upload("演示加密.zip", buf.getvalue(), "unmatched")
        self.assertEqual(j["suggestion"]["archive"]["status"], "password")
        result = self.post(f"jobs/{j['id']}/unpack", password="demo", remember=False)
        self.idle()
        self.assertEqual(result["count"], 1)
        self.assertEqual(self.api("settings")["archive_passwords_count"], 0)


class Risks(Base):
    """期望的安全行为。原始 1.6.4 不能满足这些断言，单独运行以复现。"""

    def test_number_prefix(self):
        long = self.project("PRJ-2026-7011")
        self.project("PRJ-2026-701")
        j = self.upload("PRJ-2026-7011_会议纪要.txt", b"prefix", "archived")
        self.assertEqual(j["suggestion"]["project_id"], long["id"], j["suggestion"]["evidence"])

    def test_mixed_zip(self):
        self.project("PRJ-2026-702")
        self.project("PRJ-2026-703")
        raw = bundle({"PRJ-2026-702_会议纪要.txt":"甲", "PRJ-2026-703_会议纪要.txt":"乙"})
        self.upload("混合会议材料.zip", raw, "pending_review")

    def test_rename_undo(self):
        p = self.project("PRJ-2026-704")
        j = self.upload("PRJ-2026-704_会议纪要.txt", b"rename", "archived")
        self.api(f"projects/{p['id']}", "PUT", json=dict(project_no=p["project_no"],
                 customer_id=p["customer_id"], name=p["name"], short_name="变更后的简称"))
        current = self.api("jobs")[0]
        self.assertTrue(Path(current["staged_path"]).is_file())
        self.post(f"jobs/{j['id']}/undo")
        self.assertEqual((config.review_dir()/j["original_name"]).read_bytes(), b"rename")

    def test_relocate(self):
        self.project("PRJ-2026-705")
        j = self.upload("PRJ-2026-705_会议纪要.txt", b"relocate", "archived")
        old, new = config.root(), Path.home()/"已搬迁"
        rel = Path(j["staged_path"]).relative_to(old)
        old.rename(new)
        try:
            self.post("settings", archive_root=str(new))
            self.assertEqual((new/rel).read_bytes(), b"relocate")
            hit = self.api("search", params={"q":"PRJ-2026-705"})[0]
            self.assertEqual(hit["archive_path"], str(new/rel))
        finally:
            new.rename(old)
            self.post("settings", archive_root=str(old))

    def test_changed_while_pending(self):
        p = self.project("PRJ-2026-706")
        j = self.upload("修改前.txt", b"before", "pending_review", project_id=p["id"])
        Path(j["staged_path"]).write_bytes(b"after")
        r = self.post(f"jobs/{j['id']}/confirm", project_id=p["id"], doc_type="PM-MOM")
        file = m.db.one("SELECT * FROM files WHERE id=?", (r["file_id"],))
        self.assertEqual(file["sha256"], hashlib.sha256(Path(file["archive_path"]).read_bytes()).hexdigest())

    def test_undo_status(self):
        self.project("PRJ-2026-707")
        self.upload("PRJ-2026-707_等保测评报告_草稿.txt", b"draft", "archived")
        j = self.upload("PRJ-2026-707_等保测评报告_正式.txt", b"final", "archived")
        self.assertEqual(j["result"]["replaced"], "V0.1")
        self.post(f"jobs/{j['id']}/undo")
        d = m.db.one("SELECT d.* FROM documents d JOIN files f ON f.document_id=d.id WHERE f.job_id=?", (j["id"],))
        self.assertEqual((d["current_version"], d["status"]), ("V0.1", "草稿"))



class Release(Base):
    def test_batch_and_quality(self):
        p = self.project("PRJ-2026-821")
        start = self.api("quality")["preset"]
        items = []
        for n in (1, 2):
            j = self.upload(f"花园材料{n}.txt", f"bulk{n}".encode(), "pending_review", project_id=p["id"])
            items.append(dict(job_id=j["id"], project_id=p["id"], doc_type="PM-MOM",
                              title=f"花园纪要{n}", expected_sha=j["sha256"]))
        result = self.post("review/preview", items=items)
        self.assertEqual(result["success"], 2, result)
        for item, row in zip(items, result["items"]):
            item["expected_document"] = row["preview"]["expected_document"]
        result = self.post("review/confirm", items=items + items[:1])
        self.assertEqual(result["success"], 2, result)
        self.assertFalse(result["items"][-1]["ok"])
        self.assertEqual(self.api("quality")["preset"], start + 2)

    def test_delivery_rules(self):
        p = self.project("PRJ-2026-822")
        jobs = [self.upload("PRJ-2026-822_" + name + ".txt", f"delivery{n}".encode(), "archived")
                for n,name in enumerate(["会议纪要","项目周报_草稿","人员清单","等保测评报告","等保测评报告"])]
        ids = [j["file_id"] for j in jobs]
        route = f"projects/{p['id']}/delivery"
        for invalid in ([ids[1]], [ids[2]], [ids[3]], [], [ids[0],ids[0]]):
            self.assertEqual(self.client.post("/api/"+route, json={"files":invalid}).status_code, 400)
        pack = self.post(route, files=[ids[0],ids[2],ids[4]], allow_sensitive=True)
        with zipfile.ZipFile(pack["path"]) as z:
            self.assertEqual(len(z.namelist()), 4)
            self.assertFalse(any("PRJ-" in name for name in z.namelist()))
            self.assertEqual({z.read(n) for n in z.namelist() if n.endswith(".txt")},
                             {b"delivery0",b"delivery2",b"delivery4"})
            manifest = z.read("交付文件/文件清单.csv")
            self.assertIn(hashlib.sha256(b"delivery4").hexdigest().encode(), manifest)

    def test_version_compare(self):
        p = self.project("PRJ-2026-823")
        a = self.upload("PRJ-2026-823_等保测评报告.txt", b"compare1", "archived")
        j = self.upload("未知资料甲.txt", b"compare2", "pending_review", project_id=p["id"])
        body = dict(project_id=p["id"], doc_type="RPT-DJ", title=a["suggestion"]["title"])
        plan = self.post("preview-name", **body, ext=".txt")
        self.assertEqual(plan["previous"]["id"], a["file_id"])
        self.assertEqual(plan["version"], "V1.1")
        self.assertIsNone(self.post("preview-name", **body, independent=True)["previous"])
        self.post(f"jobs/{j['id']}/confirm", **body, independent=True)
        self.assertEqual(len(m.db.q("SELECT id FROM documents WHERE project_id=?", (p["id"],))), 2)

    def test_private_and_volatile(self):
        from unittest.mock import patch
        p = self.post("projects",project_no="PRJ-2026-824",customer_short="紫苏",local_only=True)
        self.post("settings",session_secrets=True,deepseek_enabled=True,deepseek_api_key="demo-private-key",
                  archive_passwords=["demo-volatile"],jev_enabled=True,jev_api_key="demo-fake")
        try:
            with patch.object(m.ai, "deepseek_analyze") as ds, patch.object(m.ai, "jev_classify") as jev:
                self.upload("文档私有.txt", b"local-sample", "pending_review", project_id=p["id"])
                self.upload("孤立材料.txt", b"another-local", "unmatched")
                self.post("settings",local_only=True)
                self.assertEqual(self.client.post("/api/settings/test/deepseek").status_code, 400)
                self.assertFalse(ds.called or jev.called)
            self.assertNotIn("demo-",config.SETTINGS_FILE.read_text())
            self.assertTrue(self.api("settings")["archive_passwords_count"])
        finally:
            self.post("settings",deepseek_enabled=False,deepseek_api_key="",jev_enabled=False,jev_api_key="",
                      archive_passwords=[],session_secrets=False,local_only=False)
            self.api(f"projects/{p['id']}", "PUT", json=dict(project_no=p["project_no"],
                     customer_id=p["customer_id"], local_only=False))

    def test_ai_log_redaction(self):
        from unittest.mock import patch
        p = self.project("PRJ-2026-825")
        self.post("settings",deepseek_enabled=True,deepseek_api_key="dummy")
        try:
            with patch.object(m.ai, "deepseek_analyze", return_value=({"title":"示例标题"}, {"input":"私有正文"}, {}, 5)):
                j = self.upload("示例项目周报.txt", b"ai-redaction", "archived", project_id=p["id"])
            result = m.db.one("SELECT request,response FROM ai_calls WHERE job_id=?", (j["id"],))
            self.assertEqual(result, {"request":"{}", "response":"{}"})
            self.post("privacy/clear")
            self.assertIsNone(m.db.one("SELECT id FROM ai_calls"))
        finally:
            self.post("settings",deepseek_enabled=False,deepseek_api_key="")

    def test_text_search_and_reset(self):
        p = self.project("PRJ-2026-826")
        self.upload("测试报告会议纪要.txt", ("序言"*3200+"沧海明珠终章").encode(), "archived", project_id=p["id"])
        def search(q,scope):
            return self.api("search", params={"q":q,"scope":scope})
        for attempt in range(2):
            end = time.monotonic() + 10
            while not search("沧海明珠","body") and time.monotonic() < end:
                time.sleep(.05)
            self.assertTrue(search("沧海明珠","body"))
            self.assertTrue(search("明珠","body"))
            self.assertTrue(search("明珠 终章","body"))
            self.assertFalse(search("明珠 金凤","body"))
            self.assertTrue(search("PRJ-2026-826 终章","all"))
            self.assertFalse(search("沧海明珠","name"))
            self.post("settings",fulltext_enabled=False)
            self.assertFalse(search("沧海明珠","body"))
            self.assertEqual(m.db.one("SELECT count(*) n FROM contents")["n"],0)
            self.post("settings",fulltext_enabled=True)

    def test_content_changed(self):
        p = self.project("PRJ-2026-827")
        j = self.upload("文档修改.txt", b"write-a", "pending_review", project_id=p["id"])
        src = Path(j["staged_path"])
        src.write_bytes(b"write-b")
        response = self.client.post(f"/api/jobs/{j['id']}/confirm",
                  json=dict(project_id=p["id"],doc_type="PM-MOM",expected_sha=j["sha256"]))
        self.assertEqual(response.status_code, 400)
        self.assertTrue(src.exists())
        self.post(f"jobs/{j['id']}/rerun")
        self.idle()
        self.assertEqual(self.api("jobs")[0]["sha256"],hashlib.sha256(b"write-b").hexdigest())

    def test_failed_move(self):
        from unittest.mock import patch
        p = self.project("PRJ-2026-828")
        a = self.upload("PRJ-2026-828_等保测评报告.txt", b"move-a", "archived")
        j = self.upload("文档移动.txt", b"move-b", "pending_review", project_id=p["id"])
        insert = m.db.insert
        def failure(table, row):
            if table == "files":
                raise OSError("模拟数据库写入失败")
            return insert(table,row)
        with patch.object(m.db, "insert",side_effect=failure), self.assertRaises(OSError):
            m.pipeline.confirm(j["id"],dict(project_id=p["id"],doc_type="RPT-DJ",title=a["suggestion"]["title"]))
        self.assertEqual(Path(a["staged_path"]).read_bytes(),b"move-a")
        self.assertEqual(Path(j["staged_path"]).read_bytes(),b"move-b")
        self.assertEqual(m.db.one("SELECT state FROM files WHERE id=?", (a["file_id"],))["state"], "archived")
        self.assertFalse((config.DATA_DIR/"pending-move.json").exists())

    def test_failed_migration(self):
        self.project("PRJ-2026-829")
        j = self.upload("PRJ-2026-829_会议纪要.txt", b"old-root", "archived")
        old = config.root()
        target = Path.home()/"不完整的库"
        target.mkdir()
        self.assertEqual(self.client.post("/api/settings",json={"archive_root":str(target)}).status_code,400)
        self.assertEqual(old,config.root())
        self.assertEqual(Path(j["staged_path"]).read_bytes(),b"old-root")

    def test_crash_recovery(self):
        import json
        a,b = config.root()/"日志前",config.root()/"日志后"
        b.write_bytes(b"journal")
        log = config.DATA_DIR/"pending-move.json"
        log.write_text(json.dumps(dict(token="demo",moves=[[str(a),str(b),hashlib.sha256(b"journal").hexdigest()]])))
        m.storage.recover(m.db)
        self.assertEqual(a.read_bytes(),b"journal")
        self.assertFalse(log.exists())

    def test_paging(self):
        with m.db.atomic():
            for i in range(250):
                m.db.insert("jobs", dict(status="ignored",source="分页演练",original_name=f"分页{i}.txt"))
        rows=[]
        for offset in range(0,250,40):
            page=self.api("jobs",params=dict(status="ignored",paged=True,offset=offset,limit=40))
            self.assertGreaterEqual(page["total"],250)
            rows.extend(x["id"] for x in page["items"])
        self.assertGreaterEqual(len(set(rows)),250)


    def test_quality_correction(self):
        p = self.project("PRJ-2026-830")
        before = self.api("quality")["total"]
        old = config.get("auto_threshold")
        try:
            self.post("settings",auto_threshold=0.99)
            j = self.upload("PRJ-2026-830_会议纪要.txt", b"verify-judgement", "pending_review")
        finally:
            self.post("settings",auto_threshold=old)
        self.assertEqual(j["suggestion"]["doc_type"], "PM-MOM")
        self.post(f"jobs/{j['id']}/confirm", project_id=p["id"], doc_type="RPT-DJ")
        after = self.api("quality")["total"]
        self.assertEqual([after[k]-before[k] for k in ("n","project","kind","both")], [1,1,0,0])
        self.post(f"jobs/{j['id']}/undo")
        self.assertEqual(self.api("quality")["total"], before)

    def test_labeled_replay(self):
        a = self.project("PRJ-2026-851")
        b = self.post("projects",project_no="PRJ-2026-8512",customer_id=a["customer_id"],name="玉兰示例")
        cases = [
            ("prj-2026-8512_会议纪要.txt", "样本甲", b, "PM-MOM"),
            ("PRJ-2026-851_项目周报.txt", "样本乙", a, "PM-WR"),
            ("工作日报.txt", "项目编号PRJ-2026-8512主题", b, "PM-WR"),
            ("等保测评报告.txt", "项目编号 PRJ-2026-851", a, "RPT-DJ"),
            ("PRJ-2026-8512验收单.txt","样本丙", b, "ACC-SIGN"),
        ]
        for name, text, project, code in cases:
            with self.subTest(name=name):
                path = Path.home()/name
                path.write_text(text)
                sug = m.pipeline.analyze(path,m.Task(path=str(path)),0)
                self.assertEqual((sug["project_id"],sug["doc_type"]),(project["id"],code))
        old = config.get("auto_threshold")
        try:
            self.post("settings",auto_threshold=0.01)
            j = self.upload("PRJ-2026-851_项目周报.txt", b"conflicting-preset", "pending_review", project_id=b["id"])
            self.assertTrue(j["suggestion"]["conflicts"])
            raw = bundle({**{f"PRJ-2026-851_项目周报{i}.txt":"内容" for i in range(65)},
                          "PRJ-2026-8512_项目周报.txt":"另一项目"})
            j = self.upload("例会纪要材料.zip",raw,"pending_review")
            self.assertEqual(len(j["suggestion"]["conflicts"]),2)
        finally:
            self.post("settings",auto_threshold=old)

    def test_stale_version(self):
        p = self.project("PRJ-2026-832")
        a = self.upload("PRJ-2026-832_等保测评报告.txt", b"stable-a", "archived")
        body = dict(project_id=p["id"], doc_type="RPT-DJ", title=a["suggestion"]["title"],version="V1.0")
        plan = self.post("preview-name", **body, ext=".txt")
        self.assertEqual(plan["expected_file"], a["file_id"])
        for n in (1,2):
            j = self.upload(f"交接原件{n}.txt", f"stable-{n}".encode(), "pending_review", project_id=p["id"])
            resp = self.client.post(f"/api/jobs/{j['id']}/confirm",json={**body,
                **{k:v for k,v in plan.items() if k.startswith("expected_")}})
            self.assertEqual(resp.status_code, 200 if n==1 else 400, resp.text[:200])
        self.assertTrue(Path(j["staged_path"]).exists())

    def test_history_increment(self):
        p = self.project("PRJ-2026-831")
        history = m.pipeline.history
        name = "紫萱调度平台会议纪要.txt"
        self.upload(name, b"history-first", "archived",project_id=p["id"])
        self.assertEqual(history.suggest(name,"","",{p["id"]})["project_id"],p["id"])
        old = history.docs[-1]
        b = self.upload("蔷薇业务系统会议纪要.txt", b"history-next", "archived", project_id=p["id"])
        history.refresh()
        self.assertIs(history.docs[-2],old)
        self.post(f"jobs/{b['id']}/undo")
        history.refresh()
        self.assertEqual(history.docs[-1]["id"],old["id"])
        self.assertFalse(any(x["id"]==b["file_id"] for x in history.docs))


class Gemini(Base):
    def setUp(self):
        from unittest.mock import patch
        import os
        env = patch.dict(os.environ, {"GEMINI_API_KEY":""})
        env.start()
        self.addCleanup(env.stop)
        self.post("settings",gemini_enabled=True,gemini_api_key="local-test-placeholder",local_only=False)
        self.addCleanup(self.post, "settings",gemini_enabled=False,gemini_api_key="",gemini_consensus=False,
                        local_only=False,jev_enabled=False,jev_api_key="",deepseek_enabled=False,deepseek_api_key="")
        self.chosen = {"doc_type":"PM-MOM", "status":"正式", "kind":"minutes"}
        self.sensitive = .05
        self.score = .98
        self.calls = []
        mock = patch.object(m.gemini.httpx, "post", side_effect=self.reply)
        self.http = mock.start()
        self.addCleanup(mock.stop)

    def reply(self, url, **kwargs):
        self.calls.append((url,kwargs))
        answers = {}
        for field,q in kwargs["json"]["questions"].items():
            if q["type"] == "noul":
                answers[field] = dict(type="noul",noul=self.sensitive)
                continue
            choice = self.chosen.get(field,"unknown")
            keys = q["criteria"]
            probs = {k:(self.score if k==choice else (1-self.score)/(len(keys)-1)) for k in keys}
            answers[field] = dict(type="choice",choice=choice,probabilities=probs,confidence=self.score)
        return m.gemini.httpx.Response(200,json={"answers":answers})

    def test_configuration(self):
        s=self.api("settings")
        self.assertTrue(s["gemini_session"])
        self.assertNotIn("gemini_api_key",s)
        self.assertNotIn("local-test-placeholder",config.SETTINGS_FILE.read_text())
        self.assertTrue(self.api("state")["ai"]["gemini"])
        self.assertTrue(self.post("settings/test/gemini")["sample_ok"])
        endpoint, req = self.calls[-1]
        self.assertEqual(endpoint, "https://generativelanguage.googleapis.com/v1beta/decisions")
        self.assertEqual(req["headers"]["x-goog-api-key"],"local-test-placeholder")
        self.assertEqual(req["json"]["model"],"gemini-decision-2")
        self.assertNotIn("local-test-placeholder",repr(req["json"]))
        self.assertEqual(list(req["json"]["questions"]),["kind"])
        self.post("settings",gemini_api_key="")
        self.assertFalse(self.api("state")["ai"]["gemini"])
        self.assertEqual(self.client.post("/api/settings/test/gemini").status_code,502)
        self.assertEqual(len(self.calls),1)

    def test_review_and_raw_metrics(self):
        p = self.post("projects",project_no="PRJ-2026-901",customer_short="松杉",name="流云天台")
        self.chosen["project"]="p"+str(p["id"])
        before=self.api("quality")["gemini"]
        j = self.upload("流云天台手写内容.txt", b"anonymous-review", "pending_review")
        sug = j["suggestion"]
        self.assertEqual((sug["project_id"],sug["doc_type"],sug["method"]),(p["id"],"PM-MOM","Gemini Decision 2"))
        self.assertTrue(sug["review_required"])
        self.assertEqual(len(self.calls),1)
        self.assertEqual(set(self.calls[0][1]["json"]["questions"]),{"project","doc_type","status","sensitive"})
        self.post(f"jobs/{j['id']}/confirm",project_id=p["id"],doc_type="PM-WR")
        after=self.api("quality")["gemini"]
        self.assertEqual([after[k]-before[k] for k in ("project_n","project","kind_n","kind")],[1,1,1,0])
        log=m.db.one("SELECT * FROM ai_calls WHERE job_id=?",(j["id"],))
        self.assertEqual((log["provider"],log["request"],log["response"]),("gemini","{}","{}"))

    def test_lock_and_sensitive(self):
        p = self.project("PRJ-2026-902")
        self.sensitive=.90
        self.post("settings",gemini_consensus=True)
        j=self.upload("内容待定_草稿.txt", b"g-locked", "pending_review",project_id=p["id"])
        self.assertNotIn("project",self.calls[-1][1]["json"]["questions"])
        self.assertEqual((j["suggestion"]["status"],j["suggestion"]["sensitivity"]),("草稿","高"))
        self.assertEqual(j["suggestion"]["project_id"],p["id"])
        self.upload("PRJ-2026-902_会议纪要.txt",b"g-local", "archived")
        self.upload("人员清单.txt",b"g-high-risk","unmatched")
        self.assertEqual(len(self.calls),1)

    def test_privacy(self):
        p = self.project("PRJ-2026-903")
        private = self.post("projects",project_no="PRJ-2026-904", customer_short="星野机密",local_only=True)
        try:
            self.upload("机密文件.txt",b"private-g","pending_review",project_id=private["id"])
            self.upload("无项目材料.txt",b"unknown-g","unmatched")
            self.upload("PRJ-2026-904_会议纪要.txt",b"conflict-g","pending_review",project_id=p["id"])
            self.post("settings",local_only=True)
            self.upload("未命名文稿.txt",b"global-g","pending_review",project_id=p["id"])
            self.assertEqual(self.client.post("/api/settings/test/gemini").status_code,400)
            self.http.assert_not_called()
        finally:
            self.api(f"projects/{private['id']}", "PUT",json=dict(project_no=private["project_no"],
                     customer_id=private["customer_id"], local_only=False))

    def test_agreement(self):
        p=self.project("PRJ-2026-905")
        self.post("settings",gemini_consensus=True)
        a=self.upload("内容甲.txt","会议纪要\n甲项".encode(),"archived", project_id=p["id"])
        self.assertFalse(a["suggestion"]["review_required"])
        self.chosen["doc_type"]="PM-WR"
        b=self.upload("内容乙.txt","会议纪要\n乙项".encode(),"pending_review", project_id=p["id"])
        self.assertEqual(b["suggestion"]["doc_type"],"PM-MOM")
        self.assertTrue(b["suggestion"]["review_required"])
        self.score=.55
        c=self.upload("内容丙.txt",b"low-probability","pending_review",project_id=p["id"])
        self.assertIsNone(c["suggestion"]["gemini"]["doc_type"])

    def test_no_reroute(self):
        from unittest.mock import patch
        p=self.project("PRJ-2026-906")
        self.post("settings",jev_enabled=True,jev_api_key="fake",deepseek_enabled=True,deepseek_api_key="fake")
        self.http.side_effect=None
        self.http.return_value=m.gemini.httpx.Response(429,text="echo-local-test-placeholder")
        with patch.object(m.ai,"jev_classify") as jev, patch.object(m.ai,"deepseek_analyze",return_value=({}, {}, {}, 2)) as ds:
            j=self.upload("限流样本.txt",b"limit-g","pending_review",project_id=p["id"])
            jev.assert_not_called()
            self.assertEqual(len(ds.call_args.args),4)
            self.assertIn("429",str(j["suggestion"]["errors"]))
            self.assertNotIn("local-test-placeholder",str(j))
        self.http.return_value=m.gemini.httpx.Response(200,json={"answers":{"kind":{"type":"choice","choice":"invented","probabilities":{"invented":1}}}})
        self.assertEqual(self.client.post("/api/settings/test/gemini").status_code,502)

    def test_shortlist_and_omissions(self):
        rows=[dict(id=i,project_no=str(i),customer_short="匿名客户",name="春藤工程"+str(i),short_name="春藤"+str(i),
                   local_only=(i==3)) for i in range(60)]
        m.gemini.classify("模拟文件.txt","匿名客户"+"文"*8000,rows,59)
        data=self.calls[-1][1]["json"]
        choices=data["questions"]["project"]["criteria"]
        self.assertEqual(len(choices),17)
        self.assertIn("p59",choices)
        self.assertNotIn("p3",choices)
        self.assertLess(len(data["input"]),4100)
        self.assertNotIn("uri",data)
        m.gemini.classify("无关文件.txt","内容缺失",rows)
        self.assertNotIn("project",self.calls[-1][1]["json"]["questions"])
        self.assertFalse(self.api("state")["ai"]["jev"])


class CRM(Base):
    def test_only_new_projects(self):
        p = self.project("PRJ-CRM-991")
        sample = [
            {"project_code":"prj-crm-991","name":"改名请求","customer":"另一客户"},
            {"project_code":"PRJ-CRM-992","name":"资料项目","customer":p["customer_full"],
             "category":"安全咨询","stage":"结项"},
            {"project_code":"PRJ-CRM-992","name":"重复行","customer":"另一客户"},
            {"project_code":"../错误","name":"路径符号","customer":"虚构客户"},
            {"project_code":"PRJ-CRM-993","name":"缺少客户"},
        ]
        result = m.crm.import_missing(m.db, sample)
        self.assertEqual([result[k] for k in ("received","created","skipped","failed")],[5,1,2,2])
        latest = self.api("projects")
        old = next(row for row in latest if row["id"] == p["id"])
        created = next(row for row in latest if row["project_no"] == "PRJ-CRM-992")
        self.assertEqual(old["name"], p["name"])
        self.assertEqual(old["dir_name"], p["dir_name"])
        self.assertEqual((created["customer_id"],created["biz_line"],created["status"]),
                         (p["customer_id"],"安全咨询","已结项"))
        self.assertEqual(m.crm.import_missing(m.db, sample)["created"],0)

    def test_sync_and_login_recovery(self):
        from unittest.mock import patch
        url = "crm/sync"
        self.api(url,"PUT",json={"auto":True})
        self.addCleanup(self.api,url,"PUT",json={"auto":False})
        self.assertTrue(self.api(url)["auto"])
        with patch.object(m.crm,"fetch_projects",side_effect=m.crm.LoginRequired("请扫码")):
            self.post(url)
            deadline = time.monotonic() + 5
            while self.api(url)["busy"]:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.01)
            self.assertEqual(self.api(url)["phase"],"login_required")
        with patch.object(m.crm,"fetch_projects",return_value={
            "items": [{"project_code":"PRJ-CRM-994","name":"测试同步","customer":"虚构客户"}],
            "all_codes": ["PRJ-CRM-994"], "account": "示例"
        }) as fetch:
            self.post(url)
            deadline = time.monotonic() + 5
            while self.api(url)["busy"]:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.01)
            state = self.api(url)
            self.assertEqual(state["phase"], "preview")
            self.assertEqual(state["result"]["new"],1)
            self.assertFalse(any(r["project_no"]=="PRJ-CRM-994" for r in self.api("projects")))
            self.assertEqual(self.client.post("/api/"+url+"/apply",json={"token":"invalid"}).status_code,400)
            self.assertEqual(self.post(url+"/apply",token=state["token"])["result"]["created"],1)
            self.assertGreater(self.api(url)["last"],0)
            fetch.assert_called_once()


    def test_cleanup_mine_with_backup(self):
        from unittest.mock import patch
        import sqlite3
        mine = self.project("PRJ-CRM-995")
        empty = self.project("PRJ-CRM-996")
        archived = self.project("PRJ-CRM-997")
        manual = self.project("PRJ-CRM-998")
        row = self.upload("PRJ-CRM-997_会议纪要.txt", b"unique-crm-cleanup-test", "archived")
        old_path = Path(row["staged_path"])
        self.assertTrue(old_path.is_file())
        path = lambda p: config.root()/p["customer_dir"]/p["dir_name"]
        saved = [dict(project_code=mine["project_no"],name=mine["name"],customer=mine["customer_full"])]
        sample = {"items": saved, "all_codes": [mine["project_no"],empty["project_no"],archived["project_no"]], "account":"样例"}

        def preview():
            with patch.object(m.crm,"fetch_projects",return_value=sample):
                self.post("crm/sync")
                deadline = time.monotonic()+5
                while self.api("crm/sync")["busy"]:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.01)
            state = self.api("crm/sync")
            self.assertEqual(state["phase"],"preview")
            return state

        state = preview()
        candidates = {r["id"]: r for r in state["result"]["candidates"]}
        self.assertEqual(set(candidates), {empty["id"],archived["id"]})
        self.assertFalse(candidates[empty["id"]]["has_data"])
        self.assertTrue(candidates[archived["id"]]["has_data"])

        result = self.post("crm/sync/apply",token=state["token"],cleanup=True)
        self.assertEqual(result["result"]["cleanup"]["removed"],1)
        self.assertFalse(path(empty).exists())
        self.assertTrue(old_path.is_file())
        self.assertTrue(path(manual).is_dir())
        self.assertTrue(path(mine).is_dir())

        state=preview()
        result=self.post("crm/sync/apply",token=state["token"],cleanup=True,with_data=True)["result"]["cleanup"]
        self.assertEqual(result["removed"],1)
        backup=Path(result["backup"])
        self.assertTrue((backup/"恢复清单.json").is_file())
        self.assertFalse(old_path.exists())
        self.assertEqual((backup/"项目目录"/old_path.relative_to(config.root())).read_bytes(),b"unique-crm-cleanup-test")
        self.assertNotIn(archived["id"],{p["id"] for p in self.api("projects")})
        self.assertFalse(self.api("search",params={"q":"PRJ-CRM-997"}))
        self.assertIsNone(m.db.one("SELECT id FROM jobs WHERE id=?",(row["id"],)))
        with sqlite3.connect(backup/"清理前数据库.db") as db:
            self.assertEqual(db.execute("SELECT id FROM projects WHERE id=?",(archived["id"],)).fetchone()[0],archived["id"])
        self.assertEqual(preview()["result"]["candidates"],[])

    def test_scheduler_only_mine(self):
        from unittest.mock import Mock, patch
        previous = {key:config.get(key) for key in ("crm_auto","crm_scope","crm_last_sync")}
        try:
            config.update({"crm_auto":True,"crm_scope":"all","crm_last_sync":time.time()-m.crm.DAILY-1})
            sync=m.crm.Sync(m.db)
            sync.stop_event=Mock()
            sync.stop_event.wait.side_effect=[False,True]
            with patch.object(sync,"launch",return_value=True) as launch:
                sync._schedule()
                launch.assert_called_once_with(False,"mine")
        finally:
            config.update(previous)

    def test_cleanup_rollback(self):
        from unittest.mock import patch
        p = self.project("PRJ-CRM-999")
        folder=config.root()/p["customer_dir"]/p["dir_name"]
        content=folder/"未经登记.txt"
        content.write_bytes(b"keep-me")
        candidates=m.crm.crm_cleanup.plan(m.db, [], [p["project_no"]])
        with patch.object(m.crm.crm_cleanup,"_delete_records",side_effect=ValueError("模拟失败")):
            with self.assertRaises(ValueError):
                m.crm.crm_cleanup.remove(m.db,candidates,[],[p["project_no"]],with_data=True)
        self.assertEqual(content.read_bytes(),b"keep-me")
        self.assertIsNotNone(m.db.one("SELECT id FROM projects WHERE id=?",(p["id"],)))
        with self.assertRaises(ValueError):
            m.crm.crm_cleanup.plan(m.db,[{"project_code":"MISSING"}], [p["project_no"]])



class Benchmark(Base):
    def test_catalog(self):
        import statistics
        import sys
        m.index.stop()
        p = self.project("PRJ-2026-900")
        previous = 0
        for count in (1000,10000,50000):
            with m.db.atomic():
                rows = [(p["id"], f"示例归档{i:06d}", str(config.root()/f"文件{i:06d}.txt")) for i in range(previous+1,count+1)]
                m.db.conn.executemany("INSERT INTO files(project_id,title,archive_path) VALUES (?,?,?)", rows)
                base = m.db.one("SELECT max(id) n FROM files")["n"]-len(rows)
                m.db.conn.executemany("INSERT INTO contents(rowid,body) VALUES (?,?)",
                    ((base+i, "模拟记录 流水号"+str(i+previous).zfill(6)) for i in range(1,len(rows)+1)))
            previous = count
            for scope,q in (("body",f"流水号{count:06d}"),("body","模拟记录 流水号"),("all",f"流水号{count:06d}")):
                timings = []
                for _ in range(3):
                    t = time.perf_counter()
                    result = self.api("search",params=dict(scope=scope,q=q,limit=80))
                    timings.append((time.perf_counter()-t)*1000)
                self.assertEqual(len(result), 80 if " " in q else 1)
                self.assertEqual(result[0]["title"], f"示例归档{count:06d}")
                print(count,scope,q,"median ms",round(statistics.median(timings),1))
            if sys.platform == "darwin":
                import resource
                print("process peak MiB",round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1048576,1))


unittest.main(defaultTest=["Flow","Risks","Release","Gemini","CRM"])
