import argparse
import json
import logging
import os
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from urllib.parse import parse_qs, quote, urlsplit

import win32clipboard
import win32con

from library import Library, ROOT
from settings import SETTINGS


HERE = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PORT = 8765
ADDRESS = f"http://{HOST}:{PORT}"
STATIC = {"/": ("index.html", "text/html"), "/style.css": ("style.css", "text/css"),
          "/interface.js": ("interface.js", "text/javascript")}


def copy_file(path):
    # DROPFILES is Windows Explorer's clipboard format for real file objects.
    drop = struct.pack("<IiiII", 20, 0, 0, 0, 1) + (str(path) + "\0\0").encode("utf-16le")
    for attempt in range(8):
        try:
            win32clipboard.OpenClipboard()
            break
        except OSError:
            if attempt == 7:
                raise RuntimeError("Windows 剪贴板正在被占用，请重试")
            time.sleep(.06)
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(win32con.CF_HDROP, drop)
        effect = win32clipboard.RegisterClipboardFormat("Preferred DropEffect")
        win32clipboard.SetClipboardData(effect, struct.pack("<I", 1))
    finally:
        win32clipboard.CloseClipboard()


class AppServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, library):
        self.library = library
        self.rescan = Event()
        self.scanning = False
        super().__init__((HOST, PORT), Handler)

    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def process_inbox(self):
        while True:
            force = self.rescan.is_set()
            self.rescan.clear()
            self.scanning = True
            try:
                self.library.scan(force=force)
            except Exception:
                logging.exception("定时扫描失败")
            finally:
                self.scanning = False
            self.rescan.wait(25)


class Handler(BaseHTTPRequestHandler):
    def log_request(self, *_):
        pass

    def send_response_headers(self, status, mime, length, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def reply(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response_headers(status, "application/json; charset=utf-8", len(body))
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Host") != f"{HOST}:{PORT}":
            self.send_error(403)
            return
        path = urlsplit(self.path)
        try:
            if path.path in STATIC:
                name, mime = STATIC[path.path]
                body = (HERE / name).read_bytes()
                self.send_response_headers(200, mime + "; charset=utf-8", len(body))
                self.wfile.write(body)
            elif path.path == "/api/health":
                self.reply({"service": "cpp-library", "ai_review": self.server.library.ai_review})
            elif path.path == "/api/certificates":
                params = parse_qs(path.query)
                view, query, version, kind = [params.get(key, [default])[0][:350] for key, default
                                             in (("view", "cpp"), ("q", ""), ("version", ""), ("kind", ""))]
                payload = self.server.library.listing(view, query, version, kind)
                self.reply({**payload, "scanning": self.server.scanning,
                            "organization": SETTINGS.get("organization", ""),
                            "ai_review": self.server.library.ai_review})
            elif path.path.startswith("/pdf/"):
                identity = path.path.removeprefix("/pdf/")
                with self.server.library.lock:
                    file = self.server.library.document_path(identity)
                    with file.open("rb") as handle:
                        if b"%PDF-" not in handle.read(1024):
                            raise ValueError("归档 PDF 当前无法读取，可能已被绿盾重新加密")
                        handle.seek(0)
                        self.send_response_headers(
                            200, "application/pdf", os.fstat(handle.fileno()).st_size,
                            {"Content-Disposition": "inline; filename*=UTF-8''" + quote(file.name)},
                        )
                        shutil.copyfileobj(handle, self.wfile)
            else:
                self.reply({"error": "页面不存在"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            return
        except FileNotFoundError as error:
            self.reply({"error": str(error)}, 404)
        except ValueError as error:
            self.reply({"error": str(error)}, 400)

    def do_POST(self):
        if (self.headers.get("Host") != f"{HOST}:{PORT}"
                or self.headers.get("Origin") != ADDRESS
                or self.headers.get("X-Certificate-Library") != "1"):
            self.reply({"error": "请从本机证书库操作"}, 403)
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length < 32000:
                raise ValueError("请求内容无效")
            data = json.loads(self.rfile.read(length))
            path = urlsplit(self.path).path
            lib = self.server.library
            if path == "/api/scan":
                self.server.rescan.set()
                self.reply({"message": "已请求扫描投递文件夹"})
                return
            action, _, identity = path.removeprefix("/api/").partition("/")
            if action == "copy":
                with lib.lock:
                    file = lib.document_path(identity)
                    with file.open("rb") as handle:
                        if b"%PDF-" not in handle.read(1024):
                            raise ValueError("归档 PDF 当前无法读取，可能已被绿盾重新加密")
                    copy_file(file)
                self.reply({"message": "已复制 PDF 文件", "filename": file.name})
            elif action == "edit":
                lib.update(identity, data)
                self.reply({"message": "证书信息已保存"})
            elif action == "duplicate":
                lib.confirm_duplicate(identity, data.get("keep"))
                self.reply({"message": "已保留库内证书，移除重复投递"})
            elif action == "split":
                breaks = data.get("breaks")
                if not isinstance(breaks, list) or any(type(number) is not int for number in breaks):
                    raise ValueError("请填写新证书的起始页码")
                lib.split(identity, breaks)
                self.reply({"message": "已拆分，请分别核对新证书"})
            else:
                self.reply({"error": "操作不存在"}, 404)
        except FileNotFoundError as error:
            self.reply({"error": str(error)}, 404)
        except (ValueError, TypeError, RuntimeError) as error:
            self.reply({"error": str(error)}, 400)
        except Exception:
            logging.exception("界面操作失败")
            self.reply({"error": "操作失败，详情已记录到日志"}, 500)


def open_edge():
    locations = [
        Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")),
        Path(os.environ.get("ProgramFiles", "C:/Program Files")),
        Path(os.environ.get("LOCALAPPDATA", "")),
    ]
    for base in locations:
        edge = base / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        if edge.is_file():
            subprocess.Popen([str(edge), ADDRESS], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
    raise RuntimeError("找不到本机 Microsoft Edge")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--open", action="store_true")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--local-only", action="store_true", help="仅使用本地规则处理投递文件")
    args = parser.parse_args()
    root = args.root.resolve()
    library = Library(root, ai_review=SETTINGS.get("codex_review") is True and not args.local_only)
    logging.basicConfig(filename=library.data / "运行日志.log", encoding="utf-8",
                        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        server = AppServer(library)
    except OSError:
        with urllib.request.urlopen(ADDRESS + "/api/health", timeout=4) as response:
            if json.load(response).get("service") != "cpp-library":
                raise RuntimeError("本机端口 8765 已被其他程序使用")
        if args.open:
            open_edge()
        return
    Thread(target=server.process_inbox, name="certificate-import", daemon=True).start()
    if args.open:
        open_edge()
    server.serve_forever()


if __name__ == "__main__":
    main()
