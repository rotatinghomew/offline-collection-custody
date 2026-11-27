"""合成一次完整的离线交班演练，并给出每一步的判定结果。

演练使用本地生成的 Ed25519 密钥，不修改 fixtures 与 evidence。所有时间都
按演练计划推进；平板与站点在同一进程内模拟，站点只在“回到站点”时收件。

运行：python3 -m sampleflow.drill
"""
import json
import tempfile
from pathlib import Path

from .field import FieldTablet
from .signing import DrillSigner, Verifier
from .station import Station, StationError

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "fixtures"
EVIDENCE = ROOT / "evidence"


def build(work_dir):
    work_dir = Path(work_dir)
    key_dir = work_dir / "keys"
    station_signer = DrillSigner(key_dir, "station")
    editor = DrillSigner(key_dir, "T-EDIT")
    extra = {"station": station_signer.public_pem(), "T-EDIT": editor.public_pem()}
    # 已生成的演练公钥写回工作目录，站点重启后仍能验签。
    for signer in (station_signer, editor):
        if signer.private_path.is_file():
            extra[signer.name] = signer.export_public().read_bytes()
    verifier = Verifier(EVIDENCE, extra_keys=extra)
    station = Station(FIXTURES, EVIDENCE, work_dir, verifier=verifier,
                      station_signer=station_signer)
    return station, editor


def timeline(station, editor):
    """演练计划：人员换班、平板重启、报失与补传。"""
    log = []

    def show(title):
        log.append({"step": title, "labels": [
            {"label": row["label"], "status": row["status"], "detail": row["detail"]}
            for row in station.all_label_statuses()]})

    # 1. 站点按人员、平板、样区、班次批准两个连续的离线班次。
    for shift, operator, start, end in (
            ("S-N1", "P41", "2026-12-04T06:00:00Z", "2026-12-04T10:00:00Z"),
            ("S-N2", "P42", "2026-12-04T10:00:00Z", "2026-12-04T14:00:00Z")):
        if not any(row["shift"] == shift for row in station.shifts):
            station.approve_shift(operator, "T-EDIT", "north", shift, start, end)
    grants = [row for row in station.shifts if row["device"] == "T-EDIT"]

    # 2. 班前授时，两部人员依次使用同一台平板。
    tablet = FieldTablet("T-EDIT", editor, grants, boot="E1")
    anchor = station.issue_anchor("T-EDIT", "E1", "2026-12-04T05:30:00Z", 0, 20)
    tablet.install_anchor(anchor)
    log.append({"step": "班前授时", "anchor": anchor})

    # 3. 上一班在授权时段内取样：署名 P41，直到交班前。
    tablet.advance(2 * 3600 + 10 * 60 + 30)          # 07:40:30
    first = tablet.take_sample("L401", "小粒咖啡鲜果", "P41", "S-N1")
    log.append({"step": "上一班取样", "record": first["record"],
                "label": first["label"].as_dict()})

    # 4. 交班前站点告知 P41 交班停用；交接前的记录保留原署名。
    station.record_custody("P41", "operator", "shift-end",
                           "2026-12-04T10:00:00Z", "2026-12-04T10:02:00Z")
    tablet.apply_custody([event for event in station.custody
                          if event["target"] == "P41"])

    # 5. 换班后 P42 用自己预置且仍有效的批准登记；P41 不能再登。
    tablet.advance(16200 - tablet.tick)              # 10:00:00
    attempts = []
    for operator, shift, wait in (("P41", "S-N1", 30), ("P42", "S-N2", 30)):
        tablet.advance(wait)
        try:
            outcome = tablet.take_sample(f"L40{len(attempts) + 2}", "土样", operator, shift)
            attempts.append({"operator": operator, "record": outcome["record"]})
        except Exception as error:  # 演练里记录拒绝原因
            attempts.append({"operator": operator, "rejected": str(error)})
    log.append({"step": "换班登记", "attempts": attempts})

    # 6. 平板修改普通时间后继续登记，不影响可信时间。
    tablet.set_wall_clock("2026-12-04T23:59:00Z")
    tablet.advance(710)                               # 10:12:50
    second = tablet.take_sample("L404", "制备种子", "P42", "S-N2")
    log.append({"step": "改表后登记", "record": second["record"],
                "wall_clock": tablet.wall_clock})

    # 7. 平板重启后失去授时连续性：重登前登记没有可信时间。
    tablet.reboot("E2", tick=0)
    untimed = tablet.take_sample("L405", "鲜果混合样", "P42", "S-N2", untimed=True)
    log.append({"step": "重启后未授时登记", "record": untimed["record"]})

    # 8. 补传只有部分记录，收样台先按标签得到结论。
    for name, material in (("L401", "小粒咖啡鲜果"), ("L402", "土样"),
                           ("L403", "土样"), ("L404", "制备种子"),
                           ("L405", "鲜果混合样")):
        if name not in station.field_labels:
            station.register_label(name, material)
    partial = tablet.export()
    partial["records"] = [row for row in partial["records"]
                          if row["record"] in {first["record"]["record"],
                                               second["record"]["record"]}]
    partial["signatures"] = {row["record"]: tablet.signatures[row["record"]]
                             for row in partial["records"]}
    receipt = station.ingest_export(partial, received_at="2026-12-04T14:30:00Z")
    for label in ("L401", "L402", "L403", "L404", "L405"):
        station.note_arrival(label, "2026-12-04T14:20:00Z", "store-edit")
    log.append({"step": "部分补传", "receipt": receipt,
                "labels": [{"label": row["label"], "status": row["status"],
                            "detail": row["detail"]}
                           for row in (station.label_status(name)
                                       for name in ("L401", "L402", "L403", "L404", "L405"))]})

    # 9. 收样台按标签入藏可入藏的那张；重复入藏不生成第二份回执。
    outcomes = []
    for label in ("L401", "L404"):
        try:
            outcomes.append({"label": label,
                             "result": station.receive_at_intake(
                                 label, "store-edit", "2026-12-04T14:40:00Z")})
        except StationError as error:
            outcomes.append({"label": label, "rejected": str(error)})
    try:
        outcomes.append({"label": "L404", "repeat": station.receive_at_intake(
            "L404", "store-edit", "2026-12-04T14:45:00Z")})
    except StationError as error:
        outcomes.append({"label": "L404", "repeat_rejected": str(error)})
    log.append({"step": "按标签入藏", "outcomes": outcomes})

    # 10. 平板报失：站点指定最后仍在保管中的时刻，之后的上传不改保管边界。
    station.mark_lost("T-EDIT", "2026-12-04T10:05:00Z", "2026-12-04T15:00:00Z")
    log.append({"step": "报失", "labels": [
        {"label": row["label"], "status": row["status"], "detail": row["detail"]}
        for row in (station.label_status(name) for name in ("L401", "L404"))]})

    # 11. 授权复核：另一部平板在旧标签上补登了不同人员/样区的凭据，
    #     已入藏的 L401 被冻结；复核人给出有依据的归属后恢复。
    reporter = DrillSigner(station.work_dir / "keys", "T-RPT")
    station.verifier.add_key("T-RPT", reporter.public_pem())
    grant = {"shift": "S-N9", "operator": "P49", "device": "T-RPT", "zone": "south",
             "start": "2026-12-04T06:00:00Z", "end": "2026-12-04T14:00:00Z"}
    if not any(row["shift"] == "S-N9" for row in station.shifts):
        station.approve_shift("P49", "T-RPT", "south", "S-N9",
                              "2026-12-04T06:00:00Z", "2026-12-04T14:00:00Z")
    rival = FieldTablet("T-RPT", reporter, [grant], boot="R1")
    rival.install_anchor(station.issue_anchor("T-RPT", "R1",
                                              "2026-12-04T05:40:00Z", 0, 15))
    rival.advance(2 * 3600)
    rival.take_sample("L401", "小粒咖啡鲜果", "P49", "S-N9")
    station.ingest_export(rival.export(), received_at="2026-12-04T15:20:00Z")
    frozen = station.label_status("L401")
    log.append({"step": "冲突凭据到站", "status": frozen["status"],
                "detail": frozen["detail"],
                "retained_receipt": frozen["retained_receipt"]})
    station.add_review("L401", "R-1", "2026-12-04T16:00:00Z",
                       "EV-T-EDIT-E1-1", "纸面交接记录与现场签字核对一致")
    resolved = station.label_status("L401")
    log.append({"step": "授权复核", "status": resolved["status"],
                "chosen": resolved["chosen"], "detail": resolved["detail"]})
    station.save()
    return log


def main():
    with tempfile.TemporaryDirectory(prefix="sampleflow-drill-") as work_dir:
        station, editor = build(work_dir)
        log = timeline(station, editor)
        print(json.dumps(log, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
