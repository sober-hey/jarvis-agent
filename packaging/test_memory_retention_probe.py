"""Offline retention mutation and bounded-memory probes; no model/network calls."""
import json
import os
import tracemalloc
import unittest
from unittest.mock import patch
import memory_retention
from test_memory_retention import RetentionTests


def main():
    # Two independent protection layers since rrel16 #6: the projection-based
    # _protect pass, and the in-transaction recompute from current entries.
    # Mutation 1 removes the projection layer: belief_versions history is only
    # protected there, so that test must fail; entry-to-entry references are
    # still caught by the recompute layer.
    def failed(result):
        return {t.id().rsplit('.',1)[-1] for t,_ in result.failures+result.errors}
    def run(names):
        return unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite([RetentionTests(n) for n in names]))
    drop_projection = lambda db: db.execute('DELETE FROM retention_refs_v2')
    with patch('memory_retention._protect', drop_projection):
        r1 = run(['test_belief_history_reference_preserved'])
    assert failed(r1) == {'test_belief_history_reference_preserved'}, 'projection mutation was not killed'
    # Mutation 2 removes both layers for entry references: nested closure must fail.
    with patch('memory_retention._protect', drop_projection), \
         patch('memory_retention.reference_ids', lambda payload, refs: set()):
        r2 = run(['test_nested_reference_closure_and_cycles'])
    assert failed(r2) == {'test_nested_reference_closure_and_cycles'}, 'recompute mutation was not killed'
    # Positive control: unmutated code passes both.
    r0 = run(['test_belief_history_reference_preserved','test_nested_reference_closure_and_cycles'])
    assert not failed(r0), 'unmutated retention failed'
    print('TTL_REFERENCE_MUTATION_KILLED=2/2')
    fixture=RetentionTests('test_ttl_scope_and_age'); fixture.setUp()
    try:
        with fixture.store.connection() as db:
            db.executemany('INSERT INTO entries(id,category,created_at,source,payload,refs) VALUES(?,?,?,?,?,?)',
                ((f'{i:032x}','recall','2020-01-01T00:00:00+00:00','probe',json.dumps({'data':'x'*4096}),'[]') for i in range(20000)))
        tracemalloc.start()
        with fixture.store.connection() as db:
            negative=db.execute('SELECT * FROM entries').fetchall()
        negative_peak=tracemalloc.get_traced_memory()[1]; tracemalloc.stop(); del negative
        tracemalloc.start()
        result=fixture.maintain()
        bounded_peak=tracemalloc.get_traced_memory()[1]; tracemalloc.stop()
        assert result['deleted']==20000
        assert max(result['batches'])<=5000
        assert bounded_peak < negative_peak
        print(json.dumps({'rows':20000,'bounded_peak_bytes':bounded_peak,'negative_full_load_bytes':negative_peak,'batches':result['batches']}))
    finally:
        fixture.doCleanups()

if __name__=='__main__': main()
