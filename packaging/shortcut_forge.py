"""Deterministic Shortcuts compiler. The LLM supplies intent, never plist fields.

Grounding: macOS ToolKit v78; control-flow field facts checked against Cherri
shortcutgen.go (GPL-2.0, reference only, no code copied). Exported trigger carrier
facts: viticci/shortcuts-playground-plugin AUTOMATION_TRIGGERS.md and macOS 27
samples; ToolKit names are NOT serialized carrier names. No upstream code/data
is shipped here. All output is built by this module.
"""
from __future__ import annotations
import datetime
import json
import re
import urllib.parse
import uuid
from typing import Any

PREFIX = 'is.workflow.actions.'
DINGTALK_URL = 'dingtalk://dingtalkclient/page/link?url=https://attend.dingtalk.com/attend/index.html'
# r11: optional client-supplied DingTalk corp id (multi-org users otherwise
# get an organization picker on the attendance H5). Charset-restricted and
# length-bounded client data; never echoed outside the compiled openurl.
CORP_ID_RE = re.compile(r'[A-Za-z0-9_-]{1,128}')
# r11: dedup guard for repeated scheduled opens. Stored Content keeps a
# yyyymmdd*10000+HHmm stamp of the last open on device; the same window then
# computes a zero delta and later runs only notify. A missing/garbage stored
# stamp coerces to 0 and never suppresses an open (fail-open).
DEDUP_KEY = 'jarvis.attendance.openstamp'
CONTROL_EXCEPTIONS = {
    PREFIX+'conditional': {
        'keys': frozenset({'GroupingIdentifier','WFControlFlowMode','WFInput','WFCondition','WFConditionalActionString','WFNumberValue'}),
        'source':'https://github.com/electrikmilk/cherri/blob/main/shortcutgen.go#L884 (field facts only; no GPL implementation copied)',
    }
}
# UUID is envelope metadata, not a ToolKit action parameter.
EXTRA_ACTION_KEYS = {
    'date': {'WFDateActionMode'},
    'format.date': {'WFDate','WFDateFormat','WFDateFormatStyle','WFTimeFormatStyle','WFLocale'},
    'getcurrentlocation': {'Accuracy'},
    'getdistance': {'WFGetDirectionsCustomLocation','WFGetDistanceDestination','WFGetDirectionsActionMode','WFDistanceUnit'},
    'setvariable': {'WFInput','WFVariableName'},
    'getvariable': {'WFVariable'},
    'number': {'WFNumberActionNumber'},
    'math': {'WFInput','WFMathOperand','WFMathOperation'},
    'exit': set(),
    # r11 template actions (all present in ToolKit v80 Tools/Parameters):
    # Haversine distance (getdistance is a Maps action and does not run in the
    # background, so scheduled/locked triggers would never see a distance) and
    # the Stored Content dedup guard.
    'calculateexpression': {'Input'},
    'properties.locations': {'WFInput','WFContentItemPropertyName'},
    'setstoredcontent': {'WFInput','WFStoredContentKey','WFStoredContentGlobalValue'},
    'getstoredcontent': {'WFStoredContentKey','WFStoredContentGlobalValue'},
}
# LLM/simple input remains on the small schema. Complex templates have a
# separate immutable allowlist and cannot be chosen through LLM parameters.
COMPILED_ACTION_SPECS = {
    **{PREFIX + name: frozenset(keys) for name, keys in EXTRA_ACTION_KEYS.items()},
    PREFIX+'gettext': frozenset({'WFTextActionText'}),
    PREFIX+'notification': frozenset({'WFNotificationActionTitle','WFNotificationActionBody','WFNotificationActionSound'}),
    PREFIX+'openurl': frozenset({'WFInput'}),
    **{name: record['keys'] for name, record in CONTROL_EXCEPTIONS.items()},
}
TRIGGER_ID = 'com.apple.shortcuts.WFTimeOfDayTrigger.at_time_on_recurring_day'
TRIGGER_CARRIERS = {TRIGGER_ID: {'identifier':'WFTimeOfDayTrigger','parameters':{'WFTime':'WFTimeComponents'}}}
LIMITATIONS = [
    {'code':'dingtalk_fast_checkin_required','message':'需在钉钉开启『极速打卡』（一次性），快捷指令无法代按打卡按钮'},
    {'code':'ios_trigger_confirmation_unverified','message':'iOS 导入触发器是否运行前询问、锁屏运行及定位授权后的执行行为仍需真机确认'},
    {'code':'dingtalk_app_intent_unverified','message':'本机未安装钉钉，无法核实其 App Intent；使用公开 URL scheme 打开钉钉考勤页'},
    {'code':'location_polling_schedule','message':'位置触发器无法通过动作导入问题可靠填写，改为每个时段内每15分钟检查当前位置；未承诺连续地理围栏或恰好到达时触发'},
    {'code':'location_background_unverified','message':'「获取距离」动作标注不支持后台运行，锁屏/后台触发时可能拿不到距离而误判范围外，需真机验证；失败时不会打开钉钉'},
]

class IntentRejected(ValueError): pass


def validate_intent(obj: object) -> dict[str, Any]:
    if not isinstance(obj,dict) or set(obj)-{'name','intent','corp_id'}: raise IntentRejected('shape')
    it=obj.get('intent')
    if not isinstance(it,dict) or set(it)!={'kind','weekdays','time_windows','location','operations','questions'}:raise IntentRejected('intent')
    if it['kind']!='attendance' or it['location']!='company':raise IntentRejected('kind')
    if it['operations']!=['dingtalk_attendance','notify'] or it['questions']!=['company_address','radius_m']:raise IntentRejected('operations')
    days=it['weekdays'];windows=it['time_windows']
    if not isinstance(days,list) or not days or any(type(d)!=int or d not in range(1,8) for d in days) or len(set(days))!=len(days):raise IntentRejected('days')
    if not isinstance(windows,list) or not 1<=len(windows)<=3:raise IntentRejected('windows')
    for w in windows:
        if not isinstance(w,list) or len(w)!=2 or any(not isinstance(t,str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]',t) for t in w):raise IntentRejected('time')
        a,b=[int(t[:2])*60+int(t[3:]) for t in w]
        if not 0<b-a<=180:raise IntentRejected('duration')
    return it


def attendance_rule(prompt: str) -> dict[str, Any] | None:
    if not any(w in prompt for w in ('打卡','考勤','钉钉')):return None
    # Fail explicitly when we cannot preserve the request, never invent a time.
    matches=re.findall(r'(\d{1,2})\s*[–—~～\-至到]\s*(\d{1,2})',prompt)
    if not matches or len(matches)>3:return None
    windows=[[f'{int(a):02d}:00',f'{int(b):02d}:00'] for a,b in matches]
    # The rule fallback only accepts weekday phrases it can preserve exactly.
    # Unknown restrictions must never turn into an everyday schedule.
    if any(w in prompt for w in ('周天不','周日不','星期天不','星期日不')):
        days=[1,2,3,4,5,6]
    elif any(w in prompt for w in ('周一到周五','周一至周五','星期一到星期五','工作日')):
        days=[1,2,3,4,5]
    elif '周末' in prompt:
        days=[6,7]
    elif any(w in prompt for w in ('周','星期','礼拜')):
        raise IntentRejected('weekday expression unsupported')
    elif '每天' in prompt:
        days=list(range(1,8))
    else:
        raise IntentRejected('recurrence unspecified')
    obj={'intent':{'kind':'attendance','weekdays':days,'time_windows':windows,'location':'company','operations':['dingtalk_attendance','notify'],'questions':['company_address','radius_m']}}
    validate_intent(obj)
    return obj


def uid() -> str:return str(uuid.uuid4()).upper()


def attendance_url(corp_id: object = None) -> str:
    """DingTalk attendance deep link; corp_id goes into the INNER attendance
    URL query (multi-org users otherwise face an organization picker)."""
    if corp_id is None:
        return DINGTALK_URL
    if not isinstance(corp_id, str) or not CORP_ID_RE.fullmatch(corp_id):
        raise IntentRejected('corp_id')
    return ('dingtalk://dingtalkclient/page/link?url='
            + urllib.parse.quote('https://attend.dingtalk.com/attend/index.html'
                                 + '?corpId=' + corp_id, safe=''))


def _corp_of(url: object) -> str | None:
    """Extract the corpId from an inner-attendance-query URL (inverse of
    attendance_url), for validating a compiled plan's openurl."""
    if not isinstance(url, str) or not url.startswith('dingtalk://dingtalkclient/page/link?url='):
        return None
    inner = urllib.parse.unquote(url.split('url=', 1)[1])
    if not inner.startswith('https://attend.dingtalk.com/attend/index.html?corpId='):
        return None
    return inner.split('corpId=', 1)[1]

def attachment(ref: dict[str, Any]) -> dict[str, Any]:
    return {'Value':ref,'WFSerializationType':'WFTextTokenAttachment'}

def token(ref: dict[str, Any]) -> dict[str, Any]:
    return {'Value':{'string':'\ufffc','attachmentsByRange':{'{0, 1}':ref}},'WFSerializationType':'WFTextTokenString'}


def token_text(*parts: Any) -> dict[str, Any]:
    """Mixed literal text and variable references in one token string."""
    s='';ranges={}
    for part in parts:
        if isinstance(part,dict):
            i=len(s);s+='\ufffc';ranges['{%d, 1}'%i]=part
        else:
            s+=str(part)
    return {'Value':{'string':s,'attachmentsByRange':ranges},'WFSerializationType':'WFTextTokenString'}


def compile_attendance(obj: dict[str, Any]) -> dict[str, Any]:
    it=validate_intent(obj);actions=[];questions=[]
    def add(short: str, **params: Any) -> dict[str, Any]:
        ident=uid();params={'UUID':ident,**params};actions.append({'identifier':PREFIX+short,'params':params})
        return {'Type':'ActionOutput','OutputUUID':ident,'OutputName':short}
    def cond(ref:dict[str,Any],op:int,**value:Any)->str:
        g=uid();add('conditional',GroupingIdentifier=g,WFControlFlowMode=0,WFInput={'Type':'Variable','Variable':attachment(ref)},WFCondition=op,**value);return g
    def end(g:str):add('conditional',GroupingIdentifier=g,WFControlFlowMode=2)
    def notify(body:str):add('notification',WFNotificationActionTitle='公司考勤',WFNotificationActionBody=body,WFNotificationActionSound=True)
    def notify_tok(ref:dict[str,Any],prefix:str,suffix:str=''):add('notification',WFNotificationActionTitle='公司考勤',WFNotificationActionBody=token_text(prefix,ref,suffix),WFNotificationActionSound=True)
    now=add('date',WFDateActionMode='Current Date')
    weekday=add('format.date',WFDate=attachment(now),WFDateFormatStyle='Custom',WFDateFormat='EEEE',WFTimeFormatStyle='None',WFLocale='en_US_POSIX')
    # Locale fixed: Sunday is stable, not device-region-dependent numeric e.
    names=['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday']
    for d in range(1,8):
        if d not in it['weekdays']:
            g=cond(weekday,4,WFConditionalActionString=names[d-1]);add('exit');end(g)
    # Also enforce windows for manual runs: imported triggers alone must not
    # make a tap outside the requested hours open the attendance page.
    clock=add('format.date',WFDate=attachment(now),WFDateFormatStyle='Custom',WFDateFormat='HHmm',WFTimeFormatStyle='None',WFLocale='en_US_POSIX')
    clock_number=add('number',WFNumberActionNumber=token(clock))
    zero=add('number',WFNumberActionNumber=0)
    add('setvariable',WFInput=attachment(zero),WFVariableName='考勤时段内')
    for start,stop in it['time_windows']:
        ga=cond(clock_number,3,WFNumberValue=int(start.replace(':','')))
        gb=cond(clock_number,0,WFNumberValue=int(stop.replace(':','')))
        one=add('number',WFNumberActionNumber=1)
        add('setvariable',WFInput=attachment(one),WFVariableName='考勤时段内')
        end(gb);end(ga)
    flag=add('getvariable',WFVariable=attachment({'Type':'Variable','VariableName':'考勤时段内'}))
    outside=cond(flag,4,WFNumberValue=0);add('exit');end(outside)
    # r11: pure-math Haversine distance in km. The r10 getdistance action is a
    # Maps action marked UnsupportedEnvironments:["Background"] - the 12
    # scheduled triggers run locked/background and would never get a distance
    # (client device feedback). Plain arithmetic + Calculate Expression runs
    # everywhere; the private Calculate framework (the action's engine) lists
    # asin/sqrt trig functions in its math localization tables.
    # Coordinates come in as decimal degrees: company ones via import
    # questions (pre-decimal, e.g. "31.2304"), the device ones by extracting
    # the Latitude/Longitude properties of the current location.
    def expr(*parts: Any) -> dict[str, Any]:
        return token_text(*parts)
    here=add('getcurrentlocation',Accuracy='Best')
    here_lat=add('properties.locations',WFInput=attachment(here),WFContentItemPropertyName='Latitude')
    here_lon=add('properties.locations',WFInput=attachment(here),WFContentItemPropertyName='Longitude')
    lat_index=len(actions);company_lat=add('number',WFNumberActionNumber=0)
    questions.append({'Category':'Parameter','ActionIndex':lat_index,'ParameterKey':'WFNumberActionNumber','Text':'公司坐标纬度（小数度，如 31.2304）？','DefaultValue':''})
    lon_index=len(actions);company_lon=add('number',WFNumberActionNumber=0)
    questions.append({'Category':'Parameter','ActionIndex':lon_index,'ParameterKey':'WFNumberActionNumber','Text':'公司坐标经度（小数度，如 121.4737）？','DefaultValue':''})
    radius_index=len(actions);radius=add('number',WFNumberActionNumber=500)
    # r11: default 200 m lost to indoor GPS error (typically 50-200 m); 500 m
    # with an explicit hint, per client device feedback.
    questions.append({'Category':'Parameter','ActionIndex':radius_index,'ParameterKey':'WFNumberActionNumber','Text':'公司范围半径是多少米？（室内定位误差约50-200米，建议500以上）','DefaultValue':500})
    # Haversine: d = 2R*asin(sqrt(sin²(Δφ/2)+cosφ1·cosφ2·sin²(Δλ/2))), R=6371 km.
    # Radians per degree: pi/180 inside the expressions. All operands are
    # action outputs / literals - no geocoding, no Maps, background-safe.
    dlat=add('calculateexpression',Input=token_text('((',attachment(here_lat),'-(',attachment(company_lat),'))*(pi/180))'))
    dlon=add('calculateexpression',Input=token_text('((',attachment(here_lon),'-(',attachment(company_lon),'))*(pi/180))'))
    # Squares are written as x*x, not x^2: '^' is exponentiation in Shortcuts'
    # Calculate Expression but XOR elsewhere; plain products are unambiguous.
    s1=add('calculateexpression',Input=token_text('sin(',attachment(dlat),'/2)'))
    s2=add('calculateexpression',Input=token_text('sin(',attachment(dlon),'/2)'))
    c1=add('calculateexpression',Input=token_text('cos(',attachment(company_lat),'*(pi/180))'))
    c2=add('calculateexpression',Input=token_text('cos(',attachment(here_lat),'*(pi/180))'))
    h=add('calculateexpression',Input=token_text('sqrt(',attachment(s1),'*',attachment(s1),'+',attachment(c1),'*',attachment(c2),'*',attachment(s2),'*',attachment(s2),')'))
    distance=add('calculateexpression',Input=token_text('2*6371*asin(',attachment(h),')'))
    # Convert radius to km; threshold as distance minus radius (dynamic
    # comparison operands are not supported by the conditional action).
    radius_km=add('math',WFInput=attachment(radius),WFMathOperation='÷',WFMathOperand=1000)
    add('setvariable',WFInput=attachment(radius_km),WFVariableName='公司半径公里')
    delta=add('math',WFInput=attachment(distance),WFMathOperation='-',WFMathOperand=token(radius_km))
    # r11 dedup, all with primitives already proven in r10: date -> custom
    # format "yyyyMMddHH" (the time WINDOW, minute-exact stamps would differ
    # within one window) -> number (coerces the token text, missing content
    # becomes 0) -> math difference against the stored stamp. Same window =>
    # delta 0 => already-opened branch (notify only); a later window =>
    # delta > 0 => range check and a fresh open. First ever run sees 0 stored
    # and opens. Stamps are monotonic in wall-clock time.
    stamp=add('format.date',WFDate=attachment(now),WFDateFormatStyle='Custom',WFDateFormat='yyyyMMddHH',WFTimeFormatStyle='None',WFLocale='en_US_POSIX')
    stamp_n=add('number',WFNumberActionNumber=token(stamp))
    last=add('getstoredcontent',WFStoredContentKey=DEDUP_KEY,WFStoredContentGlobalValue=False)
    last_n=add('number',WFNumberActionNumber=token(last))
    ddelta=add('math',WFInput=attachment(stamp_n),WFMathOperation='-',WFMathOperand=token(last_n))
    ddup=cond(ddelta,1,WFNumberValue=0)
    add('notification',WFNotificationActionTitle='公司考勤',WFNotificationActionBody='本时段已打开过钉钉考勤，未重复打开',WFNotificationActionSound=False)
    add('conditional',GroupingIdentifier=ddup,WFControlFlowMode=1)
    g=cond(delta,1,WFNumberValue=0)
    add('openurl',WFInput=attendance_url(obj.get('corp_id')))
    add('setstoredcontent',WFInput=attachment(stamp),WFStoredContentKey=DEDUP_KEY,WFStoredContentGlobalValue=False)
    notify_tok(distance,'已为你打开钉钉考勤（当前距离 ',' 公里）')
    add('conditional',GroupingIdentifier=g,WFControlFlowMode=1)
    notify_tok(distance,'不在公司范围，未打卡（当前距离 ',' 公里）')
    end(g)
    end(ddup)
    triggers=[]
    for start,stop in it['time_windows']:
        a=int(start[:2])*60+int(start[3:]);b=int(stop[:2])*60+int(stop[3:])
        for minute in range(a,b,15):
            # WFTime is the observed native export field; WFTimeComponents is
            # the ToolKit authoring field, checked separately before signing.
            triggers.append({'identifier':TRIGGER_ID,'params':{'WFTimeComponents':{'hour':minute//60,'minute':minute%60}},'workflow':{'WFTriggerIdentifier':'WFTimeOfDayTrigger','WFTriggerUUID':uid(),'WFTriggerSerializedParameters':{'WFTime':datetime.datetime(2001,1,1,minute//60,minute%60).astimezone().astimezone(datetime.timezone.utc).replace(tzinfo=None)}}})
    # The radius question carries an explicit indoor-accuracy hint (r11).
    return {'name':'公司考勤','actions':actions,'summary':'在指定时段每15分钟检查星期和公司距离；符合范围时打开钉钉考勤并通知，否则通知不在公司范围及当前距离；同一时段只打开一次。','triggers':triggers,'import_questions':questions,'unsupported_capabilities':LIMITATIONS}


def validate_compiled(actions):
    """Allow only locally constructed template fields, then verify graph links."""
    if not 8 <= len(actions) <= 100: raise IntentRejected('action count')
    seen=set();stack=[];groups=set()
    def check_refs(value):
        if isinstance(value,dict):
            if value.get('Type')=='ActionOutput' and value.get('OutputUUID') not in seen:raise IntentRejected('forward reference')
            for v in value.values():check_refs(v)
        elif isinstance(value,list):
            for v in value:check_refs(v)
    for a in actions:
        ident=a['identifier'];p=a['params'];allowed=COMPILED_ACTION_SPECS.get(ident)
        if allowed is None or set(p)-set(allowed)-{'UUID'}:raise IntentRejected('action schema')
        if ident==PREFIX+'openurl':
            # r11: the URL is the fixed attendance link, optionally carrying a
            # charset-validated corpId in the inner attendance query.
            if p.get('WFInput') not in (DINGTALK_URL, attendance_url(_corp_of(p.get('WFInput')))):raise IntentRejected('URL')
        check_refs(p)
        if ident==PREFIX+'conditional':
            g=p.get('GroupingIdentifier');m=p.get('WFControlFlowMode')
            if g is None:
                raise IntentRejected('group identifier')
            try:uuid.UUID(g)
            except (ValueError,TypeError,AttributeError):raise IntentRejected('group identifier') from None
            if m==0:
                if not isinstance(p.get('WFInput',{}).get('Variable',{}),dict) or p['WFInput']['Variable'].get('WFSerializationType')!='WFTextTokenAttachment':raise IntentRejected('conditional input')
                if g in groups:raise IntentRejected('duplicate group')
                groups.add(g);stack.append([g,False])
            elif not stack or stack[-1][0]!=g or m not in (1,2):raise IntentRejected('control flow')
            elif m==1:
                if stack[-1][1]:raise IntentRejected('duplicate else')
                stack[-1][1]=True
            elif m==2:stack.pop()
        if not isinstance(p.get('UUID'),str) or p['UUID'] in seen:raise IntentRejected('UUID')
        seen.add(p['UUID'])
    if stack:raise IntentRejected('unclosed condition')


def public_triggers(triggers: list[dict[str,Any]]) -> list[dict[str,Any]]:
    # API JSON has no datetime values. Exact plist carrier is represented as ISO.
    return json.loads(json.dumps(triggers,default=lambda v:v.isoformat() if isinstance(v,datetime.datetime) else str(v),ensure_ascii=False))

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "shortcut_forge",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
