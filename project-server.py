#!/usr/bin/env python3
import base64
import hashlib
import json
import os
import secrets
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "3000"))
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
rooms = {}
rooms_lock = threading.Lock()
MAX_ROOM = 24
ACC = {"cap", "beanie", "bucket", "shades", "round", "chain", "hoodie"}
ASSETS = os.path.join(ROOT, "assets")
TYPES = {".glb": "model/gltf-binary", ".gltf": "model/gltf+json", ".json": "application/json", ".png": "image/png", ".jpg": "image/jpeg", ".bin": "application/octet-stream"}


def num(value, low, high, fallback=0):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return fallback
    if value != value:
        return fallback
    return max(low, min(high, value))


def whole(value, low, high, fallback=0):
    return int(num(value, low, high, fallback))


def text(value, limit=18):
    return "".join(ch for ch in str(value or "") if ord(ch) >= 32)[:limit]


def clean_state(raw, player_id):
    raw = raw if isinstance(raw, dict) else {}
    car = raw.get("car")
    if isinstance(car, dict):
        car = {
            "ty": text(car.get("ty"), 12) or "sedan",
            "col": whole(car.get("col"), 0, 0xFFFFFF, 0x2A4A9A),
            "taxi": bool(car.get("taxi")),
            "x": num(car.get("x"), -80, 1280),
            "z": num(car.get("z"), -80, 1280),
            "yaw": num(car.get("yaw"), -25.13, 25.13),
        }
    else:
        car = None
    cops = []
    if isinstance(raw.get("cops"), list):
        for cop in raw["cops"][:8]:
            if not isinstance(cop, dict):
                continue
            cops.append({
                "x": num(cop.get("x"), -80, 1280),
                "z": num(cop.get("z"), -80, 1280),
                "yaw": num(cop.get("yaw"), -25.13, 25.13),
            })
    gun = raw.get("gun") if raw.get("gun") in ("p9", "c9", "rev") else None
    acc = [a for a in (raw.get("acc") if isinstance(raw.get("acc"), list) else [])[:6] if a in ACC]
    return {
        "t": "state",
        "id": player_id,
        "name": text(raw.get("name"), 18) or "PLAYER",
        "skin": whole(raw.get("skin"), 0, 0xFFFFFF, 0x3A2415),
        "top": whole(raw.get("top"), 0, 0xFFFFFF, 0xF6F6F2),
        "pants": whole(raw.get("pants"), 0, 0xFFFFFF, 0x2F4F80),
        "shoe": whole(raw.get("shoe"), 0, 0xFFFFFF, 0x0A0A0A),
        "hair": text(raw.get("hair"), 14) or "dread",
        "hairC": whole(raw.get("hairC"), 0, 0xFFFFFF, 0x0B0B0B),
        "x": num(raw.get("x"), -80, 1280),
        "z": num(raw.get("z"), -80, 1280),
        "yaw": num(raw.get("yaw"), -25.13, 25.13),
        "gun": gun,
        "wanted": whole(raw.get("wanted"), 0, 5),
        "acc": acc,
        "car": car,
        "cops": cops,
    }


class Client:
    def __init__(self, sock):
        self.sock = sock
        self.id = "p" + secrets.token_hex(6)
        self.room = None
        self.state = None
        self.send_lock = threading.Lock()
        self.last = 0.0
        self.last_fx = 0.0

    def send(self, payload):
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        header = bytearray([0x81])
        length = len(data)
        if length < 126:
            header.append(length)
        elif length <= 0xFFFF:
            header.append(126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(127)
            header.extend(struct.pack("!Q", length))
        with self.send_lock:
            self.sock.sendall(bytes(header) + data)


def broadcast(room, payload, except_id=None):
    with rooms_lock:
        peers = [peer for peer in rooms.get(room, {}).values() if peer.id != except_id]
    for peer in peers:
        try:
            peer.send(payload)
        except OSError:
            pass


def leave_room(client):
    old_room = client.room
    if not old_room:
        return
    with rooms_lock:
        room = rooms.get(old_room)
        if room:
            room.pop(client.id, None)
            if not room:
                rooms.pop(old_room, None)
    client.room = None
    broadcast(old_room, {"t": "leave", "id": client.id})


def join_room(client, room_key, name):
    leave_room(client)
    with rooms_lock:
        room = rooms.setdefault(room_key, {})
        full = len(room) >= MAX_ROOM
        roster = []
        if not full:
            room[client.id] = client
            client.room = room_key
            roster = [peer.state for peer in room.values() if peer.id != client.id and peer.state]
    if full:
        client.send({"t": "error", "msg": "That server is full"})
        return
    # no state is broadcast until the first real position arrives (no ghost at 0,0)
    client.state = None
    client.send({"t": "welcome", "id": client.id, "room": room_key, "players": roster})


def handle_message(client, message):
    if not isinstance(message, dict):
        return
    kind = message.get("t")
    if kind == "join":
        room_key = text(message.get("room"), 80) or "server-na:public"
        if len(room_key) > 80:
            room_key = room_key[:80]
        join_room(client, room_key, message.get("name"))
    elif kind == "state" and client.room:
        now = time.monotonic()
        if now - client.last < 0.03:
            return
        client.last = now
        client.state = clean_state(message, client.id)
        broadcast(client.room, client.state, client.id)
    elif kind == "fx" and client.room:
        now = time.monotonic()
        if now - client.last_fx < 0.05:
            return
        client.last_fx = now
        broadcast(client.room, {"t": "fx", "id": client.id, "dx": num(message.get("dx"), -1, 1), "dy": num(message.get("dy"), -1, 1), "dz": num(message.get("dz"), -1, 1)}, client.id)
    elif kind == "leave":
        leave_room(client)


def recv_exact(sock, count):
    chunks = []
    remaining = count
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise ConnectionError("socket closed")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def send_frame(sock, opcode, payload=b""):
    header = bytearray([0x80 | opcode])
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length <= 0xFFFF:
        header.append(126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", length))
    sock.sendall(bytes(header) + payload)


def read_frame(sock):
    first, second = recv_exact(sock, 2)
    fin = bool(first & 0x80)
    opcode = first & 0x0F
    masked = bool(second & 0x80)
    length = second & 0x7F
    if length == 126:
        length = struct.unpack("!H", recv_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", recv_exact(sock, 8))[0]
    if length > 65536:
        raise ConnectionError("frame too large")
    mask = recv_exact(sock, 4) if masked else None
    payload = recv_exact(sock, length) if length else b""
    if mask:
        payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
    return fin, opcode, payload


def websocket_loop(client):
    try:
        buf = b""
        while True:
            fin, opcode, payload = read_frame(client.sock)
            if opcode == 8:
                try:
                    send_frame(client.sock, 8)
                except OSError:
                    pass
                break
            if opcode == 9:
                send_frame(client.sock, 10, payload)
                continue
            if opcode not in (0, 1):
                continue
            buf += payload
            if len(buf) > 65536:
                break
            if not fin:
                continue
            payload, buf = buf, b""
            try:
                message = json.loads(payload.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            handle_message(client, message)
    except (OSError, ConnectionError, struct.error):
        pass
    finally:
        leave_room(client)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/ws" and self.headers.get("Upgrade", "").lower() == "websocket":
            self.open_websocket()
            return
        if path in ("/", "/project.html"):
            self.serve_project()
            return
        if path == "/health":
            with rooms_lock:
                body = json.dumps({"ok": True, "rooms": len(rooms)}).encode("utf-8")
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.send_header("cache-control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/assets/"):
            self.serve_asset(path[8:])
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        self.send_response(404)
        self.send_header("content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Not found")

    def serve_project(self):
        try:
            with open(os.path.join(ROOT, "project.html"), "rb") as handle:
                body = handle.read()
        except OSError:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("content-type", "text/html; charset=utf-8")
        self.send_header("content-length", str(len(body)))
        self.send_header("cache-control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def serve_asset(self, name):
        full = os.path.normpath(os.path.join(ASSETS, name))
        ext = os.path.splitext(full)[1].lower()
        if not full.startswith(ASSETS + os.sep) or ext not in TYPES or not os.path.isfile(full):
            self.send_response(404)
            self.end_headers()
            return
        with open(full, "rb") as handle:
            body = handle.read()
        self.send_response(200)
        self.send_header("content-type", TYPES[ext])
        self.send_header("content-length", str(len(body)))
        self.send_header("cache-control", "max-age=300")
        self.end_headers()
        self.wfile.write(body)

    def open_websocket(self):
        key = self.headers.get("Sec-WebSocket-Key", "")
        if not key:
            self.send_response(400)
            self.end_headers()
            return
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode("ascii")).digest()).decode("ascii")
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.wfile.flush()
        self.connection.settimeout(45)
        client = Client(self.connection)
        websocket_loop(client)


def main():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    print(f"Project Python server listening on http://localhost:{PORT}")
    print("Open that URL on each device. No npm or Node.js is required.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
