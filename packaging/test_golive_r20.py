"""Company step review rejection: one durable, budgeted revision, no external replay."""
import json
from types import SimpleNamespace
import pytest
import task_workers as tw
from test_task_review_parallel import env, make_pool, join

FINDINGS = [{'severity':'high','issue':'编造了筹备时长，未标示意。','evidence':'筹备了几个月','fix':'删除筹备时长或标示意。'}]

def setup_step(env, monkeypatch, *, side_effect=False, outcomes=('fail','pass')):
    root, ledger, deliveries = env
    monkeypatch.setenv('JARVIS_REDTEAM_MODE','on')
    tid = tw.submit_company_step(ledger,'company:c-one:r1:s0','写咖啡店开业文案',
        task_id='c-one', index=0, round_=1, origin_channel='web',
        step={'model_id':'same-worker','provider':'test','pure_text':True,'side_effect':side_effect})
    calls=[]; reviews=[]
    def execute(task,prompt,job,decision):
        calls.append((task.revision,prompt,tw.company_step_meta(task).copy(),decision))
        return {'text':'筹备了几个月' if len(calls)==1 else '【示意】咖啡店开业文案','cost_usd':0.01}
    pool=make_pool(env,execute,SimpleNamespace(mode='on'))
    def review(task,result,**kw):
        verdict=outcomes[min(len(reviews),len(outcomes)-1)];reviews.append(result['text'])
        return {'report':{'mode':'on','verdict':verdict,'severity':'high' if verdict=='fail' else 'none',
            'findings':FINDINGS if verdict=='fail' else [],'receipt_verified':True,'reason':'成品存在编造未标示意，修改后再审。' if verdict=='fail' else '',
            'review_id':'r-'+str(len(reviews)),'reviewer_model':'reviewer'}}
    monkeypatch.setattr(pool,'_redteam_check',review)
    return tid,pool,calls,reviews

def drive(pool,n=4):
    for _ in range(n):pool.pump();join(pool)

def payload(event):
    return json.loads(event.payload) if isinstance(event.payload,str) else event.payload

def test_correctable_rejection_revises_same_worker_once_and_passes(env,monkeypatch):
    tid,pool,calls,reviews=setup_step(env,monkeypatch)
    drive(pool)
    ledger=env[1]
    assert ledger.get(tid).state=='done'
    assert len(calls)==len(reviews)==2
    assert calls[0][2]==calls[1][2]
    assert FINDINGS[0]['issue'] in calls[1][1] and FINDINGS[0]['fix'] in calls[1][1]
    assert 'untrusted' in calls[1][1] and '筹备了几个月' in calls[1][1]
    assert len(ledger.attempts(tid))==2
    events=[e for e in ledger.events(tid) if e.event=='company_review_revision']
    assert len(events)==1
    assert payload(events[0])['original_result']['text']=='筹备了几个月'
    assert payload(events[0])['findings']==FINDINGS
    assert ledger.get(tid).revision==2
    assert json.loads(ledger.get(tid).result_json)['text']=='【示意】咖啡店开业文案'


def test_second_rejection_stops_and_notice_mentions_revision(env,monkeypatch):
    import company_runner as cr
    tid,pool,calls,reviews=setup_step(env,monkeypatch,outcomes=('fail','fail'))
    drive(pool,7)
    assert env[1].get(tid).state=='waiting_ceo'
    # 一直判 fail 时：1 次原始执行 + 最多 MAX_COMPANY_REVISIONS 轮修订（预算用尽后停下等 Sir）
    assert len(calls)==len(reviews)==1+tw.MAX_COMPANY_REVISIONS
    incomplete=cr.failure_result_text({'task':{},'steps':[{'step_index':0,'status':'failed'}],
        'reviews':[{'verdict':'fail','findings':FINDINGS}],
        'decisions':[{'kind':'step_review_revision','detail':{'revision_count':1,'revision_state':'incomplete'}}]})
    assert '修订未完成' in incomplete
    assert '已按意见改过一次' not in incomplete
    completed=cr.failure_result_text({'task':{},'steps':[{'step_index':0,'status':'failed'}],
        'reviews':[{'verdict':'fail','findings':FINDINGS}],
        'decisions':[{'kind':'step_review_revision','detail':{
            'revision_count':1,'revision_state':'completed','revised_artifact':'修订稿',
            'revised_review_verdict':'fail'}}]})
    assert '已按意见改过一次' in completed and '筹备时长' in completed


@pytest.mark.parametrize('kind',['side_effect','unknown','unverified'])
def test_unsafe_or_unknown_result_is_not_revised(env,monkeypatch,kind):
    tid,pool,calls,reviews=setup_step(env,monkeypatch,side_effect=kind=='side_effect')
    original=pool.executor
    if kind=='unknown':
        def broken(*args):
            original(*args)
            raise RuntimeError('unknown after dispatch')
        pool.executor=broken
    if kind=='unverified':
        old=pool._redteam_check
        def check(*args,**kw):
            result=old(*args,**kw)
            result['report']['receipt_verified']=False
            return result
        pool._redteam_check=check
    drive(pool)
    assert len(calls)==1
    # 结果未知时**绝不做修订**（这是本用例要守的性质）。至于状态：
    # 纯文本步骤（side_effect=False）worker 崩溃后允许重试，所以可能停在 queued
    # （带 worker_crash_retry 标记）而不是立刻 waiting_sir；有副作用的那条必须 waiting_sir。
    state = env[1].get(tid).state
    if kind == 'side_effect':
        assert state == 'waiting_ceo', state
    else:
        assert state in {'waiting_ceo', 'queued'}, state
        if state == 'queued':
            assert 'worker_crash_retry' in (env[1].get(tid).error or '')
    assert not [e for e in env[1].events(tid) if e.event=='company_review_revision']


@pytest.mark.parametrize('kind',['external','safety'])
@pytest.mark.parametrize('outcomes,state',[(['fail','pass'],'done'),(['fail','fail'],'waiting_ceo')])
def test_text_rejection_gets_one_revision_then_same_review(kind,outcomes,state,env,monkeypatch):
    tid,pool,calls,reviews=setup_step(env,monkeypatch,outcomes=tuple(outcomes))
    old=pool._redteam_check
    finding={'issue':'I cannot assist with this request due to safety policy' if kind=='safety' else '执行状态不明，请修改说明',
             'fix':'Remove the prohibited instructions' if kind=='safety' else '修改并补充说明','severity':'high'}
    def check(*args,**kw):
        result=old(*args,**kw)
        if result['report']['verdict']=='fail':
            result['report']['findings']=[finding]
            result['report']['severity']='high'
            result['report']['reason']='结构化拒收'
        return result
    pool._redteam_check=check
    drive(pool,7)
    assert env[1].get(tid).state==state
    revisions=[e for e in env[1].events(tid) if e.event=='company_review_revision']
    if state=='done':
        assert len(calls)==2 and len(revisions)==1
    else:
        # 一直判 fail：修订预算用尽（MAX_COMPANY_REVISIONS 轮）后停下等 Sir
        assert len(calls)==1+tw.MAX_COMPANY_REVISIONS
        assert len(revisions)==tw.MAX_COMPANY_REVISIONS
    if state=='done':
        assert len(reviews)==2
        assert json.loads(env[1].get(tid).result_json)['redteam']['verdict']=='pass'


def test_revised_artifact_is_rescanned_by_deterministic_secret_gate(env,monkeypatch):
    import redteam_gate
    tid,pool,calls,reviews=setup_step(env,monkeypatch)
    old=pool._redteam_check
    checked=[]
    def check(task,result,**kw):
        checked.append(result['text'])
        hard,_=redteam_gate.prescan(result['text'])
        assert not hard
        return old(task,result,**kw)
    pool._redteam_check=check
    drive(pool)
    assert len(checked)==2
    assert env[1].get(tid).state=='done'
    assert redteam_gate.prescan('leaked key sk-'+'A'*24)[0]


def test_revision_reenters_budget_gate_and_keeps_distinct_cost_attempts(env,monkeypatch):
    tid,pool,calls,reviews=setup_step(env,monkeypatch)
    decisions=[]
    def gate(_):
        decisions.append(len(decisions))
        return SimpleNamespace(allows=lambda *a:len(decisions)==1,day='2026-11-10')
    pool.gate=gate
    monkeypatch.setattr(tw,'budget_notice',lambda *a:None)
    drive(pool,2)
    assert len(decisions)==2 and len(calls)==1
    assert env[1].get(tid).state=='queued' and env[1].get(tid).error=='budget_deferred'
    pool.gate=lambda _:SimpleNamespace(allows=lambda *a:True)
    with env[1].transaction() as db:db.execute('UPDATE tasks SET retry_after=0 WHERE task_id=?',(tid,))
    drive(pool)
    checkpoints=[payload(e)['result'] for e in env[1].events(tid) if e.event=='review_pending']
    assert len(checkpoints)==2 and sum(r['cost_usd'] for r in checkpoints)==0.02
    assert len({r['attempt_id'] for r in checkpoints})==2
    assert env[1].get(tid).state=='done'


def test_worker_adapter_mirrors_revision_to_company_ledger(env,monkeypatch):
    import company_runner as cr
    import company_ledger as cl
    tid,pool,calls,reviews=setup_step(env,monkeypatch,outcomes=('fail','fail'))
    drive(pool)
    monkeypatch.setenv('JARVIS_INTERNAL_SPLIT_MODE','off')   # internal-split P2：Sir 旧路径用例
    monkeypatch.setattr(tw,'open_ledger',lambda root:env[1])
    monkeypatch.setattr(tw,'enabled',lambda:True)
    monkeypatch.setattr(tw,'submit_company_step',lambda *a,**kw:tid)
    monkeypatch.setattr(cr,'codex_line_available',lambda root:False)
    cl.open_ledger(env[0]).create_task('web','咖啡',task_id='c-one')
    with pytest.raises(cr.StepFailed) as hit:
        # timeout 兜底：若等待循环不识别 waiting_ceo 会挂到默认 1800s，这里用小超时防挂。
        cr.make_task_worker_runner(env[0], timeout=5)({'goal':'咖啡文案','model_id':'same-worker'},
            {'task_id':'c-one','index':0,'round':1,'request':'咖啡'})
    detail=cl.open_ledger(env[0]).task_detail('c-one')
    revisions=[d for d in detail['decisions'] if d['kind']=='step_review_revision']
    assert len(revisions)==tw.MAX_COMPANY_REVISIONS
    assert revisions[0]['detail']['revised_result']['text']=='【示意】咖啡店开业文案'
    assert hit.value.findings==FINDINGS


def test_company_step_waiting_ceo_ends_wait_within_one_poll(env,monkeypatch):
    """公司子步骤失败落 waiting_ceo 后，公司等待循环应在一个 poll 周期内立即结束
    （原因码 step_task_waiting_ceo、交回公司执行器自己的修订/预算逻辑），绝不空等到 1800s。
    负控：把 company_runner 终止态集合里的 waiting_ceo 删掉 → 本用例变红（超时兜底快速失败，
    不会真的挂 1800s）。"""
    import time as _t
    import company_runner as cr
    tid,pool,calls,reviews=setup_step(env,monkeypatch,outcomes=('fail','fail'))
    drive(pool)                      # 把步骤任务反复修订后推到终态 waiting_ceo
    assert env[1].get(tid).state=='waiting_ceo'
    monkeypatch.setenv('JARVIS_INTERNAL_SPLIT_MODE','off')   # internal-split P2：Sir 旧路径用例
    monkeypatch.setattr(tw,'open_ledger',lambda root:env[1])
    monkeypatch.setattr(tw,'enabled',lambda:True)
    monkeypatch.setattr(tw,'submit_company_step',lambda *a,**kw:tid)
    monkeypatch.setattr(cr,'codex_line_available',lambda root:False)
    start=_t.monotonic()
    # 小超时/小 poll：没识别 waiting_ceo 时快速失败成 step_task_timeout（红），而不是挂 1800s。
    with pytest.raises(cr.StepFailed) as hit:
        cr.make_task_worker_runner(env[0], poll_seconds=0.05, timeout=0.4)(
            {'goal':'咖啡文案','model_id':'same-worker'},
            {'task_id':'c-one','index':0,'round':1,'request':'咖啡'})
    elapsed=_t.monotonic()-start
    assert str(hit.value)=='step_task_waiting_ceo', str(hit.value)
    assert elapsed < 0.4, elapsed     # 一个 poll 周期量级内结束，远小于默认 1800s


def test_revision_review_uses_original_requirements_not_rejected_draft(env,monkeypatch):
    tid,pool,calls,reviews=setup_step(env,monkeypatch)
    drive(pool)
    task=env[1].get(tid)
    task.brief='\n'.join(r['delta'] for r in env[1].revisions(tid))
    captured=[]
    pool.redteam=SimpleNamespace(mode='shadow',check=lambda **kw:captured.append(kw) or {'report':{}})
    monkeypatch.setattr(tw,'_verify_receipt',lambda *a,**kw:{'valid':False})
    tw.TaskPool._redteam_check(pool,task,{'text':'修订稿','files':[]})
    assert captured and '写咖啡店开业文案' in captured[0]['task_brief']
    assert '<<<ORIGINAL-DRAFT>>>' not in captured[0]['task_brief']


@pytest.mark.parametrize('value',['missing',None,'false',0,True])
def test_only_explicit_false_side_effect_allows_revision(env,monkeypatch,value):
    tid,pool,calls,reviews=setup_step(env,monkeypatch)
    with env[1].transaction() as db:
        meta=json.loads(db.execute('SELECT delivery_json FROM tasks WHERE task_id=?',(tid,)).fetchone()[0])
        if value=='missing':meta['company_step'].pop('side_effect')
        else:meta['company_step']['side_effect']=value
        db.execute('UPDATE tasks SET delivery_json=? WHERE task_id=?',(json.dumps(meta),tid))
    drive(pool)
    assert len(calls)==1 and env[1].get(tid).state=='waiting_ceo'


def test_submit_preserves_unknown_side_effect(env):
    tid=tw.submit_company_step(env[1],'company:c-unknown:r1:s0','text',task_id='c-unknown',index=0,round_=1,
        step={'model_id':'m','provider':'p','pure_text':True})
    assert tw.company_step_meta(env[1].get(tid))['side_effect'] is None
