"""Candidate19 prompt contracts and bounded host evidence."""
import json
from types import SimpleNamespace
from datetime import datetime
from zoneinfo import ZoneInfo
import ceo,company_runner as cr,task_workers as tw,redteam_gate as rg
from test_ceo import policy,available_planning_models

def test_worker_and_planner_receive_host_clock_and_content_policy(available_planning_models):
    today=datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d')
    prompts=[cr.build_step_brief({'goal':'写正文'},{}),
             ceo.build_messages('写正文',policy=policy())[0]['content'],
             tw.build_prompt(SimpleNamespace(),{},[], '/job')]
    for prompt in prompts:
        assert today in prompt and 'Asia/Shanghai' in prompt
        assert '查询次数' in prompt and '过程由系统记录' in prompt
        assert '完成标准' in prompt and '不得要求' in prompt

import pytest

@pytest.mark.parametrize('text',['本会话执行了8组查询。新闻事实：X已发布。','成功读取全文；耗时20秒。新闻事实：X已发布。'])
def test_process_self_report_does_not_trigger_deterministic_rejection(text):
    findings=cr.host_check_findings({'steps':[{'pure_text':True}]},[{'index':0,'status':'ok','output':text}])
    assert not findings

@pytest.mark.parametrize('supported',[True,False])
def test_reviewer_receives_process_advice_and_still_rejects_unverified_facts(supported):
    artifact='执行8组查询；新闻事实：X已发布。'
    messages=rg.build_messages('核实新闻',artifact,evidence='主机独立回执：'+('X已发布。' if supported else '只有Y已发布。'))
    system=messages[0]['content']
    assert '删去过程自述' in system and '不单独作为拒收理由' in system
    assert '事实在主机回执里对不上仍须拒收' in system
    from test_redteam_gate import FakeReviewer,judge,POLICY,EXEC
    findings=[] if supported else [{'issue':'事实无主机依据','evidence':'新闻事实：X已发布。','fix':'删去无依据事实'}]
    report=rg.review('核实新闻',artifact,evidence='主机独立回执：'+('X已发布。' if supported else '只有Y已发布。'),
                     policy=POLICY,executor_model=EXEC,recorder=lambda _:None,
                     reviewer=FakeReviewer(judge('pass' if supported else 'fail','none' if supported else 'high',findings)))
    assert report['verdict']==('pass' if supported else 'fail')
    if not supported:assert report['findings'][0]['issue']=='事实无主机依据' 


def test_all_review_surfaces_receive_same_process_policy():
    captured=[]
    def complete(messages):
        captured.extend(messages)
        return ceo.RelayedText(json.dumps({'verdict':'pass','summary':'成品完成','issues':[]}),ceo.RELAY_LINE_DIRECT)
    complete.model='ceo-test'
    ceo.review('任务',[{'output':'成品'}],completer=complete)
    assert '删去过程自述' not in tw.review_brief(SimpleNamespace(title='工作',brief='核对'))
    for prompt in [rg.build_messages('任务','成品')[0]['content'],str(captured)]:
        assert '删去过程自述' in prompt and '事实在主机回执里对不上仍须拒收' in prompt

@pytest.mark.parametrize('category',['wr_gzh','wr_new','creative_leaf'])
def test_creative_worker_marks_fiction_and_prior_art_is_style_only(monkeypatch,category):
    table={'status':'ok','table':{'categories':[{'key':'creative_root','prior_art_kind':'creative'},{'key':'creative_leaf','parent':'creative_root'}]}}
    monkeypatch.setattr(ceo.model_recommendations,'load',lambda *a,**k:table)
    brief=cr.build_step_brief({'task_category':category,'goal':'写咖啡推文'}, {})
    assert '虚构细节' in brief and '示意' in brief and '待你补充' in brief
    assert '不得归到任何参考来源名下' in brief
    assert '结构、语气、标题' in brief and '不引用其中的具体事实' in brief


def test_two_long_quotations_each_survive_safe_budget():
    first='A'*180;second='B'*180
    source='Publisher 日期2026-11-10'+('前言。'*400)+first+('中间。'*600)+second+('结尾。'*300)
    row=tw._host_claim_excerpt(source,[first,second])
    assert first in row['excerpt'] and second in row['excerpt']
    assert len(row['excerpt'])<=tw.HOST_EXCERPT_MAX_CHARS
    assert row['matches']==[first,second]
    assert 'excerpt_truncated' in row

@pytest.mark.parametrize('url',['https://127.1/x','https://localhost/x','https://example.com:444/'])
def test_shared_fetch_receipt_blocks_unsafe_urls_before_transport(monkeypatch,url):
    import search
    calls=[]
    monkeypatch.setattr(search,'_ds_request',lambda *a,**k:calls.append(a))
    with pytest.raises(ValueError):search.fetch_official_receipt(url,'mock')
    assert not calls

def test_shared_fetch_receipt_reuses_production_dns_and_transport(monkeypatch):
    import search
    calls=[]
    monkeypatch.setattr(search,'_fetch_dns_preflight',lambda url:calls.append(('dns',url)))
    monkeypatch.setattr(search,'_ds_request',lambda *a,**k:calls.append(('transport',a,k)) or {'http_status':200,'body':{'title':'test','content':'body'}})
    result=search.fetch_official_receipt('https://example.com/a','mock',timeout=2,max_response_bytes=1000)
    assert result['http_status']==200 and calls[0]==('dns','https://example.com/a')
    assert calls[1][2]=={'with_status':True,'timeout':2,'max_response_bytes':1000}


