"""按完整的 CRM 项目清单移出不属于当前账号的本地项目。"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime
from pathlib import Path

from . import config, projects, storage

BACKUP_DIR = ".crm-cleanup"


def code(value):
    return str(value or "").strip().casefold()


def _project_path(row, root):
    path = root / row["customer_dir"] / row["dir_name"]
    if path.parent.parent != root or path.resolve() != path or path.is_symlink():
        raise ValueError("项目目录不在标准库内或存在链接")
    return path


def _contains_files(path):
    if not path.exists():
        return False
    if not path.is_dir():
        raise ValueError("项目路径不是目录")

    def onerror(error):
        raise error

    for base, directories, files in os.walk(path, onerror=onerror, followlinks=False):
        if any(name.lower() not in ("thumbs.db", "desktop.ini", ".ds_store") for name in files):
            return True
        if any((Path(base) / name).resolve() != Path(base) / name for name in directories):
            return True
    return False


def plan(db, mine, all_codes):
    """仅处理 CRM 明确存在且不属于我的项目，保留本地其他项目。"""
    mine_codes = {code(row.get("project_code")) for row in mine}
    visible = {code(no) for no in all_codes}
    if not visible or not mine_codes.issubset(visible) or "" in visible or "" in mine_codes:
        raise ValueError("CRM 项目清单不完整，不能执行清理")
    root = config.root().resolve()
    if not root.is_dir():
        raise ValueError("归档库当前不可访问")
    result = []

    with db.writes:
        counts = {row["project_id"]: row["n"] for row in db.q(
            "SELECT project_id,count(*) n FROM files GROUP BY project_id")}
        docs = {row["project_id"] for row in db.q("SELECT DISTINCT project_id FROM documents")}
        rules = {row["project_id"] for row in db.q("SELECT DISTINCT project_id FROM rules")}
        owners = {}
        active_paths = db.q("""SELECT project_id,archive_path AS path FROM files
                               WHERE state IN ('archived','superseded')
                               UNION ALL SELECT NULL,staged_path FROM jobs
                               WHERE status IN ('processing','pending_review','unmatched','duplicate','error','unpacked')""")
        for record in active_paths:
            if not record["path"]:
                continue
            try:
                relative = Path(record["path"]).resolve().relative_to(root)
            except ValueError:
                continue
            if len(relative.parts) >= 3:
                key = root.joinpath(*relative.parts[:2])
                owners.setdefault(key, set()).add(record["project_id"])
        for row in projects.list_projects(db, counts_needed=False):
            no = code(row["project_no"])
            if no not in visible or no in mine_codes:
                continue
            pid = row["id"]
            files = counts.get(pid, 0)
            entry = {"id": pid, "project_no": row["project_no"], "name": row["name"],
                     "customer": row["customer_short"], "files": files, "has_data": False,
                     "blocked": "", "path": ""}
            try:
                folder = _project_path(row, root)
                entry["path"] = str(folder)
                if owners.get(folder, set()) - {pid}:
                    raise ValueError("目录内有其他项目的归档记录或待处理文件")
                entry["has_data"] = bool(files or pid in docs or pid in rules or _contains_files(folder))
                # 已登记的在用文件必须实际属于将移动的目录。
                for file in db.q("""SELECT archive_path FROM files WHERE project_id=?
                                    AND state IN ('archived','superseded')""", (pid,)):
                    path = Path(file["archive_path"] or "")
                    if folder not in path.resolve().parents or not path.is_file():
                        raise ValueError("有归档文件缺失或位于项目目录之外")
            except (OSError, ValueError) as error:
                entry["blocked"] = str(error) if isinstance(error, ValueError) else "项目目录暂不可访问"
            result.append(entry)
    return result


def _delete_records(db, project_id):
    # 保留收件箱中的文件与其他项目的处理记录。历史记录的完整备份在移出目录。
    jobs = db.q("""SELECT j.id FROM jobs j JOIN files f ON f.id=j.file_id
                    WHERE f.project_id=? AND j.status='archived'""", (project_id,))
    for job in jobs:
        jid = job["id"]
        db.x("DELETE FROM operations WHERE job_id=?", (jid,))
        db.x("DELETE FROM ai_calls WHERE job_id=?", (jid,))
        db.x("UPDATE source_seen SET job_id=NULL WHERE job_id=?", (jid,))
        db.x("DELETE FROM jobs WHERE id=?", (jid,))
    db.x("DELETE FROM contents WHERE rowid IN (SELECT id FROM files WHERE project_id=?)", (project_id,))
    db.x("DELETE FROM indexed WHERE id IN (SELECT id FROM files WHERE project_id=?)", (project_id,))
    db.x("DELETE FROM files WHERE project_id=?", (project_id,))
    db.x("DELETE FROM documents WHERE project_id=?", (project_id,))
    db.x("DELETE FROM rules WHERE project_id=?", (project_id,))
    db.x("DELETE FROM projects WHERE id=?", (project_id,))


def remove(db, candidates, mine, all_codes, with_data=False):
    """重新核对项目及文件状态，将目录完整移入隐藏备份目录后移除数据库记录。"""
    allowed = {item["id"] for item in candidates
               if not item["blocked"] and (with_data or not item["has_data"])}
    if not allowed:
        return {"removed": 0, "kept": len(candidates), "backup": ""}
    root = config.root().resolve()
    with db.writes:
        current = [item for item in plan(db, mine, all_codes)
                   if item["id"] in allowed and not item["blocked"]
                   and (with_data or not item["has_data"])]
        if not current:
            return {"removed": 0, "kept": len(candidates), "backup": ""}
        base = root / BACKUP_DIR
        if base.resolve() != base:
            raise ValueError("清理备份目录位置异常")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        backup = base / stamp
        backup.mkdir(parents=True)
        db.backup(backup / "清理前数据库.db")
        moves = []
        for item in current:
            folder = Path(item["path"])
            moves.append({"project_no": item["project_no"], "source": str(folder),
                          "backup": str(backup / "项目目录" / folder.relative_to(root))})
        (backup / "恢复清单.json").write_text(
            json.dumps(moves, ensure_ascii=False, indent=2), encoding="utf-8")
        with storage.file_changes(db) as move:
            for item, record in zip(current, moves):
                source, destination = Path(record["source"]), Path(record["backup"])
                if source.exists():
                    if not with_data and _contains_files(source):
                        raise ValueError("项目新增了文件，请重新预览")
                    move(source, destination, directory=True)
                _delete_records(db, item["id"])
        db.history_revision += 1
        db.index_event.set()
        # 客户目录只在真正为空时删除，其他项目和客户资料继续保留。
        for record in moves:
            try:
                Path(record["source"]).parent.rmdir()
            except OSError:
                pass
        return {"removed": len(current), "kept": len(candidates) - len(current), "backup": str(backup)}
