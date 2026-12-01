#!/usr/bin/env python3
from __future__ import annotations
import json, os, subprocess, sys, time
from pathlib import Path
BASE=Path('/Volumes/扩展硬盘/软件开发/JARVIS')
OUT=BASE/'work/sec4/docs/reports/sec4-evidence'
OUT.mkdir(parents=True, exist_ok=True)
PYTEST=BASE/'runtime/bin/uv'

def discover(root: Path):
    files=[]
    packaging=root/'packaging'
    for p in sorted(packaging.glob('test_secretary*.py')):
        files.append(p)
    for p in sorted(packaging.glob('test_jarvis_socket*.py')):
        files.append(p)
    for p in sorted(packaging.glob('test_web_server*.py')):
        files.append(p)
    files.extend(sorted((root/'tests').rglob('test_*.py')))
    return files

def run_one(tree: Path, p: Path, tag: str):
    rel=str(p.relative_to(tree)); safe=rel.replace('/','__').replace('.py','')
    log=OUT/f'{tag}__{safe}.log'
    env=os.environ.copy(); env.update({'JARVIS_BASE':str(BASE),'HOME':str(BASE/'home'),'TMPDIR':str(BASE/'run/tmp'),'PYTHONPYCACHEPREFIX':str(BASE/'run/pycache'),'PYTHONPATH':str(tree/'packaging')+os.pathsep+str(tree)})
    cmd=[str(PYTEST),'run','--offline','pytest','-q',rel]
    start=time.time()
    try:
        cp=subprocess.run(cmd,cwd=tree,env=env,text=True,capture_output=True,timeout=600)
        rc=cp.returncode; out=cp.stdout+cp.stderr; status='pass' if rc==0 else 'fail'
    except subprocess.TimeoutExpired as e:
        rc=124; status='timeout'; out=(e.stdout or '')+(e.stderr or '')
    log.write_text(out,encoding='utf-8',errors='replace')
    return {'file':rel,'status':status,'rc':rc,'seconds':round(time.time()-start,2),'log':str(log)}

def main():
    trees={'base':BASE/'work/rel16','candidate':BASE/'work/sec4'}
    lists={k:discover(v) for k,v in trees.items()}; names=sorted({str(p.relative_to(trees[k])) for k in lists for p in lists[k]})
    results={k:[] for k in trees}; (OUT/'test-selection.json').write_text(json.dumps({'files':names,'counts':{k:len(v) for k,v in lists.items()}},ensure_ascii=False,indent=2))
    for name in names:
        for tag,tree in trees.items():
            p=tree/name
            if not p.exists(): results[tag].append({'file':name,'status':'missing','rc':2,'seconds':0,'log':''})
            else: results[tag].append(run_one(tree,p,tag))
    (OUT/'test-results.json').write_text(json.dumps(results,ensure_ascii=False,indent=2))
    by={k:{r['file']:r for r in v} for k,v in results.items()}; rows=[]; new=[]
    for name in names:
        b=by['base'][name]; c=by['candidate'][name]; bp=b['status']; cp=c['status']; row={'file':name,'base':bp,'candidate':cp,'new':cp in {'fail','timeout'} and bp=='pass'}; rows.append(row)
        if row['new']: new.append(name)
    summary={'files':len(rows),'base_pass':sum(r['base']=='pass' for r in rows),'candidate_pass':sum(r['candidate']=='pass' for r in rows),'base_fail':sum(r['base']!='pass' for r in rows),'candidate_fail':sum(r['candidate']!='pass' for r in rows),'new_count':len(new),'new_files':new,'rows':rows}
    (OUT/'test-summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2)); print(json.dumps({k:v for k,v in summary.items() if k!='rows'},ensure_ascii=False)); return 0 if not new else 1
if __name__=='__main__': raise SystemExit(main())
