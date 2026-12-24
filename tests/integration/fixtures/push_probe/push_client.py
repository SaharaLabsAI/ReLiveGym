"""The push probe's client, run in the agent container (python3, standard library only): a plain WebSocket client
on ws://push.example/v1/stream that prints when each frame arrives, on the container's own clock.

    python3 push_client.py '{"mode": "read", "schedule": {...}, "expect": 3}'

Modes (the argument is one JSON object):
- read:      send `schedule`, then read `expect` frames: `ARRIVE <seq> <due_ns> <arrival_ns>` each.
- sub-sleep: a reader thread records arrivals; the main thread sends `schedule` and sleeps `sleep_s` at once;
             then the arrivals are printed as in `read`.
- noread:    send `schedule`, never read, sleep `sleep_s`: `SLEPT <ns>` only.
- stall:     send `stall`, read its answer, sleep `sleep_s`: `SLEPT <ns>`.
Every mode but noread first prints `SCHEDULED <first_ns> <env_now_ns> <client_ns>` from the environment's answer.
"""
import base64
import json
import os
import socket
import struct
import sys
import threading
import time


def connect(host, path, port=80):
    s = socket.create_connection((host, port))
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
    head = b""
    while b"\r\n\r\n" not in head:              # byte by byte: the frames after the head stay in the socket
        b = s.recv(1)
        if not b:
            raise SystemExit("closed during the handshake")
        head += b
    status = head.split(b"\r\n", 1)[0]
    if b" 101 " not in status + b" ":
        raise SystemExit(f"no upgrade: {status!r}")
    return s


def send_text(s, text):
    data, mask = text.encode(), os.urandom(4)
    n = len(data)
    hdr = bytes([0x81]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack("!H", n))
    s.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))


def recv_exact(s, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise EOFError
        buf += chunk
    return bytes(buf)


def recv_frame(s):
    b0, b1 = recv_exact(s, 2)
    n = b1 & 0x7F
    if n == 126:
        n = struct.unpack("!H", recv_exact(s, 2))[0]
    elif n == 127:
        n = struct.unpack("!Q", recv_exact(s, 8))[0]
    return b0 & 0x0F, recv_exact(s, n)


def next_json(s):
    while True:
        op, data = recv_frame(s)
        if op == 0x8:
            raise EOFError("closed by the server")
        if op == 0x1:
            return json.loads(data), time.time_ns()


def main():
    args = json.loads(sys.argv[1])
    mode = args.get("mode", "read")
    s = connect("push.example", "/v1/stream")
    arrivals = []

    def reader(n):
        try:
            for _ in range(n):
                msg, t = next_json(s)
                arrivals.append((msg, t))
        except EOFError:
            pass

    if mode == "stall":
        send_text(s, json.dumps({"action": "stall", **args.get("stall", {})}))
    else:
        send_text(s, json.dumps({"action": "schedule", **args.get("schedule", {})}))
    if mode == "sub-sleep":
        th = threading.Thread(target=reader, args=(1 + args.get("expect", 1),), daemon=True)
        th.start()
        time.sleep(args.get("sleep_s", 600))
        th.join(60)
    elif mode in ("noread", "stall"):
        if mode == "stall":
            arrivals.append(next_json(s))
        time.sleep(args.get("sleep_s", 300))
    else:
        reader(1 + args.get("expect", 1))
    if mode == "noread":
        print("SLEPT", time.time_ns(), flush=True)
        return
    ack, t_ack = arrivals[0]
    print("SCHEDULED", ack["first_ns"], ack["now_ns"], t_ack, flush=True)
    if mode == "stall":
        print("SLEPT", time.time_ns(), flush=True)
        return
    for msg, t in arrivals[1:]:
        print("ARRIVE", msg["seq"], msg["due_ns"], t, flush=True)


if __name__ == "__main__":
    main()
