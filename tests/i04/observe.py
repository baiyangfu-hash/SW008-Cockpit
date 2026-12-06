"""Read-only observers for disposable I04 fixtures. Only copy-out SQLite connections."""
import hashlib
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

HEAD = "042a3b411d8b15b3df80ac610f157cac8b8c8361"
WHEEL = "d1e214ae39f3fc09aeff485214a974a76256bdef9853352ad44dcf6f7dec196d"
OLD = "f32c64777481d17f756665859b545a6bcffd51d49750d404a69d4bfaa409a1c5"
SIDE = ("", "-wal", "-shm", "-journal")
NAME = "fixtureworker"

def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()

def entries(root, *, skip=()):
    result = {}
    for directory, names, files in os.walk(root):
        names[:] = [n for n in names if n not in skip]
        for name in sorted(files):
            path = Path(directory) / name
            key = path.relative_to(root).as_posix()
            # Native session holds an exclusive lock on its window-registration byte.
            if path.parent.name == "studio-windows" and path.suffix == ".lock":
                result[key] = ["window registration", path.stat().st_size]
            else:
                result[key] = digest(path)
    return result

def command(argv, *, cwd, env=None):
    proc = subprocess.run(list(map(str, argv)), cwd=cwd, env=env, capture_output=True,
                          encoding="utf-8", errors="replace", timeout=90)
    return dict(argv=list(map(str, argv)), cwd=str(cwd), exit=proc.returncode,
                stdout=proc.stdout, stderr=proc.stderr)

def checked(args, *, cwd, env=None):
    r=command(args, cwd=cwd, env=env)
    if r["exit"]: raise RuntimeError(str(r))
    return r["stdout"]

def git(root):
    return {name:checked(["git","--no-optional-locks","-C",root,*args],cwd=root) for name,args in {
        "head":["rev-parse","HEAD"],"refs":["show-ref"],"index":["ls-files","--stage"],
        "status":["status","--porcelain=v1","--untracked-files=all","--ignored"]}.items()}

def ledger(db):
    members=[Path(str(db)+s) for s in SIDE]
    def physical():
        return {s or "main":digest(p) if p.is_file() else None for s,p in zip(SIDE,members)}
    before=physical()
    with tempfile.TemporaryDirectory() as tmp:
        for original in members:
            if original.exists(): shutil.copyfile(original,Path(tmp)/original.name)
        assert before==physical(), "Source changed during passive observation"
        with closing(sqlite3.connect(str(Path(tmp)/db.name))) as c:
            tables={}
            for name, in c.execute("select name from sqlite_master where type='table' order by name"):
                quoted='"'+name.replace('"','""')+'"'
                rows=sorted(json.dumps(list(row),ensure_ascii=False,default=lambda b:b.hex()) for row in c.execute("select * from "+quoted))
                tables[name]=[len(rows),hashlib.sha256(json.dumps(rows).encode()).hexdigest()]
            events=c.execute("select event_hash,event_type,aggregate_id,previous_hash from events order by rowid").fetchall()
            draft=c.execute("select request_id,subject_project_id,objective from planning_drafts order by request_id").fetchall()
            roster=c.execute("select name,registered_by from agent_registry order by name").fetchall() if "agent_registry" in tables else []
    assert before==physical(), "Observation changed original files"
    return dict(location=str(db),files=before,tables=tables,events=events,drafts=draft,roster=roster)

def snapshot(contexts):
    result={}
    for tag,(root,profile,db) in contexts.items():
        # Git commands are read-only. Track working files, configuration and hooks.
        files=entries(root,skip=(".git",".auto-pm","releases"))
        gitfiles={s:digest(root/".git"/s) for s in ("config","HEAD","index") if (root/".git"/s).is_file()}
        private={**{"account/"+k:v for k,v in entries(profile).items()},
                 **{"local/"+k:v for k,v in entries(root/".auto-pm").items()}}
        # Raw application logs may contain local paths. Keep only paths and hashes.
        logs={k:v for k,v in private.items() if k.lower().endswith(".log")}
        result[tag]=dict(root=str(root),git=git(root),gitfiles=gitfiles,hooks=entries(root/".git/hooks"),
                         files=files,private={k:v for k,v in private.items() if k not in logs},
                         logs=logs,ledger=ledger(db))
    return result

def differences(before,after):
    return [k for k in sorted(before.keys() | after.keys()) if before.get(k)!=after.get(k)]

def verdict(before, after, positive, tag):
    for key in before:
        a,b=before[key],after[key]
        for field in ("root","git","gitfiles","hooks","files"):
            assert a[field]==b[field],(key,field)
        db1,db2=a["ledger"],b["ledger"]
        if positive and key==tag:
            assert db1["drafts"]==db2["drafts"] and db1["location"]==db2["location"]
            assert db2["roster"]==sorted([*db1["roster"],(NAME,"no-agent-marker")]),db2["roster"]
            assert db2["events"][:-1]==db1["events"]
            event=db2["events"][-1]
            assert event[1:3]==("AGENT_REGISTERED",NAME)
            if db1["events"]: assert event[3]==db1["events"][-1][0]
            assert set(differences(db1["tables"],db2["tables"]))=={"events","agent_registry"}
            private_diff=differences(a["private"],b["private"])
            assert all(Path(p).name in {Path(db1["location"]).name+s for s in SIDE} for p in private_diff),private_diff
        else:
            assert db1==db2,(key,"ledger")
            assert a["private"]==b["private"],(key,differences(a["private"],b["private"]))

def trial(record, file, contexts, label, argv, cwd, tag, expected, env=None):
    row=dict(case=label,before=snapshot(contexts))
    record["cases"].append(row)
    save(file,record)
    row["call"]=command(argv,cwd=cwd,env=env)
    save(file,record)
    row["after"]=snapshot(contexts)
    row["log_changes"]={key:differences(row["before"][key]["logs"],row["after"][key]["logs"]) for key in contexts}
    save(file, record)
    result=row["call"]
    if expected:
        assert result["exit"]!=0 and expected in result["stderr"],result
    else:
        assert result["exit"]==0 and NAME in result["stdout"],result
    verdict(row["before"],row["after"],not expected,tag)
    row["passed"]=True
    save(file,record)

def save(file, data):
    file.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding="utf-8")

def record():
    return dict(product=HEAD,wheel=WHEEL,environment=platform.platform(),python=sys.version,
                run=os.getenv("GITHUB_RUN_ID"),test_commit=os.getenv("GITHUB_SHA"),cases=[])
