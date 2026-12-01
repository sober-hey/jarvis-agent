"""Owner contracts: missing task fails closed; precise revision and audited escalation."""
import json
import pytest
import task_workers as tw
from test_task_review_parallel import env
from test_golive_r20 import setup_step, drive, payload


def test_missing_current_task_is_safe_refusal_and_records_event(env, monkeypatch):
    tid, pool, calls, reviews = setup_step(env, monkeypatch)
    task = env[1].get(tid)
    aid = 'missing-task-bound-attempt'
    env[1].start_attempt(tid, aid)
    env[1].finish_attempt(aid, 'completed', text='old draft')
    with env[1].transaction() as db:
        db.execute('DELETE FROM tasks WHERE task_id=?', (tid,))
    assert tw.company_review_revision(env[1], task, aid, {
        'redteam': {'verdict': 'fail', 'receipt_verified': True, 'findings': []}}) is False
    events = [e for e in env[1].events(tid) if e.event == 'company_review_revision_refused']
    assert len(events) == 1 and payload(events[0])['reason'] == 'task_missing'
    assert not [e for e in env[1].events(tid) if e.event == 'company_review_revision']
    attempt = env[1].attempts(tid)[0]
    assert attempt.state == 'failed' and attempt.error == 'company_task_missing'
    assert env[1].get(tid) is None
    print('MISSING_ROW_RECEIPT', json.dumps({'task':None,'attempt_state':attempt.state,
          'attempt_error':attempt.error,'event':events[0].event,'payload':payload(events[0])}))


def test_revision_itemises_findings_and_three_options(env, monkeypatch):
    tid, pool, calls, reviews = setup_step(env, monkeypatch)
    drive(pool)
    prompt = calls[1][1]
    assert '问题 1' in prompt and '筹备了几个月' in prompt
    for required in ['删除', '句末', '（示意）', '【待你补充：xxx】', '待补清单', '不得新增任何未经提供的具体事实', '三选一']:
        assert required in prompt


def recommendation():
    return {'status': 'ok', 'table': {'sir_pin_mode':'prefer', 'categories': [
        {'key':'wr_gzh','primary':'gemini-3.8-flash','secondary':[
            'gemini-3.8-flash','gemini-disabled','claude-opus-5-5','gemini-next','gemini-last']}],
        'models': []}}


def configure(env, monkeypatch, available):
    import model_recommendations as mr
    import company_model_selection as cms
    monkeypatch.setattr(mr, 'load', lambda *a, **kw: recommendation())
    monkeypatch.setattr(cms, 'candidates', lambda *a, **kw: available)
    tid, pool, calls, reviews = setup_step(env, monkeypatch)
    with env[1].transaction() as db:
        meta = json.loads(db.execute('SELECT delivery_json FROM tasks WHERE task_id=?',(tid,)).fetchone()[0])
        meta['company_step'].update(task_category='wr_gzh',model_id='gemini-3.8-flash',provider='gemini-line')
        db.execute('UPDATE tasks SET delivery_json=? WHERE task_id=?',(json.dumps(meta),tid))
    return tid, pool, calls, reviews


def test_revision_uses_first_enabled_stronger_secondary_and_audits(env, monkeypatch):
    available = [{'id':m,'line':'gemini-line'} for m in ['gemini-3.8-flash','claude-opus-5-5','gemini-next','gemini-last']]
    tid, pool, calls, reviews = configure(env, monkeypatch, available)
    original = tw.company_step_meta(env[1].get(tid))
    drive(pool)
    assert calls[0][2]['model_id']=='gemini-3.8-flash'
    assert calls[1][2]['model_id']=='gemini-next'
    event = next(e for e in env[1].events(tid) if e.event=='company_review_revision')
    swap = payload(event)['model_change']
    assert swap['from']=='gemini-3.8-flash' and swap['to']=='gemini-next'
    assert swap['changed'] is True and swap['reason']
    assert calls[1][2]['model_choice_reason']==swap['reason']
    assert env[1].get(tid).state=='done'
    after = tw.company_step_meta(env[1].get(tid))
    routing = {'model_id','provider','model_choice_reason'}
    assert {k:v for k,v in after.items() if k not in routing} == {k:v for k,v in original.items() if k not in routing}
    assert len([e for e in env[1].events(tid) if e.event=='company_review_revision'])==1
    assert len(calls)==2
    print('REVISION_RECEIPT',json.dumps({'models':[x[2]['model_id'] for x in calls],
          'model_change':swap,'same_permissions':True,'attempts':len(env[1].attempts(tid)),
          'revision_events':1,'terminal_state':env[1].get(tid).state},ensure_ascii=False))


def test_gemini_prefer_allows_next_non_gemini_with_explicit_reason(env, monkeypatch):
    import model_recommendations as mr
    import company_model_selection as cms
    table = recommendation()
    table['table']['categories'][0]['secondary'] = ['claude-opus-5-5', 'deepseek-v4-pro']
    monkeypatch.setattr(mr, 'load', lambda *a, **kw: table)
    monkeypatch.setattr(cms, 'candidates', lambda *a, **kw: [
        {'id':'claude-opus-5-5','line':'claude-line'}, {'id':'deepseek-v4-pro','line':'deepseek-line'}])
    step, swap = tw.company_revision_model({'task_category':'wr_gzh','model_id':'gemini-3.8-flash'}, env[0])
    assert step['model_id'] == 'deepseek-v4-pro'
    assert swap['changed'] is True and 'Gemini' in swap['reason'] and '宽松' in swap['reason']


def test_no_available_stronger_secondary_keeps_original_and_audits(env, monkeypatch):
    tid,pool,calls,reviews=configure(env,monkeypatch,[{'id':'gemini-3.8-flash','line':'gemini-line'}])
    drive(pool)
    assert calls[1][2]['model_id']=='gemini-3.8-flash'
    swap=payload(next(e for e in env[1].events(tid) if e.event=='company_review_revision'))['model_change']
    assert swap['changed'] is False and swap['reason']=='no_enabled_stronger_same_category_secondary'


def test_submit_preserves_category_and_choice_reason(env):
    tid=tw.submit_company_step(env[1],'company:c-two:r1:s0','text',task_id='c-two',index=0,round_=1,
        step={'model_id':'gemini-3.8-flash','provider':'gemini-line','task_category':'wr_gzh','model_choice_reason':'Sir preference','pure_text':True})
    assert tw.company_step_meta(env[1].get(tid))['task_category']=='wr_gzh'
    assert tw.company_step_meta(env[1].get(tid))['model_choice_reason']=='Sir preference'
