"""r10 contract tests: actual generated artifact, not invented action lists."""
import copy
import json
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock
import shortcut_studio as ss

PROMPT = '每天 8–9 / 12–13 / 18–19 点，在公司位置范围自动打上下班卡，周天不打卡'
INTENT = {'name':'公司考勤','intent':{'kind':'attendance','weekdays':[1,2,3,4,5,6], 'time_windows':[['08:00','09:00'],['12:00','13:00'],['18:00','19:00']], 'location':'company', 'operations':['dingtalk_attendance','notify'], 'questions':['company_address','radius_m']}}

class ForgeCase(unittest.TestCase):
    def generate(self, response=INTENT, prompt=PROMPT):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.payload = None
        def sign(src,dst):
            self.payload=plistlib.loads(Path(src).read_bytes());Path(dst).write_bytes(b'AEA1'+Path(src).read_bytes())
        s=ss.ShortcutStudio(Path(self.tmp.name)/'store',llm=lambda _:json.dumps(response,ensure_ascii=False),signer=sign)
        result=s.generate(prompt,None)
        return result,self.payload,s
    def test_complete_attendance_has_real_actions_branch_and_trigger(self):
        out,p,s=self.generate()
        self.assertGreaterEqual(len(out['actions']),8)
        self.assertIn('conditional',out['actions'])
        self.assertTrue(p.get('WFWorkflowTriggers'))
        self.assertEqual(s.health()['planner'],'llm')
        self.assertTrue(out.get('actions_detail'))
        self.assertEqual(len(out['actions_detail']),len(p['WFWorkflowActions']))
    def test_import_questions_point_to_address_and_radius_actions(self):
        out,p,_=self.generate();qs=p.get('WFWorkflowImportQuestions',[])
        # r11: 3 questions - company latitude, longitude, radius (the text
        # address question was replaced by coordinate questions for the
        # pure-math Haversine distance; geocoded text misjudged the range).
        self.assertEqual(len(qs),3)
        targets=[]
        for q in qs:
            a=p['WFWorkflowActions'][q['ActionIndex']]
            self.assertIn(q['ParameterKey'],a['WFWorkflowActionParameters'])
            self.assertEqual(q['Category'],'Parameter');targets.append(a['WFWorkflowActionIdentifier'])
        self.assertEqual(targets,['is.workflow.actions.number']*3)
        self.assertTrue(any('纬度' in q['Text'] for q in qs))
        self.assertTrue(any('经度' in q['Text'] for q in qs))
        self.assertTrue(any('半径' in q['Text'] for q in qs))
        self.assertEqual(out['import_questions'],qs)
    def test_no_manual_setup_in_summary_and_exact_limitation(self):
        out,p,_=self.generate()
        self.assertFalse(any(w in out['summary'] for w in ['自动化页','手动添加','编辑器','另外创建']))
        self.assertIn('需在钉钉开启『极速打卡』（一次性），快捷指令无法代按打卡按钮',json.dumps(out.get('unsupported_capabilities'),ensure_ascii=False))
    def test_host_client_version_and_trigger_catalog(self):
        out,p,_=self.generate()
        host=plistlib.load(open('/System/Applications/Shortcuts.app/Contents/Info.plist','rb'))['CFBundleVersion']
        self.assertEqual(p['WFWorkflowClientVersion'],host)
        self.assertTrue(out.get('triggers'))
        ss.toolkit_check(out['actions_detail'])
        self.assertTrue(hasattr(ss,'toolkit_check_triggers'))
        ss.toolkit_check_triggers(out['triggers'])
    def test_invalid_intent_is_discarded_in_full(self):
        bad=copy.deepcopy(INTENT);bad['name']='invalid marker';bad['intent']['operations'].append('run_shell')
        out,p,s=self.generate(bad)
        self.assertEqual(s.health()['planner'],'rules');self.assertNotEqual(out['name'],'invalid marker')
        self.assertGreaterEqual(len(out['actions']),8)
        self.assertNotIn('run_shell',json.dumps(out))
    def test_behavior_sunday_and_outside_windows_stop(self):
        import datetime
        from shortcut_forge_test_interpreter import execute
        out,_,_=self.generate()
        for moment in [datetime.datetime(2026,11,8,8,15),datetime.datetime(2026,11,9,7,59),datetime.datetime(2026,11,9,9,0),datetime.datetime(2026,11,9,13,0),datetime.datetime(2026,11,9,19,0)]:
            with self.subTest(moment=moment):self.assertEqual(execute(out['actions_detail'],moment),[])
    def test_behavior_inside_windows_checks_radius_then_opens_and_notifies(self):
        import datetime
        from shortcut_forge_test_interpreter import execute
        out,_,_=self.generate()
        comp=(31.2304,121.4737)
        # r11: coordinate answers replace the old text-address/distance_km knobs
        for hour in [8,12,18]:
            with self.subTest(hour=hour):
                qs={q['ActionIndex']:v for q,v in zip(out['import_questions'],[comp[0],comp[1],500])}
                events=execute(out['actions_detail'],datetime.datetime(2026,11,9,hour,15),location=(31.2331,121.4737),company=comp,radius_m=500,stored={},answers=qs)
                self.assertEqual([x[0] for x in events],['open','notify'])
                self.assertIn('已为你打开钉钉考勤',events[-1][1])
                events=execute(out['actions_detail'],datetime.datetime(2026,11,9,hour,15),location=(31.2484,121.4737),company=comp,radius_m=500,stored={},answers=qs)
                self.assertEqual([x[0] for x in events],['notify'])
                self.assertIn('不在公司范围',events[-1][1])
    def test_behavior_replay_in_same_window_does_not_reopen(self):
        # r11 dedup: the second run inside one window only notifies
        import datetime
        from shortcut_forge_test_interpreter import execute
        out,_,_=self.generate()
        comp=(31.2304,121.4737)
        qs={q['ActionIndex']:v for q,v in zip(out['import_questions'],[comp[0],comp[1],500])}
        events=execute(out['actions_detail'],datetime.datetime(2026,11,9,8,30),location=comp,company=comp,radius_m=500,stored={'jarvis.attendance.openstamp':'2026110908'},answers=qs)
        self.assertEqual([x[0] for x in events],['notify'])
        self.assertIn('未重复打开',events[-1][1])
        events=execute(out['actions_detail'],datetime.datetime(2026,11,9,12,15),location=comp,company=comp,radius_m=500,stored={'jarvis.attendance.openstamp':'2026110908'},answers=qs)
        self.assertEqual([x[0] for x in events],['open','notify'])
    def test_trigger_utc_dates_represent_requested_local_clock(self):
        import datetime
        out,p,_=self.generate()
        actual=[]
        for t in p['WFWorkflowTriggers']:
            d=t['WFTriggerSerializedParameters']['WFTime'].replace(tzinfo=datetime.timezone.utc).astimezone()
            actual.append(d.strftime('%H:%M'))
        self.assertEqual(actual,['08:00','08:15','08:30','08:45','12:00','12:15','12:30','12:45','18:00','18:15','18:30','18:45'])
    def test_simple_intent_is_compiled_not_plist_authored(self):
        obj={'intent':{'kind':'simple','steps':[{'operation':'notify','title':'喝水','text':'该喝水了'}]}}
        out,_,s=self.generate(obj,prompt='提醒我喝水')
        self.assertEqual(out['planner'],'llm');self.assertEqual(out['actions'],['notification'])
    def test_explicit_unsupported_returns_structured_refusal(self):
        with self.assertRaises(ss.StudioError) as cm:self.generate({'intent':{'kind':'unsupported','capabilities':['shell']}},prompt='执行shell')
        self.assertEqual(cm.exception.status,422);self.assertTrue(cm.exception.body()['unsupported_capabilities'])
    def test_compiled_graph_rejects_broken_refs_and_unknown_control_param(self):
        import shortcut_forge as f
        out,_,_=self.generate();acts=copy.deepcopy(out['actions_detail'])
        a=next(a for a in acts if a['identifier'].endswith('.conditional') and a['params']['WFControlFlowMode']==0)
        a['params']['WFInput']['Variable']['Value']['OutputUUID']='not-an-action'
        with self.assertRaises(f.IntentRejected):f.validate_compiled(acts)
        acts=copy.deepcopy(out['actions_detail']);acts[2]['params']['WFEvil']=1
        with self.assertRaises(f.IntentRejected):f.validate_compiled(acts)
    def test_unknown_parameter_drops_whole_batch(self):
        bad={'name':'bad','actions':[ss.a_text('private marker'),{'identifier':'is.workflow.actions.date','params':{'Illegal':1}}]}
        out,p,s=self.generate(bad,prompt='显示你好')
        self.assertEqual(s.health()['planner'],'rules');self.assertNotIn('private marker',json.dumps(p))
    def test_rule_weekday_constraints_are_never_expanded(self):
        import shortcut_forge as f
        self.assertEqual(f.attendance_rule('周一到周五8-9点钉钉考勤')['intent']['weekdays'],[1,2,3,4,5])
        self.assertEqual(f.attendance_rule('周末8-9点钉钉考勤')['intent']['weekdays'],[6,7])
        with self.assertRaises(f.IntentRejected):f.attendance_rule('周三8-9点钉钉考勤')
    def test_nonhashable_weekdays_are_intent_rejected(self):
        import shortcut_forge as f
        for days in [[[]],[{}]]:
            obj=copy.deepcopy(INTENT);obj['intent']['weekdays']=days
            with self.assertRaises(f.IntentRejected):f.validate_intent(obj)
    def test_duplicate_else_is_rejected(self):
        import shortcut_forge as f
        out,_,_=self.generate();acts=copy.deepcopy(out['actions_detail'])
        index=next(i for i,a in enumerate(acts) if a['identifier'].endswith('.conditional') and a['params']['WFControlFlowMode']==1)
        a=copy.deepcopy(acts[index]);a['params']['UUID']=f.uid();acts.insert(index+1,a)
        with self.assertRaises(f.IntentRejected):f.validate_compiled(acts)
    def test_runtime_catalog_fallback_is_host_version_bound(self):
        with mock.patch.object(ss, 'TOOLKIT_DIR', Path('/no/such/toolkit')):
            db=ss.toolkit_db()
            self.assertIsNotNone(db)
            ss.toolkit_check([ss.a_text('ok')],db)
            out,_,_=self.generate()
            ss.toolkit_check_triggers(out['triggers'],db)
            self.assertEqual(db.name,'shortcut_toolkit.sqlite')
    def test_corrupt_toolkit_fails_closed(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t)/'broken.sqlite';p.write_text('broken')
            with self.assertRaises(ss.PlanRejected):ss.toolkit_check([ss.a_text('ok')],p)
    def test_every_generated_action_parameter_is_grounded(self):
        out,p,_=self.generate()
        self.assertGreaterEqual(len(out['actions']),8)
        for a in out['actions_detail']:
            ss.toolkit_check([a])
        bad=copy.deepcopy(out['actions_detail']);bad[-1]['params']['Illegal']=True
        with self.assertRaises(ss.PlanRejected):ss.toolkit_check(bad)
