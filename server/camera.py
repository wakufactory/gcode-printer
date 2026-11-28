#!/usr/bin/env python3
"""Bambu A1 / P1 シリーズのカメラ (TCP 6000) クライアント。

プロトコル (bambu-connect / pybambu 等のオープンソース実装で判明している仕様):
  - ポート 6000 に TCP 接続し、TLS (証明書検証なし, TLS 1.2) で包む
  - 80 バイトの認証パケットを送る:
      u32 LE 0x40, u32 LE 0x3000, u32 0, u32 0,
      ユーザー名 "bblp" を 32 バイトに 0 埋め,
      アクセスコードを 32 バイトに 0 埋め
  - 以後、16 バイトヘッダ + JPEG 本体の繰り返し:
      ヘッダ先頭 u32 LE が JPEG のバイト数、残り 12 バイトは固定値
      (00 00 00 00 | 01 00 00 00 | 00 00 00 00)。違うものは読み飛ばす
  - フレームレートは 0.5〜1 fps 程度。同時接続は実質 1 クライアント。

CameraPump がバックグラウンドで最新フレームを保持し、HTTP 側は
それを単発 JPEG / MJPEG ストリームとして配信する。
"""
from __future__ import annotations

import socket
import ssl
import struct
import threading
import time

_CAMERA_PORT = 6000
_FRAME_MAGIC = b"\x00\x00\x00\x00\x01\x00\x00\x00\x00\x00\x00\x00"
_MAX_FRAME = 8 * 1024 * 1024


class CameraError(Exception):
    pass


def _auth_packet(access_code: str) -> bytes:
    header = struct.pack("<IIII", 0x40, 0x3000, 0, 0)
    user = b"bblp".ljust(32, b"\x00")
    code = access_code.encode("utf-8")[:32].ljust(32, b"\x00")
    return header + user + code


def _read_exact(sock: ssl.SSLSocket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise CameraError("接続が切れました")
        buf += chunk
    return bytes(buf)


def frames(host: str, access_code: str, timeout: float = 15.0):
    """カメラに接続し、JPEG フレーム (bytes) を yield し続ける。"""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    except Exception:
        pass
    raw = socket.create_connection((host, _CAMERA_PORT), timeout=timeout)
    try:
        sock = ctx.wrap_socket(raw, server_hostname=host)
    except Exception:
        raw.close()
        raise
    try:
        sock.settimeout(timeout)
        sock.sendall(_auth_packet(access_code))
        while True:
            header = _read_exact(sock, 16)
            size = struct.unpack("<I", header[:4])[0]
            if header[4:] != _FRAME_MAGIC:
                continue  # ヘッダのみのパケットは読み飛ばす
            if not (0 < size <= _MAX_FRAME):
                raise CameraError(f"不正なフレームサイズ: {size}")
            payload = _read_exact(sock, size)
            if payload[:2] == b"\xff\xd8" and payload[-2:] == b"\xff\xd9":
                yield payload
    finally:
        try:
            sock.close()
        except Exception:
            pass


class CameraPump:
    """最新フレームを保持するバックグラウンドポンプ (接続は 1 本だけ)。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition()
        self._frame: bytes | None = None
        self._seq = 0
        self._target: tuple[str, str] | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.connected = False
        self.last_error: str | None = None
        self.last_frame_at: float = 0.0

    # -- 制御 ------------------------------------------------------
    def start(self, host: str, access_code: str) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive() \
                    and self._target == (host, access_code):
                return
            self._stop.set()
            self._target = (host, access_code)
            self._stop = threading.Event()
            self._thread = threading.Thread(
                target=self._run, args=(host, access_code, self._stop),
                daemon=True, name="camera-pump")
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            self._thread = None
            self._target = None
            self.connected = False

    def _run(self, host: str, code: str, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                for payload in frames(host, code):
                    if stop.is_set():
                        break
                    with self._cond:
                        self._frame = payload
                        self._seq += 1
                        self.connected = True
                        self.last_error = None
                        self.last_frame_at = time.time()
                        self._cond.notify_all()
            except Exception as e:  # 接続失敗・切断は記録してリトライ
                self.connected = False
                self.last_error = f"{type(e).__name__}: {e}"
            if not stop.is_set():
                stop.wait(3.0)

    # -- 参照 ------------------------------------------------------
    def latest(self) -> tuple[int, bytes | None]:
        with self._cond:
            return self._seq, self._frame

    def wait_frame(self, after_seq: int, timeout: float = 30.0
                   ) -> tuple[int, bytes | None]:
        """after_seq より新しいフレームを待つ (MJPEG 配信用)。"""
        with self._cond:
            self._cond.wait_for(lambda: self._seq > after_seq, timeout=timeout)
            return self._seq, self._frame

    def state(self) -> dict:
        with self._cond:
            return {
                "running": bool(self._thread and self._thread.is_alive()),
                "connected": self.connected,
                "frames": self._seq,
                "last_error": self.last_error,
                "age_sec": (round(time.time() - self.last_frame_at, 1)
                            if self.last_frame_at else None),
            }
