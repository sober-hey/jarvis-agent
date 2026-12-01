"""R1: offline privacy, provider isolation, durable research and review regressions."""
import json
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import search
from self_evolution import SelfEvolution
from test_self_evolution import _build_evolution


class EvolutionR1(unittest.TestCase):
    def setUp(self):
        self.evo, self.mind = _build_evolution(self)
        import socket
        dns = patch.object(socket, 'getaddrinfo', return_value=[
            (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 443))])
        dns.start()
        self.addCleanup(dns.stop)
        self.base = self.evo.root / 'inputs'
        (self.base / 'docs').mkdir(parents=True)
        (self.base / 'data/devmap').mkdir(parents=True)
        self.env = patch.dict('os.environ', {'JARVIS_BASE': str(self.base)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_dynamic_topics_use_all_three_sources_without_personal_body(self):
        (self.base / 'docs/LEARNING_LOOP_DESIGN.md').write_text('## 一、章程与差距\n**a. 差距感知。**\n## 二、其他\nPRIVATE_TEXT')
        (self.base / 'data/devmap/features.json').write_text(json.dumps({'nodes': [
            {'id': 'x', 'name': '暂停的接入', 'status': 'paused', 'desc': 'PRIVATE_TEXT'},
            {'id': 'y', 'name': '待办的记忆', 'status': 'todo'},
            {'id': 'z', 'name': '已完成', 'status': 'done'}]}))
        self.mind.append('model_error', {'error_type': 'TimeoutError', 'text': 'PRIVATE_TEXT'}, source='test')
        topics = self.evo._research_topics()
        self.assertTrue(any('差距' in t for t in topics))
        self.assertTrue(any('暂停的接入' in t for t in topics))
        self.assertTrue(any('TimeoutError' in t for t in topics))
        self.assertNotIn('PRIVATE_TEXT', repr(topics))
        self.assertNotIn('已完成', repr(topics))
        self.assertLessEqual(len(topics), 8)
        self.assertEqual(len(topics), len(set(topics)))

    def test_deepseek_search_is_official_only_and_errors_are_not_silent(self):
        with patch.object(search, '_resolve_key', return_value='fixture'), patch.object(search, '_ds_request', return_value=[{'url': 'https://example.org/a', 'title': 'A'}]) as call, patch.object(search, '_get_html', side_effect=AssertionError('forbidden')):
            rows = search.search_official('query', 3)
            self.assertEqual(rows[0]['title'], 'A')
            self.assertEqual(call.call_args.args[0], 'https://api.deepseek.com/v1/tools/search')
        with patch.object(search, '_resolve_key', return_value='fixture'), patch.object(search, '_ds_request', side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                search.search_official('query', 3)

    def test_material_and_fetch_failure_still_make_linked_research_proposal(self):
        self.evo.search_fn = None
        rows = [{'title': 'SQLite recovery', 'url': 'https://www.sqlite.org/wal.html', 'snippet': 'WAL recovery documentation'}]
        with patch.object(search, 'search_official', return_value=rows), patch.object(search, 'fetch_official', return_value=None), patch.object(self.evo, '_http', side_effect=AssertionError('no direct network')), patch.object(self.evo, '_model', return_value={'text': 'not JSON'}):
            proposals = self.evo.research_session(['durable recovery'])
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0].source_url, rows[0]['url'])
        payload = self.mind.recent('evolution_proposal', 1)[0]['payload']
        self.assertEqual(payload['proposal_type'], 'research')
        self.assertTrue(payload['requires_validation'])
        self.assertTrue(any(e['stage'] == 'deepseek_fetch' for e in self.evo.last_session_errors))
        with self.assertRaises(PermissionError):
            self.evo.apply_proposal(proposals[0].proposal_id, '', None)

    def test_review_r1_bounds_and_default_notification(self):
        with patch.object(search, '_resolve_key', return_value='fixture'), patch.object(search, '_ds_request', return_value=[{'url': 'https://example.org/'+str(i)} for i in range(100)]) as request:
            for count, expected in [(-1, 1), (0, 1), (100, 50)]:
                self.assertEqual(len(search.search_official('test', count)), expected)
                self.assertEqual(request.call_args.args[1]['count'], expected)
        with patch.object(search, '_resolve_key', return_value='fixture'), patch.object(search, '_ds_request', side_effect=AssertionError('must reject before network')):
            for url in ['file:///etc/passwd', 'https://127.0.0.1/', 'https://localhost/', 'https://user:pw@example.org/', 'https://example.local/', 'https://10.0.0.1/', 'https://example.org:444/']:
                with self.assertRaises(ValueError):
                    search.fetch_official(url)
        with patch.object(self.evo, 'research_session', return_value=[]), patch.object(self.evo, 'notify_pending_proposals', side_effect=AssertionError('default sends')):
            self.evo.run_weekly()

    def test_dns_nonpublic_answer_blocks_before_request(self):
        import socket
        blocked = ['10.0.0.1', '127.0.0.1', '169.254.1.1', '240.0.0.1',
                   '224.0.0.1', '0.0.0.0', '100.64.0.1', '100.127.255.254',
                   '::1', 'fc00::1', 'fe80::1', 'ff02::1', '::',
                   '::ffff:127.0.0.1', '::ffff:100.64.0.1']
        with patch.object(search, '_resolve_key', return_value='fixture'), patch.object(
            search, '_ds_request', return_value={'content': 'unsafe'}) as request:
            for address in blocked:
                family = socket.AF_INET6 if ':' in address else socket.AF_INET
                answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 443)),
                           (family, socket.SOCK_STREAM, 6, '', (address, 443))]
                with self.subTest(address=address), patch.object(socket, 'getaddrinfo', return_value=answers):
                    with self.assertRaises(ValueError):
                        search.fetch_official('https://docs.example.org/a')
            request.assert_not_called()

    def test_dns_public_answers_preserve_original_url(self):
        import socket
        url = 'https://docs.example.org/path?q=1#part'
        answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 443)),
                   (socket.AF_INET6, socket.SOCK_STREAM, 6, '', ('2606:4700:4700::1111', 443))]
        with patch.object(socket, 'getaddrinfo', return_value=answers) as dns, patch.object(
            search, '_resolve_key', return_value='fixture'), patch.object(
            search, '_ds_request', return_value={'content': 'ok'}) as request:
            self.assertEqual(search.fetch_official(url), 'ok')
        dns.assert_called_once_with('docs.example.org', 443, type=socket.SOCK_STREAM)
        self.assertEqual(request.call_args.args[1], {'url': url})

    def test_dns_failure_and_empty_answer_block_before_request(self):
        import socket
        with patch.object(search, '_resolve_key', return_value='fixture'), patch.object(
            search, '_ds_request') as request:
            with patch.object(socket, 'getaddrinfo', side_effect=socket.gaierror('fixture')):
                with self.assertRaises(socket.gaierror):
                    search.fetch_official('https://docs.example.org/a')
            with patch.object(socket, 'getaddrinfo', return_value=[]):
                with self.assertRaises(ValueError):
                    search.fetch_official('https://docs.example.org/a')
            request.assert_not_called()

    def test_dns_timeout_blocks_before_request(self):
        import socket, threading, time
        release = threading.Event()
        def slow(*args, **kwargs):
            release.wait(2)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 443))]
        with patch.object(socket, 'getaddrinfo', side_effect=slow), patch.object(
            search, '_DNS_TIMEOUT', 0.02), patch.object(search, '_resolve_key', return_value='fixture'), patch.object(
            search, '_ds_request') as request:
            start = time.monotonic()
            try:
                with self.assertRaises(TimeoutError):
                    search.fetch_official('https://docs.example.org/a')
                self.assertLess(time.monotonic()-start, 0.5)
                request.assert_not_called()
            finally:
                release.set()

    def test_dns_failure_is_single_source_error_and_next_source_survives(self):
        import socket
        self.evo.search_fn = None
        rows = [{'url': 'https://bad.example.org/a', 'title': 'Bad', 'snippet': 'Evidence'},
                {'url': 'https://good.example.org/a', 'title': 'Good', 'snippet': 'Evidence'}]
        def dns(host, *args, **kwargs):
            if host == 'bad.example.org':
                raise socket.gaierror('fixture')
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 443))]
        with patch.object(socket, 'getaddrinfo', side_effect=dns), patch.object(
            search, 'search_official', return_value=rows), patch.object(search, '_resolve_key', return_value='fixture'), patch.object(
            search, '_ds_request', return_value={'content': 'Evidence'}) as request:
            proposals = self.evo.research_session(['bounded research'])
        self.assertEqual(len(proposals), 2)
        self.assertTrue(any(p.source_url == rows[1]['url'] for p in proposals))
        self.assertTrue(any(e['stage'] == 'deepseek_fetch' and e['error_type'] == 'gaierror'
                            for e in self.evo.last_session_errors))
        self.assertEqual(request.call_count, 1)

    def test_fetch_preserves_original_exception_class(self):
        with patch.object(search, '_resolve_key', return_value='fixture'), patch.object(search, '_ds_request', side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                search.fetch_official('https://example.org/a')

    def test_fetch_rejects_ambiguous_ip_and_local_hosts_before_request(self):
        rejected = [
            'https://127.1/', 'https://2130706433/', 'https://0x7f000001/',
            'https://0177.0.0.1/', 'https://127.0.0x0.1/',
            'https://localhost/', 'https://x.local/', 'https://x.internal/',
            'https://10.0.0.1/', 'https://[::1]/', 'https://user@example.org/',
            'https://singlelabel/',
        ]
        with patch.object(search, '_resolve_key', return_value='fixture'), patch.object(
            search, '_ds_request', side_effect=AssertionError('rejected URL reached fetch')
        ):
            for url in rejected:
                with self.subTest(url=url), self.assertRaises(ValueError):
                    search.fetch_official(url)

    def test_fetch_accepts_dotted_public_domain_and_posts_original_url(self):
        with patch.object(search, '_resolve_key', return_value='fixture'), patch.object(
            search, '_ds_request', return_value={'content': 'ok'}
        ) as request:
            self.assertEqual(search.fetch_official('https://docs.example.org/path'), 'ok')
        self.assertEqual(request.call_args.args[1]['url'], 'https://docs.example.org/path')

    def test_web_candidate_imports_package_context(self):
        import importlib
        module = importlib.import_module('packaging.self_evolution')
        instance = object.__new__(module.SelfEvolution)
        instance._error = lambda *args: None
        instance.search_fn = None
        with patch('packaging.search.search_official', return_value=[]), patch(
            'packaging.search.fetch_official', return_value=None
        ):
            self.assertEqual(instance._web_candidates('bounded'), [])

    def test_web_candidate_imports_direct_script_context(self):
        module = __import__('self_evolution')
        instance = object.__new__(module.SelfEvolution)
        instance._error = lambda *args: None
        instance.search_fn = None
        with patch('search.search_official', return_value=[]), patch(
            'search.fetch_official', return_value=None
        ):
            self.assertEqual(instance._web_candidates('bounded'), [])

    def test_partial_topic_failure_continues_other_topics(self):
        def rows(query, max_results):
            if 'failed topic' in query:
                raise TimeoutError()
            return [{'url': 'https://example.org/ok', 'title': 'Evidence', 'snippet': 'Material'}]
        with patch.object(search, 'search_official', side_effect=rows), patch.object(search, 'fetch_official', return_value=None):
            proposals = self.evo.research_session(['failed topic', 'working topic'])
            self.assertEqual(len(proposals), 1)
            self.assertTrue(any(e['stage'] == 'deepseek_search' and e['error_type'] == 'TimeoutError' for e in self.evo.last_session_errors))
            self.assertEqual(self.evo.research_session(['working topic']), [])

    def test_research_card_cannot_be_approved_even_with_valid_bytes(self):
        with patch.object(search, 'search_official', return_value=[{'url': 'https://example.org/a', 'title': 'A', 'snippet': 'Evidence'}]), patch.object(search, 'fetch_official', return_value='Evidence'):
            proposal = self.evo.research_session(['bounded research'])[0]
        self.assertEqual(proposal.estimated_value, 0.0)
        self.assertEqual(len(self.evo.get_pending_proposals()), 1)
        with self.assertRaises(PermissionError):
            self.evo.approve_proposal(proposal.proposal_id, '', None, reviewer='Hermes')

    def test_default_review_failure_skips_only_that_candidate(self):
        stamp = datetime.now(UTC).isoformat()
        candidates = [{'url': 'https://github.com/example/' + name, 'title': name,
                       'updated': stamp, 'content': 'Evidence'} for name in ['bad', 'good']]
        good = {'estimated_value': 0.8, 'summary': 'Isolated adapter trial', 'skill_name': 'isolated_trial',
                'useful': True, 'novel': True, 'evidence_sufficient': True,
                'requires_core_change': False, 'rationale': 'Fixture gap'}
        with patch.object(self.evo, '_candidates', return_value=candidates), patch.object(self.evo, '_model', side_effect=[{'text': 'not JSON'}, {'text': json.dumps(good)}]):
            proposals = self.evo.research_session(['review failure recovery'])
        self.assertEqual(len(proposals), 1)
        self.assertEqual(self.evo.last_session_errors[0]['error_type'], 'ReviewBodyInvalid')

    def test_bad_candidate_does_not_discard_other_source(self):
        self.evo.search_fn = None
        rows = [{'url': 'http://127.0.0.1/', 'title': 'bad', 'snippet': 'bad'}, {'url': 'https://docs.python.org/3/library/sqlite3.html', 'title': 'SQLite', 'snippet': 'Thread safety documentation'}]
        with patch.object(search, 'search_official', return_value=rows), patch.object(search, 'fetch_official', side_effect=TimeoutError), patch.object(self.evo, '_model', side_effect=RuntimeError('private')):
            proposals = self.evo.research_session(['thread safe database'])
        self.assertEqual(len(proposals), 1)
        self.assertTrue(proposals[0].source_url.startswith('https://docs.python.org'))
        self.assertNotIn('private', repr(self.evo.last_session_errors))

    def test_topics_fallback_is_bounded(self):
        topics = self.evo._research_topics()
        self.assertGreater(len(topics), 0)
        self.assertLessEqual(len(topics), 8)

    def test_weekly_does_not_notify_when_explicitly_disabled(self):
        self.evo.search_fn = None
        with patch.object(search, 'search_official', return_value=[{'url': 'https://example.org/a', 'title': 'A', 'snippet': 'Evidence'}]), patch.object(search, 'fetch_official', return_value='Evidence'), patch.object(self.evo, '_model', return_value={'text': '{}'}), patch.object(self.evo, '_notify_pending', side_effect=AssertionError('message forbidden')):
            proposals = self.evo.run_weekly(now=datetime.now(UTC), notify=False)
        self.assertGreaterEqual(len(proposals), 1)


if __name__ == '__main__':
    unittest.main()
