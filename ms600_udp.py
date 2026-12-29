"""Read only the installed X30 gas_client 1.0.4. Does not access a serial port."""
from decimal import Decimal
import json
import re
from x30_settings import PC_IP as SOURCE
import socket

HOST = ("192.168.1.106", 8686)
LABEL = "gas_client · 192.168.1.106:8686"
READ = b'{"command":"get_gas"}'
HEADER = b"\x22\x01\x0f\x01"
GASES = {"CO":"PPM","H2S":"PPM","O2":"%VOL","EX":"%LEL","CO2":"PPM","NOX":"PPM"}
SCALE = {"No amplify":1, "10 times amplify":10}
ALARM = ("无报警","低报警","高报警","高低报警联动","离线","故障")


def _object(fields):
    result = dict(fields)
    if len(result) != len(fields):
        raise ValueError("气体报文含重复字段")
    return result


def decode(data, *, allow_partial=False):
    if (not 6 < len(data) <= 4096 or data[:4] != HEADER
            or int.from_bytes(data[4:6],"big") != len(data)-6):
        raise ValueError("气体回包帧头或长度不匹配")
    try:
        rows = json.loads(data[6:].decode("utf-8"), object_pairs_hook=_object)
    except (ValueError,RecursionError) as exc:
        raise ValueError("气体数据格式无效") from exc
    if not isinstance(rows,list) or len(rows)>6 or (not allow_partial and len(rows)!=6):
        raise ValueError("未收到完整六通道数据")
    if not rows:
        raise ValueError("机载服务已响应，检测仪尚未返回通道，正在重试")
    readings = {}
    for i, row in enumerate(rows,1):
        if not isinstance(row,dict) or any(not isinstance(row.get(key),str) for key in
                ("name","unit","value","magnification","alarmStatus")):
            raise ValueError("气体字段不完整")
        name, unit, raw = row["name"], row["unit"], row["value"]
        if name not in GASES or name in readings or GASES[name]!=unit:
            raise ValueError("气体通道或单位与当前仪器不符")
        factor = SCALE.get(row["magnification"])
        if not factor or not re.fullmatch(r"\d{1,3}",row["alarmStatus"],re.ASCII):
            raise ValueError("气体倍率或报警码无法识别")
        code = int(row["alarmStatus"])
        valid = code < 4 and bool(re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,4})?",raw))
        scaled = Decimal(raw)*factor if valid else None
        decimals = max(0,len(raw.partition(".")[2])-(1 if factor==10 else 0))
        if name=="O2" and valid and scaled>100:
            valid=False
        readings[name]=dict(channel=i, name=name, unit=unit, alarm=code,
            alarm_text=ALARM[code] if code<len(ALARM) else "未知状态 "+str(code),
            value=float(scaled) if valid else None, decimals=decimals, factor=factor,
            raw_value=raw[:20], magnification=row["magnification"], approximate=factor>1)
    return [readings[k] for k in GASES if k in readings]


def open_feed(source):
    if source!=SOURCE:
        raise ValueError("气体读取仅使用 X30 专用网卡")
    sock = socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
    try:
        sock.bind((source,0))
        sock.connect(HOST)  # only receive datagrams from this specific peer
        sock.settimeout(.35)
        return sock
    except Exception:
        sock.close()
        raise
