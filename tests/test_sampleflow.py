"""离线登记、授时、交班停用、补传与收样入口的编号串联测试。"""
import tempfile
import unittest
from pathlib import Path

from sampleflow import intake, policy
from sampleflow.field import FieldError, FieldTablet
from sampleflow.signing import DrillSigner, Verifier
from sampleflow.station import Station, StationError
from sampleflow.timebase import parse_time

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "fixtures"
EVIDENCE = ROOT / "evidence"


def make_drill(device="T-DRILL", boot="D1"):
    work = Path(tempfile.mkdtemp(prefix="sampleflow-test-"))
    station_signer = DrillSigner(work / "keys", "station")
    device_signer = DrillSigner(work / "keys", device)
    verifier = Verifier(EVIDENCE, extra_keys={
        "station": station_signer.public_pem(),
        device: device_signer.public_pem(),
    })
    station = Station(FIXTURES, EVIDENCE, work, verifier=verifier,
                      station_signer=station_signer)
    grants = [
        {"shift": "S-D1", "operator": "P-D1", "device": device, "zone": "east",
         "start": "2026-12-04T06:00:00Z", "end": "2026-12-04T10:00:00Z"},
        {"shift": "S-D2", "operator": "P-D2", "device": device, "zone": "east",
         "start": "2026-12-04T10:00:00Z", "end": "2026-12-04T14:00:00Z"},
    ]
    for grant in grants:
        station.approve_shift(grant["operator"], grant["device"], grant["zone"],
                              grant["shift"], grant["start"], grant["end"])
    tablet = FieldTablet(device, device_signer, grants, boot=boot)
    anchor = station.issue_anchor(device, boot, "2026-12-04T05:30:00Z", 0, 20)
    tablet.install_anchor(anchor)
    return station, tablet, work


def advance_to(tablet, moment):
    target = parse_time(moment)
    base = parse_time(tablet.anchor["utc"])
    tablet.tick = int((target - base).total_seconds()) + int(tablet.anchor["tick"])


def upload(station, tablet, when="2026-12-04T15:00:00Z"):
    export = tablet.export()
    return station.ingest_export(export, received_at=when)


class FixtureVerdicts(unittest.TestCase):
    """夹具本身：每种处置都能由资料推出。"""

    @classmethod
    def setUpClass(cls):
        cls.station = Station(FIXTURES, EVIDENCE,
                              Path(tempfile.mkdtemp(prefix="sampleflow-fixture-")))
        cls.statuses = {row["label"]: row for row in cls.station.all_label_statuses()}

    def test_l201_conflicting_credentials_frozen(self):
        row = self.statuses["L201"]
        self.assertEqual(row["status"], intake.FROZEN)
        self.assertEqual({item["operator"] for item in row["conflict"]["credentials"]},
                         {"P26", "P28"})
        # 已入藏的原收样信息仍在
        self.assertEqual(row["retained_receipt"]["received"], "2026-12-04T11:32:00Z")

    def test_l202_contradictory_evidence_still_held(self):
        row = self.statuses["L202"]
        self.assertEqual(row["status"], intake.HOLD)
        self.assertIn("排他", row["detail"])

    def test_l203_reboot_without_retiming(self):
        row = self.statuses["L203"]
        self.assertEqual(row["status"], intake.HOLD)
        self.assertIn("重启", row["detail"])

    def test_l204_crosses_lost_boundary(self):
        row = self.statuses["L204"]
        self.assertEqual(row["status"], intake.HOLD)
        self.assertEqual(row["records"][0]["record"], "EV-E")
        self.assertIn("跨过", row["detail"])

    def test_ev_d_keeps_earlier_time_not_upload_time(self):
        record = next(row for row in self.station.all_records() if row["record"] == "EV-D")
        result = policy.assess_record(record, self.station.context())
        self.assertEqual(result["verdict"], policy.READY)
        self.assertEqual(result["trusted_range"].lo, parse_time("2026-12-04T08:18:28Z"))


class FieldRegistration(unittest.TestCase):
    def test_handover_keeps_previous_signature_and_new_operator_uses_own_grant(self):
        station, tablet, _ = make_drill()
        advance_to(tablet, "2026-12-04T07:40:00Z")
        station.register_label("L501", "鲜果")
        first = tablet.take_sample("L501", "鲜果", "P-D1", "S-D1")
        self.assertEqual(first["record"]["operator"], "P-D1")
        self.assertIn("P-D1", first["label"].text())

        station.record_custody("P-D1", "operator", "shift-end",
                               "2026-12-04T10:00:00Z", "2026-12-04T10:02:00Z")
        tablet.apply_custody(station.custody)
        advance_to(tablet, "2026-12-04T10:05:00Z")

        with self.assertRaises(FieldError):
            tablet.take_sample("L502", "土样", "P-D1", "S-D1")
        with self.assertRaises(FieldError):
            tablet.take_sample("L503", "土样", "P-D2", "S-D1")  # 新人员借旧班次
        second = tablet.take_sample("L503", "土样", "P-D2", "S-D2")
        self.assertEqual(second["record"]["operator"], "P-D2")

    def test_wall_clock_changes_do_not_move_trusted_time(self):
        station, tablet, _ = make_drill()
        advance_to(tablet, "2026-12-04T07:00:00Z")
        tablet.set_wall_clock("2026-12-05T03:00:00Z")
        station.register_label("L504", "鲜果")
        tablet.take_sample("L504", "鲜果", "P-D1", "S-D1")
        upload(station, tablet)
        row = station.label_status("L504")
        self.assertEqual(row["status"], intake.READY)
        self.assertTrue(row["records"][0]["trusted_range"].startswith("2026-12-04T06:59:40Z"))

    def test_reboot_needs_retiming(self):
        station, tablet, _ = make_drill()
        station.register_label("L505", "鲜果")
        tablet.reboot("D2", tick=0)
        with self.assertRaises(FieldError):
            tablet.take_sample("L505", "鲜果", "P-D2", "S-D2")
        record = tablet.take_sample("L505", "鲜果", "P-D2", "S-D2", untimed=True)
        upload(station, tablet)
        row = station.label_status("L505")
        self.assertEqual(row["status"], intake.HOLD)
        self.assertIn("重新授时", row["detail"])

        # 重新授时后，新启动标识下的新登记恢复可信时间。
        anchor = station.issue_anchor("T-DRILL", "D2", "2026-12-04T10:30:00Z", 0, 15)
        tablet.install_anchor(anchor)
        station.register_label("L506", "鲜果")
        tablet.advance(60)
        tablet.take_sample("L506", "鲜果", "P-D2", "S-D2")
        upload(station, tablet)
        self.assertEqual(station.label_status("L506")["status"], intake.READY)

    def test_old_anchor_cannot_be_used_after_reboot(self):
        station, tablet, _ = make_drill()
        old = tablet.anchor
        tablet.reboot("D2")
        with self.assertRaises(FieldError):
            tablet.install_anchor(old)


class UploadAndIntake(unittest.TestCase):
    def test_partial_upload_then_intake_and_idempotence(self):
        station, tablet, _ = make_drill()
        station.register_label("L601", "鲜果")
        advance_to(tablet, "2026-12-04T08:00:00Z")
        tablet.take_sample("L601", "鲜果", "P-D1", "S-D1")
        station.note_arrival("L601", "2026-12-04T14:00:00Z", "store-1")
        self.assertEqual(station.label_status("L601")["status"], intake.HOLD)

        upload(station, tablet)
        self.assertEqual(station.label_status("L601")["status"], intake.READY)
        first = station.receive_at_intake("L601", "store-1", "2026-12-04T14:30:00Z")
        self.assertTrue(first["created"])
        second = station.receive_at_intake("L601", "store-1", "2026-12-04T14:31:00Z")
        self.assertFalse(second["created"])
        self.assertEqual(second["receipt"], first["receipt"])
        self.assertEqual(len([r for r in station.receipts if r["label"] == "L601"]), 1)

    def test_upload_rejects_bad_signature(self):
        station, tablet, _ = make_drill()
        station.register_label("L602", "鲜果")
        result = tablet.take_sample("L602", "鲜果", "P-D1", "S-D1", untimed=True)
        export = tablet.export()
        export["records"][0]["operator"] = "P-D2"
        outcome = station.ingest_export(export)
        self.assertEqual(outcome["accepted"], [])
        self.assertEqual(len(outcome["rejected"]), 1)
        self.assertTrue(station.rejected_uploads)

    def test_report_false_on_device_uses_last_custody_time(self):
        station, tablet, _ = make_drill()
        station.register_label("L603", "鲜果")
        advance_to(tablet, "2026-12-04T09:00:00Z")
        tablet.take_sample("L603", "鲜果", "P-D1", "S-D1")
        station.note_arrival("L603", "2026-12-04T14:00:00Z", "store-1")
        station.mark_lost("T-DRILL", "2026-12-04T09:05:00Z",
                          "2026-12-04T20:00:00Z")
        upload(station, tablet, when="2026-12-04T20:30:00Z")
        row = station.label_status("L603")
        self.assertEqual(row["status"], intake.READY)
        self.assertTrue(row["records"][0]["trusted_range"].endswith("2026-12-04T09:00:20Z"))

        station.register_label("L604", "鲜果")
        advance_to(tablet, "2026-12-04T09:10:00Z")
        tablet.take_sample("L604", "鲜果", "P-D1", "S-D1")
        station.note_arrival("L604", "2026-12-04T14:00:00Z", "store-1")
        upload(station, tablet, when="2026-12-04T20:40:00Z")
        self.assertEqual(station.label_status("L604")["status"], intake.REJECT)

    def test_crossing_lost_boundary_holds(self):
        station, tablet, _ = make_drill()
        station.register_label("L605", "鲜果")
        advance_to(tablet, "2026-12-04T09:05:00Z")
        tablet.take_sample("L605", "鲜果", "P-D1", "S-D1")
        station.note_arrival("L605", "2026-12-04T14:00:00Z", "store-1")
        station.mark_lost("T-DRILL", "2026-12-04T09:05:10Z",
                          "2026-12-04T20:00:00Z")
        upload(station, tablet)
        row = station.label_status("L605")
        self.assertEqual(row["status"], intake.HOLD)
        self.assertIn("跨过", row["detail"])


class ReviewAndFreeze(unittest.TestCase):
    def test_conflict_freezes_then_review_picks_attribution(self):
        station, tablet, _ = make_drill()
        # 两条同标签、不同人员与样区的凭据
        station.register_label("L701", "鲜果")
        advance_to(tablet, "2026-12-04T08:00:00Z")
        tablet.take_sample("L701", "鲜果", "P-D1", "S-D1")
        # 另一部平板在同标签上登记
        other_signer = DrillSigner(Path(station.work_dir / "keys"), "T-OTHER")
        station.verifier.add_key("T-OTHER", other_signer.public_pem())
        grant = {"shift": "S-O1", "operator": "P28", "device": "T-OTHER", "zone": "west",
                 "start": "2026-12-04T07:00:00Z", "end": "2026-12-04T14:00:00Z"}
        station.shifts.append(grant)
        other = FieldTablet("T-OTHER", other_signer, [grant], boot="O1")
        anchor = station.issue_anchor("T-OTHER", "O1", "2026-12-04T07:00:00Z", 100, 10)
        other.install_anchor(anchor)
        other.advance(3600)
        other.take_sample("L701", "鲜果", "P28", "S-O1")
        upload(station, tablet, when="2026-12-04T14:50:00Z")
        station.ingest_export(other.export(), received_at="2026-12-04T15:00:00Z")

        station.note_arrival("L701", "2026-12-04T14:00:00Z", "store-1")
        status = station.label_status("L701")
        self.assertEqual(status["status"], intake.HOLD)
        self.assertIsNotNone(status["conflict"])

        # 未授权的人不能复核
        with self.assertRaises(StationError):
            station.add_review("L701", "P-D1", "2026-12-04T16:00:00Z",
                               "EV-T-DRILL-D1-1", "口头说明")
        station.add_review("L701", "R-1", "2026-12-04T16:00:00Z",
                           "EV-T-DRILL-D1-1", "纸面交接记录与现场签字")
        resolved = station.label_status("L701")
        self.assertEqual(resolved["status"], intake.READY)
        self.assertEqual(resolved["chosen"], "EV-T-DRILL-D1-1")
        self.assertIn("复核", resolved["detail"])

    def test_review_cannot_grant_permission_that_never_existed(self):
        station, tablet, _ = make_drill()
        station.register_label("L702", "鲜果")
        # 用一个未批准的班次登记（平板侧不能跳过批准，直接构造记录更贴近“伪造”）。
        advance_to(tablet, "2026-12-04T08:00:00Z")
        outcome = tablet.take_sample("L702", "鲜果", "P-D1", "S-D1")
        outcome["record"]["shift"] = "S-NOPE"
        # 用设备的真实签名覆盖不了改过的班次，站点应拒收。
        bad = dict(outcome["record"])
        export = {"records": [bad],
                  "signatures": {bad["record"]: tablet.signatures[bad["record"]]}}
        result = station.ingest_export(export)
        self.assertEqual(result["accepted"], [])

    def test_already_received_label_freezes_when_conflict_arrives(self):
        station, tablet, _ = make_drill()
        station.register_label("L703", "鲜果")
        advance_to(tablet, "2026-12-04T08:00:00Z")
        tablet.take_sample("L703", "鲜果", "P-D1", "S-D1")
        upload(station, tablet)
        station.note_arrival("L703", "2026-12-04T14:00:00Z", "store-1")
        first = station.receive_at_intake("L703", "store-1", "2026-12-04T14:20:00Z")
        self.assertTrue(first["created"])

        other_signer = DrillSigner(Path(station.work_dir / "keys"), "T-OTHER2")
        station.verifier.add_key("T-OTHER2", other_signer.public_pem())
        grant = {"shift": "S-O2", "operator": "P28", "device": "T-OTHER2", "zone": "west",
                 "start": "2026-12-04T07:00:00Z", "end": "2026-12-04T14:00:00Z"}
        station.shifts.append(grant)
        other = FieldTablet("T-OTHER2", other_signer, [grant], boot="O2")
        other.install_anchor(station.issue_anchor("T-OTHER2", "O2",
                                                  "2026-12-04T07:00:00Z", 0, 10))
        other.advance(3600)
        other.take_sample("L703", "鲜果", "P28", "S-O2")
        station.ingest_export(other.export(), received_at="2026-12-04T15:00:00Z")
        self.assertEqual(station.label_status("L703")["status"], intake.FROZEN)
        frozen = station.label_status("L703")
        self.assertEqual(frozen["status"], intake.FROZEN)
        self.assertEqual(frozen["retained_receipt"], first["receipt"])
        with self.assertRaises(StationError):
            station.receive_at_intake("L703", "store-1", "2026-12-04T15:10:00Z")


class EvidenceAndRecognition(unittest.TestCase):
    def _station_with_shift_crossing(self):
        station, tablet, _ = make_drill()
        station.register_label("L801", "鲜果")
        advance_to(tablet, "2026-12-04T09:59:50Z")
        tablet.take_sample("L801", "鲜果", "P-D1", "S-D1")
        station.note_arrival("L801", "2026-12-04T14:00:00Z", "store-1")
        upload(station, tablet)
        return station

    def test_crossing_shift_without_evidence_holds(self):
        station = self._station_with_shift_crossing()
        row = station.label_status("L801")
        self.assertEqual(row["status"], intake.HOLD)
        self.assertIn("班次", row["detail"])

    def test_independent_evidence_narrows_range_and_resolves(self):
        station = self._station_with_shift_crossing()
        # 值班台在 09:59:55–09:59:58 目击登记，落在班次结束前。
        station.independent.append({
            "evidence": "EV-W8", "record": "EV-T-DRILL-D1-1",
            "observer": "station-duty", "from_time": "2026-12-04T09:59:55Z",
            "to_time": "2026-12-04T09:59:58Z", "reported": "2026-12-04T15:00:00Z"})
        row = station.label_status("L801")
        self.assertEqual(row["status"], intake.READY)
        self.assertIn("独立证据", row["records"][0]["time_source"])

    def test_contradictory_evidence_still_holds(self):
        station = self._station_with_shift_crossing()
        for name, start, end in (
                ("EV-W9a", "2026-12-04T09:59:40Z", "2026-12-04T09:59:45Z"),
                ("EV-W9b", "2026-12-04T10:00:05Z", "2026-12-04T10:00:10Z")):
            station.independent.append({
                "evidence": name, "record": "EV-T-DRILL-D1-1",
                "observer": "station-duty", "from_time": start, "to_time": end,
                "reported": "2026-12-04T15:00:00Z"})
        row = station.label_status("L801")
        self.assertEqual(row["status"], intake.HOLD)
        self.assertIn("排他", row["detail"])

    def test_review_assigns_time_but_cannot_create_permission(self):
        station, tablet, _ = make_drill()
        station.register_label("L802", "鲜果")
        tablet.reboot("D2")
        record = tablet.take_sample("L802", "鲜果", "P-D2", "S-D2", untimed=True)
        upload(station, tablet)
        station.note_arrival("L802", "2026-12-04T14:00:00Z", "store-1")
        self.assertEqual(station.label_status("L802")["status"], intake.HOLD)

        station.add_review("L802", "R-1", "2026-12-04T16:00:00Z",
                           record["record"]["record"], "同班人员书面说明",
                           review_time=("2026-12-04T11:00:00Z",
                                        "2026-12-04T11:05:00Z"))
        row = station.label_status("L802")
        self.assertEqual(row["status"], intake.READY)
        self.assertEqual(row["records"][0]["time_source"], "复核认定")

        # 复核不能把未批准的班次变成已批准：另起一条没有批准的登记。
        station.register_label("L803", "鲜果")
        tablet.install_anchor(station.issue_anchor("T-DRILL", "D2",
                                                   "2026-12-04T11:00:00Z", 0, 15))
        tablet.advance(60)
        forged = tablet.take_sample("L803", "鲜果", "P-D2", "S-D2")
        forged_record = dict(forged["record"], shift="S-NEVER")
        station.uploads[forged_record["record"]] = dict(
            forged_record, signature_ok=True,
            uploaded="2026-12-04T15:00:00Z")
        station.add_review("L803", "R-1", "2026-12-04T16:30:00Z",
                           forged_record["record"], "复核确认归属")
        self.assertEqual(station.label_status("L803")["status"], intake.REJECT)


class Service(unittest.TestCase):
    def test_http_round_trip(self):
        import json as jsonlib
        from threading import Thread
        from urllib.request import Request, urlopen
        from sampleflow.service import make_server

        work = Path(tempfile.mkdtemp(prefix="sampleflow-http-"))
        server = make_server(work)
        worker = Thread(target=server.serve_forever)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"

        with urlopen(base + "/labels/L201", timeout=3) as response:
            self.assertEqual(jsonlib.load(response)["status"], intake.FROZEN)
        with urlopen(base + "/labels/L202", timeout=3) as response:
            self.assertEqual(jsonlib.load(response)["status"], intake.HOLD)

        body = jsonlib.dumps({"label": "L202", "station_operator": "store-1",
                              "now": "2026-12-04T16:00:00Z"}).encode()
        request = Request(base + "/intake", data=body,
                          headers={"Content-Type": "application/json"})
        from urllib.error import HTTPError
        with self.assertRaises(HTTPError) as error:
            urlopen(request, timeout=3)
        error.exception.close()
        self.assertEqual(error.exception.code, 400)


if __name__ == "__main__":
    unittest.main()
