"""A stand-in for www.googleapis.com, to run the workflows without Google.

n8n reaches it as its HTTPS proxy, so the real Google Drive and YouTube nodes
run unchanged; every other host is refused. Drive files and uploads live in
memory. Plain requests to the proxy itself control it:

    GET  /state                                  files and uploads as JSON
    POST /add?id=..&name=..&parent=..&path=..    a new Drive file

    python fake_google.py <port> <cert.pem> <key.pem>
"""
import json
import os
import re
import shutil
import ssl
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

FILES, UPLOADS, CALLS = {}, {}, []


class Base(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, status, body=b"", kind="application/json", **headers):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        for name, value in {"Content-Type": kind, "Content-Length": len(body), **headers}.items():
            self.send_header(name, str(value))
        self.end_headers()
        self.wfile.write(body)

    def read(self):
        return self.rfile.read(int(self.headers.get("content-length") or 0))

    @property
    def parts(self):
        u = urlsplit(self.path)
        return u.path, {k: v[0] for k, v in parse_qs(u.query).items()}


class Google(Base):
    def do(self):
        path, q = self.parts
        body = self.read()
        CALLS.append(f"{self.command} {path}")
        if path.startswith("/upload/session/"):
            return self.chunk(UPLOADS[path.rsplit("/", 1)[1]], body)
        if self.headers.get("authorization") != "Bearer fake-token":
            return self.reply(401, {"error": {"code": 401, "message": "bad token"}})
        if path == "/drive/v3/files":
            parent = re.search(r"'([^']+)' in parents", q["q"]).group(1)
            assert "mimeType contains 'video/'" in q["q"] and "trashed = false" in q["q"]
            return self.reply(200, {"files": [f for f in FILES.values() if parent in f["parents"]]})
        if path.startswith("/drive/v3/files/"):
            f = FILES[path.rsplit("/", 1)[1]]
            if q.get("alt") == "media":
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(os.path.getsize(f["path"])))
                self.end_headers()
                with open(f["path"], "rb") as fh:
                    return shutil.copyfileobj(fh, self.wfile, 1 << 20)
            if self.command == "PATCH":
                f["parents"] = [p for p in f["parents"] if p not in q["removeParents"]] + [q["addParents"]]
                f["moves"].append(q["addParents"])
            return self.reply(200, f)
        if path == "/upload/youtube/v3/videos":
            meta = json.loads(body)
            if "REJECT" in meta["snippet"]["title"]:
                return self.reply(403, {"error": {"code": 403, "message": "The quota is used up.",
                                                  "errors": [{"reason": "quotaExceeded"}]}})
            vid = f"vid{len(UPLOADS) + 1}"
            UPLOADS[vid] = {"meta": meta, "bytes": 0, "head": "", "done": False, "id": vid,
                            "at": datetime.now(timezone.utc).isoformat()}
            return self.reply(200, Location=f"https://www.googleapis.com/upload/session/{vid}")
        if path == "/youtube/v3/videos":
            up = UPLOADS[q["id"]]
            # Like a project YouTube restricts: "public" ends up private.
            status = up["meta"]["status"]["privacyStatus"]
            return self.reply(200, {"items": [{"id": up["id"], "status": {
                "privacyStatus": "private" if status == "public" else status}}]})
        self.reply(404, {"error": {"code": 404, "message": path}})

    def chunk(self, up, body):
        start, end, size = map(int, re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", self.headers["content-range"]).groups())
        assert start == up["bytes"] and end - start + 1 == len(body)
        up["head"] = up["head"] or body[4:8].decode("latin-1")
        up["bytes"], up["done"] = end + 1, end + 1 == size
        if up["done"]:
            return self.reply(200, {"id": up["id"]})
        self.reply(308, Range=f"bytes=0-{end}")

    do_GET = do_POST = do_PUT = do_PATCH = do


class Proxy(Base):
    def do_CONNECT(self):
        if self.path != "www.googleapis.com:443":
            CALLS.append(f"REFUSED {self.path}")
            return self.reply(403, {"error": "only www.googleapis.com is faked"})
        self.send_response(200)
        self.end_headers()
        Google(self.server.tls.wrap_socket(self.connection, server_side=True), self.client_address, self.server)
        self.close_connection = True

    def do_GET(self):
        self.reply(200, {"files": FILES, "uploads": UPLOADS, "calls": CALLS})

    def do_POST(self):
        _, q = self.parts
        FILES[q["id"]] = {"id": q["id"], "name": q["name"], "mimeType": "video/mp4", "parents": [q["parent"]],
                          "path": q["path"], "createdTime": datetime.now(timezone.utc).isoformat(), "moves": []}
        self.reply(200, FILES[q["id"]])


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Proxy)
    server.tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    server.tls.load_cert_chain(sys.argv[2], sys.argv[3])
    server.serve_forever()
