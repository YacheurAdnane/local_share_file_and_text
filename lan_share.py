#!/usr/bin/env python3
"""
LAN Drop - make a folder on THIS computer browsable and downloadable to others
on the same network. No upload, no copying, no zipping.

The computer that has the files runs this script and points it at a folder.
That folder becomes a live, browsable share: everyone who opens the link can
walk through it and download any file directly - the bytes are read straight
from the original files on demand.

RUN (on the computer that has the files):
    python3 lan_share.py ./carla                 share a folder, browsable by all
    python3 lan_share.py ~/a ~/b                  share several folders/files
    python3 lan_share.py ./carla --password=lab3  require a password to enter
    python3 lan_share.py ./carla --port=9000      use a different port

Then:
  - Give the http://<your-ip>:8000 link it prints to the other PCs.
  - They enter their name (and password, if set), browse the folder, and
    download whatever they want.

Only the computer running this script can browse its WHOLE disk (to add more
shares). Everyone else can only see and download inside the folders you shared.

Pure standard library. Python 3.7+. For trusted local networks.
"""

import json
import os
import sys
import time
import threading
import uuid
import socket
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _ChunkedWriter:
    """Wraps the response stream so zipfile can write to it as HTTP chunked output."""
    def __init__(self, wfile):
        self.wfile = wfile
        self.count = 0
    def write(self, data):
        if not data:
            return 0
        if not isinstance(data, (bytes, bytearray)):
            data = bytes(data)
        n = len(data)
        self.wfile.write(b"%X\r\n" % n)
        self.wfile.write(data)
        self.wfile.write(b"\r\n")
        self.count += n
        return n
    def tell(self):
        return self.count
    def flush(self):
        try:
            self.wfile.flush()
        except Exception:
            pass
    def seekable(self):
        return False

# ---- command line ----
PORT = 8000
PASSWORD = ""
_paths = []
for _a in sys.argv[1:]:
    if _a in ("-h", "--help"):
        print(__doc__)
        sys.exit(0)
    elif _a.startswith("--password="):
        PASSWORD = _a.split("=", 1)[1]
    elif _a.startswith("--port="):
        try:
            PORT = int(_a.split("=", 1)[1])
        except ValueError:
            pass
    else:
        _paths.append(_a)

SHARE_PATHS = [os.path.abspath(os.path.expanduser(p)) for p in _paths]
# where the host's "add more" file browser opens first
if SHARE_PATHS and os.path.isdir(SHARE_PATHS[0]):
    START_DIR = SHARE_PATHS[0]
elif SHARE_PATHS:
    START_DIR = os.path.dirname(SHARE_PATHS[0]) or os.path.expanduser("~")
else:
    START_DIR = os.path.expanduser("~")
if not os.path.isdir(START_DIR):
    START_DIR = os.path.expanduser("~")

LONGPOLL_SECONDS = 20
OFFLINE_AFTER = 30
MAX_EVENTS = 4000

# where client-uploaded files are stored (the only things ever copied)
UPLOAD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lan_share_uploads")

# ---- single shared space (anyone can share; anyone can download) ----
space = {"seq": 0, "events": [], "shares": {}, "users": {}, "password": PASSWORD}
lock = threading.Lock()


def add_event(ev):
    space["seq"] += 1
    ev["seq"] = space["seq"]
    ev["time"] = time.time()
    space["events"].append(ev)
    if len(space["events"]) > MAX_EVENTS:
        space["events"] = space["events"][-MAX_EVENTS:]
    return ev


def add_share(base_path, sender, sender_id="", uploaded=False, display_name=None):
    """Register a file or folder as a share. Folders are browsable; nothing is enumerated up front."""
    base_path = os.path.abspath(os.path.expanduser(base_path))
    if not os.path.exists(base_path):
        return None, "That path does not exist."
    sid = uuid.uuid4().hex
    if os.path.isfile(base_path):
        try:
            size = os.path.getsize(base_path)
        except Exception:
            return None, "Cannot read that file."
        share = {"kind": "file", "name": display_name or os.path.basename(base_path),
                 "base": base_path, "size": size, "sender": sender,
                 "senderId": sender_id, "uploaded": uploaded}
    else:
        name = display_name or os.path.basename(base_path.rstrip("/\\")) or base_path
        share = {"kind": "folder", "name": name, "base": base_path, "size": 0,
                 "sender": sender, "senderId": sender_id, "uploaded": False}
    space["shares"][sid] = share
    add_event({"type": "share", "shareId": sid, "kind": share["kind"], "name": share["name"],
               "size": share["size"], "sender": sender, "senderId": sender_id})
    return sid, None


def online_users():
    cutoff = time.time() - OFFLINE_AFTER
    return [{"id": cid, "name": u["name"]}
            for cid, u in space["users"].items() if u["last"] >= cutoff]


def within(base_real, target_real):
    return target_real == base_real or target_real.startswith(base_real + os.sep)


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip


def janitor():
    while True:
        time.sleep(5)
        with lock:
            cutoff = time.time() - OFFLINE_AFTER
            gone = [cid for cid, u in space["users"].items() if u["last"] < cutoff]
            for cid in gone:
                uname = space["users"][cid]["name"]
                del space["users"][cid]
                add_event({"type": "system", "text": uname + " left"})


class Handler(BaseHTTPRequestHandler):
    server_version = "LANDrop/3.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def is_local(self):
        ip = self.client_address[0]
        return ip in ("127.0.0.1", "::1") or ip.startswith("::ffff:127.")

    def _send_json(self, obj, status=200):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def _send_html(self, text):
        data = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def _read_body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        return self.rfile.read(length) if length else b""

    def _query(self):
        return urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)

    def _member(self, cid):
        return cid in space["users"]

    # ---- routing ----
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send_html(HTML_PAGE)
        elif path == "/api/info":
            self._send_json({"ok": True, "hasPassword": bool(space["password"])})
        elif path == "/api/poll":
            self.handle_poll()
        elif path == "/api/ls":
            self.handle_ls()
        elif path == "/api/get":
            self.handle_get()
        elif path == "/api/zip":
            self.handle_zip()
        elif path == "/api/browse":
            self.handle_browse()
        else:
            self._send_json({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/join":
            self.handle_join()
        elif path == "/api/chat":
            self.handle_chat()
        elif path == "/api/share":
            self.handle_share()
        elif path == "/api/upload":
            self.handle_upload()
        elif path == "/api/setpassword":
            self.handle_setpassword()
        elif path == "/api/unshare":
            self.handle_unshare()
        elif path == "/api/leave":
            self.handle_leave()
        else:
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
                if length:
                    self.rfile.read(length)
            except Exception:
                pass
            self._send_json({"ok": False, "error": "not found"}, 404)

    # ---- session ----
    def handle_join(self):
        try:
            d = json.loads(self._read_body() or b"{}")
        except Exception:
            return self._send_json({"ok": False, "error": "Bad request."}, 400)
        name = (d.get("name") or "").strip()[:40]
        password = d.get("password") or ""
        if not name:
            return self._send_json({"ok": False, "error": "Enter your name."})
        if space["password"] and password != space["password"]:
            return self._send_json({"ok": False, "error": "Wrong password."})
        with lock:
            cid = uuid.uuid4().hex
            space["users"][cid] = {"name": name, "last": time.time()}
            add_event({"type": "system", "text": name + " joined"})
        return self._send_json({"ok": True, "clientId": cid,
                                "isHost": self.is_local(), "startDir": START_DIR})

    def handle_chat(self):
        try:
            d = json.loads(self._read_body() or b"{}")
        except Exception:
            return self._send_json({"ok": False, "error": "Bad request."}, 400)
        cid = d.get("clientId") or ""
        text = (d.get("text") or "").strip()[:2000]
        if not text:
            return self._send_json({"ok": False, "error": "Empty message."})
        with lock:
            if not self._member(cid):
                return self._send_json({"ok": False, "error": "Not joined."}, 403)
            space["users"][cid]["last"] = time.time()
            sender = space["users"][cid]["name"]
            add_event({"type": "chat", "sender": sender, "senderId": cid, "text": text})
        return self._send_json({"ok": True})

    def handle_leave(self):
        try:
            d = json.loads(self._read_body() or b"{}")
        except Exception:
            d = {}
        cid = d.get("clientId") or ""
        with lock:
            if self._member(cid):
                uname = space["users"][cid]["name"]
                del space["users"][cid]
                add_event({"type": "system", "text": uname + " left"})
        return self._send_json({"ok": True})

    def handle_poll(self):
        q = self._query()
        cid = q.get("client", [""])[0]
        try:
            since = int(q.get("since", ["0"])[0])
        except ValueError:
            since = 0
        deadline = time.time() + LONGPOLL_SECONDS
        while True:
            with lock:
                if not self._member(cid):
                    return self._send_json({"ok": False, "error": "Not joined."}, 403)
                space["users"][cid]["last"] = time.time()
                new_events = [e for e in space["events"] if e["seq"] > since]
                users = online_users()
            if new_events or time.time() >= deadline:
                return self._send_json({"ok": True, "events": new_events, "users": users})
            time.sleep(0.4)

    # ---- browse inside a shared folder (any joined user, sandboxed to the share) ----
    def handle_ls(self):
        q = self._query()
        cid = q.get("client", [""])[0]
        sid = q.get("share", [""])[0]
        sub = q.get("sub", [""])[0]
        with lock:
            if not self._member(cid):
                return self._send_json({"ok": False, "error": "Not joined."}, 403)
            share = space["shares"].get(sid)
        if not share or share["kind"] != "folder":
            return self._send_json({"ok": False, "error": "Not a shared folder."}, 404)
        base_real = os.path.realpath(share["base"])
        target = os.path.realpath(os.path.join(base_real, sub))
        if not within(base_real, target):
            return self._send_json({"ok": False, "error": "Invalid path."}, 403)
        if not os.path.isdir(target):
            return self._send_json({"ok": False, "error": "Folder not found."}, 404)
        try:
            names = os.listdir(target)
        except Exception:
            return self._send_json({"ok": False, "error": "Cannot open that folder."})
        entries = []
        for name in names:
            if name.startswith("."):
                continue
            full = os.path.join(target, name)
            try:
                is_dir = os.path.isdir(full)
                size = 0 if is_dir else os.path.getsize(full)
            except Exception:
                continue
            rel = os.path.relpath(full, base_real).replace(os.sep, "/")
            entries.append({"name": name, "isDir": is_dir, "size": size, "sub": rel})
        entries.sort(key=lambda e: (not e["isDir"], e["name"].lower()))
        cur = os.path.relpath(target, base_real).replace(os.sep, "/")
        if cur == ".":
            cur = ""
        parent = "" if not cur else "/".join(cur.split("/")[:-1])
        return self._send_json({"ok": True, "share": sid, "name": share["name"],
                                "sub": cur, "parent": parent, "entries": entries})

    def handle_get(self):
        q = self._query()
        cid = q.get("client", [""])[0]
        sid = q.get("share", [""])[0]
        sub = q.get("sub", [""])[0]
        with lock:
            if not self._member(cid):
                return self._send_json({"ok": False, "error": "Not joined."}, 403)
            share = space["shares"].get(sid)
        if not share:
            return self._send_json({"ok": False, "error": "Not found."}, 404)
        if share["kind"] == "file" and not sub:
            target = os.path.realpath(share["base"])
        else:
            base_real = os.path.realpath(share["base"])
            target = os.path.realpath(os.path.join(base_real, sub))
            if not within(base_real, target):
                return self._send_json({"ok": False, "error": "Invalid path."}, 403)
        if not os.path.isfile(target):
            return self._send_json({"ok": False, "error": "File is no longer available."}, 404)
        name = os.path.basename(target)
        try:
            size = os.path.getsize(target)
        except Exception:
            return self._send_json({"ok": False, "error": "File is no longer available."}, 404)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + urllib.parse.quote(name))
        self.end_headers()
        try:
            with open(target, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except Exception:
            pass

    def handle_zip(self):
        """Stream an entire shared folder (or a subfolder) as a .zip, structure preserved."""
        q = self._query()
        cid = q.get("client", [""])[0]
        sid = q.get("share", [""])[0]
        sub = q.get("sub", [""])[0]
        with lock:
            if not self._member(cid):
                return self._send_json({"ok": False, "error": "Not joined."}, 403)
            share = space["shares"].get(sid)
        if not share or share["kind"] != "folder":
            return self._send_json({"ok": False, "error": "Not a shared folder."}, 404)
        base_real = os.path.realpath(share["base"])
        target = os.path.realpath(os.path.join(base_real, sub))
        if not within(base_real, target):
            return self._send_json({"ok": False, "error": "Invalid path."}, 403)
        if not os.path.isdir(target):
            return self._send_json({"ok": False, "error": "Folder not found."}, 404)
        top = os.path.basename(target) or share["name"] or "folder"
        zipname = top + ".zip"

        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + urllib.parse.quote(zipname))
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        cw = _ChunkedWriter(self.wfile)
        try:
            # ZIP_STORED = no compression: fast, and just packages the tree as-is
            with zipfile.ZipFile(cw, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
                for root, dirs, files in os.walk(target):
                    dirs[:] = [d for d in dirs if not d.startswith(".")]
                    for fn in sorted(files):
                        if fn.startswith("."):
                            continue
                        full = os.path.join(root, fn)
                        try:
                            if os.path.islink(full) and not within(base_real, os.path.realpath(full)):
                                continue
                            if not os.path.isfile(full):
                                continue
                            arc = top + "/" + os.path.relpath(full, target).replace(os.sep, "/")
                            zf.write(full, arc)
                        except Exception:
                            continue
        except Exception:
            return  # client disconnected mid-stream
        try:
            self.wfile.write(b"0\r\n\r\n")
        except Exception:
            pass

    # ---- host only: browse the whole disk to choose what to share ----
    def handle_browse(self):
        if not self.is_local():
            return self._send_json({"ok": False, "error": "Only the host can browse files."}, 403)
        q = self._query()
        path = q.get("path", [""])[0] or START_DIR
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.isdir(path):
            parent = os.path.dirname(path)
            path = parent if os.path.isdir(parent) else START_DIR
        try:
            names = os.listdir(path)
        except Exception:
            return self._send_json({"ok": False, "error": "Cannot open that folder."})
        entries = []
        for name in names:
            if name.startswith("."):
                continue
            full = os.path.join(path, name)
            try:
                is_dir = os.path.isdir(full)
                size = 0 if is_dir else os.path.getsize(full)
            except Exception:
                continue
            entries.append({"name": name, "isDir": is_dir, "size": size, "full": full})
        entries.sort(key=lambda e: (not e["isDir"], e["name"].lower()))
        parent = os.path.dirname(path)
        if parent == path:
            parent = ""
        return self._send_json({"ok": True, "path": path, "parent": parent, "entries": entries})

    def handle_share(self):
        if not self.is_local():
            return self._send_json({"ok": False, "error": "Only the host can share files."}, 403)
        try:
            d = json.loads(self._read_body() or b"{}")
        except Exception:
            return self._send_json({"ok": False, "error": "Bad request."}, 400)
        cid = d.get("clientId") or ""
        path = d.get("path") or ""
        with lock:
            sender = space["users"][cid]["name"] if self._member(cid) else "host"
            sid, err = add_share(path, sender, sender_id=cid)
        if err:
            return self._send_json({"ok": False, "error": err})
        return self._send_json({"ok": True, "shareId": sid})

    def handle_upload(self):
        """Any joined user can share a file from their own machine by uploading it here."""
        q = self._query()
        cid = q.get("client", [""])[0]
        raw_name = urllib.parse.unquote(q.get("name", ["file"])[0])[:200] or "file"
        safe = raw_name.replace("/", "_").replace("\\", "_")
        with lock:
            if not self._member(cid):
                return self._send_json({"ok": False, "error": "Not joined."}, 403)
            sender = space["users"][cid]["name"]
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        fid = uuid.uuid4().hex
        disk_path = os.path.join(UPLOAD_DIR, fid + "_" + safe)
        length = int(self.headers.get("Content-Length", 0) or 0)
        remaining, written = length, 0
        try:
            with open(disk_path, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
                    written += len(chunk)
        except Exception:
            try:
                os.remove(disk_path)
            except Exception:
                pass
            return self._send_json({"ok": False, "error": "Upload failed."}, 500)
        with lock:
            sid, err = add_share(disk_path, sender, sender_id=cid, uploaded=True, display_name=safe)
        if err:
            try:
                os.remove(disk_path)
            except Exception:
                pass
            return self._send_json({"ok": False, "error": err})
        return self._send_json({"ok": True, "shareId": sid})

    def handle_setpassword(self):
        if not self.is_local():
            return self._send_json({"ok": False, "error": "Only the host can set the password."}, 403)
        try:
            d = json.loads(self._read_body() or b"{}")
        except Exception:
            d = {}
        with lock:
            space["password"] = (d.get("password") or "")[:100]
        return self._send_json({"ok": True, "hasPassword": bool(space["password"])})

    def handle_unshare(self):
        try:
            d = json.loads(self._read_body() or b"{}")
        except Exception:
            d = {}
        cid = d.get("clientId") or ""
        sid = d.get("shareId") or ""
        with lock:
            share = space["shares"].get(sid)
            if not share:
                return self._send_json({"ok": True})
            # the host (on this computer) can remove anything; otherwise only your own share
            if not self.is_local() and share.get("senderId") != cid:
                return self._send_json({"ok": False, "error": "You can only remove your own shares."}, 403)
            uploaded_path = share["base"] if share.get("uploaded") else None
            del space["shares"][sid]
            add_event({"type": "unshare", "shareId": sid})
        if uploaded_path:
            try:
                os.remove(uploaded_path)
            except Exception:
                pass
        return self._send_json({"ok": True})


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>LAN Drop</title>
<style>
:root{
  --bg:#E7EBEF; --panel:#FFFFFF; --ink:#15242C; --muted:#62727B; --faint:#8A99A1;
  --line:#D6DDE2; --line-soft:#E6EBEE; --signal:#E8512B; --signal-ink:#B43A1B;
  --signal-tint:#FCEDE8; --ok:#1F9E6F; --radius:14px;
  --mono:ui-monospace,"SF Mono","Cascadia Code",Menlo,Consolas,monospace;
  --sans:system-ui,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
}
*{box-sizing:border-box}
html,body{margin:0;height:100%}
body{font-family:var(--sans);background:var(--bg);color:var(--ink);-webkit-font-smoothing:antialiased}
.hidden{display:none!important}
.mono{font-family:var(--mono)}
button{font-family:inherit;cursor:pointer}
input{font-family:inherit}
:focus-visible{outline:2px solid var(--signal);outline-offset:2px}

.gate{min-height:100%;display:flex;flex-direction:column;align-items:center;justify-content:center;padding:24px;gap:18px}
.gate-card{background:var(--panel);width:100%;max-width:380px;border:1px solid var(--line);border-radius:18px;padding:26px;box-shadow:0 18px 50px -28px rgba(20,40,55,.4)}
.brand{display:flex;align-items:center;gap:10px;font-weight:680;font-size:19px;letter-spacing:-.01em}
.brand-mark{width:14px;height:14px;border-radius:4px;background:var(--signal);box-shadow:0 0 0 4px var(--signal-tint)}
.gate-sub{color:var(--muted);font-size:13.5px;line-height:1.5;margin:12px 0 18px}
.field{display:block;margin-bottom:13px}
.field span{display:block;font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:var(--faint);margin-bottom:6px;font-weight:600}
.field input{width:100%;padding:11px 13px;border:1px solid var(--line);border-radius:10px;font-size:15px;background:#FBFCFD;color:var(--ink);transition:border-color .15s,box-shadow .15s}
.field input:focus{outline:none;border-color:var(--signal);box-shadow:0 0 0 3px var(--signal-tint)}
.btn-primary{width:100%;background:var(--signal);color:#fff;border:none;padding:12px;border-radius:10px;font-size:15px;font-weight:620;letter-spacing:.01em;transition:transform .06s,background .15s}
.btn-primary:hover{background:#d8471f}
.btn-primary:active{transform:translateY(1px)}
.btn-primary[disabled]{opacity:.6;cursor:default}
.btn-primary.small{width:auto;padding:11px 16px;font-size:14px}
.btn-primary.tiny{width:auto;padding:8px 12px;font-size:12.5px}
.gate-msg{margin-top:12px;font-size:13px;color:var(--signal-ink);min-height:18px}
.gate-foot{color:var(--faint);font-size:12px;max-width:380px;text-align:center;line-height:1.5}

.app{height:100%;display:flex;flex-direction:column}
.bar{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px 18px;background:var(--panel);border-bottom:1px solid var(--line)}
.bar-left{display:flex;align-items:center;gap:9px;min-width:0}
.dot-live{width:9px;height:9px;border-radius:50%;background:var(--ok);box-shadow:0 0 0 3px rgba(31,158,111,.16);animation:pulse 2.4s infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.45}}
.role-tag{font-size:10px;letter-spacing:.08em;text-transform:uppercase;color:var(--signal-ink);background:var(--signal-tint);border:1px solid #F3D7CC;padding:2px 7px;border-radius:999px;font-weight:700}
.brand-mini{font-size:14px;font-weight:680;letter-spacing:-.01em}
.bar-right{display:flex;align-items:center;gap:12px}
.users{display:flex;align-items:center;gap:6px;flex-wrap:wrap;justify-content:flex-end}
.user-chip{display:flex;align-items:center;gap:5px;background:#F1F4F6;border:1px solid var(--line-soft);padding:3px 9px 3px 7px;border-radius:999px;font-size:12px}
.user-chip .ud{width:6px;height:6px;border-radius:50%;background:var(--ok)}
.you{color:var(--faint)}
.btn-ghost{background:transparent;border:1px solid var(--line);color:var(--muted);padding:7px 12px;border-radius:9px;font-size:13px;transition:border-color .15s,color .15s}
.btn-ghost:hover{border-color:var(--signal);color:var(--signal)}

.tabs{display:none}
.workspace{flex:1;min-height:0;display:grid;grid-template-columns:1.35fr 1fr;gap:14px;padding:14px;max-width:1180px;width:100%;margin:0 auto}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);display:flex;flex-direction:column;min-height:0;overflow:hidden}
.panel-head{display:flex;align-items:baseline;gap:10px;padding:15px 18px 12px;border-bottom:1px solid var(--line-soft)}
.panel-head h2{margin:0;font-size:14px;font-weight:660;letter-spacing:.01em}
.panel-head .hint{font-size:12px;color:var(--faint)}

/* host: add more shares from disk */
.share-panel{margin:12px 16px 4px;border:1px solid var(--line);border-radius:12px;background:#FAFBFC;overflow:hidden}
.share-head{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap;padding:11px 13px 8px}
.share-title{font-size:13px;font-weight:660}
.share-note{font-size:11px;color:var(--faint)}
.path-bar{display:flex;gap:6px;padding:0 13px}
.path-input{flex:1;min-width:0;padding:7px 10px;border:1px solid var(--line);border-radius:8px;font-size:12px;background:#fff;color:var(--ink)}
.path-input:focus{outline:none;border-color:var(--signal);box-shadow:0 0 0 3px var(--signal-tint)}
.mini{flex:none;border:1px solid var(--line);background:#fff;color:var(--muted);border-radius:8px;padding:7px 10px;font-size:13px;line-height:1}
.mini:hover{border-color:var(--signal);color:var(--signal)}
.mini[disabled]{opacity:.4;cursor:default}
.browse-actions{padding:8px 13px 4px}

.browse-list{max-height:200px;overflow:auto;padding:6px 8px 10px;display:flex;flex-direction:column;gap:2px}
.brow{display:flex;align-items:center;gap:9px;padding:7px 8px;border-radius:8px;font-size:13px}
.brow:hover{background:#EFF3F5}
.brow .bi{width:18px;text-align:center;flex:none}
.brow .bn{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.brow.dir .bn{cursor:pointer;font-weight:560}
.brow.dir .bn:hover{color:var(--signal);text-decoration:underline}
.brow .bsz{font-family:var(--mono);font-size:11px;color:var(--faint);flex:none;min-width:54px;text-align:right}
.brow .bget{flex:none;border:1px solid var(--line);background:#fff;color:var(--signal);border-radius:7px;padding:4px 10px;font-size:12px;text-decoration:none}
.brow .bget:hover{background:var(--signal);color:#fff;border-color:var(--signal)}
.browse-empty{padding:12px;color:var(--faint);font-size:12.5px;text-align:center}

/* shared items list */
.shares{flex:1;min-height:0;overflow:auto;padding:10px 16px 16px;display:flex;flex-direction:column;gap:10px}
.share-card{border:1px solid var(--line-soft);border-radius:11px;background:#fff;overflow:hidden;animation:rise .25s ease}
@keyframes rise{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
.share-row{display:flex;align-items:center;gap:12px;padding:11px 13px}
.file-ic{width:34px;height:40px;flex:none;border-radius:5px;border:1.5px solid var(--line);position:relative;background:#F7F9FA}
.file-ic::after{content:"";position:absolute;top:-1px;right:-1px;border-width:0 10px 10px 0;border-style:solid;border-color:#fff var(--line)}
.folder-ic{background:#FFF6E9;border-color:#E7D2A8}
.folder-ic::after{border-color:#FFF6E9 #E7D2A8}
.file-meta{min-width:0;flex:1}
.file-name{font-size:14px;font-weight:580;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.file-sub{font-size:11.5px;color:var(--faint);margin-top:3px}
.dl{flex:none;background:var(--signal);color:#fff;border:none;border-radius:8px;padding:8px 14px;font-size:13px;font-weight:580;text-decoration:none;display:inline-flex;align-items:center;gap:6px;transition:background .15s,transform .06s}
.dl:hover{background:#d8471f}
.dl:active{transform:translateY(1px)}
.open-btn{flex:none;background:#fff;border:1px solid var(--line);color:var(--muted);border-radius:8px;padding:8px 14px;font-size:13px;font-weight:560;transition:border-color .15s,color .15s}
.open-btn:hover{border-color:var(--signal);color:var(--signal)}
.file-remove{flex:none;border:none;background:none;color:var(--faint);font-size:18px;line-height:1;padding:2px 6px}
.file-remove:hover{color:var(--signal)}
.share-browse{border-top:1px solid var(--line-soft);background:#FAFBFC}
.bcrumb{display:flex;align-items:center;gap:8px;padding:9px 12px 4px}
.crumb{font-size:12px;color:var(--muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-family:var(--mono)}
.empty{padding:18px;color:var(--faint);font-size:13px;text-align:center}

.chat-log{flex:1;min-height:0;overflow:auto;padding:14px 16px;display:flex;flex-direction:column;gap:9px}
.msg{max-width:78%;padding:9px 12px;border-radius:13px;font-size:14px;line-height:1.42;word-wrap:break-word;overflow-wrap:anywhere}
.msg .who{font-size:11px;color:var(--faint);margin-bottom:3px;font-weight:600}
.msg.them{align-self:flex-start;background:#F1F4F6;border:1px solid var(--line-soft);border-bottom-left-radius:5px}
.msg.me{align-self:flex-end;background:var(--signal-tint);border:1px solid #F3D7CC;border-bottom-right-radius:5px}
.msg .mtime{font-family:var(--mono);font-size:10px;color:var(--faint);margin-top:4px}
.sys{align-self:center;font-size:12px;color:var(--faint);background:#EEF1F3;padding:4px 11px;border-radius:999px;text-align:center}
.sys-share{align-self:stretch;display:flex;align-items:center;gap:10px;justify-content:space-between;background:#F7F2EE;border:1px solid #F0DFD6;border-radius:10px;padding:8px 11px;font-size:12.5px;color:var(--muted)}
.sys-share .ss-text{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sys-share .ss-dl{flex:none;color:var(--signal);text-decoration:none;font-weight:620;font-size:12px;border:1px solid #F3D7CC;background:var(--signal-tint);padding:5px 11px;border-radius:7px}
.sys-share .ss-dl:hover{background:var(--signal);color:#fff;border-color:var(--signal)}
.dl.zip{background:#fff;color:var(--signal);border:1px solid var(--line)}
.dl.zip:hover{background:var(--signal);color:#fff;border-color:var(--signal)}
.crumb-zip{flex:none;margin-left:auto;border:1px solid var(--line);background:#fff;color:var(--signal);border-radius:7px;padding:5px 10px;font-size:12px;text-decoration:none;font-weight:560}
.crumb-zip:hover{background:var(--signal);color:#fff;border-color:var(--signal)}

/* host password setter */
.pass-row{display:flex;gap:6px;padding:6px 13px 4px}
.pass-row .path-input{font-family:var(--sans);font-size:12px}

/* per-sharer color */
.share-card{border-left-width:3px}
.sender-name{font-weight:600}
.cdot{width:8px;height:8px;border-radius:50%;flex:none;display:inline-block}

/* sharing files via chat */
.chat-panel{position:relative}
.chat-panel.drag{outline:2px dashed var(--signal);outline-offset:-6px}
.chat-drop{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;background:rgba(232,81,43,.06);color:var(--signal-ink);font-weight:620;font-size:15px;pointer-events:none;z-index:5}
.attach-btn{flex:none;width:38px;height:38px;border-radius:10px;border:1px solid var(--line);background:#fff;color:var(--muted);font-size:20px;line-height:1;display:flex;align-items:center;justify-content:center;transition:border-color .15s,color .15s}
.attach-btn:hover{border-color:var(--signal);color:var(--signal)}
.uploads{display:flex;flex-direction:column;gap:7px;padding:0 14px;max-height:120px;overflow:auto}
.uploads:empty{display:none}
.uprow{background:#FAFBFC;border:1px solid var(--line-soft);border-radius:9px;padding:8px 10px}
.uprow.fail{border-color:var(--signal)}
.uprow .uphead{display:flex;justify-content:space-between;gap:10px;font-size:12.5px;margin-bottom:6px}
.uprow .upname{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.uprow .uppct{font-family:var(--mono);font-size:11px;color:var(--signal-ink);flex:none}
.uprow .upbar{height:5px;background:#E9EDF0;border-radius:3px;overflow:hidden}
.uprow .upfill{height:100%;width:0;background:var(--signal);transition:width .15s}
.chat-input{display:flex;gap:9px;padding:12px 14px;border-top:1px solid var(--line-soft)}
.chat-input input{flex:1;padding:11px 13px;border:1px solid var(--line);border-radius:10px;font-size:14.5px;background:#FBFCFD;transition:border-color .15s,box-shadow .15s}
.chat-input input:focus{outline:none;border-color:var(--signal);box-shadow:0 0 0 3px var(--signal-tint)}

.toast{position:fixed;left:50%;bottom:22px;transform:translateX(-50%) translateY(12px);background:var(--ink);color:#fff;padding:10px 16px;border-radius:10px;font-size:13.5px;opacity:0;transition:opacity .2s,transform .2s;pointer-events:none;z-index:50;max-width:90%;text-align:center}
.toast.show{opacity:1;transform:translateX(-50%) translateY(0)}

@media (prefers-reduced-motion: reduce){*{animation:none!important;transition:none!important}}

@media (max-width:820px){
  .tabs{display:flex;background:var(--panel);border-bottom:1px solid var(--line)}
  .tab{flex:1;background:none;border:none;padding:12px;font-size:14px;font-weight:560;color:var(--muted);border-bottom:2px solid transparent}
  .tab.active{color:var(--signal);border-bottom-color:var(--signal)}
  .workspace{grid-template-columns:1fr;padding:10px;gap:10px}
  .workspace .chat-panel{display:none}
  .workspace[data-active="chat"] .files-panel{display:none}
  .workspace[data-active="chat"] .chat-panel{display:flex}
  .bar-right .users{display:none}
}
</style>
</head>
<body>

<div id="gate" class="gate">
  <div class="gate-card">
    <div class="brand"><span class="brand-mark"></span> LAN Drop</div>
    <p class="gate-sub">Browse and download files shared from another computer on the same network.</p>
    <label class="field"><span>Your name</span><input id="f-name" maxlength="40" placeholder="e.g. Adnane" autocomplete="off"></label>
    <label class="field" id="pass-field"><span>Password</span><input id="f-pass" type="password" maxlength="100" placeholder="leave blank if none" autocomplete="off"></label>
    <button id="f-join" class="btn-primary">Enter</button>
    <div id="gate-msg" class="gate-msg"></div>
  </div>
  <div class="gate-foot">Files are never uploaded. You download them straight from the host computer, which must stay running while you transfer.</div>
</div>

<div id="app" class="app hidden">
  <header class="bar">
    <div class="bar-left">
      <span class="dot-live"></span>
      <span id="role-tag" class="role-tag hidden">host</span>
      <span class="brand-mini">LAN Drop</span>
    </div>
    <div class="bar-right">
      <div id="users" class="users"></div>
      <button id="leave" class="btn-ghost">Leave</button>
    </div>
  </header>

  <div class="tabs">
    <button class="tab active" data-tab="files">Files</button>
    <button class="tab" data-tab="chat">Chat</button>
  </div>

  <main class="workspace" data-active="files">
    <section class="panel files-panel">
      <div class="panel-head"><h2>Shared files</h2><span class="hint" id="files-hint">browse a folder and download what you need</span></div>

      <div id="share-panel" class="share-panel hidden">
        <div class="share-head">
          <span class="share-title">Add more from this computer</span>
          <span class="share-note">share a whole folder in one click &mdash; nothing is copied</span>
        </div>
        <div class="path-bar">
          <button id="up-btn" class="mini" title="Up one folder">&#8593;</button>
          <input id="path-input" class="path-input mono" spellcheck="false" autocomplete="off">
          <button id="go-btn" class="mini">Go</button>
        </div>
        <div class="browse-actions">
          <button id="share-folder" class="btn-primary tiny">Share this whole folder</button>
        </div>
        <div class="pass-row">
          <input id="room-pass" class="path-input" type="text" maxlength="100" placeholder="set a room password (blank = open)" autocomplete="off">
          <button id="set-pass" class="mini">Set</button>
        </div>
        <div id="browse-list" class="browse-list"></div>
      </div>

      <div id="shares" class="shares"></div>
      <div id="file-empty" class="empty">Nothing shared yet.</div>
    </section>

    <section class="panel chat-panel" id="chat-panel">
      <div class="panel-head"><h2>Chat</h2><span class="hint">drop a file here to share it</span></div>
      <div id="chat-log" class="chat-log"></div>
      <div id="uploads" class="uploads"></div>
      <div class="chat-input">
        <input id="chat-file" type="file" multiple hidden>
        <button id="attach" class="attach-btn" title="Share a file">+</button>
        <input id="chat-text" maxlength="2000" placeholder="Message everyone" autocomplete="off">
        <button id="chat-send" class="btn-primary small">Send</button>
      </div>
      <div id="chat-drop" class="chat-drop hidden">Drop files to share</div>
    </section>
  </main>
</div>

<script>
var S = { name:null, clientId:null, lastSeq:0, alive:false, seen:{}, isHost:false,
          browsePath:"", browseParent:"", shareCount:0 };
function el(id){ return document.getElementById(id); }

function fmtSize(n){
  if(n < 1024) return n + " B";
  if(n < 1048576) return (n/1024).toFixed(1) + " KB";
  if(n < 1073741824) return (n/1048576).toFixed(1) + " MB";
  return (n/1073741824).toFixed(2) + " GB";
}
function fmtTime(t){ var d=new Date(t*1000); return d.toLocaleTimeString([], {hour:"2-digit", minute:"2-digit"}); }
function esc(s){ var d=document.createElement("div"); d.textContent = s==null?"":String(s); return d.innerHTML; }

var toastT;
function toast(msg){
  var t = el("toast");
  if(!t){ t=document.createElement("div"); t.id="toast"; t.className="toast"; document.body.appendChild(t); }
  t.textContent = msg; t.classList.add("show");
  clearTimeout(toastT); toastT = setTimeout(function(){ t.classList.remove("show"); }, 2600);
}

async function checkPassword(){
  try{
    var r = await fetch("/api/info"); var d = await r.json();
    if(d.ok && !d.hasPassword){ el("pass-field").classList.add("hidden"); }
  }catch(e){}
}

async function join(){
  var name = el("f-name").value.trim();
  var password = el("f-pass").value;
  var msg = el("gate-msg"); msg.textContent = "";
  if(!name){ msg.textContent = "Enter your name."; return; }
  var btn = el("f-join"); btn.disabled = true; btn.textContent = "Connecting...";
  try{
    var r = await fetch("/api/join", {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({name:name, password:password})});
    var d = await r.json();
    if(!d.ok){ msg.textContent = d.error || "Could not join."; btn.disabled=false; btn.textContent="Enter"; return; }
    S.name=name; S.clientId=d.clientId; S.lastSeq=0; S.alive=true; S.seen={}; S.shareCount=0; S.isHost=!!d.isHost;
    el("chat-log").innerHTML=""; el("shares").innerHTML=""; el("file-empty").style.display="";
    if(S.isHost){
      el("role-tag").classList.remove("hidden");
      el("share-panel").classList.remove("hidden");
      el("files-hint").textContent = "browse a folder and download, or add more shares below";
      browseTo(d.startDir || "");
    } else {
      el("role-tag").classList.add("hidden");
      el("share-panel").classList.add("hidden");
      el("files-hint").textContent = "browse a folder and download what you need";
    }
    document.querySelector(".workspace").dataset.active = "files";
    document.querySelectorAll(".tab").forEach(function(x){ x.classList.remove("active"); });
    var ft = document.querySelector('.tab[data-tab="files"]'); if(ft) ft.classList.add("active");
    el("gate").classList.add("hidden"); el("app").classList.remove("hidden");
    pollLoop();
  }catch(e){
    msg.textContent = "Cannot reach the server."; btn.disabled=false; btn.textContent="Enter";
  }
}

function userColor(seed){
  seed = String(seed || "");
  var h = 0;
  for(var i=0;i<seed.length;i++){ h = (h*31 + seed.charCodeAt(i)) % 360; }
  return "hsl(" + h + ",58%,42%)";
}

function renderUsers(users){
  var box = el("users"); box.innerHTML = "";
  users.forEach(function(u){
    var col = userColor(u.id);
    var c = document.createElement("span"); c.className="user-chip";
    c.innerHTML = '<span class="cdot" style="background:'+col+'"></span>' + esc(u.name) +
                  (u.id===S.clientId ? ' <span class="you">(you)</span>' : '');
    box.appendChild(c);
  });
}

function addChat(ev){
  var log = el("chat-log");
  var mine = ev.senderId === S.clientId;
  var m = document.createElement("div"); m.className = "msg " + (mine?"me":"them");
  m.innerHTML = (mine ? "" : '<div class="who">'+esc(ev.sender)+'</div>') +
    '<div>'+esc(ev.text)+'</div><div class="mtime">'+fmtTime(ev.time)+'</div>';
  log.appendChild(m); log.scrollTop = log.scrollHeight;
}
function addSystem(ev){
  var log = el("chat-log");
  var s = document.createElement("div"); s.className="sys"; s.textContent = ev.text;
  log.appendChild(s); log.scrollTop = log.scrollHeight;
}

/* ---- shared items ---- */
function getUrl(sid, sub){
  return "/api/get?share=" + encodeURIComponent(sid) + "&client=" + encodeURIComponent(S.clientId) +
         (sub ? "&sub=" + encodeURIComponent(sub) : "");
}
function zipUrl(sid, sub){
  return "/api/zip?share=" + encodeURIComponent(sid) + "&client=" + encodeURIComponent(S.clientId) +
         (sub ? "&sub=" + encodeURIComponent(sub) : "");
}
function addShare(ev){
  el("file-empty").style.display = "none";
  S.shareCount++;
  var box = el("shares");
  var col = userColor(ev.senderId || ev.sender);
  var mine = ev.senderId && ev.senderId === S.clientId;
  var canRemove = S.isHost || mine;
  var who = '<span class="sender-name" style="color:'+col+'">'+esc(ev.sender)+(mine?' (you)':'')+'</span>';
  var removeBtn = canRemove ? '<button class="file-remove" title="Stop sharing">&times;</button>' : '';
  var card = document.createElement("div"); card.className = "share-card"; card.dataset.sid = ev.shareId;
  card.style.borderLeftColor = col;
  if(ev.kind === "folder"){
    card.innerHTML =
      '<div class="share-row">' +
        '<span class="file-ic folder-ic"></span>' +
        '<div class="file-meta"><div class="file-name">'+esc(ev.name)+'</div>' +
          '<div class="file-sub">shared folder &middot; by '+who+'</div></div>' +
        '<a class="dl zip" href="'+zipUrl(ev.shareId,"")+'" download>Download .zip</a>' +
        '<button class="open-btn">Open</button>' + removeBtn +
      '</div>' +
      '<div class="share-browse hidden"></div>';
    var btn = card.querySelector(".open-btn");
    btn.onclick = function(){
      var area = card.querySelector(".share-browse");
      if(area.classList.contains("hidden")){ btn.textContent = "Close"; openFolder(ev.shareId, ""); }
      else { area.classList.add("hidden"); btn.textContent = "Open"; }
    };
  } else {
    card.innerHTML =
      '<div class="share-row">' +
        '<span class="file-ic"></span>' +
        '<div class="file-meta"><div class="file-name">'+esc(ev.name)+'</div>' +
          '<div class="file-sub">'+fmtSize(ev.size)+' &middot; by '+who+'</div></div>' +
        '<a class="dl" href="'+getUrl(ev.shareId,"")+'" download>Download</a>' + removeBtn +
      '</div>';
  }
  if(canRemove){ card.querySelector(".file-remove").onclick = function(){ unshare(ev.shareId); }; }
  box.appendChild(card);
}
function addShareChat(ev){
  var log = el("chat-log");
  var col = userColor(ev.senderId || ev.sender);
  var wrap = document.createElement("div"); wrap.className = "sys-share"; wrap.dataset.sid = ev.shareId;
  var icon = ev.kind === "folder" ? "&#128193;" : "&#128196;";
  var href = ev.kind === "folder" ? zipUrl(ev.shareId, "") : getUrl(ev.shareId, "");
  var label = ev.kind === "folder" ? "Download .zip" : "Download";
  wrap.innerHTML = '<span class="ss-text"><span class="cdot" style="background:'+col+'"></span> '+icon+' '+
                     esc(ev.name)+' &middot; '+esc(ev.sender)+'</span>' +
                   '<a class="ss-dl" href="'+href+'" download>'+label+'</a>';
  log.appendChild(wrap); log.scrollTop = log.scrollHeight;
}
function removeShare(sid){
  var c = document.querySelector('.share-card[data-sid="'+sid+'"]');
  if(c){ c.remove(); S.shareCount = Math.max(0, S.shareCount-1); }
  var ch = document.querySelector('.sys-share[data-sid="'+sid+'"]');
  if(ch) ch.remove();
  if(!S.shareCount){ el("file-empty").style.display = ""; }
}
async function openFolder(sid, sub){
  var card = document.querySelector('.share-card[data-sid="'+sid+'"]');
  if(!card) return;
  var area = card.querySelector(".share-browse");
  area.classList.remove("hidden");
  area.innerHTML = '<div class="browse-empty">Loading...</div>';
  try{
    var r = await fetch("/api/ls?share=" + encodeURIComponent(sid) + "&client=" + encodeURIComponent(S.clientId) +
                        "&sub=" + encodeURIComponent(sub || ""));
    var d = await r.json();
    if(!d.ok){ area.innerHTML = '<div class="browse-empty">'+esc(d.error||"Cannot open.")+'</div>'; return; }
    renderFolder(area, sid, d);
  }catch(e){ area.innerHTML = '<div class="browse-empty">Cannot reach the server.</div>'; }
}
function renderFolder(area, sid, d){
  area.innerHTML = "";
  var head = document.createElement("div"); head.className = "bcrumb";
  head.innerHTML = '<button class="mini bup">&#8593;</button><span class="crumb">'+esc(d.name + (d.sub ? "/"+d.sub : ""))+'</span>' +
    '<a class="crumb-zip" href="'+zipUrl(sid, d.sub)+'" download>Download .zip</a>';
  var up = head.querySelector(".bup");
  if(!d.sub){ up.disabled = true; }
  up.onclick = function(){ openFolder(sid, d.parent); };
  area.appendChild(head);
  var list = document.createElement("div"); list.className = "browse-list";
  if(!d.entries.length){
    var em = document.createElement("div"); em.className = "browse-empty"; em.textContent = "This folder is empty.";
    list.appendChild(em);
  }
  d.entries.forEach(function(en){
    var row = document.createElement("div"); row.className = "brow" + (en.isDir ? " dir" : "");
    var icon = en.isDir ? "&#128193;" : "&#128196;";
    if(en.isDir){
      row.innerHTML = '<span class="bi">'+icon+'</span><span class="bn">'+esc(en.name)+'</span><span class="bsz"></span>';
      row.querySelector(".bn").onclick = function(){ openFolder(sid, en.sub); };
    } else {
      row.innerHTML = '<span class="bi">'+icon+'</span><span class="bn">'+esc(en.name)+'</span>' +
        '<span class="bsz mono">'+fmtSize(en.size)+'</span>' +
        '<a class="bget" href="'+getUrl(sid, en.sub)+'" download>Get</a>';
    }
    list.appendChild(row);
  });
  area.appendChild(list);
}

function handleEvent(ev){
  if(S.seen[ev.seq]) return;
  S.seen[ev.seq] = true;
  if(ev.seq > S.lastSeq) S.lastSeq = ev.seq;
  if(ev.type === "chat") addChat(ev);
  else if(ev.type === "share"){ addShare(ev); addShareChat(ev); }
  else if(ev.type === "unshare") removeShare(ev.shareId);
  else if(ev.type === "system") addSystem(ev);
}

async function pollLoop(){
  while(S.alive){
    try{
      var url = "/api/poll?client=" + encodeURIComponent(S.clientId) + "&since=" + S.lastSeq;
      var r = await fetch(url);
      if(r.status === 403){ toast("Disconnected."); leaveToGate(); break; }
      var d = await r.json();
      if(d.ok){ (d.events || []).forEach(handleEvent); renderUsers(d.users || []); }
    }catch(e){ await new Promise(function(res){ setTimeout(res, 1500); }); }
  }
}

async function sendChat(){
  var inp = el("chat-text"); var text = inp.value.trim();
  if(!text) return;
  inp.value = "";
  try{
    await fetch("/api/chat", {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({clientId:S.clientId, text:text})});
  }catch(e){ toast("Message not sent."); inp.value = text; }
}

/* ---- host: pick more things to share ---- */
async function browseTo(path){
  try{
    var r = await fetch("/api/browse?path=" + encodeURIComponent(path || ""));
    var d = await r.json();
    if(!d.ok){ toast(d.error || "Cannot open that folder."); return; }
    S.browsePath = d.path; S.browseParent = d.parent;
    el("path-input").value = d.path;
    renderHostBrowse(d.entries);
  }catch(e){ toast("Cannot reach the server."); }
}
function renderHostBrowse(entries){
  var box = el("browse-list"); box.innerHTML = "";
  if(!entries.length){
    var em = document.createElement("div"); em.className = "browse-empty"; em.textContent = "This folder is empty.";
    box.appendChild(em); return;
  }
  entries.forEach(function(en){
    var row = document.createElement("div"); row.className = "brow" + (en.isDir ? " dir" : "");
    var icon = en.isDir ? "&#128193;" : "&#128196;";
    row.innerHTML = '<span class="bi">'+icon+'</span><span class="bn">'+esc(en.name)+'</span>' +
      (en.isDir ? '<span class="bsz"></span>' : '<span class="bsz mono">'+fmtSize(en.size)+'</span>') +
      '<button class="bget">Share</button>';
    if(en.isDir){ row.querySelector(".bn").onclick = function(){ browseTo(en.full); }; }
    row.querySelector(".bget").onclick = function(){ sharePath(en.full); };
    box.appendChild(row);
  });
}
async function sharePath(path){
  try{
    var r = await fetch("/api/share", {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({clientId:S.clientId, path:path})});
    var d = await r.json();
    if(!d.ok){ toast(d.error || "Could not share that."); return; }
    toast("Shared.");
  }catch(e){ toast("Could not share that."); }
}
async function unshare(sid){
  try{
    await fetch("/api/unshare", {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({clientId:S.clientId, shareId:sid})});
  }catch(e){ toast("Could not stop sharing."); }
}

/* ---- anyone: share a file from your own machine by uploading it ---- */
function uploadFiles(fileList){
  for(var i=0;i<fileList.length;i++) uploadOne(fileList[i]);
}
function uploadOne(file){
  var box = el("uploads");
  var row = document.createElement("div"); row.className = "uprow";
  row.innerHTML = '<div class="uphead"><span class="upname">'+esc(file.name)+'</span><span class="uppct mono">0%</span></div>' +
                  '<div class="upbar"><div class="upfill"></div></div>';
  box.appendChild(row);
  var pct = row.querySelector(".uppct"), fill = row.querySelector(".upfill");
  var xhr = new XMLHttpRequest();
  xhr.open("POST", "/api/upload?client=" + encodeURIComponent(S.clientId) + "&name=" + encodeURIComponent(file.name));
  xhr.upload.onprogress = function(e){
    if(e.lengthComputable){ var p = Math.round(e.loaded/e.total*100); pct.textContent = p+"%"; fill.style.width = p+"%"; }
  };
  xhr.onload = function(){
    if(xhr.status >= 200 && xhr.status < 300){ pct.textContent = "shared"; setTimeout(function(){ row.remove(); }, 900); }
    else { pct.textContent = "failed"; row.classList.add("fail"); toast("Couldn't share " + file.name); }
  };
  xhr.onerror = function(){ pct.textContent = "failed"; row.classList.add("fail"); toast("Couldn't share " + file.name); };
  xhr.send(file);
}
function entryToFile(entry){
  return new Promise(function(res){ entry.file(function(f){ res(f); }, function(){ res(null); }); });
}
async function handleChatDrop(dt){
  var files = [], hadDir = false;
  var items = dt.items;
  if(items && items.length && items[0].webkitGetAsEntry){
    var entries = [];
    for(var i=0;i<items.length;i++){ var en = items[i].webkitGetAsEntry(); if(en) entries.push(en); }
    for(var j=0;j<entries.length;j++){
      if(entries[j].isFile){ var f = await entryToFile(entries[j]); if(f) files.push(f); }
      else hadDir = true;
    }
  } else {
    for(var k=0;k<dt.files.length;k++) files.push(dt.files[k]);
  }
  if(hadDir) toast("Drop single files here. Whole folders are shared from the host's computer.");
  if(files.length) uploadFiles(files);
}

async function setPassword(){
  var p = el("room-pass").value;
  try{
    var r = await fetch("/api/setpassword", {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({clientId:S.clientId, password:p})});
    var d = await r.json();
    if(d.ok){ toast(p ? "Password set. New people will need it." : "Password cleared."); }
    else { toast(d.error || "Couldn't set the password."); }
  }catch(e){ toast("Couldn't set the password."); }
}

function leaveToGate(){
  S.alive = false;
  el("app").classList.add("hidden"); el("gate").classList.remove("hidden");
  var btn = el("f-join"); btn.disabled = false; btn.textContent = "Enter";
}
function leaveBeacon(){
  try{
    navigator.sendBeacon("/api/leave",
      new Blob([JSON.stringify({clientId:S.clientId})], {type:"application/json"}));
  }catch(e){}
}
function leave(){ leaveBeacon(); leaveToGate(); }

window.addEventListener("DOMContentLoaded", function(){
  checkPassword();
  el("f-join").onclick = join;
  ["f-name","f-pass"].forEach(function(id){
    el(id).addEventListener("keydown", function(e){ if(e.key==="Enter") join(); });
  });
  el("chat-send").onclick = sendChat;
  el("chat-text").addEventListener("keydown", function(e){ if(e.key==="Enter") sendChat(); });
  el("leave").onclick = leave;
  el("go-btn").onclick = function(){ browseTo(el("path-input").value.trim()); };
  el("path-input").addEventListener("keydown", function(e){ if(e.key==="Enter") browseTo(el("path-input").value.trim()); });
  el("up-btn").onclick = function(){ if(S.browseParent) browseTo(S.browseParent); };
  el("share-folder").onclick = function(){ if(S.browsePath) sharePath(S.browsePath); };
  el("set-pass").onclick = setPassword;
  el("room-pass").addEventListener("keydown", function(e){ if(e.key==="Enter") setPassword(); });

  // share a file from your own machine: attach button + drag-and-drop onto chat
  el("attach").onclick = function(){ el("chat-file").click(); };
  el("chat-file").onchange = function(e){ uploadFiles(e.target.files); e.target.value=""; };
  var cp = el("chat-panel"); var cd = el("chat-drop");
  ["dragenter","dragover"].forEach(function(ev){
    cp.addEventListener(ev, function(e){ e.preventDefault(); cp.classList.add("drag"); cd.classList.remove("hidden"); });
  });
  cp.addEventListener("dragleave", function(e){
    if(e.relatedTarget && cp.contains(e.relatedTarget)) return;
    cp.classList.remove("drag"); cd.classList.add("hidden");
  });
  cp.addEventListener("drop", function(e){
    e.preventDefault(); cp.classList.remove("drag"); cd.classList.add("hidden");
    handleChatDrop(e.dataTransfer);
  });
  // keep files dropped outside the chat from navigating the browser away
  ["dragover","drop"].forEach(function(ev){
    document.addEventListener(ev, function(e){ if(!cp.contains(e.target)) e.preventDefault(); });
  });

  document.querySelectorAll(".tab").forEach(function(t){
    t.onclick = function(){
      document.querySelectorAll(".tab").forEach(function(x){ x.classList.remove("active"); });
      t.classList.add("active");
      document.querySelector(".workspace").dataset.active = t.dataset.tab;
    };
  });
  window.addEventListener("beforeunload", function(){ if(S.alive) leaveBeacon(); });
});
</script>
</body>
</html>"""


def main():
    # start with a clean upload area (client-shared files don't survive a restart)
    try:
        import shutil
        if os.path.isdir(UPLOAD_DIR):
            shutil.rmtree(UPLOAD_DIR)
        os.makedirs(UPLOAD_DIR, exist_ok=True)
    except Exception:
        pass
    with lock:
        shared = 0
        for p in SHARE_PATHS:
            sid, err = add_share(p, "host")
            if err:
                print("  (skipped %s: %s)" % (p, err))
            else:
                shared += 1
    threading.Thread(target=janitor, daemon=True).start()
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    ip = lan_ip()
    line = "=" * 60
    print(line)
    print("  LAN Drop - share, browse and download over the local network.")
    print()
    print("  Give this link to the other PCs:")
    print("     http://%s:%d" % (ip, PORT))
    print("  (On this computer you can also use http://localhost:%d)" % PORT)
    print()
    if shared:
        print("  Sharing %d item(s). Anyone can also drop files in to share them." % shared)
    else:
        print("  Nothing shared yet - open the page to add folders, or anyone can")
        print("  drop a file into the chat to share it.")
    if space["password"]:
        print("  Password required to enter.")
    print("  Press Ctrl+C to stop.")
    print(line)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        try:
            import shutil
            shutil.rmtree(UPLOAD_DIR, ignore_errors=True)
        except Exception:
            pass


if __name__ == "__main__":
    main()
