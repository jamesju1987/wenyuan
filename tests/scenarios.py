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


unittest.main(defaultTest="Flow")
