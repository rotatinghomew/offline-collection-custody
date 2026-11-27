"""把登记判定汇总成按临时标签查询的入藏结论。

收样台只拿到标签上的编号。这个模块把标签、平板记录、到站与入藏、复核
意见放在一起，给出“待核 / 拒绝 / 可入藏 / 冻结流转”和下一步处置。

关键约束：
- 同一标签出现不同人员或不同样区的登记凭据时停止入藏；已入藏的要冻结
  流转并保留原收样信息，直到授权的复核人员给出有依据的归属。
- 复核可以认定某次登记的时间，也可以在同一标签的多条凭据中选定归属；
  不能补发当时没有的离线权限，也不能把“无此项批准”变成批准。
"""
from . import policy

READY = "可入藏"
HOLD = "待核"
REJECT = "拒绝"
FROZEN = "冻结流转"

NEXT_STEP = {
    READY: "可交收样台按标签入藏。",
    HOLD: "暂缓入藏；等待平板补传、重新授时或授权复核。",
    REJECT: "不得入藏；如实样已到站，单独封存并通知值班人员。",
    FROZEN: "已入藏样本冻结流转，保留原收样信息，通知值班人员等待授权复核。",
}


def _credentials(assessments):
    groups = {}
    for assessment in assessments:
        key = (assessment["operator"], assessment["zone"])
        groups.setdefault(key, []).append(assessment["record"])
    return groups


def _conflict(assessments):
    groups = _credentials(assessments)
    if len(groups) <= 1:
        return None
    return {
        "credentials": [
            {"operator": operator, "zone": zone, "records": records}
            for (operator, zone), records in sorted(groups.items())
        ],
        "detail": "同一标签出现不同人员或样区的凭据，暂停入藏",
    }


def _latest_review(reviews, assessments, authorized_reviewers):
    """取最晚的一条复核；只认授权名单内、有依据、指向本标签记录的复核。"""
    records = {assessment["record"] for assessment in assessments}
    valid, rejected = [], []
    for review in reviews:
        problems = []
        if review.get("reviewer") not in authorized_reviewers:
            problems.append("复核人不在授权名单")
        if not review.get("basis"):
            problems.append("缺少依据")
        if review.get("affirm_record") not in records:
            problems.append("没有指向本标签的登记记录")
        if problems:
            rejected.append({**review, "problems": problems})
        else:
            valid.append(review)
    if not valid:
        return None, rejected
    return max(valid, key=lambda item: item["decided_at"]), rejected


def _rank(assessment):
    order = {policy.READY: 0, policy.HOLD: 1, policy.REJECT: 2}
    return (order.get(assessment["verdict"], 3), assessment.get("uploaded") or "")


def resolve_label(label, material, assessments, intake_row, receipt, reviews,
                  authorized_reviewers):
    conflict = _conflict(assessments)
    review, rejected_reviews = _latest_review(reviews, assessments,
                                              authorized_reviewers)
    chosen = None
    detail = "尚未收到这台平板的登记记录"

    if review is not None:
        chosen = next(a for a in assessments if a["record"] == review["affirm_record"])
        detail = f"按 {review['reviewer']} 于 {review['decided_at']} 的复核认定"
        if conflict is not None:
            detail += "；冲突凭据已由复核选定归属"
    elif conflict is not None:
        detail = conflict["detail"]
    elif assessments:
        chosen = min(assessments, key=_rank)
        detail = chosen["reason"]

    if conflict is not None and review is None:
        # 同一标签出现了不同人员或样区的凭据：先停下，等授权复核定归属。
        chosen = None
    verdict = chosen["verdict"] if chosen is not None else policy.HOLD
    delivered = receipt is not None
    if delivered and verdict != policy.READY:
        status = FROZEN
    elif verdict == policy.READY:
        status = READY
    elif verdict == policy.REJECT:
        status = REJECT
    else:
        status = HOLD

    next_step = NEXT_STEP[status]
    if status == HOLD and conflict is not None:
        next_step = "停止入藏；由授权的复核人员在冲突凭据中给出有依据的归属后再处理。"

    return {
        "label": label,
        "material": material,
        "status": status,
        "verdict": verdict,
        "detail": detail,
        "next_step": next_step,
        "conflict": conflict,
        "review": review,
        "rejected_reviews": rejected_reviews,
        "records": [
            {
                "record": item["record"],
                "operator": item["operator"],
                "device": item["device"],
                "zone": item["zone"],
                "shift": item["shift"],
                "signature_ok": item["signature_ok"],
                "verdict": item["verdict"],
                "reason": item["reason"],
                "trusted_range": policy.describe_interval(item["trusted_range"]),
                "time_source": item["time_source"],
                "uploaded": item["uploaded"],
            }
            for item in assessments
        ],
        "chosen": chosen["record"] if chosen is not None else None,
        "intake": intake_row,
        "receipt": receipt,
        "freeze": status == FROZEN,
        "retained_receipt": receipt if status == FROZEN else None,
    }
