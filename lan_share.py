#!/usr/bin/env python3
"""
LAN Drop - share files and chat with other PCs on the SAME local network.

WHY A SERVER: two separate browsers can't talk to each other on their own.
One computer runs this file; everyone else opens the link it prints. That host
relays the files and chat between everyone in the same room.

RUN:
    python3 lan_share.py

Then open the link it prints (e.g. http://192.168.1.23:8000) on this PC and on
the other PCs on the same Wi-Fi / LAN. Pure standard library - no installation.
Works on Python 3.7+ (Linux, macOS, Windows).
"""

import json
import os
import time
import threading
import uuid
import socket
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8000
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FILES_DIR = os.path.join(BASE_DIR, "lan_share_files")
os.makedirs(FILES_DIR, exist_ok=True)

LONGPOLL_SECONDS = 20      # how long a poll request waits for new activity
OFFLINE_AFTER = 30         # seconds without polling before a user is "offline"
MAX_EVENTS = 1000          # how much room history to keep

rooms = {}                 # room name -> room dict
lock = threading.Lock()


def make_room(password):
    return {
        "password": password,
        "seq": 0,
        "events": [],      # list of {seq, type, ...}
        "files": {},       # fileId -> {name, size, path, sender}
        "users": {},       # clientId -> {name, last}
    }


def add_event(room, ev):
    room["seq"] += 1
    ev["seq"] = room["seq"]
    ev["time"] = time.time()
    room["events"].append(ev)
    if len(room["events"]) > MAX_EVENTS:
        room["events"] = room["events"][-MAX_EVENTS:]
    return ev


def online_users(room):
    cutoff = time.time() - OFFLINE_AFTER
    return [{"id": cid, "name": u["name"]}
            for cid, u in room["users"].items() if u["last"] >= cutoff]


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
    """Remove users who stopped polling and announce that they left."""
    while True:
        time.sleep(5)
        with lock:
            for room in rooms.values():
                cutoff = time.time() - OFFLINE_AFTER
                gone = [cid for cid, u in room["users"].items() if u["last"] < cutoff]
                for cid in gone:
                    uname = room["users"][cid]["name"]
                    del room["users"][cid]
                    add_event(room, {"type": "system", "text": uname + " left the room"})


class Handler(BaseHTTPRequestHandler):
    server_version = "LANDrop/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass  # keep the terminal quiet

    # ---- helpers ----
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

    # ---- routing ----
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send_html(HTML_PAGE)
        elif path == "/api/poll":
            self.handle_poll()
        elif path == "/api/download":
            self.handle_download()
        else:
            self._send_json({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/join":
            self.handle_join()
        elif path == "/api/chat":
            self.handle_chat()
        elif path == "/api/upload":
            self.handle_upload()
        elif path == "/api/leave":
            self.handle_leave()
        else:
            # drain any body so keep-alive stays in sync
            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
                if length:
                    self.rfile.read(length)
            except Exception:
                pass
            self._send_json({"ok": False, "error": "not found"}, 404)

    # ---- endpoints ----
    def handle_join(self):
        try:
            d = json.loads(self._read_body() or b"{}")
        except Exception:
            return self._send_json({"ok": False, "error": "Bad request."}, 400)
        name = (d.get("name") or "").strip()[:40]
        room_name = (d.get("room") or "").strip()[:60]
        password = d.get("password") or ""
        if not name or not room_name:
            return self._send_json({"ok": False, "error": "Enter your name and a room."})
        with lock:
            room = rooms.get(room_name)
            created = False
            if room is None:
                room = make_room(password)
                rooms[room_name] = room
                created = True
            elif room["password"] != password:
                return self._send_json({"ok": False, "error": "Wrong password for this room."})
            cid = uuid.uuid4().hex
            room["users"][cid] = {"name": name, "last": time.time()}
            note = " created and joined the room" if created else " joined the room"
            add_event(room, {"type": "system", "text": name + note})
        return self._send_json({"ok": True, "clientId": cid, "created": created})

    def handle_chat(self):
        try:
            d = json.loads(self._read_body() or b"{}")
        except Exception:
            return self._send_json({"ok": False, "error": "Bad request."}, 400)
        room_name = d.get("room") or ""
        cid = d.get("clientId") or ""
        text = (d.get("text") or "").strip()[:2000]
        if not text:
            return self._send_json({"ok": False, "error": "Empty message."})
        with lock:
            room = rooms.get(room_name)
            if not room or cid not in room["users"]:
                return self._send_json({"ok": False, "error": "Not in room."}, 403)
            room["users"][cid]["last"] = time.time()
            sender = room["users"][cid]["name"]
            add_event(room, {"type": "chat", "sender": sender, "senderId": cid, "text": text})
        return self._send_json({"ok": True})

    def handle_upload(self):
        q = self._query()
        room_name = q.get("room", [""])[0]
        cid = q.get("client", [""])[0]
        fname = urllib.parse.unquote(q.get("name", ["file"])[0])[:200] or "file"
        fname = fname.replace("/", "_").replace("\\", "_")

        with lock:
            room = rooms.get(room_name)
            if not room or cid not in room["users"]:
                return self._send_json({"ok": False, "error": "Not in room."}, 403)
            sender = room["users"][cid]["name"]

        length = int(self.headers.get("Content-Length", 0) or 0)
        file_id = uuid.uuid4().hex
        sub = os.path.join(FILES_DIR, file_id[:2])
        os.makedirs(sub, exist_ok=True)
        disk_path = os.path.join(sub, file_id + "_" + fname)

        remaining = length
        written = 0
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
            room = rooms.get(room_name)
            if not room:
                return self._send_json({"ok": False, "error": "Room is gone."}, 410)
            room["files"][file_id] = {"name": fname, "size": written,
                                      "path": disk_path, "sender": sender}
            if cid in room["users"]:
                room["users"][cid]["last"] = time.time()
            add_event(room, {"type": "file", "fileId": file_id, "name": fname,
                             "size": written, "sender": sender, "senderId": cid})
        return self._send_json({"ok": True, "fileId": file_id})

    def handle_download(self):
        q = self._query()
        room_name = q.get("room", [""])[0]
        file_id = q.get("id", [""])[0]
        with lock:
            room = rooms.get(room_name)
            info = room["files"].get(file_id) if room else None
            if not info:
                return self._send_json({"ok": False, "error": "File not found."}, 404)
            path, name, size = info["path"], info["name"], info["size"]
        if not os.path.exists(path):
            return self._send_json({"ok": False, "error": "File is no longer available."}, 404)

        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        disp = urllib.parse.quote(name)
        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + disp)
        self.end_headers()
        try:
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except Exception:
            pass

    def handle_poll(self):
        q = self._query()
        room_name = q.get("room", [""])[0]
        cid = q.get("client", [""])[0]
        try:
            since = int(q.get("since", ["0"])[0])
        except ValueError:
            since = 0
        deadline = time.time() + LONGPOLL_SECONDS
        while True:
            with lock:
                room = rooms.get(room_name)
                if not room or cid not in room["users"]:
                    return self._send_json({"ok": False, "error": "Not in room."}, 403)
                room["users"][cid]["last"] = time.time()
                new_events = [e for e in room["events"] if e["seq"] > since]
                users = online_users(room)
            if new_events or time.time() >= deadline:
                return self._send_json({"ok": True, "events": new_events, "users": users})
            time.sleep(0.4)

    def handle_leave(self):
        try:
            d = json.loads(self._read_body() or b"{}")
        except Exception:
            d = {}
        room_name = d.get("room") or ""
        cid = d.get("clientId") or ""
        with lock:
            room = rooms.get(room_name)
            if room and cid in room["users"]:
                uname = room["users"][cid]["name"]
                del room["users"][cid]
                add_event(room, {"type": "system", "text": uname + " left the room"})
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
body{font-family:var(--sans);background:var(--bg);color:var(--ink);-webkit-font-smoothing:antialiased;}
.hidden{display:none!important}
.mono{font-family:var(--mono)}
button{font-family:inherit;cursor:pointer}
input{font-family:inherit}
:focus-visible{outline:2px solid var(--signal);outline-offset:2px}

/* ---- gate ---- */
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
.gate-msg{margin-top:12px;font-size:13px;color:var(--signal-ink);min-height:18px}
.gate-foot{color:var(--faint);font-size:12px;max-width:380px;text-align:center;line-height:1.5}

/* ---- app shell ---- */
.app{height:100%;display:flex;flex-direction:column}
.bar{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px 18px;background:var(--panel);border-bottom:1px solid var(--line)}
.bar-left{display:flex;align-items:center;gap:9px;min-width:0}
.dot-live{width:9px;height:9px;border-radius:50%;background:var(--ok);box-shadow:0 0 0 3px rgba(31,158,111,.16);animation:pulse 2.4s infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.45}}
.room-label{font-size:11px;letter-spacing:.1em;text-transform:uppercase;color:var(--faint)}
.room-name{font-size:14px;font-weight:600;letter-spacing:.02em;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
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

/* ---- drop zone (signature) ---- */
.dropzone{margin:14px 16px 6px;border:1.5px dashed var(--line);border-radius:12px;background:#FAFBFC;transition:border-color .15s,background .15s}
.dropzone.drag{border-color:var(--signal);background:var(--signal-tint)}
.dz-inner{padding:22px 16px;text-align:center;display:flex;flex-direction:column;align-items:center;gap:6px}
.dz-port{width:46px;height:30px;border-radius:6px;border:2px solid var(--ink);position:relative;opacity:.85;transition:border-color .15s}
.dz-port::before{content:"";position:absolute;left:50%;top:-9px;transform:translateX(-50%);width:14px;height:9px;border:2px solid var(--ink);border-bottom:none;border-radius:3px 3px 0 0;transition:border-color .15s}
.dropzone.drag .dz-port,.dropzone.drag .dz-port::before{border-color:var(--signal)}
.dz-title{margin:4px 0 0;font-weight:620;font-size:15px}
.dz-sub{margin:0;font-size:13px;color:var(--muted)}
.link{background:none;border:none;color:var(--signal);font-size:13px;padding:0;text-decoration:underline;text-underline-offset:2px}

.transfers{padding:0 16px;display:flex;flex-direction:column;gap:8px}
.transfer{background:#FAFBFC;border:1px solid var(--line-soft);border-radius:10px;padding:9px 11px}
.transfer.fail{border-color:var(--signal)}
.trow{display:flex;justify-content:space-between;gap:10px;font-size:13px;margin-bottom:7px}
.tname{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tpct{font-family:var(--mono);font-size:12px;color:var(--signal-ink);flex:none}
.bar-track{height:5px;background:#E9EDF0;border-radius:3px;overflow:hidden}
.bar-fill{height:100%;width:0;background:var(--signal);transition:width .15s}

.file-list{flex:1;min-height:0;overflow:auto;padding:10px 16px 16px;display:flex;flex-direction:column;gap:9px}
.file-card{display:flex;align-items:center;gap:12px;padding:11px 13px;border:1px solid var(--line-soft);border-radius:11px;background:#fff;animation:rise .25s ease}
@keyframes rise{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
.file-ic{width:34px;height:40px;flex:none;border-radius:5px;border:1.5px solid var(--line);position:relative;background:#F7F9FA}
.file-ic::after{content:"";position:absolute;top:-1px;right:-1px;border-width:0 10px 10px 0;border-style:solid;border-color:#fff var(--line)}
.file-meta{min-width:0;flex:1}
.file-name{font-size:14px;font-weight:560;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.file-sub{font-size:11.5px;color:var(--faint);margin-top:2px}
.dl{flex:none;background:var(--signal);color:#fff;border:none;border-radius:8px;padding:8px 14px;font-size:13px;font-weight:580;text-decoration:none;display:inline-flex;align-items:center;gap:6px;transition:background .15s,transform .06s}
.dl:hover{background:#d8471f}
.dl:active{transform:translateY(1px)}
.empty{padding:18px;color:var(--faint);font-size:13px;text-align:center}

/* ---- chat ---- */
.chat-log{flex:1;min-height:0;overflow:auto;padding:14px 16px;display:flex;flex-direction:column;gap:9px}
.msg{max-width:78%;padding:9px 12px;border-radius:13px;font-size:14px;line-height:1.42;word-wrap:break-word;overflow-wrap:anywhere}
.msg .who{font-size:11px;color:var(--faint);margin-bottom:3px;font-weight:600}
.msg.them{align-self:flex-start;background:#F1F4F6;border:1px solid var(--line-soft);border-bottom-left-radius:5px}
.msg.me{align-self:flex-end;background:var(--signal-tint);border:1px solid #F3D7CC;border-bottom-right-radius:5px}
.msg .mtime{font-family:var(--mono);font-size:10px;color:var(--faint);margin-top:4px}
.sys{align-self:center;font-size:12px;color:var(--faint);background:#EEF1F3;padding:4px 11px;border-radius:999px;text-align:center}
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
    <p class="gate-sub">Send files and chat with people on the same network. Type a new room name to create it, or join an existing room with its password.</p>
    <label class="field"><span>Your name</span><input id="f-name" maxlength="40" placeholder="e.g. Adnane" autocomplete="off"></label>
    <label class="field"><span>Room</span><input id="f-room" maxlength="60" placeholder="e.g. lab-3" autocomplete="off"></label>
    <label class="field"><span>Password</span><input id="f-pass" type="password" maxlength="100" placeholder="set one for a new room" autocomplete="off"></label>
    <button id="f-join" class="btn-primary">Enter room</button>
    <div id="gate-msg" class="gate-msg"></div>
  </div>
  <div class="gate-foot">Everyone in the room can send and receive files and chat. Files pass through the host computer over your local network.</div>
</div>

<div id="app" class="app hidden">
  <header class="bar">
    <div class="bar-left">
      <span class="dot-live"></span>
      <span class="room-label">room</span>
      <span id="room-name" class="room-name mono"></span>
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
      <div class="panel-head"><h2>Files</h2><span class="hint">drop to send to everyone in the room</span></div>
      <div id="dropzone" class="dropzone">
        <div class="dz-inner">
          <div class="dz-port"></div>
          <p class="dz-title">Drop files here</p>
          <p class="dz-sub">or <button id="browse" class="link">choose from your computer</button></p>
          <input id="file-input" type="file" multiple hidden>
        </div>
      </div>
      <div id="transfers" class="transfers"></div>
      <div id="file-list" class="file-list"></div>
      <div id="file-empty" class="empty">No files yet. The first one you drop shows up here for everyone.</div>
    </section>

    <section class="panel chat-panel">
      <div class="panel-head"><h2>Chat</h2></div>
      <div id="chat-log" class="chat-log"></div>
      <div class="chat-input">
        <input id="chat-text" maxlength="2000" placeholder="Message the room" autocomplete="off">
        <button id="chat-send" class="btn-primary small">Send</button>
      </div>
    </section>
  </main>
</div>

<script>
var S = { room:null, name:null, clientId:null, lastSeq:0, alive:false, seen:{} };
function el(id){ return document.getElementById(id); }

function fmtSize(n){
  if(n < 1024) return n + " B";
  if(n < 1048576) return (n/1024).toFixed(1) + " KB";
  if(n < 1073741824) return (n/1048576).toFixed(1) + " MB";
  return (n/1073741824).toFixed(2) + " GB";
}
function fmtTime(t){
  var d = new Date(t*1000);
  return d.toLocaleTimeString([], {hour:"2-digit", minute:"2-digit"});
}
function esc(s){ var d=document.createElement("div"); d.textContent = s==null?"":String(s); return d.innerHTML; }

var toastT;
function toast(msg){
  var t = el("toast");
  if(!t){ t=document.createElement("div"); t.id="toast"; t.className="toast"; document.body.appendChild(t); }
  t.textContent = msg; t.classList.add("show");
  clearTimeout(toastT); toastT = setTimeout(function(){ t.classList.remove("show"); }, 2600);
}

async function join(){
  var name = el("f-name").value.trim();
  var room = el("f-room").value.trim();
  var password = el("f-pass").value;
  var msg = el("gate-msg"); msg.textContent = "";
  if(!name || !room){ msg.textContent = "Enter your name and a room."; return; }
  var btn = el("f-join"); btn.disabled = true; btn.textContent = "Connecting...";
  try{
    var r = await fetch("/api/join", {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({name:name, room:room, password:password})});
    var d = await r.json();
    if(!d.ok){ msg.textContent = d.error || "Could not join."; btn.disabled=false; btn.textContent="Enter room"; return; }
    S.room=room; S.name=name; S.clientId=d.clientId; S.lastSeq=0; S.alive=true; S.seen={};
    el("room-name").textContent = room;
    el("chat-log").innerHTML=""; el("file-list").innerHTML="";
    el("file-empty").style.display="";
    document.querySelector(".workspace").dataset.active = "files";
    document.querySelectorAll(".tab").forEach(function(x){ x.classList.remove("active"); });
    var ft = document.querySelector('.tab[data-tab="files"]'); if(ft) ft.classList.add("active");
    el("gate").classList.add("hidden"); el("app").classList.remove("hidden");
    pollLoop();
    el("chat-text").focus();
  }catch(e){
    msg.textContent = "Cannot reach the server."; btn.disabled=false; btn.textContent="Enter room";
  }
}

function renderUsers(users){
  var box = el("users"); box.innerHTML = "";
  users.forEach(function(u){
    var c = document.createElement("span"); c.className="user-chip";
    c.innerHTML = '<span class="ud"></span>' + esc(u.name) + (u.id===S.clientId ? ' <span class="you">(you)</span>' : '');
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
function addFile(ev){
  el("file-empty").style.display = "none";
  var list = el("file-list");
  var url = "/api/download?room=" + encodeURIComponent(S.room) + "&id=" + encodeURIComponent(ev.fileId);
  var card = document.createElement("div"); card.className="file-card";
  card.innerHTML =
    '<div class="file-ic"></div>' +
    '<div class="file-meta">' +
      '<div class="file-name">'+esc(ev.name)+'</div>' +
      '<div class="file-sub">from '+esc(ev.sender)+(ev.senderId===S.clientId?' (you)':'')+
      ' &middot; <span class="mono">'+fmtSize(ev.size)+'</span> &middot; <span class="mono">'+fmtTime(ev.time)+'</span></div>' +
    '</div>' +
    '<a class="dl" href="'+url+'" download>Download</a>';
  list.appendChild(card);
}

function handleEvent(ev){
  if(S.seen[ev.seq]) return;
  S.seen[ev.seq] = true;
  if(ev.seq > S.lastSeq) S.lastSeq = ev.seq;
  if(ev.type === "chat") addChat(ev);
  else if(ev.type === "file") addFile(ev);
  else if(ev.type === "system") addSystem(ev);
}

async function pollLoop(){
  while(S.alive){
    try{
      var url = "/api/poll?room=" + encodeURIComponent(S.room) +
                "&client=" + encodeURIComponent(S.clientId) +
                "&since=" + S.lastSeq;
      var r = await fetch(url);
      if(r.status === 403){ toast("Disconnected from the room."); leaveToGate(); break; }
      var d = await r.json();
      if(d.ok){
        (d.events || []).forEach(handleEvent);
        renderUsers(d.users || []);
      }
    }catch(e){
      await new Promise(function(res){ setTimeout(res, 1500); });
    }
  }
}

async function sendChat(){
  var inp = el("chat-text"); var text = inp.value.trim();
  if(!text) return;
  inp.value = "";
  try{
    await fetch("/api/chat", {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({room:S.room, clientId:S.clientId, text:text})});
  }catch(e){ toast("Message not sent."); inp.value = text; }
}

function uploadFiles(files){
  for(var i=0;i<files.length;i++) uploadOne(files[i]);
}
function uploadOne(file){
  var box = el("transfers");
  var row = document.createElement("div"); row.className="transfer";
  row.innerHTML = '<div class="trow"><span class="tname">'+esc(file.name)+'</span><span class="tpct mono">0%</span></div>'+
                  '<div class="bar-track"><div class="bar-fill"></div></div>';
  box.appendChild(row);
  var pct = row.querySelector(".tpct"); var fill = row.querySelector(".bar-fill");
  var xhr = new XMLHttpRequest();
  var url = "/api/upload?room=" + encodeURIComponent(S.room) +
            "&client=" + encodeURIComponent(S.clientId) +
            "&name=" + encodeURIComponent(file.name);
  xhr.open("POST", url);
  xhr.upload.onprogress = function(e){
    if(e.lengthComputable){ var p = Math.round(e.loaded/e.total*100); pct.textContent = p+"%"; fill.style.width = p+"%"; }
  };
  xhr.onload = function(){
    if(xhr.status >= 200 && xhr.status < 300){ pct.textContent = "sent"; setTimeout(function(){ row.remove(); }, 700); }
    else { pct.textContent = "failed"; row.classList.add("fail"); toast("Upload failed: " + file.name); }
  };
  xhr.onerror = function(){ pct.textContent = "failed"; row.classList.add("fail"); toast("Upload failed: " + file.name); };
  xhr.send(file);
}

function leaveToGate(){
  S.alive = false;
  el("app").classList.add("hidden"); el("gate").classList.remove("hidden");
  var btn = el("f-join"); btn.disabled = false; btn.textContent = "Enter room";
}
function leaveBeacon(){
  try{
    navigator.sendBeacon("/api/leave",
      new Blob([JSON.stringify({room:S.room, clientId:S.clientId})], {type:"application/json"}));
  }catch(e){}
}
function leave(){ leaveBeacon(); leaveToGate(); }

window.addEventListener("DOMContentLoaded", function(){
  el("f-join").onclick = join;
  ["f-name","f-room","f-pass"].forEach(function(id){
    el(id).addEventListener("keydown", function(e){ if(e.key==="Enter") join(); });
  });
  el("chat-send").onclick = sendChat;
  el("chat-text").addEventListener("keydown", function(e){ if(e.key==="Enter") sendChat(); });
  el("leave").onclick = leave;
  el("browse").onclick = function(){ el("file-input").click(); };
  el("file-input").onchange = function(e){ uploadFiles(e.target.files); e.target.value=""; };

  var dz = el("dropzone");
  ["dragenter","dragover"].forEach(function(ev){
    dz.addEventListener(ev, function(e){ e.preventDefault(); dz.classList.add("drag"); });
  });
  dz.addEventListener("dragleave", function(e){
    e.preventDefault();
    if(e.relatedTarget && dz.contains(e.relatedTarget)) return;
    dz.classList.remove("drag");
  });
  dz.addEventListener("drop", function(e){
    e.preventDefault(); dz.classList.remove("drag");
    if(e.dataTransfer.files.length) uploadFiles(e.dataTransfer.files);
  });
  // stop the browser from opening files dropped outside the zone
  ["dragover","drop"].forEach(function(ev){
    document.addEventListener(ev, function(e){
      if(!dz.contains(e.target)) e.preventDefault();
    });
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
    threading.Thread(target=janitor, daemon=True).start()
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    ip = lan_ip()
    line = "=" * 56
    print(line)
    print("  LAN Drop is running.")
    print("  On THIS computer:      http://localhost:%d" % PORT)
    print("  On the SAME network:   http://%s:%d" % (ip, PORT))
    print("  Share that second link with the other PCs.")
    print("  Press Ctrl+C to stop.")
    print(line)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
