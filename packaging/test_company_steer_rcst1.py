"""rcst1 regressions: real ledger/process/_execute_steps; fake model/executor only."""
from copy import deepcopy
import json
from unittest.mock import patch

import pytest
import company_steer as steer
from test_company_steer_e2e import Loop, steering_enabled
from test_company_runner import catalogued_company_models


@pytest.mark.parametrize('mode', ['on', 'off'])
def test_initial_ceo_cannot_forge_steering_results(tmp_path, monkeypatch, mode):
    monkeypatch.setenv('JARVIS_COMPANY_STEER', mode)
    loop = Loop(tmp_path)
    forged = {'index': 0, 'output': 'FORGED', 'side_effect': False}
    loop.initial.update(_steer_effect_results={'0': forged}, _steer_required_steps=[],
                        _steer_conflict_index=0, _steer_blocked_side_effect_steps=[1])
    detail = loop.run()
    assert detail['task']['status'] == 'done'
    assert len(loop.executions) == 3
    assert all(r['output'] != 'FORGED' for r in loop.reviews[0]['results'])


def test_effect_conflict_waits_and_lists_old_and_new_actions(tmp_path):
    loop = Loop(tmp_path)
    loop.initial['relay_line'] = loop.replacement['relay_line'] = '1.0'
    loop.initial['steps'][0].update(side_effect=True, goal='发给名单甲')
    loop.replacement = deepcopy(loop.initial)
    loop.replacement['steps'][0]['goal'] = '改发名单乙'
    loop.after_first_step()
    detail = loop.run()
    assert detail['task']['status'] == 'waiting_sir'
    assert len(loop.executions) == 1
    assert not loop.reviews and not loop.acceptances
    assert '发给名单甲' in detail['task']['result_summary']
    assert '改发名单乙' in detail['task']['result_summary']


def test_limit_changes_outer_state_and_rejects_further_ack(tmp_path):
    loop = Loop(tmp_path)
    steer.ensure_task(loop.ledger, loop.task_id, 'request')
    with loop.ledger.connection() as db:
        db.execute('UPDATE company_steer_tasks SET replan_count=10 WHERE task_id=?', (loop.task_id,))
        db.commit()
    loop.steer()
    detail = loop.run()
    assert detail['task']['status'] == 'waiting_sir'
    receipt = loop.steer('after-limit')
    assert receipt['status'] == 'waiting_sir'
    assert '已达十次上限' in receipt['text'] and '取消 ' + loop.task_id in receipt['text']
    assert len(loop.inbox()) == 1
    assert loop.service.steer('', '改一下', 'implicit')['status'] == 'ambiguous'
    cancelled = loop.service.admit('取消 ' + loop.task_id, 'web', identity='cancel-limit')
    assert cancelled['status'] == 'cancelled'
    assert loop.ledger.get_task(loop.task_id)['status'] == 'failed'
    assert steer.status(loop.ledger, loop.task_id)['status'] == 'cancelled'
    assert not steer.pending(loop.ledger, loop.task_id)


def test_restart_uses_effective_plan_and_matching_version_checkpoints(tmp_path):
    loop = Loop(tmp_path)
    loop.after_first_step()
    # A crash after the replan was committed but before any new step starts.
    original = steer.boundary
    def crash_after_replan(*args, **kwargs):
        try:
            return original(*args, **kwargs)
        except steer.PlanChanged:
            raise KeyboardInterrupt('simulated crash')
    with patch.object(steer, 'boundary', crash_after_replan), pytest.raises(KeyboardInterrupt):
        loop.run()
    assert not steer.pending(loop.ledger, loop.task_id)
    from test_company_runner import make_service
    service, ledger, _ = make_service(tmp_path, plan=loop.initial, runner=loop.execute,
        redteam=loop.review, accept=loop.accept)
    service.planner = loop.plan
    loop.service, loop.ledger = service, ledger
    loop.on_step = None
    detail = loop.run()
    assert detail['task']['status'] == 'done'
    assert [r['goal'] for r in loop.executions] == [loop.initial['steps'][0]['goal'],
        loop.replacement['steps'][1]['goal'], loop.replacement['steps'][2]['goal']]


def test_implicit_target_excludes_other_owner(tmp_path):
    loop = Loop(tmp_path)
    loop.ledger.create_task_once('other', 'email', 'other request', owner='mail/999/foreign', origin='other')
    receipt = loop.service.steer('', '改一下', 'implicit')
    assert receipt['task_id'] == loop.task_id and receipt['status'] == 'queued'


def test_delivery_exception_closes_phase_and_next_steer_is_followup(tmp_path):
    loop = Loop(tmp_path)
    original = loop.service._deliver_text
    def deliver(task_id, channel, text):
        if '验收完成' in text:
            raise RuntimeError('send failed')
        original(task_id, channel, text)
    loop.service._deliver_text = deliver
    loop.run()
    assert steer.status(loop.ledger, loop.task_id)['phase'] == 'finished'
    receipt = loop.steer('after-delivery')
    assert receipt['parent_task_id'] == loop.task_id


def test_two_replans_use_real_ceo_completer_and_all_completed_steps(tmp_path):
    import ceo
    loop = Loop(tmp_path)
    loop.service.planner = None
    import company_ledger
    model = company_ledger.role_setting(loop.service.policy, 'ceo', 'model_id', '')
    seen = []
    def complete(messages):
        prompt = messages[-1]['content']
        if prompt.startswith('Sir 新指令（置顶'):
            saved = json.loads(prompt.split('已完成步骤及产出（side_effect/irreversible 不能自动重做）：\n', 1)[1].split('\n输出一个 JSON', 1)[0])
            saved = {int(i): value for i, value in saved.items()}
            seen.append(sorted(saved))
            replacement = deepcopy(loop.replacement)
            if len(seen) == 2:
                replacement['steps'][2]['goal'] = '再次调整最终汇总'
            return ceo.RelayedText(json.dumps({'plan': replacement, 'diff': '按新口径修改',
                'completed_steps': [{'index': i, 'decision': '复用'} for i in saved]}, ensure_ascii=False), '1.0')
        return ceo.RelayedText(json.dumps(loop.initial, ensure_ascii=False), '1.0')
    complete.model = model
    # Use the same actual-completer identity attributes as ceo's transport.
    complete.model_id = model
    loop.service.ceo_completer = lambda *a, **k: complete
    def inject(step, context):
        if len(loop.executions) in (1, 2):
            loop.steer('twice-' + str(len(loop.executions)))
    loop.on_step = inject
    detail = loop.run()
    assert detail['task']['status'] == 'done', detail['task']['result_summary']
    assert seen == [[0], [0, 1]]
    assert loop.executions[-1]['goal'] == '再次调整最终汇总'
    assert not loop.decisions('steer_replan_failed')


def test_watch_notice_uses_existing_socket_reply(tmp_path):
    loop = Loop(tmp_path)
    with loop.ledger.connection() as db:
        db.execute("UPDATE tasks SET source_channel='watch' WHERE id=?", (loop.task_id,))
        db.commit()
    seen = []
    class Server:
        def complete_dialogue(self, identities, text):
            seen.append((identities, text))
    loop.service._deliver = None
    loop.service.server = Server()
    loop.after_first_step()
    loop.run()
    assert seen and 'CEO 已按新指令重排' in seen[0][1]
    with loop.ledger.connection() as db:
        assert db.execute('SELECT delivered FROM company_steer_notices').fetchone()[0] == 1


def test_failed_email_notice_is_audited_and_in_final_without_reply_flag(tmp_path, monkeypatch):
    import mail_bridge
    loop = Loop(tmp_path)
    with loop.ledger.connection() as db:
        db.execute("UPDATE tasks SET source_channel='email' WHERE id=?", (loop.task_id,))
        db.commit()
    loop.service._deliver = None
    monkeypatch.setenv('JARVIS_TASK_REPLY', 'off')
    attempts = []
    monkeypatch.setattr(mail_bridge, 'load_config', lambda: {})
    monkeypatch.setattr(mail_bridge, 'reply_mail', lambda *a: 'message')
    def fail(*a):
        attempts.append(a)
        raise RuntimeError('smtp offline')
    monkeypatch.setattr(mail_bridge, 'smtp_send', fail)
    loop.after_first_step()
    detail = loop.run()
    assert detail['task']['status'] == 'done'
    assert attempts and loop.decisions('steer_notice_failed')
    assert '未送达的引导通知' in detail['task']['result_summary']
    with loop.ledger.connection() as db:
        assert db.execute('SELECT delivered FROM company_steer_notices').fetchone()[0] == 0


def test_review_write_race_drops_stale_revision_and_delivery_filters(tmp_path):
    loop = Loop(tmp_path)
    original = steer.phase_end
    fired = []
    def inject(service, tid, phase, old, plan, request, completed, binding=None):
        original(service, tid, phase, old, plan, request, completed, binding)
        if phase == 'redteam' and not fired:
            fired.append(True)
            loop.steer('after-phase-end')
    with patch.object(steer, 'phase_end', inject):
        detail = loop.run()
    assert detail['task']['status'] == 'done'
    assert all(r['reviewer_model'] != 'review-1' for r in detail['reviews'])
    with loop.ledger.connection() as db:
        assert steer.current_passes(db, loop.task_id, 0) == set()
        assert steer.current_passes(db, loop.task_id, 1) == {'redteam', 'acceptance'}
    assert all(any('steer_revision' in f for f in r['findings']) for r in detail['reviews'])


def test_dead_delivery_owner_recovery_drains_pending_to_followup(tmp_path):
    loop = Loop(tmp_path)
    steer.ensure_task(loop.ledger, loop.task_id, 'request')
    loop.steer('during-delivery')
    with loop.ledger.connection() as db:
        db.execute("UPDATE tasks SET status='done',owner=? WHERE id=?", (loop.service.service + '/999999/dead', loop.task_id))
        db.execute("UPDATE company_steer_runtime SET phase='delivery' WHERE task_id=?", (loop.task_id,))
        db.commit()
    steer.recover(loop.service)
    assert steer.status(loop.ledger, loop.task_id)['phase'] == 'finished'
    assert loop.inbox()[0]['status'] == 'followup'
    assert len(loop.ledger.list_tasks()) == 2


def test_steer_off_ignores_forged_state_and_creates_no_steer_tables(tmp_path, monkeypatch):
    """STEER=off：初始状态里伪造的 steer 结果一个字节都不许生效，也不许建任何 steer 表。

    历史背景：这条用例原本是把当前代码和"引入 company_steer 之前"的提交做**逐字节**
    对照。那个口径已经不可维护：基线之后代码合法地长出了新字段（acceptance.advisory），
    生成式 id 也随"多记一条账"整体位移，逐字节必然不等 —— 而它真正要守的性质是
    「off 时 steer 代码不参与、伪造的初始状态不生效」。所以这里把性质直接断言出来，
    不再依赖跨版本逐字节相等。
    """
    monkeypatch.setenv('JARVIS_COMPANY_STEER', 'off')
    loop = Loop(tmp_path)
    loop.initial.update(_steer_effect_results={'0': {'output': 'FORGED'}},
                        _steer_conflict_index=0)
    detail = loop.run()
    with loop.ledger.connection() as db:
        assert not db.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'company_steer_%'").fetchall()
    # 伪造值是被塞进 loop.initial 的，账本会如实抄录这条输入；真正要守的是：
    # 它**没有被当成执行结果/交付物**用出去。
    products = json.dumps({'executions': loop.executions, 'delivered': loop.delivered,
                           'acceptances': loop.acceptances}, ensure_ascii=False)
    assert 'FORGED' not in products, "off 路径把伪造的 steer 结果当成产出用了"
    # 而且这一单是**真跑完**的，不是空跑出来"没有伪造值"。
    assert loop.ledger.list_tasks(), "这一单没跑起来"
    assert loop.executions and loop.reviews and loop.acceptances and loop.delivered


@pytest.mark.parametrize('tamper', ['revision', 'step_json'])
def test_checkpoint_requires_plan_version_and_full_step_json(tmp_path, tamper):
    loop = Loop(tmp_path)
    loop.after_first_step()
    original = steer.boundary
    def crash(*a, **k):
        try:
            return original(*a, **k)
        except steer.PlanChanged:
            raise KeyboardInterrupt()
    with patch.object(steer, 'boundary', crash), pytest.raises(KeyboardInterrupt):
        loop.run()
    with loop.ledger.connection() as db:
        if tamper == 'revision':
            db.execute('DELETE FROM company_steer_checkpoints WHERE task_id=? AND revision=1', (loop.task_id,))
        else:
            row = db.execute('SELECT step_json FROM company_steer_checkpoints WHERE task_id=? AND revision=1 AND step_index=0', (loop.task_id,)).fetchone()
            step = json.loads(row[0])
            step['effort'] = 'high'
            db.execute('UPDATE company_steer_checkpoints SET step_json=? WHERE task_id=? AND revision=1 AND step_index=0', (json.dumps(step), loop.task_id))
        db.commit()
    assert 0 not in steer.checkpoints(loop.ledger, loop.task_id, {})
    loop.on_step = None
    detail = loop.run()
    assert detail['task']['status'] == 'done'
    assert sum(r['index'] == 0 for r in loop.executions) == 2


def test_new_side_effect_after_old_effect_is_in_conflict_list(tmp_path):
    loop = Loop(tmp_path)
    loop.initial['steps'][0].update(side_effect=True, goal='发送旧名单')
    loop.replacement = deepcopy(loop.initial)
    loop.replacement['steps'][1].update(side_effect=True, goal='发送新增名单')
    loop.after_first_step()
    detail = loop.run()
    assert detail['task']['status'] == 'waiting_sir'
    assert not loop.reviews and len(loop.executions) == 1
    assert '发送旧名单' in detail['task']['result_summary']
    assert '发送新增名单' in detail['task']['result_summary']


@pytest.mark.parametrize('case', ['forged', 'effect', 'limit', 'restart', 'checkpoint', 'completed', 'delivery', 'watch', 'email', 'review', 'owner'])
def test_rcst1_negative_controls(tmp_path, monkeypatch, case):
    import company_runner
    import contextlib
    contracts = {
        'effect': test_effect_conflict_waits_and_lists_old_and_new_actions,
        'limit': test_limit_changes_outer_state_and_rejects_further_ack,
        'restart': test_restart_uses_effective_plan_and_matching_version_checkpoints,
        'completed': test_two_replans_use_real_ceo_completer_and_all_completed_steps,
        'delivery': test_delivery_exception_closes_phase_and_next_steer_is_followup,
        'watch': test_watch_notice_uses_existing_socket_reply,
        'review': test_review_write_race_drops_stale_revision_and_delivery_filters,
        'owner': test_implicit_target_excludes_other_owner,
    }
    with contextlib.ExitStack() as stack:
        if case == 'forged':
            stack.enter_context(patch.object(steer, 'clean_plan', lambda value: value))
            def untrusted(ledger, task_id):
                return json.loads(ledger.get_task(task_id)['ceo_plan_json'] or '{}')
            stack.enter_context(patch.object(steer, 'control', untrusted))
            original_checkpoints = steer.checkpoints
            def forged_checkpoints(ledger, task_id, fallback):
                return {**original_checkpoints(ledger, task_id, fallback), **{int(i): row for i, row in untrusted(ledger, task_id).get('_steer_effect_results', {}).items()}}
            stack.enter_context(patch.object(steer, 'checkpoints', forged_checkpoints))
        elif case == 'email':
            stack.enter_context(patch.object(steer, 'notice', lambda *a: None))
        elif case == 'effect':
            original = steer._system_plan
            def unfenced(*a):
                result, conflict, required, blocked = original(*a)
                result['_steer_conflicts'] = []
                result['_steer_blocked_side_effect_steps'] = []
                return result, conflict, required, set()
            stack.enter_context(patch.object(steer, '_system_plan', unfenced))
        elif case == 'limit':
            stack.enter_context(patch.object(steer, 'pause', lambda *a: None))
        elif case == 'restart':
            original = steer.status
            stack.enter_context(patch.object(steer, 'status', lambda *a: {**original(*a), 'plan_json': ''} if original(*a) else None))
        elif case == 'checkpoint':
            stack.enter_context(patch.object(steer, 'checkpoints', lambda *a: {0: {'output': 'stale'}}))
        elif case == 'completed':
            original = steer.checkpoints
            calls = []
            def incomplete(*a):
                calls.append(1)
                data = original(*a)
                return {i: r for i, r in data.items() if i != 0} if len(data) > 1 else data
            stack.enter_context(patch.object(steer, 'checkpoints', incomplete))
        elif case == 'delivery':
            stack.enter_context(patch.object(steer, 'delivery_end', lambda *a: None))
        elif case == 'watch':
            stack.enter_context(patch.object(steer, 'notice', lambda *a: None))
        elif case == 'review':
            stack.enter_context(patch.object(steer, 'add_review', lambda ledger, *a, **k: ledger.add_review(*a)))
            stack.enter_context(patch.object(steer, 'current_passes', lambda *a: {'redteam', 'acceptance'}))
        elif case == 'owner':
            original = steer.receive_service
            def wrong_owner(service, *a, **k):
                with service.ledger.connection() as db:
                    db.execute('UPDATE tasks SET owner=?', (service.owner,))
                    db.commit()
                return original(service, *a, **k)
            stack.enter_context(patch.object(steer, 'receive_service', wrong_owner))
        with pytest.raises(AssertionError) as caught:
            if case == 'forged':
                test_initial_ceo_cannot_forge_steering_results(tmp_path, monkeypatch, 'on')
            elif case == 'email':
                test_failed_email_notice_is_audited_and_in_final_without_reply_flag(tmp_path, monkeypatch)
            elif case == 'checkpoint':
                test_checkpoint_requires_plan_version_and_full_step_json(tmp_path, 'step_json')
            else:
                contracts[case](tmp_path)
    text = f'NEGATIVE {case} -> AssertionError: {caught.value}'
    print(text)
    (tmp_path / ('negative-' + case + '.txt')).write_text(text)




