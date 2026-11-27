"""在本机模拟站点与平板的交班接口。

站点在 127.0.0.1 上以本机进程运行，平板在进山期间把记录留在本地，回到
站点后通过这个接口补传。资料端仍是只读的 exchange.py；这里只处理演练
中的写操作：验收批准、收件、到站、入藏、复核与标签查询。

运行：python3 -m sampleflow.service --work DIR --port 8877
各操作都接收 JSON，返回 JSON。
"""
import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .drill import build
from .station import StationError

ROOT = Path(__file__).resolve().parent.parent


class StationHandler(BaseHTTPRequestHandler):
    station = None  # 由 make_server 注入

    def log_message(self, *_args):
        pass

    def _send(self, status, content):
        encoded = json.dumps(content, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        path = urlsplit(self.path).path
        station = self.station
        try:
            if path == "/status":
                return self._send(200, {
                    "labels": station.all_label_statuses(),
                    "audit": station.audit[-20:],
                })
            if path.startswith("/labels/"):
                name = path.removeprefix("/labels/")
                return self._send(200, station.label_status(name))
        except StationError as error:
            return self._send(404, {"error": str(error)})
        return self._send(404, {"error": "入口不存在"})

    def do_POST(self):
        path = urlsplit(self.path).path
        station = self.station
        try:
            body = self._body()
            if path == "/shifts":
                result = station.approve_shift(
                    body["operator"], body["device"], body["zone"],
                    body["shift"], body["start"], body["end"])
            elif path == "/anchors":
                result = station.issue_anchor(
                    body["device"], body["boot"], body["utc"],
                    body["tick"], body["uncertainty_seconds"])
            elif path == "/custody":
                result = station.record_custody(
                    body["target"], body["target_type"], body["kind"],
                    body["effective"], body["learned_at"])
            elif path == "/lost":
                result = station.mark_lost(
                    body["device"], body["last_in_custody"], body["learned_at"])
            elif path == "/uploads":
                result = station.ingest_export(body, received_at=body.get("received_at"))
            elif path == "/arrivals":
                result = station.note_arrival(
                    body["label"], body["arrived"], body["station_operator"])
            elif path == "/intake":
                result = station.receive_at_intake(
                    body["label"], body["station_operator"], body["now"])
            elif path == "/reviews":
                result = station.add_review(
                    body["label"], body["reviewer"], body["decided_at"],
                    body["affirm_record"], body["basis"],
                    body.get("review_time"))
            else:
                return self._send(404, {"error": "入口不存在"})
            station.save()
            return self._send(200, result)
        except KeyError as error:
            return self._send(400, {"error": f"缺少字段 {error}"})
        except (StationError, ValueError) as error:
            return self._send(400, {"error": str(error)})


def make_server(work_dir, port=0):
    station, _editor = build(work_dir)
    handler = type("BoundStationHandler", (StationHandler,), {"station": station})
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", required=True, help="演练工作目录（保存站点状态与密钥）")
    parser.add_argument("--port", type=int, default=8877)
    options = parser.parse_args()
    server = make_server(options.work, options.port)
    print(f"站点服务监听 {server.server_address[1]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
