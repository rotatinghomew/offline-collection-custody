"""平板侧：离线登记、临时标签、重启与重新授时、交班停用。

平板不联网，也不信任自己的墙上时钟。可信时间来自站点签发、与本次启动
标识绑定的授时锚点，加上从锚点起单调递增的秒计数。重启会更换启动标识，
旧锚点失效，必须重新授时后才能恢复可信时间。

平板按预置的班次批准行事：当前使用者只能登记自己那一班；换班后新人员
使用自己已预置且仍在时段内的批准，不能借用上一位的权限。
"""
from datetime import timedelta

from .timebase import Interval, format_time, parse_time


class FieldError(ValueError):
    """平板拒绝这次登记。"""


class TemporaryLabel:
    """现场打印的纸面标签：只带稳定编号与必要的绑定提示。"""

    def __init__(self, label, material, operator, device, shift, printed_at, signature):
        self.label = label
        self.material = material
        self.operator = operator
        self.device = device
        self.shift = shift
        self.printed_at = printed_at
        self.signature = signature

    def text(self):
        return (
            f"临时取样标签 {self.label}\n"
            f"物料：{self.material}\n"
            f"取样人：{self.operator}  平板：{self.device}  班次：{self.shift}\n"
            f"打印（平板时钟，仅供现场核对）：{self.printed_at}\n"
            f"凭据指纹：{self.signature[:16]}\n"
        )

    def as_dict(self):
        return {
            "label": self.label, "material": self.material,
            "operator": self.operator, "device": self.device,
            "shift": self.shift, "printed_at": self.printed_at,
            "signature_fingerprint": self.signature[:16],
        }


class FieldTablet:
    def __init__(self, device, signer, grants, boot="A1", book=None):
        self.device = device
        self.signer = signer
        self.grants = [dict(grant) for grant in grants]
        for grant in self.grants:
            if grant["device"] != device:
                raise FieldError("预置批准不属于这台平板")
        self.boot = boot
        self.tick = 0
        self.anchor = None
        self.records = []
        self.labels = []
        self.signatures = {}
        self.known_stops = []
        self.wall_clock = None
        self.book = book if book is not None else {}
        self._next_record = {}

    # ---- 启动与授时 ----
    def install_anchor(self, anchor):
        if anchor["device"] != self.device:
            raise FieldError("授时记录不属于这台平板")
        if anchor["boot"] != self.boot:
            raise FieldError("授时记录属于另一次启动，重启后必须重新授时")
        self.anchor = dict(anchor)

    def reboot(self, boot, tick=0):
        if boot == self.boot:
            raise FieldError("重启必须更换启动标识")
        self.boot = boot
        self.tick = int(tick)
        self.anchor = None
        return {"device": self.device, "boot": self.boot, "re-timed": False}

    def advance(self, seconds):
        if seconds < 0:
            raise FieldError("单调计数不能回退")
        self.tick += int(seconds)
        return self.tick

    def set_wall_clock(self, value):
        """普通时间可以改，但不参与任何可信时间推断。"""
        self.wall_clock = format_time(parse_time(value))
        return self.wall_clock

    def nominal_time(self):
        if self.anchor is None:
            return None
        base = parse_time(self.anchor["utc"])
        return base + timedelta(seconds=self.tick - int(self.anchor["tick"]))

    def trusted_interval(self):
        if self.anchor is None:
            return None
        base = parse_time(self.anchor["utc"])
        nominal = base + timedelta(seconds=self.tick - int(self.anchor["tick"]))
        error = timedelta(seconds=int(self.anchor["uncertainty_seconds"]))
        return Interval(nominal - error, nominal + error)

    # ---- 权限与停用 ----
    def active_grant(self, operator, shift):
        for grant in self.grants:
            if grant["shift"] != shift:
                continue
            if grant["operator"] != operator:
                raise FieldError("不能用别人的班次权限登记")
            if grant["device"] != self.device:
                raise FieldError("班次批准不属于这台平板")
            now = self.nominal_time()
            if now is None:
                raise FieldError("重启后尚未重新授时，不能登记")
            start, end = parse_time(grant["start"]), parse_time(grant["end"])
            if not (start <= now < end):
                raise FieldError("当前时间不在该班次批准时段内")
            return grant
        raise FieldError("没有这位人员在本班次的离线批准")

    def apply_custody(self, events):
        """只接收站点已告知的停用；未同步的停用现场无法预知。"""
        for event in events:
            if event["target"] == self.device or event["target"] in {
                    grant["operator"] for grant in self.grants}:
                self.known_stops.append(event)

    def _stop_at(self, operator):
        moment = self.nominal_time()
        for event in self.known_stops:
            if event["kind"] not in ("shift-end", "disabled", "retired", "lost",
                                     "recalled"):
                continue
            if event["target"] not in (self.device, operator):
                continue
            if moment is not None and moment >= parse_time(event["effective"]):
                return event
        return None

    # ---- 登记与标签 ----
    def take_sample(self, label, material, operator, shift, untimed=False):
        if untimed:
            grant = next((g for g in self.grants
                          if g["shift"] == shift and g["operator"] == operator), None)
            if grant is None:
                raise FieldError("没有这位人员在本班次的离线批准")
        else:
            grant = self.active_grant(operator, shift)
        stopped = self._stop_at(operator)
        if stopped is not None:
            raise FieldError(f"站点已告知停用：{stopped['kind']}，不接受后续登记")
        if self.anchor is None and not untimed:
            raise FieldError("没有可用授时锚点，需重新授时；如确需登记请标注无时间依据")
        record_id = self._new_record_id()
        record = {
            "record": record_id,
            "label": label,
            "operator": operator,
            "device": self.device,
            "zone": grant["zone"],
            "shift": shift,
            "boot": self.boot,
            "anchor": None if untimed or self.anchor is None else self.anchor["anchor"],
            "tick": self.tick,
        }
        signature = self.signer.sign(record)
        self.signatures[record_id] = signature
        self.book[record_id] = signature
        self.records.append(record)
        printed_at = self.wall_clock or (
            format_time(self.nominal_time()) if self.nominal_time() else "未授时")
        temporary = TemporaryLabel(label, material, operator, self.device, shift,
                                    printed_at, signature)
        self.labels.append(temporary)
        return {"record": record, "label": temporary}

    def _new_record_id(self):
        index = self._next_record.get(self.boot, 0) + 1
        self._next_record[self.boot] = index
        return f"EV-{self.device}-{self.boot}-{index}"

    # ---- 补传 ----
    def export(self):
        """平板攒下的记录与签名；上传时间由站点在收件时附记，不由平板自报。"""
        records = [dict(record) for record in self.records]
        return {
            "device": self.device,
            "records": records,
            "signatures": {record["record"]: self.signatures[record["record"]]
                           for record in records},
            "anchor": self.anchor,
        }
