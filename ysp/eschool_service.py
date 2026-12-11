import hashlib
import json
from . import db
from .config import ROOT, db_path
from .eschool import EschoolClient, LOCK
from .adapters.base import SourceError


def persist_config(cfg):
    from .tenant_context import CURRENT
    tenant=CURRENT.get()
    if tenant:
        account=tenant[0]
        account.config={'rooms':cfg.get('rooms',[])}
        account.save(update_fields=['config'])
        return
    path = ROOT / 'config.json'
    tmp = path.with_suffix('.json.tmp')
    tmp.write_text(json.dumps({k:v for k,v in cfg.items() if not k.startswith('_')},ensure_ascii=False,indent=2),encoding='utf-8')
    tmp.replace(path)


ROOM_KEYS = ('areaId', 'buildingCode', 'floorCode', 'roomCode')


def _room_fields(row):
    """把一行易校园宿舍数据统一成 {areaId,buildingCode,floorCode,roomCode} 字符串。"""
    return {k: str(row.get(k) or '') for k in ROOM_KEYS}


def _saved_rooms(cfg):
    """把本机保存的 rooms（蛇形命名）换成接口字段（驼峰命名）。"""
    mapping = {'areaId': 'area_id', 'buildingCode': 'building_code', 'floorCode': 'floor_code', 'roomCode': 'room_code'}
    return [{k: str(r.get(v) or '') for k, v in mapping.items()} for r in cfg.get('rooms', [])]


def _query(client, name, params, field, value):
    """查询一级宿舍数据并挑出目标行；任何一层失败都退化为空列表而不是抛错。"""
    try:
        rows = client.electric(name, params).get('rows', [])
    except Exception:
        return []
    return [r for r in rows if str(r.get(field) or '') == str(value or '')]


def _resolve_labels(client, target):
    """逐级查询校区/楼栋/楼层/房间名；查不到就用编码兜底，保证不返回裸 id。"""
    area = _query(client, 'queryArea', {'type': 1}, 'id', target['areaId'])
    area_name = next((str(r.get('areaName') or '') for r in area), '')

    building = _query(client, 'queryBuilding', {'areaId': target['areaId']}, 'buildingCode', target['buildingCode'])
    building_name = next((str(r.get('buildingName') or '') for r in building), '')

    floor = _query(client, 'queryFloor',
                   {'areaId': target['areaId'], 'buildingCode': target['buildingCode']},
                   'floorCode', target['floorCode'])
    floor_name = next((str(r.get('floorName') or '') for r in floor), '')

    room = _query(client, 'queryRoom',
                  {'areaId': target['areaId'], 'buildingCode': target['buildingCode'],
                   'floorCode': target['floorCode']},
                  'roomCode', target['roomCode'])
    room_name = next((str(r.get('roomName') or '') for r in room), '')

    return {
        'areaName': area_name or target['areaId'],
        'buildingName': building_name or target['buildingCode'],
        'floorName': floor_name or target['floorCode'],
        'roomName': room_name or target['roomCode'],
    }


def _room_exists(client, target):
    """确认这份宿舍在易校园侧真实存在，避免恢复一条已失效的历史配置。"""
    if not all(target.values()):
        return False
    try:
        rows = client.electric('queryRoom', {k: target[k] for k in ('areaId', 'buildingCode', 'floorCode')}).get('rows', [])
    except Exception:
        return False
    return any(str(r.get('roomCode') or '') == target['roomCode'] for r in rows)


def resolve_room(client, cfg):
    """Restore an explicit bound/saved room; never select the first arbitrary room."""
    saved = [r for r in _saved_rooms(cfg) if all(r.values())]
    bound = client.electric('queryBind', {'bindType': 1}).get('rows', [])
    candidates = [_room_fields(r) for r in bound if all(_room_fields(r).values())]
    candidates = list({tuple(r[k] for k in ROOM_KEYS): r for r in candidates}.values())

    saved_keys = {tuple(r[k] for k in ROOM_KEYS) for r in saved}
    matched = next((r for r in candidates if tuple(r[k] for k in ROOM_KEYS) in saved_keys), None)

    # 只有一个绑定宿舍时才自动选它；多个就必须由用户显式确认，不猜。
    target = candidates[0] if len(candidates) == 1 else matched

    # 没有绑定结果时退回本机历史，但必须先在易校园侧验证它还在。
    if target is None and not candidates and len(saved) == 1 and _room_exists(client, saved[0]):
        target = saved[0]

    if target is None:
        return {'restored': False, 'message': '没有唯一可确认的宿舍，请首次选择并保存；下次登录会自动恢复。'}

    return {
        'restored': True,
        'selection': {**target, **_resolve_labels(client, target)},
        'message': '已从易校园接口识别宿舍。',
    }


def handle(action, body, cfg):
    with LOCK:
        client = EschoolClient()
        if action == 'status':
            return {'ok':True, **client.status(), 'source':cfg['source']['type'],
                    'rooms':cfg.get('rooms',[]),'interval_minutes':cfg['collect']['interval_minutes'],
                    'login_diagnostic':client.state.get('login_diagnostic'),
                    'login_structure':client.state.get('login_structure')}
        if action == 'captcha':
            result = client.captcha(str(body.get('phone','')).strip(),str(body.get('school_code','')).strip())
            return {'ok':True,**result}
        if action == 'send-code':
            captcha = str(body.get('captcha','')).strip()
            if not captcha: raise SourceError('请填写图片验证码。')
            client.send_code(captcha)
            return {'ok':True,'message':'短信验证码已发送，请在下方填写。'}
        if action == 'login':
            client.login(str(body.get('code','')).strip())
            cfg['source'].update(type='eschool',strict_tls=True)
            persist_config(cfg)
            return {'ok':True,**client.status(),'message':'易校园登录及电费授权成功，请选择宿舍。'}
        if action == 'authorize':
            client.authorize()
            return {'ok':True,'message':'电费会话已重新授权。'}
        if action == 'auto-room':
            restored=resolve_room(client,cfg)
            if restored['restored']:
                saved=handle('room',restored['selection'],cfg)
                restored['room']=saved['room']
            return {'ok':True,**restored}
        if action == 'locations':
            level = body.get('level')
            paths = {'area':'queryArea','building':'queryBuilding','floor':'queryFloor','room':'queryRoom'}
            if level not in paths: raise SourceError('无效的宿舍层级。')
            required = {'area':(), 'building':('areaId',), 'floor':('areaId','buildingCode'), 'room':('areaId','buildingCode','floorCode')}[level]
            params = {k:str(body.get(k,'')) for k in required}
            if not all(params.values()): raise SourceError('请先选择上一级位置。')
            if level == 'area': params['type'] = 1
            result = client.electric(paths[level],params)
            return {'ok':True,'rows':result.get('rows',[])}
        if action == 'room':
            fields = {k:str(body.get(k,'')).strip() for k in ('areaId','buildingCode','floorCode','roomCode')}
            if not all(fields.values()): raise SourceError('请选择完整宿舍。')
            options = client.electric('queryRoom',{k:v for k,v in fields.items() if k!='roomCode'}).get('rows',[])
            selected = next((r for r in options if str(r.get('roomCode')) == fields['roomCode']),None)
            if not selected: raise SourceError('未找到所选宿舍，请刷新后重选。')
            # Keep the existing history key when selecting the same physical room.
            key = 'DT-' + hashlib.sha256(json.dumps(fields,sort_keys=True).encode()).hexdigest()[:16]
            connection = db.connect(db_path(cfg))
            previous = next((r for r in db.list_rooms(connection) if r['room_key']==key),{})
            label = ' '.join(str(body.get(k,'')) for k in ('areaName','buildingName','floorName'))+' '+str(selected.get('roomName') or fields['roomCode'])
            room = dict(room_key=key,label=label.strip(),school_code=client.state['school_code'],
                area_id=fields['areaId'],building_code=fields['buildingCode'],floor_code=fields['floorCode'],room_code=fields['roomCode'],
                unit_price=float(previous.get('unit_price') or 0.538),warn_kwh=20,critical_kwh=5)
            db.upsert_room(connection,room)
            connection.execute('UPDATE rooms SET enabled=0 WHERE room_key<>?',(key,)); connection.commit()
            db.set_meta(connection,'native_unit','cny');connection.close()
            cfg['rooms']=[room];cfg['source'].update(type='eschool',strict_tls=True)
            cfg['collect'].update(interval_minutes=10,minute_offset=0,jitter_seconds=0,retry=1)
            persist_config(cfg)
            client.state['room_key']=key
            client.save()
            return {'ok':True,'room':room,'message':'宿舍已保存，点击立即采集查看余额。'}
        raise SourceError('未知操作。')
