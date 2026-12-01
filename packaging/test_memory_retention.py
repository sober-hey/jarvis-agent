from __future__ import annotations
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from inner_loop import MindStore

NOW = 1800000000.0
class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ['TMPDIR'])
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); self.root.chmod(0o700)
        guard = patch('product_home.protected_paths', return_value=()); guard.start(); self.addCleanup(guard.stop)
        self.store = MindStore(self.root)
    def row(self, category='recall', payload=None, refs=(), old=True):
        import datetime as dt, uuid
        identity = uuid.uuid4().hex
        stamp = dt.datetime.fromtimestamp(NOW - (8 if old else 1)*86400, dt.timezone.utc).isoformat()
        with self.store.connection() as db:
            db.execute('INSERT INTO entries(id,category,created_at,source,payload,refs) VALUES(?,?,?,?,?,?)',
                       (identity, category, stamp, 'test', json.dumps(payload or {}), json.dumps(refs)))
        return identity
    def maintain(self, **kwargs):
        from memory_retention import maintain_mind
        return maintain_mind(self.store, now=NOW, **kwargs)
    def test_ttl_scope_and_age(self):
        old = [self.row(c) for c in ('recall','model_call','model_response','outreach_reconciled','belief_score','relevance_cache','validation_new','model_error','context_error')]
        old.append(self.row('thought', {'kind':'idle'}))
        keep = [self.row('event'), self.row('thought', {'kind':'insight'}), self.row(old=False)]
        result = self.maintain()
        with self.store.connection() as db: ids={r[0] for r in db.execute('SELECT id FROM entries')}
        self.assertFalse(ids.intersection(old)); self.assertTrue(set(keep)<=ids)
        self.assertEqual(result['deleted'], 10)
    def test_reflection_excluded_bookkeeping_is_also_retained_for_seven_days_only(self):
        old = [self.row(c) for c in ('thought_suppressed','ref_normalized','context_scan')]
        fresh = [self.row(c, old=False) for c in ('thought_suppressed','ref_normalized','context_scan')]
        keep = [self.row('knowledge_gap'), self.row('outreach_intent'), self.row('thought', {'kind':'plan'})]
        result = self.maintain()
        with self.store.connection() as db: ids={r[0] for r in db.execute('SELECT id FROM entries')}
        self.assertFalse(ids.intersection(old)); self.assertTrue(set(fresh+keep)<=ids)
        self.assertEqual(result['deleted'], 3)

    def test_nested_reference_closure_and_cycles(self):
        a=self.row(); b=self.row(payload={'nested':{'target':'entry:'+a}})
        self.row('event', {'deep':[b]})
        self.maintain()
        with self.store.connection() as db: ids={r[0] for r in db.execute('SELECT id FROM entries')}
        self.assertTrue({a,b}<=ids)
    def test_belief_history_reference_preserved(self):
        a=self.row()
        with self.store.connection() as db:
            db.execute('INSERT INTO belief_versions(belief_id,revision,subject,attribute,value,source,obtained_at,confidence,last_verified,importance,memory_id,refs) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                       ('belief',1,'s','a','v','observed','x',1,'x',1,a,'[]'))
        self.assertEqual(self.maintain()['deleted'],0)
    def test_append_only_guard_remains_and_failure_rolls_back(self):
        self.row()
        self.maintain()
        fresh=self.row()
        with self.store.connection() as db:
            with self.assertRaises(sqlite3.IntegrityError): db.execute('DELETE FROM entries WHERE id=?',(fresh,))
        with patch('memory_retention._delete_batch', side_effect=RuntimeError('injected')):
            with self.assertRaises(RuntimeError): self.maintain()
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM entries WHERE id=?',(fresh,)).fetchone()[0],1)
            with self.assertRaises(sqlite3.IntegrityError): db.execute('DELETE FROM entries')
        self.assertEqual(self.maintain()['deleted'],1)
    def test_delete_batch_rejects_mismatch_and_does_not_delete_extra_rows(self):
        from memory_retention import _delete_batch
        allowed = self.row('recall')
        unrelated = self.row('event', old=False)
        with self.store.connection() as db:
            db.execute('CREATE TEMP TABLE retention_batch(id TEXT PRIMARY KEY)')
            db.execute('INSERT INTO retention_batch VALUES(?)', (unrelated,))
            with self.assertRaisesRegex(RuntimeError, 'retention_batch_mismatch'):
                _delete_batch(db, [allowed])
            db.rollback()
        with self.store.connection() as db:
            self.assertIsNotNone(db.execute('SELECT 1 FROM entries WHERE id=?', (allowed,)).fetchone())
            self.assertIsNotNone(db.execute('SELECT 1 FROM entries WHERE id=?', (unrelated,)).fetchone())

    def test_batch_shrunk_by_in_transaction_recompute_deletes_only_survivors(self):
        # rrel16g product-5: when only the in-transaction recompute (not the
        # projection) catches a reference, retention_batch shrinks; deletion must
        # use the shrunk batch, not the originally selected ids.
        target = self.row('recall')
        other = self.row('recall')
        owner = self.row('event', payload={'ref': target})
        with patch('memory_retention._protect', lambda db: db.execute('DELETE FROM retention_refs_v2')):
            result = self.maintain()
        self.assertEqual(result['deleted'], 1)
        with self.store.connection() as db:
            ids = {r[0] for r in db.execute('SELECT id FROM entries')}
        self.assertIn(target, ids); self.assertIn(owner, ids); self.assertNotIn(other, ids)

    def test_retention_authorization_rejects_non_batch_id(self):
        target = self.row()
        unrelated = self.row('event', old=False)
        with self.store.connection() as db:
            db.execute('BEGIN')
            with self.store.retention_authorized(db):
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute('DELETE FROM entries WHERE id=?', (unrelated,))
            db.rollback()
        with self.store.connection() as db:
            self.assertIsNotNone(db.execute('SELECT 1 FROM entries WHERE id=?', (target,)).fetchone())
            self.assertIsNotNone(db.execute('SELECT 1 FROM entries WHERE id=?', (unrelated,)).fetchone())

    def test_without_rowid_derived_cleanup(self):
        a=self.row()
        with self.store.connection() as db:
            db.execute('CREATE TABLE curiosity_pending_v1(id TEXT PRIMARY KEY) WITHOUT ROWID')
            db.execute('INSERT INTO curiosity_pending_v1 VALUES(?)',(a,))
        self.assertEqual(self.maintain()['deleted'],1)
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM curiosity_pending_v1').fetchone()[0],0)

    def test_namespaced_payload_reference_preserved_before_and_after_projection(self):
        a=self.row(); self.row('event',{'evidence':'mind:entries:'+a})
        self.assertEqual(self.maintain()['deleted'],0)
        b=self.row(); self.row('event',{'evidence':'mind:entries:'+b})
        self.assertEqual(self.maintain()['deleted'],0)

    def test_projector_lock_contention_is_retryable(self):
        import fcntl
        self.row()
        fd=os.open(self.root/'.kg_projector.lock',os.O_CREAT|os.O_RDWR,0o600)
        try:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            result = self.maintain()
            self.assertEqual(result['retryable'], True)
            self.assertEqual(result['reason'], 'projector_lock_held')
            self.assertEqual(result['deleted'], 0)
        finally: os.close(fd)
        self.assertEqual(self.maintain()['deleted'],1)

    def test_projection_rebuilds_from_entries_not_stale_cursor(self):
        target = self.row()
        owner = self.row('event', {'ref': target})
        self.maintain()
        with self.store.connection() as db:
            db.execute('DELETE FROM retention_refs_v2 WHERE owner=?', (owner,))
            db.execute('INSERT INTO retention_refs_v2 VALUES(?,?)', ('f'*32, 'e'*32))
            db.execute('UPDATE retention_ref_cursor_v2 SET seq=999999 WHERE singleton=1')
        self.assertEqual(self.maintain()['deleted'], 0)
        with self.store.connection() as db:
            self.assertEqual([row[0] for row in db.execute('SELECT target FROM retention_refs_v2 WHERE owner=?',(owner,))], [target])
            self.assertEqual(db.execute('SELECT count(*) FROM retention_refs_v2 WHERE owner=?',( 'f'*32,)).fetchone()[0],0)

    def test_large_cycle_does_not_block_unrelated_candidate(self):
        unrelated=self.row()
        ids=['1'*32,'2'*32,'3'*32]
        with self.store.connection() as db:
            for i,identity in enumerate(ids):
                db.execute('INSERT INTO entries(id,category,created_at,source,payload,refs) VALUES(?,?,?,?,?,?)',
                    (identity,'recall','2020-01-01T00:00:00+00:00','test','{}',json.dumps([ids[(i+1)%3]])))
        self.assertEqual(self.maintain(batch_size=2)['deleted'],1)
        with self.store.connection() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM entries WHERE id=?',(unrelated,)).fetchone())

    def test_switch_off(self):
        self.row()
        with patch.dict(os.environ, {'JARVIS_MEMORY_TTL':'off'}):
            self.assertEqual(self.maintain()['deleted'],0)
    def test_recheck_reference_added_after_plan(self):
        a=self.row()
        from memory_retention import _delete_batch
        def race(db, ids):
            db.execute('INSERT INTO entries(id,category,created_at,source,payload,refs) VALUES(?,?,?,?,?,?)', ('f'*32,'event','x','test','{}',json.dumps([a])))
            return _delete_batch(db, ids)
        with patch('memory_retention._delete_batch', side_effect=race): self.maintain()
        with self.store.connection() as db: self.assertIsNotNone(db.execute('SELECT 1 FROM entries WHERE id=?',(a,)).fetchone())

if __name__ == '__main__': unittest.main()


class LargeBatchTests(RetentionTests):
    def test_full_5000_batch_with_reference_shrink_needs_no_sql_variables(self):
        import sqlite3 as _s
        ids = [self.row('recall') for _ in range(5000)]
        self.row('event', payload={'ref': ids[0]})
        with self.store.connection() as db:
            pass
        real = _s.connect
        def limited(*a, **k):
            c = real(*a, **k); c.setlimit(_s.SQLITE_LIMIT_VARIABLE_NUMBER, 999); return c
        with patch('sqlite3.connect', limited):
            result = self.maintain(batch_size=5000)
        self.assertEqual(result['deleted'], 4999)


class MalformedJsonTriggerTests(RetentionTests):
    def test_projection_trigger_tolerates_malformed_json_insert(self):
        self.maintain()  # installs the projection triggers
        bad = self.row('event')
        with self.store.connection() as db:
            db.execute("INSERT INTO entries(id,category,created_at,source,payload,refs) VALUES(?,?,?,?,?,?)",
                       ('f'*32, 'event', '2020-01-01T00:00:00+00:00', 'test', '{}', 'nope'))
            # payload JSON is already enforced by the entries expression indexes;
            # the projection trigger must not add a failure for malformed refs.
            self.assertIsNotNone(db.execute("SELECT 1 FROM entries WHERE id=?", ('f'*32,)).fetchone())
