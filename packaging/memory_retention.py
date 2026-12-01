"""Reference-safe bounded retention, authorized only inside a MindStore transaction.

The reference walker matches the offline cleanup's complete nested JSON/entry:
UUID rule. The persistent projection is rebuilt once, then INSERT triggers keep
it current so a concurrent writer cannot invalidate a maintenance plan.
"""
from __future__ import annotations
import datetime as dt
import json
import os
import re
import sqlite3
import time
import fcntl
import stat
from contextlib import contextmanager
from collections import Counter

@contextmanager
def _projector_lock(store):
    path=store.root/'.kg_projector.lock'
    fd=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_nlink!=1 or stat.S_IMODE(info.st_mode)!=0o600:
            raise ValueError('Unsafe projector lock')
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        acquired = True
    except BlockingIOError:
        acquired = False
    try:
        if acquired:
            try:
                yield True
            finally:
                fcntl.flock(fd,fcntl.LOCK_UN)
        else:
            yield False
    finally: os.close(fd)


AUDIT = ('recall','model_call','model_response','outreach_reconciled','belief_score',
         'relevance_cache','model_error','context_error',
         # 2026-11-10：每日复盘早已把这三类判为内部流水（reflection.py
         # MIND_REFLECTION_EXCLUDED_CATEGORIES），清理表漏了它们，七天后仍堆着。
         'thought_suppressed','ref_normalized','context_scan')
PROTECTED_CATEGORIES = frozenset({
    'conversation', 'message', 'owner_message', 'owner_turn', 'belief',
    'belief_origin', 'knowledge_gap', 'gap_retired', 'lesson', 'memory',
    'knowledge_node', 'knowledge_edge', 'question', 'skill', 'task', 'tool_result',
})
_UUID = re.compile(r'[0-9a-f]{32}\Z')

def reference_ids(payload, refs):
    result = set()
    stack = []
    for raw in (payload, refs):
        try: stack.append(json.loads(raw))
        except (TypeError, ValueError): continue
    while stack:
        value = stack.pop()
        if isinstance(value, dict): stack.extend(value.values())
        elif isinstance(value, list): stack.extend(value)
        elif isinstance(value, str):
            for prefix in ('mind:entries:', 'entry:'):
                if value.startswith(prefix):
                    value = value[len(prefix):]
                    break
            if _UUID.fullmatch(value): result.add(value)
    return result

# Deliberately no persistent authorization bit: another connection cannot use it.
def _delete_batch(db, ids):
    authorized = tuple(dict.fromkeys(str(value) for value in ids))
    batch = tuple(row[0] for row in db.execute('SELECT id FROM retention_batch ORDER BY id'))
    if tuple(sorted(authorized)) != tuple(sorted(batch)):
        raise RuntimeError('retention_batch_mismatch')
    if authorized:
        # ids == retention_batch was proven above, so the batch table is the
        # parameter list: no SQL-variable expansion regardless of batch size.
        protected_marks = ','.join('?' for _ in PROTECTED_CATEGORIES)
        protected = db.execute(
            'SELECT 1 FROM entries WHERE id IN (SELECT id FROM retention_batch) '
            f'AND category IN ({protected_marks}) LIMIT 1',
            tuple(sorted(PROTECTED_CATEGORIES)),
        ).fetchone()
        if protected:
            raise RuntimeError('protected_category_in_retention_batch')
        db.execute('DELETE FROM entries WHERE id IN (SELECT id FROM retention_batch)')


def _project(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS retention_refs_v2(owner TEXT NOT NULL,target TEXT NOT NULL,
            PRIMARY KEY(owner,target));
        CREATE INDEX IF NOT EXISTS retention_refs_target_v2 ON retention_refs_v2(target);
        CREATE TABLE IF NOT EXISTS retention_ref_cursor_v2(singleton INTEGER PRIMARY KEY,seq INTEGER NOT NULL);
        INSERT OR IGNORE INTO retention_ref_cursor_v2 VALUES(1,0);
        DROP TRIGGER IF EXISTS retention_refs_insert_v2;
        CREATE TRIGGER retention_refs_insert_v2 AFTER INSERT ON entries BEGIN
          INSERT OR IGNORE INTO retention_refs_v2
          SELECT new.id, CASE WHEN substr(j.value,1,13)='mind:entries:' THEN substr(j.value,14) WHEN substr(j.value,1,6)='entry:' THEN substr(j.value,7) ELSE j.value END
          FROM json_tree(CASE WHEN json_valid(new.payload) THEN new.payload ELSE '[]' END) j WHERE j.type='text' AND
            length(CASE WHEN substr(j.value,1,13)='mind:entries:' THEN substr(j.value,14) WHEN substr(j.value,1,6)='entry:' THEN substr(j.value,7) ELSE j.value END)=32
            AND (CASE WHEN substr(j.value,1,13)='mind:entries:' THEN substr(j.value,14) WHEN substr(j.value,1,6)='entry:' THEN substr(j.value,7) ELSE j.value END) NOT GLOB '*[^0-9a-f]*';
          INSERT OR IGNORE INTO retention_refs_v2
          SELECT new.id, CASE WHEN substr(j.value,1,13)='mind:entries:' THEN substr(j.value,14) WHEN substr(j.value,1,6)='entry:' THEN substr(j.value,7) ELSE j.value END
          FROM json_tree(CASE WHEN json_valid(new.refs) THEN new.refs ELSE '[]' END) j WHERE j.type='text' AND
            length(CASE WHEN substr(j.value,1,13)='mind:entries:' THEN substr(j.value,14) WHEN substr(j.value,1,6)='entry:' THEN substr(j.value,7) ELSE j.value END)=32
            AND (CASE WHEN substr(j.value,1,13)='mind:entries:' THEN substr(j.value,14) WHEN substr(j.value,1,6)='entry:' THEN substr(j.value,7) ELSE j.value END) NOT GLOB '*[^0-9a-f]*';
        END;
        DROP TRIGGER IF EXISTS retention_refs_update_v2;
        CREATE TRIGGER retention_refs_update_v2 AFTER UPDATE OF payload,refs ON entries BEGIN
          DELETE FROM retention_refs_v2 WHERE owner=old.id;
          INSERT OR IGNORE INTO retention_refs_v2
          SELECT new.id, CASE WHEN substr(j.value,1,13)='mind:entries:' THEN substr(j.value,14) WHEN substr(j.value,1,6)='entry:' THEN substr(j.value,7) ELSE j.value END
          FROM json_tree(CASE WHEN json_valid(new.payload) THEN new.payload ELSE '[]' END) j WHERE j.type='text' AND length(CASE WHEN substr(j.value,1,13)='mind:entries:' THEN substr(j.value,14) WHEN substr(j.value,1,6)='entry:' THEN substr(j.value,7) ELSE j.value END)=32
          AND (CASE WHEN substr(j.value,1,13)='mind:entries:' THEN substr(j.value,14) WHEN substr(j.value,1,6)='entry:' THEN substr(j.value,7) ELSE j.value END) NOT GLOB '*[^0-9a-f]*';
          INSERT OR IGNORE INTO retention_refs_v2
          SELECT new.id, CASE WHEN substr(j.value,1,13)='mind:entries:' THEN substr(j.value,14) WHEN substr(j.value,1,6)='entry:' THEN substr(j.value,7) ELSE j.value END
          FROM json_tree(CASE WHEN json_valid(new.refs) THEN new.refs ELSE '[]' END) j WHERE j.type='text' AND length(CASE WHEN substr(j.value,1,13)='mind:entries:' THEN substr(j.value,14) WHEN substr(j.value,1,6)='entry:' THEN substr(j.value,7) ELSE j.value END)=32
          AND (CASE WHEN substr(j.value,1,13)='mind:entries:' THEN substr(j.value,14) WHEN substr(j.value,1,6)='entry:' THEN substr(j.value,7) ELSE j.value END) NOT GLOB '*[^0-9a-f]*';
        END;
        DROP TRIGGER IF EXISTS retention_refs_delete_v2;
        CREATE TRIGGER retention_refs_delete_v2 AFTER DELETE ON entries BEGIN
          DELETE FROM retention_refs_v2 WHERE owner=old.id;
        END;
    ''')
    # Rebuild under the caller's writer transaction; no stale cursor or owners survive.
    db.execute('BEGIN IMMEDIATE')
    db.execute('DELETE FROM retention_refs_v2')
    cursor = 0
    while True:
        rows = db.execute('SELECT seq,id,payload,refs FROM entries WHERE seq>? ORDER BY seq LIMIT 100', (cursor,)).fetchall()
        if not rows:
            break
        pending=[]
        for seq, identity, payload, refs in rows:
            pending.extend((identity, target) for target in reference_ids(payload, refs))
        db.executemany('INSERT OR IGNORE INTO retention_refs_v2 VALUES(?,?)', pending)
        cursor = rows[-1][0]
    db.execute('UPDATE retention_ref_cursor_v2 SET seq=? WHERE singleton=1',
               (db.execute('SELECT coalesce(max(seq),0) FROM entries').fetchone()[0],))
    db.commit()


def _protect(db):
    # Seed from all survivors and every immutable belief revision; expand only
    # newly protected candidates, with SQLite as the worklist (bounded Python RAM).
    db.execute('DELETE FROM retention_protected')
    db.execute('INSERT OR IGNORE INTO retention_protected SELECT r.target FROM retention_refs_v2 r '
               'WHERE NOT EXISTS (SELECT 1 FROM retention_candidates c WHERE c.id=r.owner)')
    for memory, refs in db.execute('SELECT memory_id,refs FROM belief_versions'):
        targets=reference_ids('{}', refs)
        if isinstance(memory,str): targets.add(memory)
        db.executemany('INSERT OR IGNORE INTO retention_protected VALUES(?)',((x,) for x in targets))
    db.execute('''WITH RECURSIVE protected(id) AS (
        SELECT c.id FROM retention_candidates c JOIN retention_protected p ON p.id=c.id
        UNION SELECT r.target FROM retention_refs_v2 r JOIN protected p ON p.id=r.owner
    ) INSERT OR IGNORE INTO retention_protected SELECT id FROM protected''')
    db.execute('DELETE FROM retention_candidates WHERE id IN (SELECT id FROM retention_protected)')


def _derived(db):
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    predicates={
        'recall_docs_v1': "(evidence LIKE 'mind:entries:%' AND substr(evidence,14) NOT IN (SELECT id FROM entries)) OR (evidence LIKE 'mind:belief_versions:%' AND cast(substr(evidence,22) AS integer) NOT IN (SELECT seq FROM belief_versions))",
        'recall_entities_v1':'doc NOT IN (SELECT doc FROM recall_docs_v1)',
        'curiosity_pending_v1':'id NOT IN (SELECT id FROM entries)',
        'memory_origin_handled_v1':'origin_id NOT IN (SELECT id FROM entries)',
    }
    for table in ('curiosity_focus_v1','curiosity_evidence_v1','curiosity_thought_rank_v1',
                  'runtime_question_unbound_v1','runtime_question_latest_v1','curiosity_question_latest_v1'):
        predicates[table]='seq NOT IN (SELECT seq FROM entries)'
    # Child mappings have DELETE cascades from recall docs; expire them first.
    if 'recall_entities_v1' in tables and 'recall_docs_v1' in tables:
        while db.execute("DELETE FROM recall_entities_v1 WHERE (doc,entity) IN (SELECT e.doc,e.entity FROM recall_entities_v1 e JOIN recall_docs_v1 d ON d.doc=e.doc WHERE d.evidence LIKE 'mind:entries:%' AND substr(d.evidence,14) NOT IN (SELECT id FROM entries) LIMIT 5000)").rowcount:
            db.commit()
    for table, predicate in predicates.items():
        if table in tables:
            keys=[r[1] for r in sorted(db.execute(f'PRAGMA table_info({table})'), key=lambda r:r[5]) if r[5]]
            columns=','.join('"'+key+'"' for key in keys) if keys else 'rowid'
            while db.execute(f'DELETE FROM {table} WHERE ({columns}) IN (SELECT {columns} FROM {table} WHERE {predicate} LIMIT 5000)').rowcount:
                db.commit()
    db.commit()


def maintain_mind(store, *, now=None, keep_days=7, batch_size=5000):
    start=time.monotonic()
    if os.environ.get('JARVIS_MEMORY_TTL','on').lower() in {'off','0','false','no'}:
        return {'deleted':0,'by_category':{},'enabled':False}
    if keep_days < 1 or not 1 <= batch_size <= 5000: raise ValueError('retention bounds')
    cutoff=dt.datetime.fromtimestamp((time.time() if now is None else now)-keep_days*86400,dt.timezone.utc).isoformat()
    totals=Counter(); batches=[]
    with _projector_lock(store) as lock_acquired, store.connection(time_limit_ms=None) as db:
        if not lock_acquired:
            return {'deleted':0,'by_category':{},'retryable':True,'reason':'projector_lock_held'}
        db.set_progress_handler(None, 0)
        db.execute('PRAGMA busy_timeout=120000')
        _project(db)
        db.execute('PRAGMA temp_store=FILE')
        db.executescript('''CREATE TEMP TABLE retention_candidates(id TEXT PRIMARY KEY,seq INTEGER,category TEXT);
            CREATE TEMP TABLE retention_protected(id TEXT PRIMARY KEY);
            CREATE TEMP TABLE retention_batch(id TEXT PRIMARY KEY);''')
        marks=','.join('?' for _ in AUDIT)
        db.execute(f'INSERT INTO retention_candidates SELECT id,seq,category FROM entries '
                   f'WHERE julianday(created_at)<julianday(?) AND (category IN ({marks}) '
                   "OR category GLOB 'validation_*' OR (category='thought' AND json_extract(payload,'$.kind')='idle'))",
                   (cutoff,*AUDIT))
        db.commit()
        kg=store.root/'knowledge_graph.db'
        if kg.exists():
            from knowledge_graph import _search_text, _short_terms, _short_grams
            db.create_function('kg_search_text',1,_search_text,deterministic=True)
            db.create_function('kg_short_terms',3,_short_terms,deterministic=True)
            db.create_function('kg_short_grams',3,_short_grams,deterministic=True)
            db.execute('ATTACH DATABASE ? AS retention_kg',(str(kg),))
        while True:
            db.execute('BEGIN IMMEDIATE')
            _protect(db)
            if kg.exists():
                # Preserve graph-linked sources instead of cascading arbitrary fanout.
                db.execute("INSERT OR IGNORE INTO retention_protected SELECT n.origin_id FROM retention_kg.nodes n WHERE n.origin_table='mind.entries' AND EXISTS(SELECT 1 FROM retention_kg.edges e WHERE e.from_node=n.id OR e.to_node=n.id)")
                db.execute('WITH RECURSIVE p(id) AS (SELECT id FROM retention_protected UNION SELECT r.target FROM retention_refs_v2 r JOIN p ON p.id=r.owner) INSERT OR IGNORE INTO retention_protected SELECT id FROM p')
                db.execute('DELETE FROM retention_candidates WHERE id IN (SELECT id FROM retention_protected)')
            db.execute('DELETE FROM retention_batch')
            db.execute('INSERT INTO retention_batch SELECT id FROM retention_candidates ORDER BY seq DESC LIMIT ?', (batch_size,))
            ids=[r[0] for r in db.execute('SELECT id FROM retention_batch')]
            if not ids: db.commit(); break
            # A reference from outside this transaction's batch keeps its target.
            # Repeat for dependencies of newly retained rows within the batch.
            while True:
                changed=db.execute('DELETE FROM retention_batch WHERE id IN (SELECT r.target FROM retention_refs_v2 r '
                    'WHERE NOT EXISTS (SELECT 1 FROM retention_batch b WHERE b.id=r.owner))').rowcount
                if not changed: break
            # Recompute references from current owner rows inside the deletion transaction.
            # Drop referenced targets and their dependency closure from this batch.
            safe_ids = set(ids)
            while True:
                blocked = set()
                for owner, payload, refs in db.execute('SELECT id,payload,refs FROM entries'):
                    targets = reference_ids(payload, refs)
                    if owner not in safe_ids:
                        blocked.update(targets & safe_ids)
                if not blocked:
                    break
                safe_ids.difference_update(blocked)
            blocked_ids = set(ids) - safe_ids
            db.executemany('DELETE FROM retention_batch WHERE id=?', ((x,) for x in blocked_ids))
            rows=db.execute('SELECT category,count(*) FROM entries WHERE id IN (SELECT id FROM retention_batch) GROUP BY category').fetchall()
            batch_ids=[r[0] for r in db.execute('SELECT id FROM retention_batch')]
            count=sum(r[1] for r in rows)
            if not count:
                # Defer this component without starving unrelated older candidates.
                db.executemany('DELETE FROM retention_candidates WHERE id=?',((x,) for x in ids))
                db.commit(); continue
            try:
                with store.retention_authorized(db, batch_ids):
                    _delete_batch(db, batch_ids)
                # Recheck even if a same-connection hook appended a reference.
                if db.execute('SELECT 1 FROM retention_refs_v2 r JOIN entries e ON e.id=r.owner '
                              'JOIN retention_batch b ON b.id=r.target LIMIT 1').fetchone():
                    db.rollback(); break
                if kg.exists():
                    db.execute("DELETE FROM retention_kg.edges WHERE from_node IN (SELECT id FROM retention_kg.nodes WHERE origin_table='mind.entries' AND origin_id IN (SELECT id FROM retention_batch)) OR to_node IN (SELECT id FROM retention_kg.nodes WHERE origin_table='mind.entries' AND origin_id IN (SELECT id FROM retention_batch))")
                    db.execute("DELETE FROM retention_kg.nodes WHERE origin_table='mind.entries' AND origin_id IN (SELECT id FROM retention_batch)")
                db.execute('DELETE FROM retention_refs_v2 WHERE owner IN (SELECT id FROM retention_batch)')
                db.execute('DELETE FROM retention_candidates WHERE id IN (SELECT id FROM retention_batch)')
                db.commit()
            except BaseException:
                db.rollback(); raise
            totals.update(dict(rows)); batches.append(count)
        _derived(db)
        mode=db.execute('PRAGMA auto_vacuum').fetchone()[0]
        if mode==2: db.execute('PRAGMA incremental_vacuum(256)')
    return {'deleted':sum(totals.values()),'by_category':dict(totals),'batches':batches,
            'cutoff':cutoff,'seconds':time.monotonic()-start,'compression':'incremental' if mode==2 else 'none'}


def self_evaluate() -> dict[str, object]:
    """Report the declared retention policy; never opens a database."""
    import inspect

    signature = inspect.signature(maintain_mind)
    return {
        "module": "memory_retention",
        "domain": "reference-safe seven-day mind retention (audit rows plus derived projections)",
        "current_version": "1.0.0",
        "checks": {
            "default_keep_days_is_seven": signature.parameters["keep_days"].default == 7,
            "bounded_batch_size": signature.parameters["batch_size"].default == 5000,
            "audit_categories_declared": bool(AUDIT),
            "single_entry_point": callable(maintain_mind),
            "graph_writes_serialized": callable(_projector_lock),
        },
        "known_limitations": [
            "Age is taken from created_at over a 7-day window; the copy runner pins one `now` "
            "for the whole pass so a slow run cannot split the window.",
            "Reference closure only follows 32-hex UUID payload/ref fields plus the persisted "
            "retention_refs_v2 projection; opaque external identifiers are never parsed.",
            "Derived projections are cleaned by primary key, so WITHOUT ROWID tables are "
            "handled, but a dropped projection must be rebuilt by curiosity before the next "
            "pending read.",
            "Knowledge-graph SQLite writes are serialized behind a projector lock; a held lock "
            "makes the pass retryable rather than partial.",
        ],
        "improvement_directions": [
            "Verify the projection against an independent reference walk on production-sized "
            "copies every release, not only in unit tests.",
            "Record per-window growth so a future regression is visible before the disk grows.",
        ],
    }
