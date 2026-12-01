"""Behavioral interpreter for the emitted contract, no Apple execution claimed.

r11: added Calculate Expression (whitelisted math functions incl. asin/sqrt),
Location property extraction, Stored Content read/write and numeric coercion
of token strings, mirroring Shortcuts' coercion of missing text to 0.
"""
import datetime
import math

_FUNCTIONS = {
    'sin': math.sin, 'cos': math.cos, 'tan': math.tan,
    'asin': math.asin, 'acos': math.acos, 'atan': math.atan,
    'sqrt': math.sqrt, 'fabs': abs, 'abs': abs,
    'exp': math.exp, 'log': math.log, 'ln': math.log,
    'floor': math.floor, 'ceil': math.ceil,
}
_CONSTANTS = {'pi': math.pi, 'e': math.e}


def _eval_expression(text, values):
    """Evaluate a Shortcuts Calculate Expression string where each \ufffc
    placeholder has been substituted with its numeric value."""
    allowed = set(_FUNCTIONS) | set(_CONSTANTS)
    code = compile(text, '<expr>', 'eval')
    for name in code.co_names:
        if name not in allowed:
            raise ValueError('function not allowed: %s' % name)
    ns = dict(_FUNCTIONS)
    ns.update(_CONSTANTS)
    return eval(code, {'__builtins__': {}}, ns)  # noqa: S307 - whitelisted names


def execute(actions, moment, *, location=None, company=None, radius_m=500,
            stored=None, distance_km=None, answers=None):
    """Run the emitted action list against a simulated moment.

    location: (lat, lon) of the device; company: (lat, lon) of the company;
    radius_m: the user-entered radius in meters; stored: pre-seeded stored
    content (as Saved on device), e.g. {'jarvis.attendance.openstamp': ...};
    answers: values for import questions keyed by action index (what the user
    filled at import time).
    distance_km is accepted for r10-shape plans (getdistance-based).
    """
    output = {}
    variables = {}
    events = []
    stack = []
    if stored is None:
        stored = {}
    if location is None:
        location = (31.2304, 121.4737)
    _positions = {a['params'].get('UUID'): i for i, a in enumerate(actions)}

    def resolve(v):
        if isinstance(v, dict):
            if v.get('WFSerializationType') == 'WFTextTokenAttachment':
                return resolve(v['Value'])
            if v.get('WFSerializationType') == 'WFTextTokenString':
                return render(v)
            if v.get('Type') == 'ActionOutput':
                return output[v['OutputUUID']]
            if v.get('Type') == 'Variable':
                return resolve(v['Variable']) if 'Variable' in v else variables[v['VariableName']]
        return v

    def to_number(v):
        """Shortcuts' coercion: missing/garbage text becomes 0."""
        v = resolve(v) if isinstance(v, (dict, list)) else v
        if v is None:
            return 0.0
        if isinstance(v, bool):
            return float(v)
        if isinstance(v, (int, float)):
            return float(v)
        try:
            return float(str(v).strip())
        except ValueError:
            return 0.0

    def render(tok):
        """Flatten a WFTextTokenString into readable text."""
        s = tok['Value']['string']
        for rng, ref in sorted(tok['Value']['attachmentsByRange'].items(), reverse=True):
            start = int(rng.strip('{}').split(',')[0])
            s = s[:start] + _fmt(resolve(ref)) + s[start + 1:]
        return s

    def _fmt(v):
        if isinstance(v, float) and v.is_integer():
            return str(int(v))
        return str(v)

    for a in actions:
        short = a['identifier'].split('.')[-1]
        p = a['params']
        value = None
        idx = None
        if answers:
            # positional index of this action for import-question answers
            idx = _positions.get(a['params'].get('UUID'))
        if idx is not None and idx in answers:
            p = dict(p)
            key = 'WFNumberActionNumber' if 'WFNumberActionNumber' in p else (
                'WFAddressLine1' if 'WFAddressLine1' in p else 'WFTextActionText')
            if key in p:
                p[key] = answers[idx]
        if short == 'conditional':
            mode = p['WFControlFlowMode']
            if mode == 0:
                parent = all(stack)
                left = resolve(p['WFInput']) if parent else None
                right = p.get('WFNumberValue', p.get('WFConditionalActionString'))
                op = p['WFCondition']
                check = False
                if parent:
                    check = {0: lambda: left < right, 1: lambda: left <= right,
                             3: lambda: left >= right, 4: lambda: left == right}[op]()
                stack.append(check)
            elif mode == 1:
                stack[-1] = not stack[-1]
            else:
                stack.pop()
            continue
        if not all(stack):
            continue
        if short == 'exit':
            break
        if a['identifier'] == 'is.workflow.actions.date':
            value = moment
        elif a['identifier'].endswith('format.date'):
            src = resolve(p['WFDate'])
            fmt = p['WFDateFormat']
            if fmt == 'EEEE':
                value = src.strftime('%A')
            elif fmt == 'HHmm':
                value = src.strftime('%H%M')
            elif fmt == 'yyyyMMddHHmm':
                value = src.strftime('%Y%m%d%H%M')
            elif fmt == 'yyyyMMddHH':
                value = src.strftime('%Y%m%d%H')
            else:
                value = src.strftime(fmt)
        elif short == 'gettext':
            value = 'Example Company Address'
        elif short == 'address':
            value = {'address': 'Example Company Address'}
        elif short == 'number':
            value = to_number(p['WFNumberActionNumber'])
        elif short == 'setvariable':
            variables[p['WFVariableName']] = resolve(p['WFInput'])
        elif short == 'getvariable':
            value = resolve(p['WFVariable'])
        elif short == 'getcurrentlocation':
            value = {'lat': location[0], 'lon': location[1]}
        elif a['identifier'] == 'is.workflow.actions.properties.locations':
            loc = resolve(p['WFInput'])
            prop = p['WFContentItemPropertyName']
            if not isinstance(loc, dict) or prop not in ('Latitude', 'Longitude'):
                raise ValueError('bad location property')
            value = loc['lat' if prop == 'Latitude' else 'lon']
        elif a['identifier'] == 'is.workflow.actions.calculateexpression':
            tok = p['Input']
            s = tok['Value']['string']
            subs = []
            for i, ch in enumerate(s):
                if ch == '\ufffc':
                    rng = '{%d, 1}' % i
                    subs.append(to_number(tok['Value']['attachmentsByRange'][rng]))
            text = s.replace('\ufffc', '%f')
            value = _eval_expression(text % tuple(subs) if subs else text, None)
        elif short == 'getdistance':
            value = distance_km
        elif short == 'math':
            lhs = to_number(p['WFInput'])
            rhs = to_number(p['WFMathOperand'])
            value = lhs / rhs if p['WFMathOperation'] == '÷' else lhs - rhs
        elif short == 'getstoredcontent':
            value = stored.get(p['WFStoredContentKey'])
        elif short == 'setstoredcontent':
            stored[p['WFStoredContentKey']] = resolve(p['WFInput'])
        elif short == 'openurl':
            events.append(('open', p['WFInput']))
        elif short == 'notification':
            body = p['WFNotificationActionBody']
            events.append(('notify', render(body) if isinstance(body, dict) else body))
        output[p['UUID']] = value
    return events

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "shortcut_forge_test_interpreter",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
