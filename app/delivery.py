"""交付包只接受明确选择的当前正式文件。内部归档包保留全部版本。"""
from __future__ import annotations
import csv
import hashlib
import io
import os
import uuid
import zipfile
from datetime import date
from pathlib import Path

from . import config, naming, projects, standards as S


def base(db, pid):
    proj = projects.get_project(db, pid)
    if not proj:
        raise ValueError("项目不存在")
    folder = config.root() / proj["customer_dir"] / proj["dir_name"]
    if config.root().resolve() not in folder.resolve().parents or not folder.is_dir():
        raise ValueError("请检查项目目录")
    return proj, folder


def options(db, pid):
    _, folder = base(db, pid)
    rows = db.q("""SELECT id,archive_name,archive_path,sha256,size,version,status,sensitivity,doc_type
                FROM files WHERE project_id=? AND state='archived' ORDER BY id DESC""", (pid,))
    result = []
    for row in rows:
        path = Path(row["archive_path"])
        reason = ""
        if row["status"] not in ("正式", "签字"):
            reason = "非正式稿"
        elif S.TYPE_MAP.get(row["doc_type"], {}).get("evidence") or S.EVIDENCE_DIR in path.as_posix():
            reason = "原始证据"
        elif not path.is_file() or path.is_symlink() or folder.resolve() not in path.resolve().parents:
            reason = "文件缺失或位置异常"
        elif S.HISTORY_DIR in path.parts or S.PACKAGE_DIR in path.parts:
            reason = "历史或归档包"
        row["reason"] = reason
        row["sensitive"] = row["sensitivity"] == "高" or row["doc_type"] in S.SENSITIVE_TYPES
        row["external"] = naming.external_name(path.name)
        result.append(row)
    return result


def package(db, pid, selected=None, allow_sensitive=False):
    external = selected is not None
    with db.writes:
        proj, folder = base(db, pid)
        entries = []
        if external:
            rows = {x["id"]: x for x in options(db, pid)}
            if not selected or len(set(selected)) != len(selected):
                raise ValueError("请勾选交付文件，不能重复")
            used = {"文件清单.csv"}
            for fid in selected:
                r = rows.get(fid)
                if not r or r["reason"] or (r["sensitive"] and not allow_sensitive):
                    raise ValueError("选项已失效或含未确认的敏感文件，请重新预览")
                path = Path(r["archive_path"])
                original = Path(r["external"])
                name = original.name
                i = 1
                while name.casefold() in used:
                    i += 1
                    name = f"{original.stem}-{i}{original.suffix}"
                used.add(name.casefold())
                entries.append((path, name, r))
        else:
            lookup = {r["archive_path"]: r for r in db.q(
                "SELECT * FROM files WHERE project_id=? AND state IN ('archived','superseded')", (pid,))}
            for f in sorted(folder.rglob("*")):
                rel = f.relative_to(folder)
                if S.PACKAGE_DIR in rel.parts or any(x.startswith(".") for x in rel.parts):
                    continue
                if f.is_symlink() or not f.is_file() or folder.resolve() not in f.resolve().parents:
                    continue
                entries.append((f, rel.as_posix(), lookup.get(str(f), {})))
        out = folder / S.PACKAGE_DIR
        out.mkdir(exist_ok=True)
        if out.is_symlink() or folder.resolve() not in out.resolve().parents:
            raise ValueError("归档包目录位置异常")
        label = "客户交付" if external else proj["project_no"] + "_归档包"
        path = naming.unique_path(out / f"{label}_{date.today():%Y%m%d}.zip")
        tmp = out / ("." + uuid.uuid4().hex + ".tmp")
        prefix = "交付文件/" if external else folder.name + "/"
        manifest = io.StringIO()
        writer = csv.writer(manifest)
        writer.writerow(["相对路径", "大小(字节)", "SHA-256", "版本", "状态"])
        try:
            with zipfile.ZipFile(tmp, "x", zipfile.ZIP_DEFLATED) as z:
                for source, name, rec in entries:
                    h, size = hashlib.sha256(), 0
                    with source.open("rb") as src, z.open(prefix + name, "w", force_zip64=True) as dst:
                        for chunk in iter(lambda: src.read(1024 * 1024), b""):
                            h.update(chunk)
                            dst.write(chunk)
                            size += len(chunk)
                    if external and rec["sha256"] != h.hexdigest():
                        raise ValueError(f"{source.name} 已变化，请核对后重新归档")
                    writer.writerow([name, size, h.hexdigest(), rec.get("version", ""), rec.get("status", "")])
                manifest_name = "文件清单.csv"
                if prefix + manifest_name in z.namelist():
                    manifest_name = "文渊清单-" + uuid.uuid4().hex[:8] + ".csv"
                z.writestr(prefix + manifest_name, "\ufeff" + manifest.getvalue())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        return {"path": str(path), "name": path.name, "files": len(entries)}
