"""MS600 V2.7 §5.4 read-only RTU codec. No I/O or calibration commands.

Function 03 responses do not echo a register address. The transport must
associate each complete reply with one outstanding request on a quiet bus.
"""
import struct


_REGISTERS = 14
_DATA = struct.Struct(">IH6sHHII4x")  # final 2 registers reserved
_ALARMS = ("无报警", "低报警", "高报警", "高低报警联动", "离线", "故障")
# Preserve the vendor's spellings. Do not infer a concentration unit from a
# gas formula, convert between units, or substitute ppm when the unit is absent.
_UNITS = (
    "PPM", "%VOL", "%LEL", "PPHM", "Mg/m3", "ppb", "MgL", "G/m3",
    "℃", "RH", "KPa", "Nm3/h", "Ug/m3", "无单位", "umol/mol", "Lux",
    "m", "bar", "ms", "°", "mL/min", "Pa", "mm", "dB", "Hz", "uSv",
)


def crc16(data: bytes) -> int:
    """CRC-16/MODBUS. The low byte is transmitted first."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xA001 if crc & 1 else 0)
    return crc


def _validate(address, channel):
    if type(address) is not int or not 1 <= address <= 247:
        raise ValueError("MS600 从站地址须为 1 至 247 的整数")
    if type(channel) is not int or not 1 <= channel <= 6:
        raise ValueError("MS600 气体通道须为 1 至 6 的整数")


def request(address: int, channel: int) -> bytes:
    """Read exactly the 14 registers for a single gas channel."""
    _validate(address, channel)
    start = 0x05 + (channel - 1) * 0x20
    body = struct.pack(">BBHH", address, 3, start, _REGISTERS)
    return body + struct.pack("<H", crc16(body))


def decode(frame: bytes, address: int, channel: int) -> dict:
    """Decode one complete RTU reply. Never use invalid readings as zero."""
    _validate(address, channel)
    if not isinstance(frame, (bytes, bytearray, memoryview)):
        raise ValueError("MS600 响应须为字节帧")
    frame = bytes(frame)
    if len(frame) not in (5, _DATA.size + 5):
        raise ValueError("MS600 响应帧长度错误")
    if crc16(frame[:-2]) != int.from_bytes(frame[-2:], "little"):
        raise ValueError("MS600 响应 CRC 校验失败")
    if frame[0] != address:
        raise ValueError(f"MS600 响应从站地址不匹配，收到 {frame[0]}")
    if frame[1] == 0x83:
        if len(frame) != 5:
            raise ValueError("MS600 异常帧长度错误")
        raise ValueError(f"MS600 从站异常码 0x{frame[2]:02X}")
    if frame[1] != 3:
        raise ValueError(f"MS600 响应功能码不匹配，收到 0x{frame[1]:02X}")
    if frame[2] != _DATA.size or len(frame) != _DATA.size + 5:
        raise ValueError("MS600 响应数据长度须为 28 字节")

    raw, alarm, label, decimals, unit_code, low, high = _DATA.unpack_from(frame, 3)
    if alarm >= len(_ALARMS):
        raise ValueError(f"MS600 未定义的告警码 0x{alarm:04X}")
    if decimals > 3:
        raise ValueError(f"MS600 小数位无效，收到 {decimals}")
    label = label.rstrip(b"\x00 ").lstrip(b" ")
    if any(c < 0x20 or c > 0x7E for c in label) or (not label and alarm < 4):
        raise ValueError("MS600 气体名称为空或含无效 ASCII 字节")
    name = label.decode("ascii")
    unit = _UNITS[unit_code] if unit_code < len(_UNITS) else f"未知单位 0x{unit_code:04X}"
    valid = alarm < 4 and unit_code < len(_UNITS) and unit_code != 0x0D
    scale = 10 ** decimals
    return dict(channel=channel, name=name, value=raw / scale if valid else None,
                unit=unit, decimals=decimals, alarm=alarm, alarm_text=_ALARMS[alarm],
                low=low / scale if valid else None, high=high / scale if valid else None)
