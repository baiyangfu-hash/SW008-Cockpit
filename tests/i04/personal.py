"""Native desktop caller runs this against the open A window and closed B window."""
import json
import os
import sys
from pathlib import Path
from observe import NAME, checked, digest, record, save, trial

def run(scratch,bundle,out,request_a,request_b):
    root_a=scratch/'A/同名 工程'
    root_b=scratch/'B/同名 工程'
    exe=bundle/'runtime/python.exe'
    cli=[exe,'-I','-B','-X','utf8',bundle/'trial_cli.py']
    index={}
    r=record()
    r.update(package_sha256=digest(bundle/'SW008-Cockpit-Trial.exe'),requests=[request_a,request_b],
             ordinary_runtime_pointer="not applicable to personal mapping")
    save(out,r)
    for tag,root,request in [('A',root_a,request_a),('B',root_b,request_b)]:
        profile=scratch/('profile-'+tag)
        env=dict(os.environ,USERPROFILE=str(profile),HOME=str(profile),LOCALAPPDATA=str(profile/'AppData/Local'),
                 APPDATA=str(profile/'AppData/Roaming'))
        db,=profile.rglob("continuity.db")
        project,=json.loads(checked([*cli,'-w',root,'project','list','--json'],cwd=root,env=env))
        pid=project['project_id']
        options=[*cli,'-w',root,'--control-root',root]
        ctx=json.loads(checked([*options,'context','resolve','--project-id',pid],cwd=root,env=env))
        assert Path(ctx['control_root'])==root and ctx['subject_project_id']==pid
        drafts=json.loads(checked([*options,'pm','drafts','--project-id',pid],cwd=root,env=env))['drafts']
        assert [item['draft']['request_id'] for item in drafts]==[request]
        r.setdefault('identity',{})[tag]=dict(root=str(root),project=pid,private_db=str(db),request=request,
                                                context=ctx,objective=drafts[0]['draft']['objective'])
        index[tag]=(root,profile,db)
    assert request_a!=request_b and index['A'][2]!=index['B'][2]
    save(out,r)
    operation=['agent','register',NAME]
    trial(r,out,index,'mismatched checkout', [*cli,'-w',root_b,'--control-root',root_a,*operation],root_b,'A','原控制根')
    trial(r,out,index,'agent self-registration', [*cli,'-w',root_a,*operation],root_a,'A','不能登记新 AI',
          env=dict(os.environ,AUTO_PM_AGENT=NAME))
    trial(r,out,index,'synthetic permitted registration', [*cli,'-w',root_a,*operation],root_a,'A',None)
    r['passed']=True
    save(out,r)
if __name__=='__main__':
    run(*map(Path,sys.argv[1:4]),*sys.argv[4:])
