"""按演练资料判定离线取样登记的可信程度。

这里的每一条规则都对应用户描述里的现场约束：

- 权限按（人员、平板、样区、班次）在班前批准，权限含起点不含终点；
  记录签下的班次若不属于该人员/设备/样区，就是借用了别人的权限。
- 登记时间只能来自班前授时、从授时点起的单调计数与误差范围；
  重启后启动标识改变，旧锚点失效，没有重新授时的记录没有可信时间。
- 停用（人员或整台设备）自生效时刻起挡住后续登记，但交班前的有效记录
  保留。报失时以站点指定的最后保管时刻为设备记录的可信保管边界，即使
  上传或标记发生在更晚的时间。
- 站点只按有把握的时间范围认可登记：范围完全越界就拒绝，跨过边界则留置
  候核，待站点认可的独立签到/交接证据把时间范围收到边界一侧后再处理；
  两条证据互相排他或与授时推算不相容时仍留置。
- 复核可以认定某次登记的时间，也可以在同一标签的多条凭据中选定归属；
  但不能补发当时没有的离线权限。
"""
from .timebase import Interval, TimebaseError, format_time, parse_time, record_interval

READY = "可入藏"
HOLD = "留置候核"
REJECT = "拒绝"

TRUSTED = "可信"
UNTIMED = "无时间依据"
DISPUTED = "证明冲突"

AUTHORIZED = "批准范围内"
NOT_APPROVED = "无有效批准"
OUTSIDE_AUTHORITY = "完全越出批准时段"
CROSSING_AUTHORITY = "跨越批准边界"

IN_CUSTODY = "保管内"
AFTER_STOP = "停用后登记"
CROSSING_CUSTODY = "跨越保管边界"


def shift_for(shift_name, shifts):
    for shift in shifts:
        if shift["shift"] == shift_name:
            return shift
    return None


def _intersect(left, right):
    lo, hi = max(left.lo, right.lo), min(left.hi, right.hi)
    return None if lo > hi else Interval(lo, hi)


def _union(windows):
    """合并有交叠或相接的窗口；调用前已确认两两不排他。"""
    ordered = sorted(windows, key=lambda window: window.lo)
    merged = [ordered[0]]
    for window in ordered[1:]:
        if window.lo <= merged[-1].hi:
            merged[-1] = Interval(merged[-1].lo, max(merged[-1].hi, window.hi))
        else:
            merged.append(window)
    return merged


def _evidence_windows(record_name, interval, independent):
    """本记录的独立证据窗口。

    每条证据是该次登记发生过的时段。同一条登记出现两个互不相交的时段时，
    两条证明彼此排斥，无论授时范围落在哪一侧都要留置。
    """
    items = []
    for item in independent:
        if item["record"] != record_name:
            continue
        window = Interval(parse_time(item["from_time"]), parse_time(item["to_time"]))
        items.append({"evidence": item, "window": window,
                      "touches": interval is not None and window.overlaps(interval)})
    if interval is None:
        return {"items": items, "windows": [], "conflict": False}
    windows = [entry["window"] for entry in items]
    conflict = False
    for index, left in enumerate(windows):
        for right in windows[index + 1:]:
            if _intersect(left, right) is None:
                conflict = True
    touching = [entry["window"] for entry in items if entry["touches"]]
    merged = [] if conflict else (_union(touching) if touching else [])
    return {"items": items, "windows": merged, "conflict": conflict}


def _authority(record, shifts, interval):
    """记录时间范围与班前批准的关系。"""
    shift = shift_for(record["shift"], shifts)
    if shift is None:
        return {"status": NOT_APPROVED, "detail": "没有这项班次批准", "shift": None}
    mismatches = []
    if shift["operator"] != record["operator"]:
        mismatches.append("人员与班次批准不符")
    if shift["device"] != record["device"]:
        mismatches.append("设备与班次批准不符")
    if shift["zone"] != record["zone"]:
        mismatches.append("样区与班次批准不符")
    if mismatches:
        return {"status": NOT_APPROVED,
                "detail": "签名字段与班次批准不符（" + "；".join(mismatches) + "）",
                "shift": shift}
    start, end = parse_time(shift["start"]), parse_time(shift["end"])
    if interval is None:
        return {"status": UNTIMED, "detail": "没有可信时间，无法证明落在批准时段内",
                "shift": shift}
    if interval.hi < start or interval.lo >= end:
        return {"status": OUTSIDE_AUTHORITY,
                "detail": "整段登记时间都在批准时段之外", "shift": shift}
    if interval.lo < start or interval.hi >= end:
        return {"status": CROSSING_AUTHORITY,
                "detail": "登记时间的可信范围跨过班次起止点", "shift": shift}
    return {"status": AUTHORIZED, "detail": "人员、设备、样区与班次一致", "shift": shift}


def _custody_events_for(record, shifts, custody):
    """与这条登记相关的停用/恢复事件。

    设备停用独立于班次；人员停用只影响本人，交班停用只在对应班次内生效，
    其它班次的批准不会被更早的停用记录牵连。
    """
    shift = shift_for(record["shift"], shifts)
    device_stops, device_returns = [], []
    operator_stops, operator_returns = [], []
    shift_start = parse_time(shift["start"]) if shift else None
    shift_end = parse_time(shift["end"]) if shift else None
    for event in custody:
        effective = parse_time(event["effective"])
        kind = event["kind"]
        if event["target_type"] == "device" and event["target"] == record["device"]:
            if kind in ("lost", "recalled", "retired", "disabled"):
                device_stops.append((effective, event))
            elif kind in ("returned", "reissued"):
                device_returns.append(effective)
        elif event["target_type"] == "operator" and event["target"] == record["operator"]:
            if kind in ("disabled", "retired"):
                operator_stops.append((effective, event))
            elif kind == "shift-end":
                # 日常交班：交接前的记录保持有效，边界只约束本次班次。
                if shift is not None and shift_start <= effective <= shift_end:
                    operator_stops.append((effective, event))
            elif kind in ("returned", "reissued"):
                operator_returns.append(effective)
    return device_stops, device_returns, operator_stops, operator_returns


def _custody(stops, returns, interval):
    """停用边界与记录时间范围的关系。"""
    if interval is None:
        return {"status": UNTIMED, "boundary": None,
                "detail": "没有可信时间，无法判断是否越过停用边界"}
    events = ([(time, "stop") for time, _ in stops]
              + [(time, "return") for time in returns])
    events.sort()
    boundary = None
    crossing = None
    for time, kind in events:
        if time <= interval.lo:
            boundary = time if kind == "stop" else None
        elif time <= interval.hi:
            if kind == "stop":
                crossing = time
    if crossing is not None:
        return {"status": CROSSING_CUSTODY, "boundary": crossing,
                "detail": "登记时间的可信范围跨过停用生效时刻"}
    if boundary is not None:
        return {"status": AFTER_STOP, "boundary": boundary,
                "detail": "登记时间完全在停用生效之后"}
    return {"status": IN_CUSTODY, "boundary": None, "detail": "登记时间在保管边界之内"}


def _geometry(record, context, interval):
    """在给定的可信时间范围上求权限与保管关系。"""
    authority = _authority(record, context["shifts"], interval)
    device_stops, device_returns, operator_stops, operator_returns = _custody_events_for(
        record, context["shifts"], context["custody"])
    device_custody = _custody(device_stops, device_returns, interval)
    operator_custody = _custody(operator_stops, operator_returns, interval)
    crossed = (
        authority["status"] == CROSSING_AUTHORITY
        or device_custody["status"] == CROSSING_CUSTODY
        or operator_custody["status"] == CROSSING_CUSTODY)
    return {
        "authority": authority,
        "device_custody": device_custody,
        "operator_custody": operator_custody,
        "crossed": crossed,
    }


def _base_interval(record, context):
    """优先采用复核认定的时间；否则从授时锚点与计数推算。"""
    if record.get("review_time"):
        return (Interval(parse_time(record["review_time"][0]),
                         parse_time(record["review_time"][1])),
                "复核认定", None)
    anchor_name = record.get("anchor")
    if anchor_name is None:
        return None, "无", "登记未绑定授时锚点（重启后尚未重新授时）"
    valid = context.get("valid_anchors")
    if valid is not None and anchor_name not in valid:
        return None, "锚点签名不成立", "授时记录未通过站点签名校验"
    try:
        interval = record_interval(record, context["anchors"])
    except TimebaseError as error:
        return None, "锚点失效", str(error)
    if interval is None:
        return None, "无", "登记没有可信时间"
    return interval, "授时锚点", None


def assess_record(record, context):
    """对一条离线登记给出时间、权限、保管三方面的判定和处置。"""
    result = {
        "record": record.get("record"),
        "label": record.get("label"),
        "operator": record["operator"],
        "device": record["device"],
        "zone": record["zone"],
        "shift": record["shift"],
        "boot": record.get("boot"),
        "anchor": record.get("anchor"),
        "tick": record.get("tick"),
        "uploaded": record.get("uploaded"),
        "signature_ok": record.get("signature_ok"),
        "reviewed_time": record.get("review_time"),
    }

    interval, source, time_reason = _base_interval(record, context)
    time_status = TRUSTED if interval is not None else UNTIMED

    authority = _authority(record, context["shifts"], interval)
    geometry = _geometry(record, context, interval)
    authority = geometry["authority"]
    evidence = _evidence_windows(record.get("record"), interval,
                                 context.get("independent", []))

    resolved_by = None
    if interval is not None and evidence["conflict"]:
        # 同一登记的独立证据彼此排他，先留置；即使授时范围本来就在一侧。
        time_status, interval = DISPUTED, None
    elif interval is not None and geometry["crossed"]:
        # 跨过权限或保管边界：按站点认可的独立证据把范围收到一侧。
        if evidence["windows"]:
            merged = evidence["windows"][0]
            narrowed = _intersect(interval, merged)
            if narrowed is None:
                time_status, interval = DISPUTED, None
            else:
                narrowed_geometry = _geometry(record, context, narrowed)
                if not narrowed_geometry["crossed"]:
                    resolved_by = evidence["items"]
                    source = source + "（独立证据收窄）"
                else:
                    source = source + "（独立证据仍跨边界）"
                interval = narrowed
                geometry = narrowed_geometry
        # 没有证据或证据收窄后仍跨边界，保持留置。

    result.update({
        "interval": interval,
        "time_source": source,
        "time_status": time_status,
        "authority": geometry["authority"],
        "device_custody": geometry["device_custody"],
        "operator_custody": geometry["operator_custody"],
        "evidence": evidence,
        "resolved_by": resolved_by,
    })
    if time_reason is not None:
        result["time_reason"] = time_reason
    result["verdict"], result["reason"] = _verdict(record, result)
    result["trusted_range"] = _trusted_range(result)
    result["recognized"] = result["verdict"] == READY
    return result


def _verdict(record, result):
    authority = result["authority"]
    if record.get("signature_ok") is False:
        return REJECT, "设备签名不成立"
    if authority["status"] == NOT_APPROVED:
        return REJECT, authority["detail"]
    if authority["status"] == OUTSIDE_AUTHORITY:
        return REJECT, authority["detail"]
    if result["time_status"] == UNTIMED:
        return HOLD, result.get("time_reason", "无时间依据")
    if result["time_status"] == DISPUTED:
        if result["evidence"]["conflict"]:
            return HOLD, "同一条登记的两条独立证据互相排他，仍留置"
        return HOLD, "独立证据与授时推算不相容，仍留置"
    if result["device_custody"]["status"] == AFTER_STOP:
        return REJECT, result["device_custody"]["detail"]
    if result["operator_custody"]["status"] == AFTER_STOP:
        return REJECT, result["operator_custody"]["detail"]
    if authority["status"] == CROSSING_AUTHORITY:
        return HOLD, authority["detail"]
    if (result["device_custody"]["status"] == CROSSING_CUSTODY
            or result["operator_custody"]["status"] == CROSSING_CUSTODY):
        return HOLD, "登记时间的可信范围跨过停用边界"
    return READY, "时间、权限与保管均可核对"


def _trusted_range(result):
    """站点最多能按有把握的时间范围认可这段登记；无法认可时为 None。"""
    interval = result["interval"]
    if interval is None or result["time_status"] in (UNTIMED, DISPUTED):
        return None
    lo, hi = interval.lo, interval.hi
    shift = result["authority"].get("shift")
    if shift is not None:
        lo = max(lo, parse_time(shift["start"]))
        hi = min(hi, parse_time(shift["end"]))
    for custody in (result["device_custody"], result["operator_custody"]):
        boundary = custody.get("boundary")
        if boundary is not None and custody["status"] != CROSSING_CUSTODY:
            hi = min(hi, boundary)
    if lo > hi:
        return None
    return Interval(lo, hi)


def describe_interval(interval):
    if interval is None:
        return "无"
    return f"{format_time(interval.lo)} 至 {format_time(interval.hi)}"
