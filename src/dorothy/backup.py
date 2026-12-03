import json
import os
import shutil
import sqlite3
import secrets
from pathlib import Path
from .core import lock, job, digest, atomic_bytes, now

def create(s):
    with lock(s), job(s,'backup'):
        name=now().replace(':','').replace('+','_')+'-'+secrets.token_hex(3)
        pending=s.backups/('.pending-'+name); pending.mkdir(parents=True)
        previous=sorted(p for p in s.backups.iterdir() if p.is_dir() and (p/'manifest.json').exists())
        prior=previous[-1] if previous else None
        for root, target in ((s.home/'config',pending/'config'),(s.storage,pending/'storage')):
            for path in root.rglob('*'):
                if path.is_file() and not any(x in path.parts for x in ('temporary','metadata')):
                    out=target/path.relative_to(root); out.parent.mkdir(parents=True,exist_ok=True)
                    prior_file=prior/out.relative_to(pending) if prior else None
                    if prior_file and prior_file.is_file() and digest(prior_file.read_bytes())==digest(path.read_bytes()):
                        try: os.link(prior_file,out)
                        except OSError: shutil.copy2(path,out)
                    else: shutil.copy2(path,out)
        out=pending/'storage/metadata/core.sqlite'; out.parent.mkdir(parents=True,exist_ok=True)
        src=sqlite3.connect(s.storage/'metadata/core.sqlite'); dst=sqlite3.connect(out)
        try: src.backup(dst)
        finally: dst.close(); src.close()
        manifest={str(p.relative_to(pending)):digest(p.read_bytes()) for p in pending.rglob('*') if p.is_file()}
        atomic_bytes(pending/'manifest.json',json.dumps(manifest,sort_keys=True).encode())
        final=s.backups/name; os.replace(pending,final)
        return dict(path=str(final),files=len(manifest),verification=verify(final),retention='不自动删除；超过保留数时提示用户处理')

def verify(path):
    path=Path(path)
    manifest=json.loads((path/'manifest.json').read_text())
    for name,sha in manifest.items():
        f=(path/name).resolve()
        if not f.is_relative_to(path.resolve()) or not f.is_file() or digest(f.read_bytes())!=sha: raise ValueError('备份文件校验失败')
    db=sqlite3.connect(f'file:{path}/storage/metadata/core.sqlite?mode=ro',uri=True)
    try:
        if db.execute('PRAGMA integrity_check').fetchone()[0]!='ok': raise ValueError('SQLite 备份损坏')
    finally: db.close()
    return dict(status='VERIFIED',files=len(manifest))

def restore_copy(path, target):
    path,target=Path(path),Path(target)
    verify(path)
    if target.exists(): raise ValueError('恢复目的地必须不存在，禁止覆盖现有文件')
    shutil.copytree(path,target)
    return dict(path=str(target),verification=verify(target))

def prune(s, confirm_delete=False):
    """Explicit opt-in deletion of this application's verified backup sets only."""
    keep=s.config['storage']['backup_keep']
    if keep<1: raise ValueError('至少保留一份备份')
    import re
    with lock(s):
        candidates=sorted(p for p in s.backups.iterdir() if p.is_dir() and not p.is_symlink() and re.fullmatch(r'\d{4}-\d{2}-\d{2}T[\d._]+-[0-9a-f]{6}',p.name) and (p/'manifest.json').is_file())
        remove=candidates[:-keep]
        for p in remove: verify(p)
        result=dict(dry_run=not confirm_delete,keep=keep,paths=[str(p) for p in remove])
        if confirm_delete:
            for p in remove: shutil.rmtree(p)
        return result
