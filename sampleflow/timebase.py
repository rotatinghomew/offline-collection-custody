"""由站点授时和启动后的单调计数推出登记时间的可信范围。

平板从不相信自己的墙上时钟：一轮登记的可信时间只来自
站点签发的授时锚点、从锚点起算的秒计数，以及该锚点的误差范围。
重启后启动标识改变，旧锚点不能再用到新计数上，需要重新授时。
"""
from datetime import datetime, timedelta, timezone


class TimebaseError(ValueError):
    """锚点与设备/启动标识对不上，或记录没有可用时间依据。"""


def parse_time(value):
    if not isinstance(value, str):
        raise ValueError("时间必须是 ISO 8601 字符串")
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError("时间必须带时区")
    return moment.astimezone(timezone.utc)


def format_time(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Interval:
    """闭区间，端点都是秒级 UTC 时间。"""

    def __init__(self, lo, hi):
        self.lo = lo
        self.hi = hi
        if lo > hi:
            raise ValueError(f"区间下界晚于上界：{format_time(lo)} > {format_time(hi)}")

    def overlaps(self, other):
        return self.lo <= other.hi and other.lo <= self.hi

    def contains(self, moment):
        return self.lo <= moment <= self.hi

    def __eq__(self, other):
        return isinstance(other, Interval) and (self.lo, self.hi) == (other.lo, other.hi)

    def __hash__(self):
        return hash((self.lo, self.hi))

    def __repr__(self):
        return f"Interval({format_time(self.lo)}, {format_time(self.hi)})"


class Anchor:
    """一条站点签发的授时记录。"""

    def __init__(self, record):
        self.record = record
        self.name = record["anchor"]
        self.device = record["device"]
        self.boot = record["boot"]
        self.utc = parse_time(record["utc"])
        self.tick = int(record["tick"])
        self.uncertainty = int(record["uncertainty_seconds"])
        if self.uncertainty < 0:
            raise TimebaseError(f"锚点 {self.name} 的误差不能为负")

    def usable_by(self, device, boot):
        return self.device == device and self.boot == boot

    def interval_at(self, tick):
        """计数 tick 对应的站点可信时间范围。

        误差范围是相对标称时刻的最大偏差，计数本身的含义是同一次启动内
        单调递增的秒数，因此标称时刻 = 锚点时刻 + (tick - 锚点计数) 秒。
        """
        elapsed = int(tick) - self.tick
        nominal = self.utc + timedelta(seconds=elapsed)
        return Interval(nominal - timedelta(seconds=self.uncertainty),
                        nominal + timedelta(seconds=self.uncertainty))


def anchor_index(anchors):
    return {anchor["anchor"]: Anchor(anchor) for anchor in anchors}


def record_interval(record, anchors):
    """按记录自带的锚点求时间范围；没有锚点就没有可信时间。"""
    if record.get("anchor") is None:
        return None
    anchor = anchors.get(record["anchor"])
    if anchor is None:
        raise TimebaseError(f"记录 {record.get('record')} 引用了未知锚点 {record['anchor']}")
    if not anchor.usable_by(record["device"], record["boot"]):
        raise TimebaseError(
            f"记录 {record.get('record')} 的锚点 {anchor.name} 不属于设备 "
            f"{record['device']} 的启动 {record['boot']}")
    return anchor.interval_at(record["tick"])


def latest_anchor(device, boot, anchors):
    """同一次启动内最晚的锚点；重启后必须重新授时，故只在同一启动内寻找。"""
    candidates = [a for a in anchors.values() if a.usable_by(device, boot)]
    if not candidates:
        return None
    return max(candidates, key=lambda a: (a.utc, a.tick))
