"""MS600-W-6, RTU 8N1, one request at a time. No serial port opens on import."""
import sys
import struct
from pathlib import Path

vendor = Path(__file__).resolve().parent / "tools" / "pyserial"
if vendor.is_dir():
    sys.path.insert(0, str(vendor))
import serial
from ms600_rtu import request, decode


def poll6(device, address, baud, cancel):
    """Do not continue after a late, invalid or unidentifiable response."""
    if baud not in (1200,2400,4800,9600,19200,38400,57600,115200):
        raise ValueError("不支持的波特率")
    frames = []
    for channel in range(1,7):
        if cancel.wait(max(.045,40/baud)):
            raise InterruptedError("气体采集已结束")
        if device.in_waiting:
            raise ValueError("串口已有输入，可能有其他主机或回包迟到，已停止读取")
        cmd = request(address, channel)
        if device.write(cmd) != len(cmd):
            raise OSError("串口请求未完整写入")
        device.flush()
        prefix = device.read(3)
        if len(prefix) != 3:
            raise ValueError("第 %d 通道未收到完整报头，请核对串口、波特率与从站地址" % channel)
        if prefix[0] != address or (prefix[1] != 0x83 and prefix[1:] != b'\x03\x1c'):
            raise ValueError("响应与 MS600 V2.7 不匹配，已停止读取")
        frame = prefix + device.read(2 if prefix[1]==0x83 else 30)
        decode(frame, address, channel)
        frames.append(frame)
    return frames


def unpack_round(packet):
    if len(packet)!=207 or packet[:4]!=b'MS6R':
        raise ValueError("MS600 数据包格式错误")
    address, seq = struct.unpack_from('!BI', packet, 4)
    channels = [decode(packet[9+i*33:42+i*33], address, i+1) for i in range(6)]
    names = [x["name"].upper() for x in channels if x["alarm"] < 4]
    if not seq or len(set(names)) != len(names):
        raise ValueError("通道名称重复或轮次无效，请核对串口回包和六路配置")
    return dict(address=address, seq=seq, channels=channels)
