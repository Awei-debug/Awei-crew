"""给界面还原的视觉审查用的原型静态服务（只读，只监听 127.0.0.1）。

以 --root 为根，只放行 --allow 给的目录（可以给多个，必须在根目录之内）；
其余路径一律 404，不列目录，只接受 GET 和 HEAD。

用法：
  python proto_server.py --root D:\\Projects --allow D:\\Projects\\Prototype --allow D:\\Projects\\repo\\data\\basemap
  python proto_server.py ... --port 8765
打开：http://127.0.0.1:<端口>/<放行目录相对根目录的路径>/index.html
"""

import argparse
import os
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer


class WhitelistHandler(SimpleHTTPRequestHandler):
    allowed_dirs: list[str] = []

    # Windows 注册表里的 MIME 不可靠，常用类型写死
    extensions_map = {
        ".html": "text/html; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
        ".mjs": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".json": "application/json",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        "": "application/octet-stream",
    }

    def allowed(self):
        real = os.path.realpath(self.translate_path(self.path))
        return any(real == d or real.startswith(d + os.sep) for d in self.allowed_dirs)

    def do_GET(self):
        if not self.allowed():
            self.send_error(404)
            return
        super().do_GET()

    def do_HEAD(self):
        if not self.allowed():
            self.send_error(404)
            return
        super().do_HEAD()

    def list_directory(self, path):
        self.send_error(404)
        return None

    def log_message(self, format, *args):
        pass  # 不刷屏


def main():
    parser = argparse.ArgumentParser(description="原型的只读静态服务，只监听 127.0.0.1")
    parser.add_argument("--root", required=True, help="服务根目录")
    parser.add_argument("--allow", action="append", required=True, help="放行的目录，可以给多个")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    root = os.path.realpath(args.root)
    allowed = [os.path.realpath(d) for d in args.allow]
    outside = [d for d in allowed if not (d == root or d.startswith(root + os.sep))]
    if outside:
        parser.error("放行目录不在根目录之内：" + "、".join(outside))
    WhitelistHandler.allowed_dirs = allowed

    handler = partial(WhitelistHandler, directory=root)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler)
    for d in allowed:
        rel = os.path.relpath(d, root).replace(os.sep, "/")
        print(f"PROTO_SERVER http://127.0.0.1:{args.port}/{'' if rel == '.' else rel + '/'}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
