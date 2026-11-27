"""站点侧：班前批准、授时、停用上报、补传收件、收样与复核。

站点只在有网络时工作；平板进山后离线。站点保存两类时间：设备签名的
登记记录本身（登记时刻由锚点推算），以及站点收件附记 uploaded。停用
事件的 learned_at 是站点获知时间，effective 是站点认定的生效时刻。
"""
import json
from pathlib import Path

from . import intake, ledger, policy
from .signing import SignatureError, Verifier
from .timebase import anchor_index, format_time, parse_time

STOP_KINDS = ("shift-end", "disabled", "retired", "lost", "recalled")
RETURN_KINDS = ("returned", "reissued")


class StationError(ValueError):
    """站点拒绝了这次操作。"""


class Station:
    def __init__(self, fixtures_dir, evidence_dir, work_dir, verifier=None,
                 station_signer=None):
        self.fixtures_dir = Path(fixtures_dir)
        self.evidence_dir = Path(evidence_dir)
        self.work_dir = Path(work_dir)
        self.signatures = ledger.load_signature_table(self.evidence_dir)
        self.verifier = verifier or Verifier(self.evidence_dir)
        self.station_signer = station_signer
        fixtures = ledger.load_fixtures(self.fixtures_dir)
        self.field_labels = {row["label"]: row["material"] for row in fixtures["field_labels"]}
        self.authorized_reviewers = {
            row["reviewer"] for row in fixtures["reviewers"] if row["authorized"]}
        self.shifts = list(fixtures["shifts"])
        self.anchors = list(fixtures["clock_anchors"])
        self.custody = list(fixtures["custody"])
        self.independent = list(fixtures["independent_evidence"])
        self.collection = list(fixtures["collection"])
        self.intake_rows = {row["label"]: dict(row) for row in fixtures["intake"]}

        self.uploads = {}
        self.arrivals = []
        self.receipts = [
            {
                "label": row["label"],
                "record": self._record_for_label(row["label"]),
                "received": row["received"],
                "station_operator": row["station_operator"],
                "original": {"arrived": row["arrived"],
                             "material": self.field_labels.get(row["label"])},
                "from_fixture": True,
            }
            for row in fixtures["intake"] if row.get("received")
        ]
        self.reviews = {}
        self.rejected_uploads = []
        self.audit = []
        self._load_state()

    # ---- 跨进程保存 ----
    @property
    def state_path(self):
        return self.work_dir / "station.json"

    def _load_state(self):
        if not self.state_path.is_file():
            return
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.uploads = state.get("uploads", {})
        self.arrivals = state.get("arrivals", [])
        if state.get("receipts"):
            self.receipts = state["receipts"]
        self.reviews = state.get("reviews", {})
        self.rejected_uploads = state.get("rejected_uploads", [])
        self.audit = state.get("audit", [])
        # 站点在演练中新增的批准、授时、停用与标签，跨进程保留。
        self.shifts = state.get("shifts", self.shifts)
        self.anchors = state.get("anchors", self.anchors)
        self.custody = state.get("custody", self.custody)
        self.field_labels = state.get("field_labels", self.field_labels)
        self.signatures.update(state.get("signatures", {}))
        self.intake_rows.update(state.get("intake_rows", {}))

    def save(self):
        self.work_dir.mkdir(parents=True, exist_ok=True)
        state = {
            "uploads": self.uploads,
            "arrivals": self.arrivals,
            "receipts": self.receipts,
            "reviews": self.reviews,
            "rejected_uploads": self.rejected_uploads,
            "audit": self.audit,
            "shifts": self.shifts,
            "anchors": self.anchors,
            "custody": self.custody,
            "field_labels": self.field_labels,
            "signatures": self.signatures,
            "intake_rows": self.intake_rows,
        }
        self.state_path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8")

    def _note(self, action, detail):
        self.audit.append({"action": action, **detail})

    def _record_for_label(self, label):
        for record in self.collection:
            if record["label"] == label:
                return record["record"]
        return None

    def register_label(self, label, material):
        """登记这次演练新发出的纸面临时标签。"""
        if not label or not material:
            raise StationError("标签编号与物料不能为空")
        if label in self.field_labels:
            raise StationError(f"标签 {label} 已登记")
        self.field_labels[label] = material
        self._note("register_label", {"label": label, "material": material})
        return {"label": label, "material": material}

    # ---- 班前批准与授时 ----
    def approve_shift(self, operator, device, zone, shift, start, end):
        start_t, end_t = parse_time(start), parse_time(end)
        if start_t >= end_t:
            raise StationError("班次起点必须早于终点")
        for existing in self.shifts:
            if existing["shift"] == shift:
                raise StationError(f"班次 {shift} 已存在")
            same_scope = (existing["operator"] == operator
                          and existing["device"] == device
                          and existing["zone"] == zone)
            overlaps = (parse_time(existing["start"]) < end_t
                        and start_t < parse_time(existing["end"]))
            if same_scope and overlaps:
                raise StationError("同一人员、设备、样区已有重叠班次")
        row = {"shift": shift, "operator": operator, "device": device, "zone": zone,
               "start": format_time(start_t), "end": format_time(end_t)}
        self.shifts.append(row)
        self._note("approve_shift", row)
        return row

    def issue_anchor(self, device, boot, utc, tick, uncertainty_seconds):
        anchor = {
            "anchor": f"CLK-{device}-{len(self.anchors) + 1}",
            "device": device,
            "boot": boot,
            "utc": format_time(parse_time(utc)),
            "tick": int(tick),
            "uncertainty_seconds": int(uncertainty_seconds),
            "signature_key": "station",
        }
        self.anchors.append(anchor)
        if self.station_signer is not None:
            self.signatures[anchor["anchor"]] = self.station_signer.sign(anchor)
        self._note("issue_anchor", anchor)
        return anchor

    def record_custody(self, target, target_type, kind, effective, learned_at):
        if target_type not in ("operator", "device"):
            raise StationError("停用对象只能是人员或设备")
        if kind not in STOP_KINDS + RETURN_KINDS:
            raise StationError("未知的停用/恢复类型")
        event = {
            "event": f"CS-{target}-{len(self.custody) + 1}",
            "target": target,
            "target_type": target_type,
            "kind": kind,
            "effective": format_time(parse_time(effective)),
            "learned_at": format_time(parse_time(learned_at)),
        }
        # 同一对象的同一生效时刻只记一次，重复上报不改变保管边界。
        for existing in self.custody:
            if (existing["target"] == target
                    and existing["target_type"] == target_type
                    and existing["kind"] == kind
                    and existing["effective"] == event["effective"]):
                return existing
        self.custody.append(event)
        self._note("record_custody", event)
        return event

    def mark_lost(self, device, last_in_custody, learned_at):
        """报失时指定最后确认仍在保管中的时刻，作为设备保管边界。"""
        return self.record_custody(device, "device", "lost", last_in_custody, learned_at)

    # ---- 补传 ----
    def receive_record(self, record, signature=None, received_at=None):
        """收一份平板登记；签名不成立的不进入判定，只留痕。

        签名随补传一起带来（平板导出的 signatures），站点按记录的设备公钥
        验签后留存。重复上传同一记录只保留第一份，不改变已收件。
        """
        record_id = record.get("record")
        if signature is None:
            signature = self.signatures.get(record_id)
        try:
            self.verifier.verify(record["device"], ledger.signed_record_body(record),
                                 signature)
        except (KeyError, SignatureError) as error:
            self.rejected_uploads.append({"record": record_id, "why": str(error)})
            self._note("reject_upload", {"record": record_id, "why": str(error)})
            raise StationError(f"拒收 {record_id}：{error}") from error
        self.signatures[record_id] = signature
        if record_id in self.uploads:
            return {"created": False, "record": self.uploads[record_id]}
        copy = dict(record)
        # 收件附记由站点在收件时写入，不用设备自报的上传时间。
        if received_at is not None:
            copy["uploaded"] = format_time(parse_time(received_at))
        copy["signature_ok"] = True
        self.uploads[record_id] = copy
        self._note("receive_record", {"record": record_id, "uploaded": record.get("uploaded")})
        return {"created": True, "record": copy}

    def ingest_uploads(self, documents, signatures=None, received_at=None):
        """接受平板导出的记录批次（可带上随附签名）。"""
        accepted, rejected = [], []
        signatures = signatures or {}
        for record in documents:
            try:
                outcome = self.receive_record(
                    record, signatures.get(record.get("record")), received_at)
                accepted.append({"record": outcome["record"]["record"],
                                 "created": outcome["created"]})
            except (StationError, KeyError) as error:
                rejected.append({"record": record.get("record"), "why": str(error)})
        return {"accepted": accepted, "rejected": rejected}

    def ingest_export(self, export, received_at=None):
        return self.ingest_uploads(export.get("records", []), export.get("signatures"),
                                   received_at)

    # ---- 判定 ----
    def _valid_reviews(self, label):
        records = {row["record"] for row in self.records_for_label(label)}
        valid = []
        for review in self.reviews.get(label, []):
            if (review.get("reviewer") in self.authorized_reviewers
                    and review.get("basis")
                    and review.get("affirm_record") in records
                    and review.get("decided_at")):
                valid.append(review)
        return valid

    def _apply_reviews(self, record):
        """把最晚一条针对本记录的复核时间叠加到判定输入上。"""
        copy = dict(record)
        reviews = [review for review in self._valid_reviews(record["label"])
                   if review.get("affirm_record") == record["record"]
                   and review.get("review_time")]
        if reviews:
            latest = max(reviews, key=lambda item: item["decided_at"])
            copy["review_time"] = latest["review_time"]
        return copy

    def valid_anchor_ids(self):
        valid = set()
        for anchor in self.anchors:
            if anchor["anchor"] in self.signatures:
                try:
                    self.verifier.verify(anchor["signature_key"],
                                         ledger.signed_anchor_body(anchor),
                                         self.signatures[anchor["anchor"]])
                    valid.add(anchor["anchor"])
                except (KeyError, SignatureError):
                    continue
        return valid

    def all_records(self):
        """夹具记录 + 已补传记录，逐条带签名结论。"""
        records = []
        seen = set()
        for record in self.collection:
            copy = dict(record)
            try:
                self.verifier.verify(copy["device"], ledger.signed_record_body(copy),
                                     self.signatures[copy["record"]])
                copy["signature_ok"] = True
            except (KeyError, SignatureError):
                copy["signature_ok"] = False
            records.append(copy)
            seen.add(copy["record"])
        for record in self.uploads.values():
            if record["record"] not in seen:
                records.append(dict(record))
                seen.add(record["record"])
        return records

    def records_for_label(self, label):
        return [record for record in self.all_records() if record["label"] == label]

    def context(self):
        return {
            "shifts": self.shifts,
            "anchors": anchor_index(self.anchors),
            "custody": self.custody,
            "independent": self.independent,
            "valid_anchors": self.valid_anchor_ids(),
        }

    def assessments(self):
        by_label = {}
        context = self.context()
        for record in self.all_records():
            result = policy.assess_record(self._apply_reviews(record), context)
            by_label.setdefault(record["label"], []).append(result)
        return by_label

    # ---- 收样 ----
    def note_arrival(self, label, arrived, station_operator):
        if label not in self.field_labels:
            raise StationError(f"未知标签 {label}")
        row = {"label": label, "arrived": format_time(parse_time(arrived)),
               "station_operator": station_operator}
        self.arrivals.append(row)
        self._note("arrival", row)
        return row

    def _arrival_of(self, label):
        fixture = self.intake_rows.get(label, {}).get("arrived")
        for row in reversed(self.arrivals):
            if row["label"] == label:
                return row["arrived"]
        return fixture

    def _receipt_of(self, label):
        return next((row for row in self.receipts if row["label"] == label), None)

    def label_status(self, label):
        if label not in self.field_labels:
            raise StationError(f"未知标签 {label}")
        assessments = self.assessments().get(label, [])
        intake_row = dict(self.intake_rows.get(label) or {
            "label": label, "arrived": None, "received": None, "station_operator": None})
        intake_row["arrived"] = self._arrival_of(label)
        return intake.resolve_label(
            label, self.field_labels[label], assessments, intake_row,
            self._receipt_of(label), self.reviews.get(label, []),
            self.authorized_reviewers)

    def all_label_statuses(self):
        return [self.label_status(label) for label in self.field_labels]

    def receive_at_intake(self, label, station_operator, now):
        """按标签入藏。同一标签重复入藏只返回原回执，不再生成第二份。"""
        status = self.label_status(label)
        existing = self._receipt_of(label)
        if status["status"] == intake.FROZEN:
            raise StationError(
                f"{label} 已冻结流转，保留原收样信息，等待授权复核")
        if existing is not None:
            return {"created": False, "receipt": existing,
                    "status": status["status"]}
        if status["intake"].get("arrived") is None:
            raise StationError(f"{label} 尚未到站，不能入藏")
        if status["status"] != intake.READY:
            raise StationError(f"{label} 当前为{status['status']}：{status['detail']}")
        receipt = {
            "label": label,
            "record": status["chosen"],
            "received": format_time(parse_time(now)),
            "station_operator": station_operator,
            "original": {"arrived": status["intake"]["arrived"],
                         "material": status["material"]},
        }
        self.receipts.append(receipt)
        self._note("receipt", receipt)
        return {"created": True, "receipt": receipt, "status": status["status"]}

    # ---- 复核 ----
    def add_review(self, label, reviewer, decided_at, affirm_record, basis,
                   review_time=None):
        if label not in self.field_labels:
            raise StationError(f"未知标签 {label}")
        if reviewer not in self.authorized_reviewers:
            raise StationError("复核人不在授权名单")
        if not basis:
            raise StationError("复核缺少依据")
        names = {row["record"] for row in self.records_for_label(label)}
        if affirm_record not in names:
            raise StationError("复核指定的登记不属于这张标签")
        review = {
            "label": label, "reviewer": reviewer,
            "decided_at": format_time(parse_time(decided_at)),
            "affirm_record": affirm_record, "basis": basis,
            "authorized": True,
        }
        if review_time is not None:
            lo, hi = parse_time(review_time[0]), parse_time(review_time[1])
            if lo > hi:
                raise StationError("复核时间范围颠倒")
            review["review_time"] = [format_time(lo), format_time(hi)]
        self.reviews.setdefault(label, []).append(review)
        self._note("review", review)
        return review
