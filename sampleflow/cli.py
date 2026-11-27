"""命令行入口：查看资料判定、按标签查询、跑一次合成演练、启动本机服务。

资料端仍是 `python3 -m exchange`；这里的入口只读演练资料并给出判定，
不会改动 fixtures/ 与 evidence/。
"""
import argparse
import json
import sys
import tempfile
from pathlib import Path

from .drill import ROOT, build, main as drill_main
from .station import Station, StationError

FIXTURES = ROOT / "fixtures"
EVIDENCE = ROOT / "evidence"


def _station(work_dir=None):
    if work_dir:
        station, _ = build(work_dir)
        return station
    return Station(FIXTURES, EVIDENCE, Path(tempfile.mkdtemp(prefix="sampleflow-")))


def _dump(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _status_row(status):
    return {
        "label": status["label"],
        "material": status["material"],
        "status": status["status"],
        "detail": status["detail"],
        "next_step": status["next_step"],
        "records": [
            {"record": row["record"], "operator": row["operator"],
             "device": row["device"], "verdict": row["verdict"],
             "trusted_range": row["trusted_range"]}
            for row in status["records"]],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)

    review = commands.add_parser("review", help="按演练资料给出每个标签的入藏结论")
    review.add_argument("--label", help="只看一个标签")
    review.add_argument("--json", action="store_true", help="输出完整判定")

    drill = commands.add_parser("drill", help="运行一次合成交班演练")
    drill.add_argument("--work", help="保存站点状态的工作目录")

    serve = commands.add_parser("serve", help="启动本机站点服务")
    serve.add_argument("--work", required=True)
    serve.add_argument("--port", type=int, default=8877)

    options = parser.parse_args(argv)
    if options.action == "review":
        station = _station()
        if options.label:
            try:
                status = station.label_status(options.label)
            except StationError as error:
                parser.error(str(error))
            _dump(status if options.json else _status_row(status))
            return 0
        rows = [_status_row(row) for row in station.all_label_statuses()]
        _dump(rows)
        return 0
    if options.action == "drill":
        if options.work:
            Path(options.work).mkdir(parents=True, exist_ok=True)
            station, editor = build(options.work)
            from .drill import timeline
            _dump(timeline(station, editor))
            return 0
        drill_main()
        return 0
    if options.action == "serve":
        from .service import make_server
        server = make_server(options.work, options.port)
        print(f"站点服务监听 {server.server_address[1]}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
