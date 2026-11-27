"""提供本地演练资料的只读读取端。"""
import argparse
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

DATA = Path(__file__).with_name("fixtures")


def sources():
    return sorted(path.stem for path in DATA.glob("*.json"))


def read(source):
    if not re.fullmatch(r"[a-z][a-z0-9_]*", source) or source not in sources():
        raise KeyError(source)
    return json.loads((DATA / f"{source}.json").read_text(encoding="utf-8"))


class PeerHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = urlsplit(self.path).path
        status = 200
        if path == "/sources":
            content = sources()
        elif path.startswith("/sources/"):
            try:
                content = read(path.removeprefix("/sources/"))
            except KeyError:
                status, content = 404, {"error": "资料不存在"}
        else:
            status, content = 404, {"error": "入口不存在"}
        encoded = json.dumps(content, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list", help="列出演练资料")
    reader = commands.add_parser("read", help="读取一份演练资料")
    reader.add_argument("source")
    server = commands.add_parser("serve", help="在本机提供只读资料")
    server.add_argument("--port", type=int, default=8765)
    options = parser.parse_args()
    if options.action == "serve":
        with ThreadingHTTPServer(("127.0.0.1", options.port), PeerHandler) as peer:
            print(f"资料服务监听 {peer.server_address[1]}", flush=True)
            try:
                peer.serve_forever()
            except KeyboardInterrupt:
                return
    else:
        try:
            value = sources() if options.action == "list" else read(options.source)
        except KeyError:
            parser.error("未知的资料名称")
        print(json.dumps(value, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
