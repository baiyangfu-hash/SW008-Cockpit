"""Exercise a genuine wheel release layout (separate fixture from the personal desktop)."""
import json
import os
import sys
import zipfile
from pathlib import Path
from observe import NAME, OLD, WHEEL, checked, digest, record, save, trial
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.application.core.lease_handover_service import agent_markers

def run(scratch,inputs,out):
    root=scratch/'governed'
    root.mkdir(parents=True)
    profile=scratch/'governance-profile'
    profile.mkdir()
    for key in ('HOME','USERPROFILE','LOCALAPPDATA','APPDATA','XDG_CONFIG_HOME','XDG_DATA_HOME'):
        os.environ[key]=str(profile)
    assert not agent_markers(os.environ), "Expected disposable Actions operator"
    def git(*args):
        return checked(['git','-C',root,*args],cwd=root)
    git('init','-q')
    pid='SW-2099-901'
    project=root/(pid+'_Synthetic')
    project.mkdir()
    (project/'.copier-answers.yml').write_text(json.dumps(dict(project_id=pid,project_name='Synthetic',stack='python')),encoding='utf-8')
    reg=root/'SYS-2026-001_WorkspaceGovernance/workspace_registry.json'
    reg.parent.mkdir()
    reg.write_text(json.dumps(dict(schema_version="workspace-registry.v1", projects=[dict(
        project_id=pid,project_root=project.name,development_root=project.name,runtime_root='runtime')])),encoding='utf-8')
    (root/'.gitignore').write_text('runtime/releases/\n.auto-pm/\n',encoding='utf-8')
    runtime=root/'runtime'
    versions={}
    for v,expected in [('1.3.4',WHEEL),('1.3.3',OLD)]:
        wheel,=inputs.rglob(f'auto_pm-{v}-*.whl')
        assert digest(wheel)==expected
        dest=runtime/'releases'/v
        with zipfile.ZipFile(wheel) as z: z.extractall(dest)
        versions[v]=dict(wheel_sha256=expected,loaded_package=str(dest/'auto_pm/__init__.py'),
                         package_init_sha256=digest(dest/'auto_pm/__init__.py'))
    pointer=runtime/'active_release.json'
    def switch(v):
        pointer.write_text(json.dumps({'release_id':v}),encoding='utf-8')
    switch('1.3.3')
    git('add','.')
    git('-c','user.name=Fixture','-c','user.email=i04@example.invalid','commit','-qm','Synthetic governed fixture')
    service=ContinuityStore(root)
    service.initialize('2099-01-01T00:00:00Z','fixture')
    project_db=service.db_path
    contexts={'G':(root,profile,project_db)}
    cwd=runtime/'releases/1.3.4'
    py=[sys.executable,'-E','-s','-B','-X','utf8']
    cli=[*py,'-m','auto_pm','-w',root]
    loaded=checked([*py,'-c','import auto_pm; print(auto_pm.__file__)'],cwd=cwd).strip()
    assert Path(loaded)==cwd/'auto_pm/__init__.py'
    r=record()
    r.update(fixture='governed Git control root with committed release mapping',versions=versions,
             package_file=loaded)
    for expected,code in [('1.3.3','RUNTIME_IDENTITY_DIVERGENCE'),('1.3.4',None)]:
        if code is None:
            switch(expected)
            git('add','runtime/active_release.json')
            git('-c','user.name=Fixture','-c','user.email=i04@example.invalid','commit','-qm','Select matching synthetic runtime')
        ctx=json.loads(checked([*cli,'context','resolve','--project-id',pid],cwd=cwd))
        r.setdefault('identities',[]).append(ctx)
        save(out,r)
        assert (ctx['effective_release_id'],ctx['configured_release_id'])==('1.3.4',expected)
        assert (root/ctx['runtime_load_path']).resolve()==Path(loaded)
        assert ctx['conflicts']==([code] if code else []),ctx['conflicts']
        trial(r,out,contexts,'different pointer' if code else 'matching pointer',
              [*cli,'agent','register',NAME],cwd,'G',code)
    r['passed']=True
    save(out,r)
if __name__=='__main__': run(*map(Path,sys.argv[1:]))
