"""Candidate21 review repair: completed revision requires artifact and durable attempt."""
import json
from pathlib import Path
import pytest
import company_runner as cr
import company_ledger as cl
import task_workers as tw
from test_task_review_parallel import env, make_pool, join
from test_golive_r20 import setup_step, drive

@pytest.mark.parametrize('artifact',[None,'',17,{},'   '])
def test_incomplete_artifact_never_silences_revision_notice(artifact):
    text=cr.failure_result_text({'task':{},'steps':[{'step_index':0,'status':'failed'}],
        'reviews':[],'decisions':[{'kind':'step_review_revision','detail':{
            'revision_count':1,'revision_state':'completed','revised_artifact':artifact,
            'revised_review_verdict':'fail'}}]})
    assert '修订未完成' in text
    assert '已按意见改过一次' not in text

@pytest.mark.parametrize('artifact',[None,'',17,{},'   '])
def test_adapter_requires_valid_revision_artifact(env,monkeypatch,artifact):
    tid,pool,calls,reviews=setup_step(env,monkeypatch,outcomes=('fail','fail'))
    drive(pool)
    with env[1].transaction() as db:
        row=json.loads(db.execute('SELECT result_json FROM tasks WHERE task_id=?',(tid,)).fetchone()[0]);row['text']=artifact
        db.execute('UPDATE tasks SET result_json=? WHERE task_id=?',(json.dumps(row),tid))
    monkeypatch.setenv('JARVIS_INTERNAL_SPLIT_MODE','off')   # internal-split P2：Sir 旧路径用例
    monkeypatch.setattr(tw,'open_ledger',lambda root:env[1]);monkeypatch.setattr(tw,'enabled',lambda:True)
    monkeypatch.setattr(tw,'submit_company_step',lambda *a,**kw:tid);monkeypatch.setattr(cr,'codex_line_available',lambda root:False)
    cl.open_ledger(env[0]).create_task('web','coffee',task_id='c-one')
    with pytest.raises(cr.StepFailed):cr.make_task_worker_runner(env[0])({'goal':'coffee','model_id':'same-worker'},{'task_id':'c-one','index':0,'round':1,'request':'coffee'})
    revisions=[d['detail'] for d in cl.open_ledger(env[0]).task_detail('c-one')['decisions'] if d['kind']=='step_review_revision']
    assert revisions and revisions[-1]['revision_state']=='incomplete'
    assert revisions[-1]['revised_artifact'] is None

@pytest.mark.parametrize('attempt_state',['unknown','failed','dispatched'])
def test_adapter_refuses_noncompleted_bound_attempt(env,monkeypatch,attempt_state):
    tid,pool,calls,reviews=setup_step(env,monkeypatch,outcomes=('fail','fail'))
    drive(pool)
    # 修订上限是 tw.MAX_COMPANY_REVISIONS，实际绑定的是**最后一轮**的 attempt；
    # 所以把所有修订轮（revision > 1）都改成非完成态，才能覆盖到真正被绑定的那条。
    with env[1].transaction() as db:
        # 表上有"每个任务最多一个 dispatched"的唯一约束，所以 dispatched 只能给最后一轮，
        # 其余修订轮记 unknown（同样是非完成态，同样不该被当成"修订已完成"）。
        db.execute("UPDATE task_attempts SET state='unknown' WHERE task_id=? AND revision>1", (tid,))
        db.execute("UPDATE task_attempts SET state=? WHERE task_id=? AND revision=("
                   "SELECT MAX(revision) FROM task_attempts WHERE task_id=?)", (attempt_state, tid, tid))
    monkeypatch.setenv('JARVIS_INTERNAL_SPLIT_MODE','off')   # internal-split P2：Sir 旧路径用例
    monkeypatch.setattr(tw,'open_ledger',lambda root:env[1]);monkeypatch.setattr(tw,'enabled',lambda:True)
    monkeypatch.setattr(tw,'submit_company_step',lambda *a,**kw:tid);monkeypatch.setattr(cr,'codex_line_available',lambda root:False)
    cl.open_ledger(env[0]).create_task('web','coffee',task_id='c-one')
    with pytest.raises(cr.StepFailed):cr.make_task_worker_runner(env[0])({'goal':'coffee','model_id':'same-worker'},{'task_id':'c-one','index':0,'round':1,'request':'coffee'})
    revisions=[d['detail'] for d in cl.open_ledger(env[0]).task_detail('c-one')['decisions'] if d['kind']=='step_review_revision']
    assert revisions[-1]['revision_state']=='incomplete'
