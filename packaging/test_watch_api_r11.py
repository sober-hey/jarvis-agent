"""r11 RED tests: corp_id + Haversine location fix + dedup + notify distance.

Locks the client-reported r10 defects. Written FIRST; must FAIL with
assertion failures (not collection errors) against the r10 production
modules, then pass on the r11 candidate. Only symbols that exist in r10
(DINGTALK_URL, compile_attendance, validate_compiled, IntentRejected) are
referenced, so the red run is a real behavioral failure.
"""
import os
import sys
import unittest
import json

_HERE = os.path.dirname(os.path.abspath(__file__))
for _cand in (os.path.join(_HERE, 'packaging'), _HERE):
    if os.path.isfile(os.path.join(_cand, 'shortcut_forge.py')):
        if _cand not in sys.path:
            sys.path.insert(0, _cand)
        break

import shortcut_forge as forge  # type: ignore

BASE_INTENT = {'name': '公司考勤', 'intent': {
    'kind': 'attendance', 'weekdays': [1, 2, 3, 4, 5, 6],
    'time_windows': [['08:00', '09:00'], ['12:00', '13:00'], ['18:00', '19:00']],
    'location': 'company', 'operations': ['dingtalk_attendance', 'notify'],
    'questions': ['company_address', 'radius_m']}}


def _actions(plan):
    return plan['actions']


def _ids(plan):
    return [a['identifier'] for a in _actions(plan)]


def _params(plan, ident):
    return [a['params'] for a in _actions(plan) if a['identifier'] == ident]


class CorpIdTests(unittest.TestCase):
    def compile(self, **kw):
        obj = json.loads(json.dumps(BASE_INTENT))
        obj.update(kw)
        return forge.compile_attendance(obj)

    def test_no_corp_id_keeps_plain_url(self):
        # invariant: absent corp_id must be byte-identical to r10 (13:58 rule)
        plan = self.compile()
        urls = _params(plan, 'is.workflow.actions.openurl')
        self.assertEqual(len(urls), 1)
        self.assertEqual(urls[0]['WFInput'], forge.DINGTALK_URL)

    def test_corp_id_joins_inner_attendance_url(self):
        plan = self.compile(corp_id='ding0123456789abcdef')
        urls = _params(plan, 'is.workflow.actions.openurl')
        self.assertEqual(len(urls), 1)
        url = urls[0]['WFInput']
        self.assertTrue(url.startswith('dingtalk://dingtalkclient/page/link?url='), url)
        # corpId must be encoded into the INNER attendance URL query
        self.assertIn('index.html%3FcorpId%3Dding0123456789abcdef', url)
        inner = __import__('urllib.parse', fromlist=['x']).unquote(url.split('url=', 1)[1])
        self.assertTrue(inner.startswith('https://attend.dingtalk.com/attend/index.html?corpId=ding0123456789abcdef'), inner)

    def test_corp_id_rejects_bad_charset_or_length(self):
        with self.assertRaises(forge.IntentRejected):
            self.compile(corp_id='bad id with spaces')
        with self.assertRaises(forge.IntentRejected):
            self.compile(corp_id='x' * 129)
        with self.assertRaises(forge.IntentRejected):
            self.compile(corp_id=12345)

    def test_corp_id_not_echoed_outside_url(self):
        plan = self.compile(corp_id='dingSECRETSECRET')
        self.assertEqual(plan['name'], '公司考勤')
        self.assertNotIn('dingSECRETSECRET', plan['summary'])
        blob = json.dumps(plan, ensure_ascii=False, default=str)
        # appears exactly once: inside the encoded openurl WFInput
        self.assertEqual(blob.count('dingSECRETSECRET'), 1)


class LocationMathTests(unittest.TestCase):
    """r10 defect: text address + Maps getdistance misjudged range and does
    not run in the background. r11: pure-math Haversine on coordinates."""

    def compile(self):
        return forge.compile_attendance(json.loads(json.dumps(BASE_INTENT)))

    def test_no_maps_getdistance_action(self):
        plan = self.compile()
        self.assertNotIn('is.workflow.actions.getdistance', _ids(plan))

    def test_calculate_expression_used_for_distance(self):
        plan = self.compile()
        self.assertIn('is.workflow.actions.calculateexpression', _ids(plan))

    def test_location_properties_extracted(self):
        plan = self.compile()
        self.assertIn('is.workflow.actions.properties.locations', _ids(plan))
        props = _params(plan, 'is.workflow.actions.properties.locations')
        self.assertEqual(sorted(p['WFContentItemPropertyName'] for p in props),
                         ['Latitude', 'Longitude'])

    def test_company_coordinates_asked_at_import(self):
        plan = self.compile()
        qs = plan['import_questions']
        lat = [q for q in qs if '纬度' in q['Text']]
        lon = [q for q in qs if '经度' in q['Text']]
        self.assertEqual(len(lat), 1)
        self.assertEqual(len(lon), 1)
        for q in lat + lon:
            a = _actions(plan)[q['ActionIndex']]
            self.assertEqual(a['identifier'], 'is.workflow.actions.number')
            self.assertIn(q['ParameterKey'], a['params'])


class RadiusAndNotifyTests(unittest.TestCase):
    def compile(self):
        return forge.compile_attendance(json.loads(json.dumps(BASE_INTENT)))

    def test_radius_default_500_with_hint(self):
        plan = self.compile()
        rq = [q for q in plan['import_questions']
              if q['ParameterKey'] == 'WFNumberActionNumber' and '半径' in q['Text']]
        self.assertEqual(len(rq), 1)
        self.assertEqual(rq[0]['DefaultValue'], 500)
        self.assertIn('500', rq[0]['Text'])
        target = _actions(plan)[rq[0]['ActionIndex']]
        self.assertEqual(target['params']['WFNumberActionNumber'], 500)

    def test_notifications_carry_distance(self):
        plan = self.compile()
        notes = _params(plan, 'is.workflow.actions.notification')
        self.assertGreaterEqual(len(notes), 2)
        # the distance output is the calculateexpression that consumes h
        h_ids = set()
        for a in _actions(plan):
            if a['identifier'] == 'is.workflow.actions.calculateexpression':
                tok = a['params']['Input']
                for ref in tok['Value']['attachmentsByRange'].values():
                    h_ids.add(ref.get('OutputUUID'))
        distance_uuid = None
        for a in _actions(plan):
            if a['identifier'] == 'is.workflow.actions.calculateexpression':
                tok = a['params']['Input']
                for ref in tok['Value']['attachmentsByRange'].values():
                    if len([x for x in tok['Value']['attachmentsByRange'].values()]) == 1 and a['params']['UUID'] in h_ids:
                        pass
        # simpler: distance is the calculateexpression whose expression contains 'asin'
        for a in _actions(plan):
            if a['identifier'] == 'is.workflow.actions.calculateexpression':
                if 'asin' in a['params']['Input']['Value']['string']:
                    distance_uuid = a['params']['UUID']
        self.assertIsNotNone(distance_uuid)
        saw = 0
        for n in notes:
            body = n['WFNotificationActionBody']
            if isinstance(body, dict) and body.get('WFSerializationType') == 'WFTextTokenString':
                for ref in body['Value']['attachmentsByRange'].values():
                    if ref.get('OutputUUID') == distance_uuid:
                        saw += 1
        self.assertGreaterEqual(saw, 2,
                                'both in-range and out-of-range notifications must carry the distance')


class DedupTests(unittest.TestCase):
    def compile(self):
        return forge.compile_attendance(json.loads(json.dumps(BASE_INTENT)))

    def test_dingtalk_open_guarded_by_stored_content(self):
        plan = self.compile()
        ids = _ids(plan)
        self.assertEqual(ids.count('is.workflow.actions.openurl'), 1)
        self.assertIn('is.workflow.actions.setstoredcontent', ids)
        self.assertIn('is.workflow.actions.getstoredcontent', ids)
        idx = ids.index('is.workflow.actions.openurl')
        context = ids[max(0, idx - 6):idx + 1]
        self.assertIn('is.workflow.actions.conditional', context,
                      'openurl must sit inside a conditional dedup/range guard')

    def test_stored_key_is_fixed(self):
        plan = self.compile()
        keys = [p['WFStoredContentKey'] for p in _params(plan, 'is.workflow.actions.setstoredcontent')
                if p.get('WFStoredContentKey')]
        self.assertTrue(keys and all(isinstance(k, str) and k for k in keys))


class ValidateCompiledR11Tests(unittest.TestCase):
    def test_validate_accepts_r11_template(self):
        obj = json.loads(json.dumps(BASE_INTENT))
        obj['corp_id'] = 'dingabc123'
        plan = forge.compile_attendance(obj)
        forge.validate_compiled(plan['actions'])

    def test_validate_rejects_foreign_openurl(self):
        obj = json.loads(json.dumps(BASE_INTENT))
        plan = forge.compile_attendance(obj)
        acts = json.loads(json.dumps(plan['actions']))
        for a in acts:
            if a['identifier'].endswith('openurl'):
                a['params']['WFInput'] = 'https://evil.example/steal'
        with self.assertRaises(forge.IntentRejected):
            forge.validate_compiled(acts)


if __name__ == '__main__':
    unittest.main(verbosity=2)


class StudioCorpIdTests(unittest.TestCase):
    """Gateway/studio-level corp_id behavior (r11)."""

    def _studio(self, response=None, prompt='每天 8–9 / 12–13 / 18–19 点，在公司位置范围自动打上下班卡，周天不打卡'):
        import importlib
        ss = importlib.import_module('shortcut_studio')
        import tempfile, plistlib
        from pathlib import Path
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        payload = {}
        def sign(src, dst):
            payload['plist'] = plistlib.loads(Path(src).read_bytes())
            Path(dst).write_bytes(b'AEA1' + Path(src).read_bytes())
        llm = (lambda _: response) if response is not None else None
        s = ss.ShortcutStudio(Path(tmp.name) / 'store', llm=llm, signer=sign)
        return s, payload

    def test_generate_accepts_corp_id_and_rejects_bad(self):
        s, payload = self._studio()
        out = s.generate('每天 8–9 / 12–13 / 18–19 点，在公司位置范围自动打上下班卡，周天不打卡', None, 'dingXYZ789')
        urls = [a['WFWorkflowActionParameters']['WFInput']
                for a in payload['plist']['WFWorkflowActions']
                if a['WFWorkflowActionIdentifier'].endswith('openurl')]
        self.assertEqual(len(urls), 1)
        self.assertIn('corpId%3DdingXYZ789', urls[0])
        with self.assertRaises(s.__class__ and __import__('shortcut_studio').StudioError):
            s.generate('每天 8–9 / 12–13 / 18–19 点，在公司位置范围自动打上下班卡，周天不打卡', None, 'bad id!')

    def test_llm_echoed_corp_id_is_ignored(self):
        # an LLM that echoes a corp_id in its plan JSON must NOT control the URL
        import json
        s, payload = self._studio(response=json.dumps({
            'name': '公司考勤', 'corp_id': 'dingLLMECHO',
            'intent': {'kind': 'attendance', 'weekdays': [1,2,3,4,5,6],
                       'time_windows': [['08:00','09:00'],['12:00','13:00'],['18:00','19:00']],
                       'location': 'company',
                       'operations': ['dingtalk_attendance','notify'],
                       'questions': ['company_address','radius_m']}}, ensure_ascii=False))
        out = s.generate('每天 8–9 / 12–13 / 18–19 点，在公司位置范围自动打上下班卡，周天不打卡', None, 'dingREAL1')
        urls = [a['WFWorkflowActionParameters']['WFInput']
                for a in payload['plist']['WFWorkflowActions']
                if a['WFWorkflowActionIdentifier'].endswith('openurl')]
        self.assertEqual(urls[0].count('corpId'), 1)
        self.assertIn('corpId%3DdingREAL1', urls[0])
        self.assertNotIn('dingLLMECHO', json.dumps(payload['plist'], default=str))

    def test_no_corp_id_is_r10_identical(self):
        s, payload = self._studio()
        out = s.generate('每天 8–9 / 12–13 / 18–19 点，在公司位置范围自动打上下班卡，周天不打卡', None)
        urls = [a['WFWorkflowActionParameters']['WFInput']
                for a in payload['plist']['WFWorkflowActions']
                if a['WFWorkflowActionIdentifier'].endswith('openurl')]
        self.assertEqual(urls, [forge.DINGTALK_URL])
        self.assertNotIn('corpId', json.dumps(out['summary']))
