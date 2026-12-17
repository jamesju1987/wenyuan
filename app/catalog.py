"""本机正文检索，后台补建存量索引，不占用归档队列。"""
from __future__ import annotations

import sqlite3
import threading
import traceback
from pathlib import Path

from . import config, extract, standards

LIVE = "f.state IN ('archived','superseded')"
TEXT_LIMIT = 250_000


class Catalog:
    def __init__(self, db):
        self.db = db
        self.stop_event = threading.Event()
        self.generation = 0
        self.thread = None
        self.wake = db.index_event
        db.x("CREATE TABLE IF NOT EXISTS indexed(id INTEGER PRIMARY KEY, status TEXT)")
        try:
            db.x("CREATE VIRTUAL TABLE IF NOT EXISTS contents USING fts5(body,tokenize='trigram')")
        except sqlite3.OperationalError:
            db.x("CREATE TABLE IF NOT EXISTS contents(rowid INTEGER PRIMARY KEY,body TEXT)")
        self.fts = "VIRTUAL" in db.one("SELECT sql FROM sqlite_master WHERE name='contents'")["sql"].upper()

    def start(self):
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._loop, name="text-catalog", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.wake.set()
        if self.thread:
            self.thread.join(5)

    def reset(self):
        with self.db.atomic():
            self.generation += 1
            self.db.x("DELETE FROM contents")
            self.db.x("DELETE FROM indexed")
        self.wake.set()

    def status(self):
        row = self.db.one(f"""SELECT count(*) total,count(i.id) processed,
                 coalesce(sum(i.status='ok'),0) searchable,coalesce(sum(i.status='error'),0) errors
                 FROM files f LEFT JOIN indexed i ON i.id=f.id WHERE {LIVE}""")
        return {**row, "enabled": bool(config.get("fulltext_enabled")), "fts": self.fts}

    def _loop(self):
        while not self.stop_event.is_set():
            self.wake.clear()
            try:
                if config.get("fulltext_enabled"):
                    self._sync()
            except Exception:
                traceback.print_exc()
            self.wake.wait(30)

    def _sync(self):
        # 撤销的版本和已合并的副本不再作为搜索内容保存。
        for item in self.db.q(f"""SELECT i.id FROM indexed i LEFT JOIN files f ON f.id=i.id
                                WHERE f.id IS NULL OR NOT ({LIVE})"""):
            with self.db.atomic():
                self.db.x("DELETE FROM contents WHERE rowid=?", (item["id"],))
                self.db.x("DELETE FROM indexed WHERE id=?", (item["id"],))
        generation = self.generation
        after = 0
        while not self.stop_event.is_set() and config.get("fulltext_enabled"):
            rows = self.db.q(f"""SELECT f.id,f.archive_path,f.snippet FROM files f
                          LEFT JOIN indexed i ON f.id=i.id WHERE {LIVE} AND i.id IS NULL
                          AND f.id>? ORDER BY f.id LIMIT 32""", (after,))
            if not rows:
                break
            for row in rows:
                if self.stop_event.is_set() or generation != self.generation:
                    return
                after = row["id"]
                path = Path(row["archive_path"])
                try:
                    if not path.is_file() or config.root().resolve() not in path.resolve().parents:
                        raise OSError("未找到库内文件")
                    info = extract.extract(path, limit=TEXT_LIMIT)
                    body = info["text"] or row["snippet"] or ""
                    status = "ok" if body else ("error" if info.get("error") else "empty")
                except Exception:
                    body, status = "", "error"
                with self.db.atomic():
                    if generation != self.generation or not config.get("fulltext_enabled"):
                        return
                    if not self.db.one(f"SELECT 1 FROM files f WHERE id=? AND archive_path=? AND {LIVE}", (after, str(path))):
                        continue
                    if body:
                        self.db.x("INSERT OR REPLACE INTO contents(rowid,body) VALUES (?,?)", (after, body.lower()))
                    self.db.x("INSERT OR REPLACE INTO indexed VALUES (?,?)", (after, status))

    def _query(self, term):
        if self.fts and len(term) >= 3:
            return 'contents MATCH ?', '"' + term.replace('"', '""') + '"'
        return "instr(body,?)>0", term

    def page(self, terms, limit, offset):
        if not config.get("fulltext_enabled"):
            return []
        # 只取当前页的正文片段。每个关键词均需命中同一版本。
        clauses, values = zip(*(self._query(t) for t in terms))
        where = " AND ".join(f"f.id IN (SELECT rowid FROM contents WHERE {c})" for c in clauses)
        return self.db.q(f"""SELECT f.*,p.project_no,p.short_name AS project_short,p.name AS project_name,
                      p.biz_line,c.short_name AS customer_short,c.full_name AS customer_full,
                      (SELECT substr(body,max(1,instr(body,?)-25),100) FROM contents WHERE rowid=f.id) AS excerpt
                      FROM files f LEFT JOIN projects p ON p.id=f.project_id
                      LEFT JOIN customers c ON c.id=p.customer_id
                      WHERE {LIVE} AND {where} ORDER BY f.id DESC LIMIT ? OFFSET ?""",
                      (terms[0], *values, limit, offset))

    def body_hits(self, term):
        if not config.get("fulltext_enabled"):
            return {}
        clause, value = self._query(term)
        rows = self.db.q(f"""SELECT rowid AS id,substr(body,max(1,instr(body,?)-25),100) AS excerpt
                            FROM contents WHERE {clause}""", (term, value))
        return {r["id"]: r["excerpt"] for r in rows}


def candidates(db, terms, hits, scope):
    # SQL 先过滤不可能的行，保留隔字匹配与“客户名 + 正文”的交叉查询。
    fields = """coalesce(f.archive_name,'')||coalesce(f.title,'')||coalesce(f.original_name,'')||
              coalesce(p.short_name,'')||coalesce(c.short_name,'')||coalesce(p.project_no,'')||
              coalesce(f.summary,'')||coalesce(f.snippet,'')||coalesce(p.name,'')||
              coalesce(c.full_name,'')||coalesce(p.biz_line,'')||coalesce(c.aliases,'')"""
    where = [LIVE]
    args = []
    for t, match in zip(terms, hits):
        cond = []
        if scope != "body":
            # 类型名称由内存中的自定义词典提供。
            if any(t[0] in x["name"].lower() for x in standards.TYPE_MAP.values()):
                continue
            cond.append(f"instr(lower({fields}),?)>0")
            args.append(t[0])
        if match:
            cond.append("f.id IN (" + ",".join(str(int(i)) for i in match) + ")")
        if not cond:
            return []
        where.append("(" + " OR ".join(cond) + ")")
    return db.q("""SELECT f.*, p.project_no, p.short_name AS project_short, p.name AS project_name, p.biz_line,
                  c.short_name AS customer_short, c.full_name AS customer_full, c.aliases AS customer_aliases
                  FROM files f LEFT JOIN projects p ON p.id=f.project_id LEFT JOIN customers c ON c.id=p.customer_id
                  WHERE """ + " AND ".join(where), tuple(args))
