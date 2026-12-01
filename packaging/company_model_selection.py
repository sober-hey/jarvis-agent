"""Safe public projection and deterministic bootstrap; no model names.

Ranking implementation model_choice.py copied verbatim from model-assign
commit ee0d0606. Credentials are checked locally, never projected to prompts.
Unknown evaluation data is explicit rather than fabricated.
"""
from pathlib import Path
import json

import model_roster
from model_choice import rank_models


def _benchmark_scores(root):
    """Only locally verified, reproducible, current intelligence evidence counts."""
    try:
        import model_intel
        moment = model_intel._now_dt()
        cycle = model_intel._current_scorecard_cycle(root)
        if not cycle:
            return {}
        card = model_intel._read_json(model_intel.intel_dir(root) / cycle / model_intel.SCORECARD_NAME)
        verified = model_intel._verified_scorecard(
            root, cycle_id=cycle, card=card, moment=moment, max_age_hours=168)
        if not verified['ok']:
            return {}
        scores = {}
        for function, body in card.get('functions', {}).items():
            for row in body.get('candidates', []):
                if row.get('capability_evidence') and row.get('fresh_sources'):
                    score = row.get('dimensions', {}).get('capability', {}).get('score')
                    if type(score) in (int, float) and 0 <= score <= 1:
                        scores.setdefault(row['model_id'], {})[function] = score * 100
        return scores
    except Exception:
        # Missing/bad/expired evidence is unknown, never a manufactured score.
        return {}


def candidates(root=None):
    root = root if root is not None else model_roster.default_data_root()
    roster = model_roster.load_existing(root)
    if roster is None:
        return []
    scores = _benchmark_scores(root)
    result = []
    for name, entry in sorted(roster.models.items()):
        if model_roster._entry_disabled(roster, entry):
            continue
        if model_roster.key_file_problem(entry.key_file, entry.base_url):
            continue
        # Text planners must not be bootstrapped onto image/video/embed APIs.
        if not set(entry.capabilities) & {'chat', 'reasoning', 'code'}:
            continue
        price = entry.price or {}
        result.append({'id': name, 'model': getattr(entry, 'model', name),
                       'line': entry.relay,
                       'capabilities': list(entry.capabilities),
                       'benchmark': scores.get(name), 'price': price or None,
                       'task_types': list(entry.capabilities),
                       'price_input_per_1m': price.get('input_cny_per_mtok', price.get('input')),
                       'price_output_per_1m': price.get('output_cny_per_mtok', price.get('output')),
                       'price_currency': 'CNY' if any(k in price for k in ('input_cny_per_mtok', 'output_cny_per_mtok')) else price.get('currency'),
                       'benchmarks': [{'score': s} for s in (value for function, value in scores.get(name, {}).items() if function in {'ceo', 'planning', 'reasoning'})]})
    return result


def summary(rows):
    return [{'id': row['id'], 'line': row['line'],
             'capabilities': row['capabilities'],
             'benchmark': row['benchmark'] if row['benchmark'] is not None else '未知',
             'price': row['price'] if row['price'] is not None else '未知'} for row in rows]


def bootstrap(policy, root=None):
    rows = candidates(root)
    if not rows:
        raise ValueError('roster_no_available_models')
    role = (policy or {}).get('roles', {}).get('ceo', {})
    assigned = str(role.get('model_id') or '').strip()
    if assigned:
        if assigned not in {r['id'] for r in rows}:
            raise ValueError('ceo_model_not_available')
        selected, detail = assigned, {'reason': 'explicit_ceo_assignment'}
    else:
        # Prefer reasoning capability, then use the evidence/cost ranking.
        task = next(cap for cap in ('reasoning', 'chat', 'code')
                    if any(cap in row['capabilities'] for row in rows))
        ranked, details = rank_models(task, rows)
        if not ranked:
            raise ValueError('roster_no_available_models')
        # Incomplete evidence stays unknown; use known cost as a deterministic
        # secondary criterion rather than silently ignoring price for all seeds.
        paired = list(zip(ranked, details))
        paired.sort(key=lambda pair: (pair[1]['score'] is None,
                    -(pair[1]['score'] or 0), pair[1]['benchmark_raw'] is None,
                    -(pair[1]['benchmark_raw'] or 0), pair[1]['cost_raw'] is None,
                    pair[1]['cost_raw'] or 0, pair[0]['id']))
        selected, detail = paired[0][0]['id'], paired[0][1]
    import company_ledger
    company_ledger.CompanyLedger(root=root).decide('ceo', 'ceo_model_selected', {
        'model_id': selected, 'ranking': detail, 'candidate_ids': [r['id'] for r in rows],
        'source': 'model-assign/ee0d0606',
    })
    return selected

def self_evaluate():
    """Static declared contracts, not evidence of a live model request."""
    return {"module": "company_model_selection", "scope": "offline helper", "runtime_verified": False}
