#!/usr/bin/env python3
"""スライス済み .gcode.3mf を Bambu Lab プリンタへ LAN 送信するモジュール。

前提: プリンタが LAN Only Mode + Developer Mode (認可検証なしで
FTPS / MQTT が使える状態)。通信はすべて標準ライブラリのみ。

  - アップロード: Implicit FTPS (port 990, bblp / アクセスコード) で
    プリンタの microSD の /cache/ へ置く
  - 印刷開始: MQTT (port 8883, TLS) の print.project_file コマンド
    (ペイロード形式は OpenBambuAPI の canonical form に準拠)
  - 状態取得: MQTT の pushing.pushall + report のマージ

単体でも使える:
  python3 sender.py status [--config config.json]
  python3 sender.py upload  file.gcode.3mf [--dry-run]
  python3 sender.py print   file.gcode.3mf [--dry-run]
"""

from __future__ import annotations

import argparse
import ftplib
import hashlib
import json
import ssl
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mqtt_min import MqttClient, MqttError, collect_print_state  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PRINTABLE_STATES = ("IDLE", "FINISH", "FAILED")


class SenderError(Exception):
    pass


# ------------------------------------------------------------------ 設定
def load_config(path: Path | None = None) -> dict:
    if path is None:
        cfg = ROOT / "config.json"
        path = cfg if cfg.exists() else ROOT / "config.example.json"
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SenderError(f"設定ファイルが読めません: {path} ({e})")
    p = data.get("printer", {})
    data["_configured"] = bool(p.get("host") and p.get("serial")
                               and p.get("access_code")
                               and "YOUR" not in str(p.get("host", "YOUR")))
    return data


def _printer(cfg: dict) -> tuple[str, str, str]:
    if not cfg.get("_configured"):
        raise SenderError(
            "プリンタ未設定です。config.json に host (IP) / serial / "
            "access_code を記入してください")
    p = cfg["printer"]
    return str(p["host"]), str(p["serial"]), str(p["access_code"])


# ------------------------------------------------------------------ 検証
def validate_3mf(path: Path) -> dict:
    """project_file で送れる .gcode.3mf か検証し、プレート情報を返す。"""
    if not zipfile.is_zipfile(path):
        raise SenderError("ファイルが 3MF (ZIP) ではありません")
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        plates = sorted(n for n in names
                        if n.startswith("Metadata/plate_") and n.endswith(".gcode"))
        if not plates:
            raise SenderError(
                "Metadata/plate_*.gcode が入っていません。"
                "スライス済み .gcode.3mf が必要です (通常の .3mf は送れません)")
        gcode = z.read(plates[0])
    return {"param": plates[0],
            "plate_md5": hashlib.md5(gcode).hexdigest(),
            "size": path.stat().st_size}


# ------------------------------------------------------------------ FTPS
def _ftp_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    # プリンタ側 (vsFTPd) のデータ接続は TLS セッション再利用が前提。
    # TLS 1.3 の非同期チケット方式だと再利用が競合して転送が止まる
    # 事例があるため、再利用が同期的に済む TLS 1.2 に上限を付ける。
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    return ctx


class _ImplicitFTP_TLS(ftplib.FTP_TLS):
    """Implicit FTPS (接続直後から TLS) 用の FTP_TLS サブクラス。

    データ接続では制御接続の TLS セッションを再利用する
    (ntransfercmd の上書き)。プリンタ側はセッション再利用を
    必須としており、これをしないと転送がタイムアウトする。
    """

    @property
    def sock(self):  # type: ignore[override]
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(
                conn, server_hostname=self.host,
                session=self.sock.session)
        return conn, size


def _stor(ftp: ftplib.FTP, name: str, fp) -> str:
    """STOR を自前ループで送る。

    ftplib の storbinary は転送後に conn.unwrap() (TLS の
    close_notify 交換) を試みるが、プリンタ側はそれに応じず
    切断するため例外になり、完了応答 226 が読み残されて
    制御接続がずれる。自前ループでは素の close で終え、
    応答は voidresp で確実に読む。
    """
    conn = ftp.transfercmd(f"STOR {name}")
    try:
        while True:
            chunk = fp.read(32768)
            if not chunk:
                break
            conn.sendall(chunk)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return ftp.voidresp()


def _nlst(ftp: ftplib.FTP) -> list[str]:
    """NLST を自前ループで読む (_stor と同じ理由)。"""
    conn = ftp.transfercmd("NLST")
    data = b""
    try:
        while True:
            try:
                chunk = conn.recv(8192)
            except OSError:
                break  # 切断側の作法にばらつきがあるため EOF とみなす
            if not chunk:
                break
            data += chunk
    finally:
        try:
            conn.close()
        except Exception:
            pass
    ftp.voidresp()
    text = data.decode("utf-8", "replace")
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


def upload(cfg: dict, filepath: Path, dry_run: bool = False,
           dest_dir: str = "/cache") -> dict:
    """FTPS でファイルを置く。

    dest_dir="/cache" が通常の置き場 (送信して開始する用)。
    "/" (カードのルート) に置くと、プリンタの画面の
    ファイル一覧から選んで印刷できる。
    """
    info = validate_3mf(filepath)
    name = filepath.name
    prefix = "" if dest_dir == "/" else dest_dir.rstrip("/")
    dest = f"{prefix}/{name}"
    if dry_run:
        host = str(cfg.get("printer", {}).get("host") or "(未設定)")
        return {"dry_run": True, "action": "upload", "host": host,
                "dest": dest, **info}
    host, _serial, code = _printer(cfg)
    ftp = _ImplicitFTP_TLS(context=_ftp_context())
    try:
        ftp.connect(host, 990, timeout=30)
        ftp.login("bblp", code)
        ftp.prot_p()
        if dest_dir == "/":
            ftp.cwd("/")
        else:
            try:
                ftp.cwd(dest_dir)
            except ftplib.error_perm:
                try:
                    ftp.mkd(dest_dir)
                    ftp.cwd(dest_dir)
                except ftplib.error_perm:
                    pass  # ルート直下に置く (url 側と合わせる必要があるため通常は来ない)
        stor_error = None
        try:
            with open(filepath, "rb") as fp:
                _stor(ftp, name, fp)
        except (OSError, ftplib.Error) as e:
            stor_error = e
        # 転送の成否は SD 上のサイズで照合する (完了応答 226 と
        # データ接続クローズの競合で 426 等が返る場合があるため、
        # サイズが一致していれば成功とみなす)
        remote_size = None
        try:
            remote_size = ftp.size(name)
        except (OSError, ftplib.Error):
            pass
        if remote_size is not None and remote_size != info["size"]:
            raise SenderError(
                f"FTPS アップロード後のサイズが一致しません "
                f"(local {info['size']} / remote {remote_size})")
        if stor_error is not None and remote_size != info["size"]:
            raise stor_error
    except SenderError:
        raise
    except (OSError, ftplib.Error) as e:
        raise SenderError(f"FTPS アップロードに失敗しました: {e} "
                          "(切り分けには sender.py ftps-test が使えます)")
    finally:
        try:
            ftp.quit()
        except Exception:
            try:
                ftp.close()
            except Exception:
                pass
    return {"uploaded": True, "dest": dest, **info}


def ftps_test(cfg: dict) -> dict:
    """FTPS の段階診断: 接続→ログイン→保護→/cache 一覧を順に試す。

    どの段階で落ちるかで、ネットワーク / 認証 / データ接続
    (セッション再利用) / SD カードのどれが問題か切り分けられる。
    """
    host, _serial, code = _printer(cfg)
    stages: list[dict] = []

    def stage(name: str, fn) -> None:
        try:
            detail = fn()
        except Exception as e:  # noqa: BLE001 - 診断用に全て拾う
            stages.append({"stage": name, "ok": False,
                           "detail": f"{type(e).__name__}: {e}"[:300]})
            raise
        stages.append({"stage": name, "ok": True,
                       "detail": str(detail)[:200] if detail else ""})

    ftp = _ImplicitFTP_TLS(context=_ftp_context())
    try:
        stage("connect", lambda: ftp.connect(host, 990, timeout=15))
        stage("login", lambda: ftp.login("bblp", code))
        stage("prot_p", ftp.prot_p)
        stage("cwd /cache", lambda: ftp.cwd("/cache"))
        stage("list (data connection)", lambda: _nlst(ftp))
    except Exception:  # noqa: BLE001 - stages に記録済み
        pass
    finally:
        try:
            ftp.quit()
        except Exception:
            try:
                ftp.close()
            except Exception:
                pass
    return {"host": host, "stages": stages,
            "all_ok": bool(stages) and all(s["ok"] for s in stages)}


# ------------------------------------------------------------------ MQTT
def status(cfg: dict, collect_seconds: float = 4.0) -> dict:
    host, serial, code = _printer(cfg)
    client = MqttClient(host, 8883, "bblp", code)
    try:
        client.connect()
        state = collect_print_state(client, serial, seconds=collect_seconds)
    except MqttError as e:
        raise SenderError(f"MQTT 接続に失敗しました: {e}")
    finally:
        client.disconnect()
    keys = ("gcode_state", "mc_percent", "mc_remaining_time", "layer_num",
            "total_layer_num", "nozzle_temper", "bed_temper", "subtask_name",
            "gcode_file", "print_error", "wifi_signal", "lights_report",
            # stg_cur = 実行中ステージ (レベリング・校正・加熱など。
            # -1 はステージなし)。UI 側で名前を引いて表示する
            "stg_cur", "stg", "mc_print_stage", "mc_print_sub_stage")
    return {k: state.get(k) for k in keys if k in state} | {"raw_ok": bool(state)}


# 印刷開始コマンド (project_file) のパラメータ定義:
# (キー, 表示名, 組み込み既定値)。config.json の print_defaults が
# 既定値を上書きし、UI のチェックボックスが印刷ごとに上書きする。
# UI はこの定義から既定値を表示する (サーバーと表示の単一の置き場)
PRINT_PARAMS = [
    ("bed_levelling", "ベッドレベリング", True),
    ("flow_cali", "ダイナミックフローキャリブレーション", True),
    ("vibration_cali", "振動補償キャリブレーション", False),
    ("timelapse", "タイムラプス", False),
    ("layer_inspect", "レイヤー検査", True),
    ("use_ams", "AMS使用", False),
]
PRINT_PARAM_DEFAULTS = {k: d for k, _label, d in PRINT_PARAMS}


def print_param_state(cfg: dict) -> list[dict]:
    """UI 表示用に、各パラメータの実効既定値 (組み込み既定に
    config の print_defaults を重ねたもの) を返す。"""
    over = cfg.get("print_defaults", {}) or {}
    return [{"key": k, "label": label, "default": bool(over.get(k, d))}
            for k, label, d in PRINT_PARAMS]


def build_payload(cfg: dict, filepath: Path, info: dict,
                  options: dict | None = None) -> dict:
    o = dict(cfg.get("print_defaults", {}))
    if options:
        o.update(options)
    d = PRINT_PARAM_DEFAULTS
    return {"print": {
        "sequence_id": "0",
        "command": "project_file",
        "param": info["param"],
        "project_id": "0", "profile_id": "0", "task_id": "0", "subtask_id": "0",
        "subtask_name": filepath.stem.replace(".gcode", ""),
        "file": "",
        "url": f"file:///sdcard/cache/{filepath.name}",
        "md5": "",
        "timelapse": bool(o.get("timelapse", d["timelapse"])),
        "bed_type": "auto",
        # 資料によって綴りが bed_leveling / bed_levelling と揺れるため両方送る
        # (実機向け実装でも両方送る例がある。未知フィールドは無視される)
        "bed_leveling": bool(o.get("bed_levelling", d["bed_levelling"])),
        "bed_levelling": bool(o.get("bed_levelling", d["bed_levelling"])),
        "flow_cali": bool(o.get("flow_cali", d["flow_cali"])),
        # Studio は送信時の振動補償キャリブレーションを常にオフで送る
        # (開始 G-code 内の振動スイープ自体はフラグ無関係に毎回走る)
        "vibration_cali": bool(o.get("vibration_cali", d["vibration_cali"])),
        "layer_inspect": bool(o.get("layer_inspect", d["layer_inspect"])),
        "ams_mapping": [0],
        "use_ams": bool(o.get("use_ams", d["use_ams"])),
    }}


def start_print(cfg: dict, filepath: Path, options: dict | None = None,
                dry_run: bool = False) -> dict:
    info = validate_3mf(filepath)
    payload = build_payload(cfg, filepath, info, options)
    if dry_run:
        host = str(cfg.get("printer", {}).get("host") or "(未設定)")
        return {"dry_run": True, "action": "print", "host": host,
                "payload": payload, **info}
    host, serial, code = _printer(cfg)

    before = status(cfg)
    gs = before.get("gcode_state")
    if gs and gs not in PRINTABLE_STATES:
        raise SenderError(f"プリンタが印刷可能な状態ではありません (現在: {gs})")

    up = upload(cfg, filepath)

    client = MqttClient(host, 8883, "bblp", code)
    try:
        client.connect()
        client.publish(f"device/{serial}/request", json.dumps(payload))
        after = collect_print_state(client, serial, seconds=5.0)
    except MqttError as e:
        raise SenderError(f"印刷開始コマンドの送信に失敗しました: {e}")
    finally:
        client.disconnect()
    return {"started": True, "upload": up,
            "state_after": after.get("gcode_state"),
            "subtask_name": after.get("subtask_name")}


def stop_print(cfg: dict, dry_run: bool = False) -> dict:
    """実行中の印刷を中止する (MQTT の print stop コマンド)。"""
    payload = {"print": {"sequence_id": "0", "command": "stop", "param": ""}}
    if dry_run:
        host = str(cfg.get("printer", {}).get("host") or "(未設定)")
        return {"dry_run": True, "action": "stop", "host": host,
                "payload": payload}
    host, serial, code = _printer(cfg)
    client = MqttClient(host, 8883, "bblp", code)
    try:
        client.connect()
        client.publish(f"device/{serial}/request", json.dumps(payload))
        after = collect_print_state(client, serial, seconds=4.0)
    except MqttError as e:
        raise SenderError(f"印刷中止コマンドの送信に失敗しました: {e}")
    finally:
        client.disconnect()
    return {"stopped": True, "state_after": after.get("gcode_state")}


def resume_print(cfg: dict, dry_run: bool = False) -> dict:
    """一時停止中の印刷を再開する (MQTT の print resume コマンド)。

    手動色変え (M400 U1) のポーズからの再開もこれでできる。
    """
    payload = {"print": {"sequence_id": "0", "command": "resume",
                         "param": ""}}
    if dry_run:
        host = str(cfg.get("printer", {}).get("host") or "(未設定)")
        return {"dry_run": True, "action": "resume", "host": host,
                "payload": payload}
    host, serial, code = _printer(cfg)
    client = MqttClient(host, 8883, "bblp", code)
    try:
        client.connect()
        client.publish(f"device/{serial}/request", json.dumps(payload))
        after = collect_print_state(client, serial, seconds=4.0)
    except MqttError as e:
        raise SenderError(f"印刷再開コマンドの送信に失敗しました: {e}")
    finally:
        client.disconnect()
    return {"resumed": True, "state_after": after.get("gcode_state")}


def set_light(cfg: dict, on: bool, dry_run: bool = False) -> dict:
    """チャンバーライトのオン/オフ (MQTT の system ledctrl コマンド)。"""
    payload = {"system": {
        "sequence_id": "0", "command": "ledctrl",
        "led_node": "chamber_light",
        "led_mode": "on" if on else "off",
        "led_on_time": 500, "led_off_time": 500,
        "loop_times": 0, "interval_time": 0}}
    if dry_run:
        host = str(cfg.get("printer", {}).get("host") or "(未設定)")
        return {"dry_run": True, "action": "light", "host": host,
                "payload": payload}
    host, serial, code = _printer(cfg)
    client = MqttClient(host, 8883, "bblp", code)
    try:
        client.connect()
        client.publish(f"device/{serial}/request", json.dumps(payload))
    except MqttError as e:
        raise SenderError(f"ライト制御コマンドの送信に失敗しました: {e}")
    finally:
        client.disconnect()
    return {"light": "on" if on else "off"}


# ------------------------------------------------------------------ CLI
def main() -> int:
    ap = argparse.ArgumentParser(description="Bambu プリンタへ LAN 送信")
    ap.add_argument("command",
                    choices=["status", "upload", "print", "ftps-test", "stop",
                             "light"])
    ap.add_argument("file", nargs="?", type=Path)
    ap.add_argument("--config", type=Path, default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--state", choices=["on", "off"], default="on",
                    help="light コマンド用")
    ap.add_argument("--root", action="store_true",
                    help="upload 用: /cache ではなくカードのルートに置く")
    args = ap.parse_args()
    cfg = load_config(args.config)
    try:
        if args.command == "status":
            result = status(cfg)
        elif args.command == "stop":
            result = stop_print(cfg, dry_run=args.dry_run)
        elif args.command == "light":
            result = set_light(cfg, args.state == "on",
                               dry_run=args.dry_run)
        elif args.command == "ftps-test":
            result = ftps_test(cfg)
        elif args.command == "upload":
            result = upload(cfg, args.file, dry_run=args.dry_run,
                            dest_dir="/" if args.root else "/cache")
        else:
            result = start_print(cfg, args.file, dry_run=args.dry_run)
    except SenderError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
