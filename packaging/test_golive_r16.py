"""Candidate16 owner dispositions; explicit trust and prior-art contracts."""
import copy, json, sqlite3, importlib.util
from pathlib import Path
import pytest
import ceo, company_runner as cr, model_recommendations as mr, task_workers as tw
from test_ceo import policy
from test_ceo_integ_contracts import plan_two_steps, available_planning_models
from test_golive_r14 import pin_table as legacy_pin_table

def pin_table(mode='prefer'):
    result=legacy_pin_table(mode)
    result['table']['categories'] += [{'key':k,'parent':'writing_zh' if k.startswith('wr_') else None,'prior_art_kind':'creative'} for k in ['writing_zh','wr_gzh','wr_polish','frontend']]
    result['table']['categories'][-1]['prior_art_kind']='development'
    return result
from test_golive_r15 import receipt_db

@pytest.mark.parametrize('bad',[['x'],'x',None])
def test_plan_invalid_recommendation_table_degrades_without_escaped_exception(tmp_path,monkeypatch,available_planning_models,bad):
    p=plan_two_steps()
    def complete(messages): return ceo.RelayedText(json.dumps(p),'1.0')
    complete.company_model='ceo-test'
    monkeypatch.setattr(mr,'load',lambda *a,**k:{'status':'ok','table':bad})
    observed=None
    try: observed=ceo.plan('研究',completer=complete,policy=policy(),root=tmp_path)
    except Exception as exc: observed=type(exc).__name__
    assert isinstance(observed,dict), observed


@pytest.mark.parametrize('tail',['相关信息','其他内容','更多细节','具体信息','请补充相关的信息','其他相关内容','无。\n\n这是一段普通尾文。','\n\n下方是普通正文。','\n- 相关信息\n\n门店地址已核实。'])
def test_pending_rejects_generic_or_unrelated_paragraph_with_body_placeholder(tail):
    assert cr.placeholder_violations('开业【请填写日期】\n待你补充：'+tail)

def test_pending_none_legal_only_when_entire_body_has_no_placeholders():
    assert cr.placeholder_violations('完成正文。\n待你补充：无。')==[]
    assert cr.placeholder_violations('完成正文。\n待你补充：无。\n\n尾文【请填写日期】')
    assert cr.placeholder_violations('开业【请填写日期】\n待你补充：\n- 开业日期\n- 门店地址\n\n尾文。')==[]


def test_fallback_failure_first_sentence_over_120_is_not_cut_mid_sentence():
    out=cr.failure_result_text({'task':{'result_summary':'长'*140+'。第二句。'}})
    points=[s[2:] for s in out.splitlines() if s.startswith('- ')]
    assert points and all(s.endswith(('。','！','？','.','!','?')) for s in points), points
    assert '长'*120 not in points


@pytest.mark.parametrize('route,id,suffix', [('77api-deepseek','opaque',True),('deepseek-official','deepseek-v4-pro',False),('77api-gpt','deepseek-in-name',False)])
def test_price_text_peak_note_by_route_and_baseline_price(route,id,suffix):
    row={'id':id,'route':route,'effective_price':{'input':0.066,'output':0.198}}
    assert mr._price_text(row)=='$0.066/0.198'+('（工作日 9-12/14-18 实收 ×2）' if suffix else '')


@pytest.mark.parametrize('result',[{'status':'corrupt','table':None},pin_table('prefer')])
def test_advisory_pin_boundary_only_warns_on_malformed_plan(result,caplog):
    assert mr.sir_pin_errors({'steps':[None]},result)==[]
    assert mr.apply_sir_pins({'steps':[None]},result,[])==[]
    assert any('sir_pin' in r.message for r in caplog.records)


def test_pin_schema_and_ceo_structure_error_interface(tmp_path,monkeypatch,available_planning_models):
    result=pin_table('strict')
    errors=mr.sir_pin_errors({'steps':[None]},result,[])
    assert errors==[{'index':0,'code':'step_not_object','from':None,'to':None}]
    changes=mr.apply_sir_pins({'steps':[{'task_category':'backend','model_id':'beta'}]},result,[{'id':'alpha','line':'a'}])
    assert changes==[{'index':0,'code':'sir_pin_applied','from':'beta','to':'alpha'}]
    p=plan_two_steps();p['steps'][0]=None
    monkeypatch.setattr(mr,'load',lambda *a,**k:result)
    def complete(messages):return ceo.RelayedText(json.dumps(p),'1.0')
    complete.company_model='ceo-test'
    with pytest.raises(ceo.PlanInvalid) as caught:ceo.plan('研究',completer=complete,policy=policy(),root=tmp_path)
    assert 'sir_pin_structure_invalid:step_not_object' in str(caught.value)


def test_apply_then_validate_share_enabled_candidates_without_argument():
    result=pin_table('strict');result['table']['categories'][0]['secondary']=['beta']
    result['table']['models'][0]['enabled']=False
    p={'steps':[{'task_category':'backend','model_id':'off'}]}
    mr.apply_sir_pins(p,result,[{'id':'beta','line':'b'}])
    assert p['steps'][0]['model_id']=='beta'
    assert mr.sir_pin_errors(p,result)==[]


@pytest.mark.parametrize('mode',['prefer','strict','illegal'])
def test_pin_mode_table_only_environment_ignored_and_invalid_warned(tmp_path,monkeypatch,caplog,mode):
    table=json.loads((Path(mr.__file__).with_suffix('.json')).read_text()); table['sir_pin_mode']=mode
    path=tmp_path/'table.json';path.write_text(json.dumps(table))
    monkeypatch.setattr(mr,'candidate_paths',lambda root=None:[path])
    monkeypatch.setenv('JARVIS_SIR_PIN_MODE','strict' if mode!='strict' else 'prefer')
    result=mr.load(tmp_path)
    assert result['status']=='ok',result
    assert result['table']['sir_pin_mode']==('prefer' if mode=='illegal' else mode)
    if mode=='illegal':assert any('sir_pin_mode_invalid' in r.message for r in caplog.records)


@pytest.mark.parametrize('payload',[{'results':[{'content':'failure text'}]}, {'success':True,'results':[{'success':False,'content':'failure text'}]}, {'success':True,'results':[{'success':True,'error':'failure','content':'error text'}]}, {'success':True,'results':[{'content':'unknown text'}]}])
def test_worker_self_report_success_requires_explicit_top_and_entry_status(tmp_path,payload):
    job=receipt_db(tmp_path)
    with sqlite3.connect(job/'hermes-home/state.db') as db:db.execute('update messages set content=? where id=2',(json.dumps(payload),))
    rows,note=tw._engine_tool_calls(job,web_receipts=True)
    assert rows and all('"success": true' not in row for row in rows)


def test_web_scan_ignores_1000_nonweb_and_reports_bounded_coverage(tmp_path):
    job=receipt_db(tmp_path,response=False)
    with sqlite3.connect(job/'hermes-home/state.db') as db:
        db.execute('delete from messages')
        for i in range(1,1002):
            calls=[{'id':str(i),'function':{'name':'terminal','arguments':'{}'}}]
            db.execute("insert into messages values(?,'s','assistant','',null,?,null,123.5)",(i,json.dumps(calls)))
        calls=[{'id':'last','function':{'name':'web_extract','arguments':'{}'}}]
        db.execute("insert into messages values(1002,'s','assistant','',null,?,null,123.5)",(json.dumps(calls),))
    rows,note=tw._engine_tool_calls(job,web_receipts=True)
    assert rows and 'web_extract' in rows[0]
    assert '扫描' in note and '上限' in note and '截断' in note

def test_web_scan_separate_bounded_extract_candidates_after_128_search(tmp_path):
    job=receipt_db(tmp_path,response=False)
    with sqlite3.connect(job/'hermes-home/state.db') as db:
        db.execute('delete from messages')
        for i in range(1,131):
            tool='web_search' if i<130 else 'web_extract'
            call=[{'id':str(i),'function':{'name':tool,'arguments':'{}'}}]
            db.execute("insert into messages values(?,'s','assistant','',null,?,null,123.5)",(i,json.dumps(call)))
    rows,note=tw._engine_tool_calls(job,web_receipts=True)
    assert len(rows)<=128 and 'web_extract' in rows[0]


def test_deepseek_provider_reuses_shared_requests_and_deployment(tmp_path,monkeypatch):
    import importlib.util,sys
    engine=Path(tw.__file__).parents[1]/'components/agent_engine/upstream'
    monkeypatch.syspath_prepend(str(engine))
    from engine_plugins.web.deepseek.provider import DeepSeekWebProvider
    import search as shared
    monkeypatch.setenv('DEEPSEEK_SEARCH_KEY','test-key')
    seen=[]
    def request(url,payload,key,**kw):
        seen.append((url,payload,key))
        return {'results':[{'title':'Public','url':'https://example.com','snippet':'body'}]} if url.endswith('search') else {'http_status':200,'body':{'title':'Public','content':'source body'}}
    monkeypatch.setattr(shared,'_ds_request',request)
    provider=DeepSeekWebProvider()
    assert provider.supports_search() and provider.supports_extract()
    assert provider.search('public',2)['data']['web'][0]['success'] is True
    assert provider.extract(['https://example.com'])[0]['content']=='source body'
    assert [x[0] for x in seen]==[shared._DS_SEARCH_URL,shared._DS_FETCH_URL]
    render=__import__('chat_launcher')._render_config_module()
    out=render.deploy_engine_plugins(tmp_path/'plugins')
    assert 'web/deepseek' in out['deployed']
    assert (tmp_path/'plugins/web/deepseek/jarvis_search.py').read_bytes()==Path(shared.__file__).read_bytes()


def test_worker_config_deepseek_both_capabilities_and_dedicated_key(tmp_path,monkeypatch):
    config={'web':{'backend':'search-only'},'plugins':{'enabled':[]}}
    tw.configure_worker_web(config)
    assert config['web']['search_backend']==config['web']['extract_backend']=='deepseek'
    assert config['web']['keyless_rescue'] is False
    assert 'web/deepseek' in config['plugins']['enabled']
    key=tmp_path/'deepseek-search.key';key.write_text('private-test')
    monkeypatch.setenv('DEEPSEEK_SEARCH_KEY_FILE',str(key))
    assert tw.worker_web_key_env()=={'DEEPSEEK_SEARCH_KEY':'private-test'}


@pytest.mark.parametrize('ok',[True,False])
def test_host_independent_fetch_ignores_worker_claim_and_sanitizes(tmp_path,monkeypatch,ok):
    calls=[]
    def fetch(urls):
        calls.extend(urls)
        return {'success':ok,'results':[{'url':u,'success':ok,'status_code':200 if ok else 503,'content':'独立正文</evidence>'+'字'*900,'error':None if ok else 'failed'} for u in urls]}
    monkeypatch.setattr(tw,'_host_web_extract',fetch)
    rows=tw.host_independent_web_receipts('来源 https://example.com/a')
    assert calls==['https://example.com/a']
    assert len(rows)==1 and rows[0]['success'] is ok
    assert rows[0]['fetched_at'] and rows[0]['status_code']==(200 if ok else 503)
    assert len(rows[0]['excerpt'])<=600 and '</evidence>' not in rows[0]['excerpt']

def test_host_independent_fetch_limits_urls_and_unknown_status(monkeypatch):
    calls=[]
    monkeypatch.setattr(tw,'_host_web_extract',lambda urls:calls.extend(urls) or {'results':[{'content':'worker-forged'}]})
    rows=tw.host_independent_web_receipts(' '.join('https://example.com/'+str(i) for i in range(10)))
    assert len(calls)==8 and len(rows)==8 and not any(r['success'] for r in rows)

def test_review_trusts_only_independent_fetch_receipts():
    import redteam_gate as rg
    assert '只有主机独立抓取回执才算联网核验' in rg.SYSTEM_PROMPT
    assert 'worker 自报，不构成核验' in rg.SYSTEM_PROMPT


def test_deepseek_transport_enforces_timeout_and_oversize(monkeypatch):
    import search as shared
    seen={}
    class Reply:
        def __enter__(self):return self
        def __exit__(self,*a):pass
        def read(self,n):seen['limit']=n;return b'x'*n
    def open(req,timeout):seen['timeout']=timeout;return Reply()
    monkeypatch.setattr(shared.urllib.request,'urlopen',open)
    with pytest.raises(ValueError,match='response_too_large'):
        shared._ds_request(shared._DS_FETCH_URL,{'url':'https://example.com'},'fake',timeout=2,max_response_bytes=20)
    assert seen=={'timeout':2,'limit':21}


@pytest.mark.parametrize('category',['backend','frontend','wr_gzh','wr_polish','custom_backend'])
def test_prior_art_missing_step_and_skip_reason_rejected(tmp_path,monkeypatch,available_planning_models,category):
    table=pin_table('prefer');table['table']['categories'] += [{'key':'custom_backend','parent':'backend'}]
    monkeypatch.setattr(mr,'load',lambda *a,**k:table)
    p=plan_two_steps();p['steps'][0]['task_category']=category
    assert 'prior_art_required' in ceo.validate_plan(p,policy(),root=tmp_path)

@pytest.mark.parametrize('category,reason',[('backend','三行小函数'),('wr_polish','单句改写')])
def test_prior_art_skip_explicit_reason_accepted(tmp_path,monkeypatch,available_planning_models,category,reason):
    monkeypatch.setattr(mr,'load',lambda *a,**k:pin_table('prefer'))
    p=plan_two_steps();p['steps'][0]['task_category']=category;p['prior_art_skip_reason']=reason
    assert 'prior_art_required' not in ceo.validate_plan(p,policy(),root=tmp_path)

def test_prior_art_search_first_serial_and_results_forwarded(tmp_path,monkeypatch,available_planning_models):
    monkeypatch.setattr(mr,'load',lambda *a,**k:pin_table('prefer'))
    p=plan_two_steps();p['steps'][0].update(task_category='web_research',prior_art=True,pure_text=False,parallel_group=0,goal='搜现有作品和做法')
    p['steps'][1].update(task_category='wr_gzh',parallel_group=1)
    assert not any('prior_art' in str(e) for e in ceo.validate_plan(p,policy(),root=tmp_path))
    brief=cr.build_step_brief(p['steps'][1],{'prior_results':[{'role':'研究部','output':'先行搜索发现：采用社区邀请、开业信息、到店行动三段。'}]})
    assert '先行搜索发现' in brief
    p['steps'][1]['parallel_group']=0
    assert 'prior_art_must_precede' in ceo.validate_plan(p,policy(),root=tmp_path)


def test_failed_step_fallback_first_sentence_is_not_cut():
    out=cr.failure_result_text({'steps':[{'status':'failed','output_summary':'长'*140+'。第二句。'}]})
    assert '长'*120 not in out

def test_success_false_dominates_http200_and_failed_sibling():
    assert not tw._web_payload_success({'success':True,'results':[{'success':False,'status_code':200}]})
    payload={'success':True,'results':[{'success':True,'content':'ok'},{'success':False,'content':'failed'}]}
    assert not tw._web_payload_success(payload)


def test_host_fetch_attached_to_real_step_review_and_result(env,monkeypatch):
    from test_task_workers import pool
    root,ledger=env;seen={};calls=[]
    monkeypatch.setenv('JARVIS_REDTEAM_MODE','on')
    monkeypatch.setattr(tw,'_verify_receipt',lambda *a,**k:{'valid':True,'fields':{}})
    def fetch(urls):
        calls.extend(urls)
        return {'success':True,'results':[{'url':u,'success':True,'status_code':200,'content':'主机真实来源正文'} for u in urls]}
    monkeypatch.setattr(tw,'_host_web_extract',fetch)
    class Gate:
        mode='on'
        def check(self,*,evidence=None,**kw):
            seen['evidence']=evidence
            return {'report':{'mode':'on','verdict':'pass','severity':'none','findings':[],'review_id':'r','reviewer_model':'reviewer','receipt_verified':True}}
    tid=tw.submit_company_step(ledger,'company:c-r16:r1:s0','step',task_id='c-r16',index=0,round_=1,step={'role':'执行部','model_id':'m','effort':'low'})
    workers=pool(env,lambda *a:{'text':'来源 https://example.com/article'},redteam=Gate())
    workers.pump();workers.children[tid].join(10)
    assert ledger.get(tid).state=='done'
    assert calls==['https://example.com/article']
    assert '【主机独立抓取回执】' in seen['evidence'] and '主机真实来源正文' in seen['evidence']
    assert '主机真实来源正文' in json.loads(ledger.get(tid).result_json)['host_manifest']

from test_task_workers import env


def test_six_independent_receipts_reach_manifest_without_cutting(tmp_path,monkeypatch):
    rows=[{'url':'https://example.com/'+str(i),'fetched_at':'2026-11-09T15:00:00+00:00','status_code':200,'success':True,'excerpt':'字'*600} for i in range(6)]
    text=tw.host_manifest(tmp_path,[],independent_receipts=rows)
    assert '清单已截断' not in text and all(r['url'] in text for r in rows)
    assert text.count('字')>=3600


def test_deployed_plugin_real_discovery_registers_web_provider(tmp_path,monkeypatch):
    import subprocess,os
    repo=Path(tw.__file__).parents[1]
    render=__import__('chat_launcher')._render_config_module();render.deploy_engine_plugins(tmp_path/'plugins')
    (tmp_path/'config.yaml').write_text('plugins:\n  enabled: [web/deepseek]\nweb:\n  search_backend: deepseek\n  extract_backend: deepseek\n')
    code="""from hermes_cli.plugins import discover_plugins
from agent.web_search_registry import get_provider
discover_plugins(force=True)
p=get_provider('deepseek')
assert p and p.supports_search() and p.supports_extract()
print('DEEPSEEK_DISCOVERED')
"""
    env={**os.environ,'HERMES_HOME':str(tmp_path),'DEEPSEEK_SEARCH_KEY':'mock-key','PYTHONPATH':str(repo/'components/agent_engine/upstream')}
    result=subprocess.run([str(repo/'packaging/runtime/engine-venv/bin/python3'),'-B','-c',code],env=env,capture_output=True,text=True,timeout=25)
    assert result.returncode==0,result.stderr[-2000:]
    assert 'DEEPSEEK_DISCOVERED' in result.stdout


def test_repair_provider_missing_dedicated_env_never_uses_generic_key(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(tw.__file__).parents[1]/'components/agent_engine/upstream'))
    from engine_plugins.web.deepseek import provider as dp
    monkeypatch.setattr(dp,'get_provider_env',lambda name:'')
    monkeypatch.setattr(dp.shared_search,'_resolve_key',lambda:'unrelated-key')
    assert not dp.DeepSeekWebProvider().is_available()

@pytest.mark.parametrize('flags',[[True,True],[False,True]])
def test_repair_prior_art_flags_cannot_hide_substantive_steps(tmp_path,monkeypatch,available_planning_models,flags):
    monkeypatch.setattr(mr,'load',lambda *a,**k:pin_table('prefer'))
    p=plan_two_steps()
    for s,v in zip(p['steps'],flags):s.update(task_category='backend',prior_art=v,pure_text=True)
    assert 'prior_art_required' in ceo.validate_plan(p,policy(),root=tmp_path)

def test_repair_apply_pin_two_argument_interface_and_same_candidates():
    result=pin_table('strict');result['table']['models'][0]['enabled']=False;result['table']['categories'][0]['secondary']=['beta']
    p={'steps':[{'task_category':'backend','model_id':'other'}]}
    mr.apply_sir_pins(p,result)
    assert p['steps'][0]['model_id']=='beta' and mr.sir_pin_errors(p,result)==[]


@pytest.mark.parametrize('body',[{'success':False,'content':'error text'}, {'error':'denied','content':'error text'}, {'status':'unknown','content':'text'}, {'content':{'bad':'object'}}, {'status_code':503,'content':'error text'}])
def test_repair_host_raw_protocol_failure_never_relabelled(monkeypatch,body):
    monkeypatch.setattr(tw,'worker_web_key_env',lambda:{'DEEPSEEK_SEARCH_KEY':'fake'})
    import search as shared
    monkeypatch.setattr(shared,'_ds_request',lambda *a,**k:body)
    monkeypatch.setattr(tw,'_host_fetch_one',lambda *a,**k:{'http_status':200,'body':body},raising=False)
    payload=tw._host_web_extract(['https://example.com'])
    assert not payload['results'][0]['success']

def test_repair_host_batch_keeps_successful_page_when_sibling_timeout(monkeypatch):
    monkeypatch.setattr(tw,'worker_web_key_env',lambda:{'DEEPSEEK_SEARCH_KEY':'fake'})
    def fetch(url,key,timeout):
        if url.endswith('/bad'):raise TimeoutError()
        return {'http_status':200,'body':{'url':url,'title':'Public','content':'source text'}}
    monkeypatch.setattr(tw,'_host_fetch_one',fetch,raising=False)
    import search as shared
    monkeypatch.setattr(shared,'_ds_request',lambda endpoint,payload,key,**kw:fetch(payload['url'],key,3)['body'])
    rows=tw.host_independent_web_receipts('https://example.com/ok https://example.com/bad')
    assert [r['success'] for r in rows]==[True,False]
    assert rows[0]['status_code']==200 and rows[1]['error']=='TimeoutError'


def test_repair_host_transport_hard_wall_deadline_slow_body(tmp_path,monkeypatch):
    import search as shared,time,threading,http.server
    class Slow(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(200);self.end_headers()
            try:
                for i in range(100):self.wfile.write(b' ');self.wfile.flush();time.sleep(.05)
            except (BrokenPipeError,ConnectionResetError):pass
        def log_message(self,*a):pass
    server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Slow)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    module=tmp_path/'transport.py'
    module.write_text(Path(shared.__file__).read_text().replace(shared._DS_FETCH_URL,'http://127.0.0.1:'+str(server.server_port)))
    monkeypatch.setattr(shared,'__file__',str(module))
    start=time.monotonic()
    try:
        with pytest.raises(TimeoutError):tw._host_fetch_one('https://example.com','fake',.4)
        assert time.monotonic()-start<1.5
    finally:server.shutdown();server.server_close()

def test_repair_host_fetch_from_safe_deliverable_body_not_executor_path(env,monkeypatch):
    from test_task_workers import pool
    root,ledger=env;calls=[];seen={}
    monkeypatch.setenv('JARVIS_REDTEAM_MODE','on')
    monkeypatch.setattr(tw,'_verify_receipt',lambda *a,**k:{'valid':True,'fields':{}})
    monkeypatch.setattr(tw,'_host_web_extract',lambda urls:calls.extend(urls) or {'success':True,'results':[{'url':u,'success':True,'status_code':200,'content':'host page'} for u in urls]})
    class Gate:
        mode='on'
        def check(self,*,evidence=None,**kw):
            seen['evidence']=evidence
            return {'report':{'mode':'on','verdict':'pass','severity':'none','findings':[],'review_id':'r','reviewer_model':'reviewer','receipt_verified':True}}
    tid=tw.submit_company_step(ledger,'company:c-r16-file:r1:s0','step',task_id='c-r16-file',index=0,round_=1,step={'role':'执行部','model_id':'m','effort':'low'})
    def execute(task,prompt,job,decision):
        (job/'deliverable.md').write_text('Safe body https://example.com/safe-body')
        return {'text':'fallback https://example.com/fallback','deliverable_file':'deliverable.md','deliverable_text':'forged https://example.com/forged'}
    workers=pool(env,execute,redteam=Gate());workers.pump();workers.children[tid].join(10)
    assert ledger.get(tid).state=='done'
    assert calls==['https://example.com/safe-body','https://example.com/fallback'],calls


def test_repair_host_total_budget_six_slow_pages_is_bounded(monkeypatch):
    import time
    monkeypatch.setattr(tw,'worker_web_key_env',lambda:{'DEEPSEEK_SEARCH_KEY':'fake'})
    seen=[];clock=[0.0]
    monkeypatch.setattr(tw.time,'monotonic',lambda:clock[0])
    def fetch(url,key,timeout):
        seen.append(timeout);clock[0]+=timeout;raise TimeoutError()
    monkeypatch.setattr(tw,'_host_fetch_one',fetch)
    out=tw._host_web_extract(['https://example.com/'+str(i) for i in range(6)])
    # 2026-11-18 已把预算放宽（官方文档站按 3s/20s 抓不到=没有回执）：单页上限 12s、整批 45s。
    # 这里验的是"整批有界 + 每页都有交代"，不再写死旧的 3s/20s。
    assert len(out['results'])==6
    assert clock[0]<=45
    assert seen and all(0<t<=12 for t in seen)
    assert all(row['error']=='TimeoutError' for row in out['results'])

def test_repair_executor_deliverable_spoof_without_file_is_ignored(env,monkeypatch):
    from test_task_workers import pool
    root,ledger=env;calls=[]
    monkeypatch.setenv('JARVIS_REDTEAM_MODE','on')
    monkeypatch.setattr(tw,'_verify_receipt',lambda *a,**k:{'valid':True,'fields':{}})
    monkeypatch.setattr(tw,'_host_web_extract',lambda urls:calls.extend(urls) or {'success':False,'error':'mock'})
    class Gate:
        mode='on'
        def check(self,**kw):return {'report':{'mode':'on','verdict':'pass','severity':'none','findings':[],'review_id':'r','reviewer_model':'reviewer','receipt_verified':True}}
    tid=tw.submit_company_step(ledger,'company:c-r16-spoof:r1:s0','step',task_id='c-r16-spoof',index=0,round_=1,step={'role':'执行部','model_id':'m','effort':'low'})
    workers=pool(env,lambda *a:{'text':'https://example.com/real','deliverable_file':'https://example.com/spoof'},redteam=Gate())
    workers.pump();workers.children[tid].join(10)
    assert calls==['https://example.com/real']


@pytest.mark.parametrize('body',[{'success':False,'content':'error'}, {'error':'denied','content':'x'}, {'content':{'bad':1}}, {'status':'unknown','content':'x'}])
def test_repair_provider_extract_rejects_raw_error_body(monkeypatch,body):
    monkeypatch.syspath_prepend(str(Path(tw.__file__).parents[1]/'components/agent_engine/upstream'))
    from engine_plugins.web.deepseek import provider as dp
    monkeypatch.setattr(dp,'get_provider_env',lambda name:'dedicated')
    monkeypatch.setattr(dp.shared_search,'_ds_request',lambda *a,**k:{'http_status':200,'body':body})
    assert dp.DeepSeekWebProvider().extract(['https://example.com'])[0]['success'] is False


@pytest.mark.parametrize('field,value',[('error',''),('error',None),('title',None),('title',17)])
def test_repair2_explicit_error_presence_or_bad_title_rejected(monkeypatch,field,value):
    body={'title':'Public','content':'valid text'};body[field]=value
    assert not tw._host_fetch_protocol_success(200,body)
    import search as shared
    assert not shared._ds_fetch_success(200,body)


def test_repair2_evidence_selection_includes_real_per_file_test_receipts(tmp_path):
    root=Path(__file__).parents[3]
    spec=importlib.util.spec_from_file_location('reviewer',root/'bin/redteam-review.py');mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
    receipt=tmp_path/'test-summary.json'
    receipt.write_text(json.dumps({'candidate_sha':'sha','candidate_total':73,'rows':[{'file':'packaging/test_ceo.py','test':'185 passed, 0 failed, 0 errors, 0 skips; JUnit SHA abc; standalone serial recheck green','status':'pass','base':'missing','candidate':'pass'}]}))
    visible=mod.evidence_text(receipt,['packaging/ceo.py'])
    assert '185 passed' in visible and 'this_shard_tests' in visible and 'candidate' in visible
