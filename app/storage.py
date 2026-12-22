"""归档和撤销的磁盘操作日志，以及用户已移动目录后的路径校验。"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import config, tidy


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _journal(db):
    return db.path.parent / "pending-move.json"


def _persist(db, plan):
    dest = _journal(db)
    tmp = dest.with_suffix(".tmp")
    with tmp.open("w", encoding="utf8") as out:
        json.dump(plan, out, ensure_ascii=False)
        out.flush()
        os.fsync(out.fileno())
    tmp.replace(dest)


def recover(db):
    """已提交只清理标记，未提交按相反顺序还原。双份或内容不同保留现场。"""
    log = _journal(db)
    if not log.exists():
        return
    plan = json.loads(log.read_text("utf8"))
    token = plan["token"]
    if not db.one("SELECT token FROM completed_moves WHERE token=?", (token,)):
        for a, b, sha in reversed(plan["moves"]):
            src, dst = Path(a), Path(b)
            if sha is None:
                # 目录清理只在同一文件系统上原子改名，不能以复制替代。
                if src.is_dir() and not src.is_symlink() and not dst.exists():
                    continue
                if src.exists() or src.is_symlink() or not dst.is_dir() or dst.is_symlink():
                    raise ValueError(f"中断的项目移动需要人工核查：{log}")
                src.parent.mkdir(parents=True, exist_ok=True)
                os.rename(dst, src)
                continue
            if src.is_file() and not dst.exists():
                continue
            if src.exists() or not dst.is_file() or dst.is_symlink() or digest(dst) != sha:
                raise ValueError(f"中断的归档需要人工核查，已保留文件和日志：{log}")
            src.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(dst), str(src))
    log.unlink()
    db.x("DELETE FROM completed_moves WHERE token=?", (token,))


@contextmanager
def file_changes(db):
    with db.writes:
        recover(db)
        plan = {"token": uuid.uuid4().hex, "moves": []}

        def move(src, dst, expected=None, directory=False):
            if src.is_symlink() or dst.exists() or dst.is_symlink():
                raise ValueError("文件位置已改变，请刷新后重试")
            if directory:
                if not src.is_dir():
                    raise ValueError("项目目录位置已改变，请刷新后重试")
                dst.parent.mkdir(parents=True, exist_ok=True)
                plan["moves"].append([str(src), str(dst), None])
                _persist(db, plan)
                os.rename(src, dst)
                return
            sha = expected or digest(src)
            dst.parent.mkdir(parents=True, exist_ok=True)
            plan["moves"].append([str(src), str(dst), sha])
            _persist(db, plan)
            shutil.move(str(src), str(dst))
            if digest(dst) != sha:
                # 同一任务在移动期间被编辑，原路径为空时把实际文件放回。
                if not src.exists():
                    shutil.move(str(dst), str(src))
                raise ValueError("归档期间文件发生变化，请重新识别")

        try:
            with db.atomic():
                yield move
                if plan["moves"]:
                    db.x("INSERT INTO completed_moves VALUES (?)", (plan["token"],))
        finally:
            recover(db)


def change_root(db, changes):
    """只重连用户已经搬好的目录。预先验证所有在用文件，拒绝部分迁移。"""
    old = config.root().absolute()
    new = Path(changes["archive_root"]).absolute()
    if new == old:
        return config.update(changes)
    if old in new.parents or new in old.parents:
        raise ValueError("新旧归档库不能互相包含")
    for entry in config.get("sources") or []:
        folder = Path(entry["path"]).resolve()
        if folder == new.resolve() or folder in new.resolve().parents or new.resolve() in folder.parents:
            raise ValueError("归档库与文件来源重叠，请先移除重叠的来源")
    with db.writes:
        check = db.q("""SELECT archive_path AS path,sha256 FROM files WHERE state IN ('archived','superseded')
                       UNION ALL SELECT staged_path,sha256 FROM jobs
                       WHERE status IN ('pending_review','unmatched','duplicate','error','unpacked')""")
        for row in check:
            if not row["path"]:
                continue
            try:
                rel = Path(row["path"]).relative_to(old)
            except ValueError:
                continue
            target = new / rel
            if not target.is_file() or new.resolve() not in target.resolve().parents:
                raise ValueError(f"新库缺少文件 {rel}，请先完整复制原库。原配置未变")
            if row["sha256"] and digest(target) != row["sha256"]:
                raise ValueError(f"新库文件内容不一致：{rel}。请核对后再迁移")
        if config.get("inbox_dir") and "inbox_dir" not in changes:
            try:
                changes["inbox_dir"] = str(new / config.inbox().relative_to(old))
            except ValueError:
                pass
        new.mkdir(exist_ok=True, parents=True)
        previous = config.all_settings()
        backup = db.path.parent / "backups"
        backup.mkdir(exist_ok=True)
        db.backup(backup / ("before-move-" + uuid.uuid4().hex + ".db"))
        changes["archive_root"] = str(new)
        try:
            with db.atomic():
                mv = tidy.Mover()
                mv.maps.append((str(old), str(new), True))
                mv.apply(db)
                config.update(changes)
                tidy.P.ensure_all_dirs(db)
        except BaseException:
            config.update(previous)
            raise
