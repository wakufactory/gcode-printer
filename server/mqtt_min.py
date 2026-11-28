#!/usr/bin/env python3
"""最小限の MQTT 3.1.1 クライアント (標準ライブラリのみ)。

Bambu Lab プリンタの LAN 通信用:
  - ポート 8883 / TLS (自己署名証明書なので検証しない)
  - ユーザー名 bblp / パスワード = LAN アクセスコード
  - CONNECT → CONNACK, PUBLISH (QoS 0), SUBSCRIBE, PING, DISCONNECT
購読側は PUBLISH パケットを読んで JSON を返すところまで面倒を見る。
"""

from __future__ import annotations

import json
import socket
import ssl
import struct
import time


class MqttError(Exception):
    pass


def _enc_len(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _enc_str(s: str) -> bytes:
    b = s.encode("utf-8")
    return struct.pack("!H", len(b)) + b


class MqttClient:
    def __init__(self, host: str, port: int = 8883, username: str = "bblp",
                 password: str = "", client_id: str = "gcode-printer-mac",
                 timeout: float = 15.0):
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.client_id = client_id
        self.timeout = timeout
        self.sock: ssl.SSLSocket | None = None
        self._packet_id = 0

    # ------------------------------------------------------------ 接続
    def connect(self) -> None:
        raw = socket.create_connection((self.host, self.port), timeout=self.timeout)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        self.sock = ctx.wrap_socket(raw, server_hostname=self.host)
        self.sock.settimeout(self.timeout)

        flags = 0x02  # clean session
        payload = _enc_str(self.client_id)
        if self.username:
            flags |= 0x80
            payload += _enc_str(self.username)
        if self.password:
            flags |= 0x40
            payload += _enc_str(self.password)
        vh = _enc_str("MQTT") + bytes([4, flags]) + struct.pack("!H", 30)
        self._send(0x10, vh + payload)
        ptype, _flags, body = self._read_packet()
        if ptype != 2 or len(body) < 2 or body[1] != 0:
            code = body[1] if ptype == 2 and len(body) >= 2 else -1
            raise MqttError(f"MQTT CONNACK エラー (code={code})。"
                            "アクセスコードと Developer Mode を確認してください")

    def disconnect(self) -> None:
        if self.sock is not None:
            try:
                self._send(0xE0, b"")
            except OSError:
                pass
            try:
                self.sock.close()
            finally:
                self.sock = None

    # ------------------------------------------------------------ 基本操作
    def publish(self, topic: str, payload: bytes | str) -> None:
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        self._send(0x30, _enc_str(topic) + payload)

    def subscribe(self, topic: str) -> None:
        self._packet_id += 1
        body = struct.pack("!H", self._packet_id) + _enc_str(topic) + b"\x00"
        self._send(0x82, body)

    def ping(self) -> None:
        self._send(0xC0, b"")

    # ------------------------------------------------------------ 受信
    def _send(self, header: int, body: bytes) -> None:
        if self.sock is None:
            raise MqttError("MQTT 未接続です")
        self.sock.sendall(bytes([header]) + _enc_len(len(body)) + body)

    def _read_exact(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise MqttError("MQTT 接続が切れました")
            buf += chunk
        return buf

    def _read_packet(self) -> tuple[int, int, bytes]:
        first = self._read_exact(1)[0]
        mult = 1
        length = 0
        while True:
            b = self._read_exact(1)[0]
            length += (b & 0x7F) * mult
            if not (b & 0x80):
                break
            mult *= 128
        body = self._read_exact(length) if length else b""
        return first >> 4, first & 0x0F, body

    def read_publish(self, timeout: float) -> tuple[str, bytes] | None:
        """次の PUBLISH を読む。来なければ None (タイムアウト)。

        SUBACK や PINGRESP など PUBLISH 以外のパケットは読み飛ばす。
        (以前は SUBACK を受けた時点で「データなし」と誤判定して
        状態取得が即終了し、UI の状態が ? のままになっていた)
        """
        if self.sock is None:
            raise MqttError("MQTT 未接続です")
        deadline = time.time() + timeout
        while True:
            remain = deadline - time.time()
            if remain <= 0:
                return None
            self.sock.settimeout(remain)
            try:
                ptype, flags, body = self._read_packet()
            except (socket.timeout, TimeoutError, ssl.SSLError, OSError):
                return None
            finally:
                self.sock.settimeout(self.timeout)
            if ptype != 3 or len(body) < 2:
                continue  # SUBACK 等は読み飛ばす
            tlen = struct.unpack("!H", body[:2])[0]
            topic = body[2:2 + tlen].decode("utf-8", "replace")
            rest = body[2 + tlen:]
            qos = (flags >> 1) & 0x03
            if qos > 0 and len(rest) >= 2:
                rest = rest[2:]  # packet id を読み飛ばす
            return topic, rest


def collect_print_state(client: MqttClient, serial: str, seconds: float = 4.0) -> dict:
    """report を数秒集めて print 状態をマージする (A1 系は差分送信のため)。"""
    topic = f"device/{serial}/report"
    client.subscribe(topic)
    client.publish(f"device/{serial}/request",
                   json.dumps({"pushing": {"sequence_id": "0", "command": "pushall",
                                           "version": 1, "push_target": 1}}))
    state: dict = {}
    deadline = time.time() + seconds
    while time.time() < deadline:
        item = client.read_publish(max(0.2, deadline - time.time()))
        if item is None:
            break
        _t, payload = item
        try:
            data = json.loads(payload.decode("utf-8", "replace"))
        except ValueError:
            continue
        if isinstance(data.get("print"), dict):
            state.update(data["print"])
    return state
