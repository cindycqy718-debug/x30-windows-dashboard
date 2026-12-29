"""Validated display readings. The motion paths never consume substituted data."""
import math

LEGS = (("fl", "LeftFront"), ("fr", "RightFront"), ("hl", "LeftBack"), ("hr", "RightBack"))
AXES = (("hipx", "Sway"), ("hipy", "Hip"), ("knee", "Knee"))
MOTOR_KEYS = {leg+"_"+axis: prefix+suffix for leg, prefix in LEGS for axis, suffix in AXES}


def number(v):
    if type(v) not in (int, float, str):
        return None
    try:
        v = float(v)
        return v if math.isfinite(v) else None
    except (ValueError, OverflowError):
        return None


def fresh(ros, key):
    entry = ros.get(key, {})
    return (entry.get("data") or {}) if entry.get("online") else {}


def event_warning(ros, *, manual=False):
    # The motion receiver and Livox driver can share /error_state on older
    # firmware. SensorHub verifies the source of each event stream separately.
    sources = (("errors", "运动"),)
    if not manual:
        sources += (("lidar_errors", "雷达"),)
    for key, name in sources:
        channel = ros.get(key, {})
        if channel.get("connected") is False or not channel:
            return f"{name}事件通道未连接"
        history = channel.get("last_event", {}).get("value")
        value = fresh(ros, key).get("value", history)
        if value:
            return f"{name}事件 0x{value:08X} 待核实"
    return ""


def valid_temperatures(v):
    if not isinstance(v, (tuple, list)) or len(v) != 12:
        return False
    return all(number(x) is not None for x in v) and any(float(x) for x in v)


def nav_errors(nav):
    """A non-zero map scale/origin does not validate a blank robot payload."""
    reasons = {}
    for key in ("state", "battery", "motors"):
        raw = nav.get(key, {}).get("items", {})
        if not raw:
            reasons[key] = "等待应答"
        elif key == "state":
            fields = ("CurRuntime", "SumRuntime", "CurOdom", "SumOdom", "Electricity")
            if not any(number(raw.get(f)) for f in fields):
                reasons[key] = "未收到有效本体数据"
            elif any(number(raw.get(f)) is None for f in ("MotionState","Speed","Electricity","ControlMode")):
                reasons[key] = "缺少本体字段"
        elif key == "battery" and not (number(raw.get("Voltage")) or 0) > 0:
            reasons[key] = "电池电压无效"
        elif key == "motors" and not valid_temperatures([raw.get(f) for f in MOTOR_KEYS.values()]):
            reasons[key] = "电机温度全零或缺失"
    return reasons


def overview(nav, ros):
    invalid = nav_errors(nav)
    def tcp(key):
        return {} if key in invalid else nav[key]["items"]
    state, battery, motors = tcp("state"), tcp("battery"), tcp("motors")
    pack = fresh(ros, "battery_state")
    odom = fresh(ros, "odom")
    data = {}
    sources = {}
    def pick(name, *choices, minimum=-math.inf, maximum=math.inf):
        data[name] = None
        for source, sample in choices:
            val = number(sample)
            if val is not None and minimum <= val <= maximum:
                data[name], sources[name] = val, source
                break
    def topic(key, field="value"):
        return (ros.get(key, {}).get("topic",key), fresh(ros, key).get(field))
    pick("battery", topic("battery"), topic("battery_state","level"),
         ("TCP 2001", battery.get("BatteryLevel")), ("TCP 1002", state.get("Electricity")),
         minimum=0, maximum=100)
    pick("voltage", topic("battery_state","voltage"), ("TCP 2001",battery.get("Voltage")), minimum=.1)
    pick("cycles", topic("battery_state","cycles"), ("TCP 2001",battery.get("Cycles")), minimum=0)
    temperatures = pack.get("temperatures") or []
    pick("battery_temp", ("/battery_state",max(temperatures,default=None)),
         ("TCP 2001",battery.get("BatteryTemperature")))
    pick("pose",topic("state"),("TCP 1002",state.get("MotionState")))
    pick("mode",topic("mode"),("TCP 1002",state.get("ControlMode")))
    pick("runtime",topic("run_time"),("TCP 1002",state.get("CurRuntime")),minimum=0)
    for key,name in (("mileage","CurOdom"),("mileage_total","SumOdom")):
        src, val = topic(key)
        pick(key, (src, val/100000 if number(val) is not None else None),
             ("TCP 1002",state.get(name)),minimum=0)
    # Odometry.twist is reported in child_frame_id. Never substitute a
    # joystick setpoint or a map-frame X component for forward speed.
    vel = odom.get("linear")
    vx = vel[0] if vel and odom.get("child_frame") == "base_link" else None
    pick("forward", ("/leg_odom · base_link", vx), ("TCP 1002", state.get("Speed")))
    temps = topic("motor_temp")[1]
    if valid_temperatures(temps):
        by_name = {k:float(v) for k,v in zip(MOTOR_KEYS,temps)}
        sources["motors"] = "/motor_temperature"
    elif motors:
        by_name = {key:float(motors[col]) for key,col in MOTOR_KEYS.items()}
        sources["motors"] = "TCP 1008"
    else:
        by_name = {}
    data["motors"] = by_name
    data["max_temp"] = max(by_name.values(), default=None)
    data["hottest"] = max(by_name, key=by_name.get, default=None)
    data["sources"] = sources
    data["invalid"] = invalid
    data["location"] = number(nav.get("state",{}).get("items",{}).get("Location"))
    return data
