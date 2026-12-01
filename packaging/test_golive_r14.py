"""Candidate14 owner dispositions: failure notice, draft policy, research and model pins."""
import copy
import datetime as dt
import json
from types import SimpleNamespace
import pytest
import ceo
import company_ledger as cl
import company_runner as cr
import model_recommendations as mr
from test_ceo import policy
from test_golive_r12 import _service
from test_ceo_integ_contracts import plan_two_steps, redteam_on, ScriptedReviewer, available_planning_models
import redteam_gate as rg




def test_strict_plan_repair_records_event_before_execution(tmp_path,monkeypatch):
    result=pin_table('strict'); row=result['table']['categories'][0]
    row.update(primary='deepseek-flash',budget='deepseek-v4-pro')
    monkeypatch.setattr(mr,'load',lambda *a,**k:result)
    p=plan_two_steps(); p['prior_art_skip_reason']='单元测试模型约束'; p['steps'][0].update(task_category='backend',model_id='deepseek-v4-pro')
    detail=_service(tmp_path,lambda *a:{'output':'资料齐全'},p)
    changes=[d for d in detail['decisions'] if d['kind']=='sir_pin_primary_applied']
    assert changes and changes[0]['detail']['to']=='deepseek-flash'
    assert detail['steps'][0]['model']=='deepseek-flash'


def test_failed_worker_review_findings_cross_adapter(tmp_path,monkeypatch):
    import task_workers as tw
    fake=SimpleNamespace(get=lambda tid:SimpleNamespace(state='waiting_sir',result_json=json.dumps({
        'redteam':{'findings':[{'issue':'缺原文链接'},{'issue':'发布日期未核对'}]}})))
    monkeypatch.setenv('JARVIS_INTERNAL_SPLIT_MODE','off')   # internal-split P2：这是 Sir 旧路径用例
    monkeypatch.setattr(tw,'open_ledger',lambda root:fake)
    monkeypatch.setattr(tw,'enabled',lambda:True)
    monkeypatch.setattr(tw,'submit_company_step',lambda *a,**k:'t-test')
    monkeypatch.setattr(cr,'codex_line_available',lambda root:False)
    with pytest.raises(cr.StepFailed) as hit:
        cr.make_task_worker_runner(tmp_path)(
            {'goal':'查新闻','model_id':'deepseek-flash'},
            {'task_id':'c-test','index':0,'round':1,'request':'新闻'})
    assert [f['issue'] for f in hit.value.findings]==['缺原文链接','发布日期未核对']


def test_failure_reason_limits_and_summary_metadata_not_shown():
    detail={'steps':[{'status':'failed','step_index':2}],
            'reviews':[{'verdict':'fail','findings':[{'issue':'甲'*200},{'issue':'乙'*200},{'issue':'丙'*200},
                {'issue':'丁'*200},{'raw_verdict':'fail','source':'untrusted'}]}]}
    out=cr.failure_result_text(detail)
    points=[line[2:] for line in out.splitlines() if line.startswith('- ')]
    assert len(points)==3 and all(len(p)<=120 for p in points)
    assert 'raw_verdict' not in out and 'untrusted' not in out and '第 3 步' in out




@pytest.mark.parametrize('text',['【新品上市】咖啡香气','［营业通知］今天照常营业','《咖啡笔记》读书会'])
def test_decorative_brackets_are_not_placeholders(text):
    assert cr.host_check_findings({'steps':[{'pure_text':True}]},[{'index':0,'output':text}])==[]


def test_strict_pin_no_primary_available_rejected(monkeypatch,tmp_path):
    result=pin_table('strict');p=plan_two_steps();p['steps'][0].update(task_category='backend',model_id='beta')
    monkeypatch.setattr(mr,'load',lambda *a,**k:result)
    before=copy.deepcopy(p)
    assert mr.apply_sir_pins(p,result,[])==[] and p==before
    assert 'step[0]:sir_pin_primary_required' in ceo.validate_plan(p,policy(),root=tmp_path)




def test_worker_human_failure_reason_persists_through_delivery(tmp_path):
    def run(step,context):
        raise cr.StepFailed('原文网页无法打开')
    detail=_service(tmp_path,run,plan_two_steps())
    assert '原文网页无法打开' in detail['task']['result_summary']


def test_role_codes_and_exception_names_redacted_in_failure():
    out=cr.failure_result_text({'failure_findings':['ceo executor model_intel PlanInvalid StepFailed /private/data/secret.txt'],
        'steps':[{'status':'failed','step_index':0}]})
    for word in ('ceo','executor','model_intel','PlanInvalid','StepFailed','/private/data'):
        assert word not in out




def test_failure_keeps_public_source_links():
    out=cr.failure_result_text({'failure_findings':['核对 https://example.com/news/item 原文发布日期'],
        'steps':[{'status':'failed','step_index':0}]})
    assert 'https://example.com/news/item' in out


def pin_table(mode='prefer'):
    return {'status':'ok','verified_at':dt.date.today().isoformat(),'table':{
        'schema_version':1,'verified_at':dt.date.today().isoformat(),'sir_pin_mode':mode,
        'models':[{'id':'alpha','available':True},{'id':'beta','available':True}],
        'categories':[{'key':'backend','label':'后端','prior_art_kind':'development','sir_pinned':True,'primary':'alpha','secondary':[],'budget':'beta'}]}}


def test_pin_mode_default_and_validation():
    body=json.loads(mr.DEFAULT_PATH.read_text())
    assert body['sir_pin_mode']=='prefer'
    body['sir_pin_mode']='invalid'
    assert mr.validate_table(body)==''  # invalid mode is advisory; load normalizes to prefer


@pytest.mark.parametrize('mode,reason,warn',[('prefer','简单任务同类省钱档',False),('prefer','',True),('strict','简单任务同类省钱档',False)])
def test_pin_prefer_warns_missing_reason(mode,reason,warn):
    plan={'steps':[{'task_category':'backend','model_id':'beta','model_choice_reason':reason}]}
    out=mr.audit_steps(plan,pin_table(mode))
    assert any(w['code']=='sir_pin_alternate_without_reason' for w in out['warnings']) is warn
    assert plan['steps'][0]['model_id']=='beta'


def test_pin_strict_changes_only_pinned_to_primary_and_keeps_provider_valid():
    plan={'steps':[{'task_category':'backend','model_id':'beta','provider':'old'},
                   {'task_category':'other','model_id':'beta','provider':'old'}]}
    changes=mr.apply_sir_pins(plan,pin_table('strict'),[{'id':'alpha','line':'new-line'}])
    assert len(changes)==1 and changes[0]['from']=='beta' and changes[0]['to']=='alpha'
    assert plan['steps'][0]['model_id']=='alpha' and plan['steps'][0]['provider']=='new-line'
    assert plan['steps'][1]['model_id']=='beta'
    other=copy.deepcopy(plan); other['steps'][0]['model_id']='beta'
    assert mr.apply_sir_pins(other,pin_table('prefer'),[])==[]
    assert other['steps'][0]['model_id']=='beta'


def test_validate_plan_strict_rejects_nonprimary(monkeypatch,tmp_path):
    monkeypatch.setattr(mr,'load',lambda *a,**k:pin_table('strict'))
    p=plan_two_steps(); p['steps'][0].update(task_category='backend',model_id='beta')
    errors=ceo.validate_plan(p,policy(),root=tmp_path)
    assert 'step[0]:sir_pin_primary_required' in errors


@pytest.mark.parametrize('mode,words',[('prefer',('Sir 指定类优先用首选','model_choice_reason','告警')),('strict',('Sir 指定类必须用首选',))])
def test_pin_prompt_mode_and_backend_scope(mode,words):
    out=mr.render_prompt_block(pin_table(mode),['alpha','beta'])
    assert all(x in out for x in words)
    assert '服务、接口、数据库、系统级代码' in out and '简单函数' in out


def test_final_prefix_known_departments_only(monkeypatch):
    monkeypatch.setattr(ceo,'DEPARTMENT_NAMES',('情报部','动态新部门'))
    for name in ceo.DEPARTMENT_NAMES:
        for colon in (':','：'):
            out=cr.final_result_text([{'output':name+colon+'咖啡开业'}],'')
            assert out=='咖啡开业'
    for text in ('未知部：咖啡开业','正文里情报部：有记录','情报部完成：有记录','```\n情报部：代码\n```'):
        assert cr.final_result_text([{'output':text}],'')==text


@pytest.mark.parametrize('cat',['rs_news','rs_deep','web_research','web_research_news'])
def test_research_brief_requires_original_and_dates(cat):
    out=cr.build_step_brief({'task_category':cat,'goal':'查新闻'},{'request':'查新闻'})
    for word in ('web_extract','每条事实','来源链接','发布日期','搜索摘要不算','发生时间','来源里没有的不写'):
        assert word in out
    normal=cr.build_step_brief({'task_category':'writing','goal':'文案'},{'request':'文案'})
    assert '搜索摘要不算' not in normal


def test_brief_draft_and_department_rules():
    out=cr.build_step_brief({'goal':'文案'},{'request':'文案'})
    for word in ('交付物不得带部门或岗位标识','待你补充','公开信息','请求里已经给出'):
        assert word in out


@pytest.mark.parametrize('text',['开业【请填写日期】','地址：［待补地址］','开业 [TBD]','优惠 <请填写优惠>','开业 {{日期}}'])
def test_placeholder_requires_pending_list_even_when_model_passes(text):
    p={'steps':[{'pure_text':True}]}
    got=cr.host_check_findings(p,[{'index':0,'output':text}])
    assert got and got[0]['severity']=='high'
    assert cr.host_check_findings(p,[{'index':0,'output':text+'\n待你补充：日期、地址、优惠。'}])==[]
    assert cr.host_check_findings(p,[{'index':0,'output':text+'\n待你补充：'}])


def test_ordinary_code_not_placeholder():
    for text in ('```python\na = [1, 2]\n```','2026 年 11 月 9 日开业','正文提到待你补充没有模板'):
        assert cr.host_check_findings({'steps':[{'pure_text':True}]},[{'index':0,'output':text}])==[]


def test_ceo_acceptance_prompt_permits_only_owner_missing_facts():
    prompts=[]
    def complete(messages):
        prompts.extend(messages)
        return ceo.RelayedText(json.dumps({'verdict':'pass','summary':'草稿可交付','issues':[]}), '1.0')
    complete.company_model='ceo-test'
    ceo.review('写咖啡店推文',[{'output':'开业【日期】\n待你补充：日期。'}],completer=complete)
    text=str(prompts)
    for word in ('待你补充','请求里已经给出','公开信息','占位符','算作完成'):
        assert word in text


def test_failure_notice_keeps_review_reasons_partial_and_recovery():
    detail={'task':{'ceo_plan_json':json.dumps({'steps':[{'goal':'核实新闻'}]})},
            'steps':[{'step_index':0,'status':'failed'},{'step_index':1,'status':'ok','artifact':'整理好的条目'}],
            'reviews':[{'verdict':'fail','findings':[{'issue':'新闻缺原始来源','fix':'打开原文核对'},'发布时间和发生时间混淆']}],
            'failure_findings':[{'issue':'情报部：无依据技术断言 /Volumes/私密/path StepFailed'}]}
    out=cr.failure_result_text(detail,root='/Volumes/私密')
    for word in ('第 1 步','新闻缺原始来源','发布时间和发生时间混淆','部分成果','补充','重新发起'):
        assert word in out
    for word in ('情报部','/Volumes/','StepFailed'):
        assert word not in out
    assert len(out)<cr.DELIVERABLE_MAX_CHARS+300


def test_failure_e2e_exception_reason_not_classname(tmp_path):
    def run(step,context): raise cr.StepFailed('internal_error')
    detail=_service(tmp_path,run,plan_two_steps())
    text=detail['task']['result_summary']
    assert detail['task']['status']=='failed'
    assert '第 1 步' in text and '重新发起' in text
    assert 'StepFailed' not in text and 'internal_error' not in text


def test_failure_e2e_ceo_rejection_is_sanitized(redteam_on,monkeypatch):
    tmp_path=redteam_on
    monkeypatch.setattr(rg,"_default_reviewer",lambda policy, *args, **kwargs:ScriptedReviewer())
    ledger=cl.CompanyLedger(tmp_path/'company.db')
    svc=cr.CompanyService(root=tmp_path,ledger=ledger,
        planner=lambda r:plan_two_steps(),step_runner=lambda *a:{'output':'已有资料'},
        redteam=None,
        accept=lambda *a:{'verdict':'fail','summary':'情报部：缺优惠','issues':['缺开业日期 /Volumes/私密/file StepFailed'],'source':'model','model':'ceo-test'},
        deliver=lambda *a:None,autostart=False)
    ack=svc.admit('写文案','web',identity='web:r14');svc.run_once()
    text=ledger.task_detail(ack['task_id'])['task']['result_summary']
    assert '验收' in text and '缺开业日期' in text and '部分成果' in text and '重新发起' in text
    assert '情报部' not in text and 'StepFailed' not in text and '/Volumes/' not in text
