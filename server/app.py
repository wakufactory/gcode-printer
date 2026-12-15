#!/usr/bin/env python3
"""G-code モデリング + 汎用 G-code 印刷 のローカルサーバー (Mac 用)。

標準ライブラリのみで動作する (生成エンジン側で shapely が必要)。

ジョブの考え方:
  ジョブ = 素の G-code 本体 (body.gcode) + メタ情報。テンプレート
  (.gcode.3mf) との合成は印刷側の操作として分離してあり、
  テンプレートを変えて再合成できる。合成済み .gcode.3mf を直接
  受け取ったジョブは印刷のみ (テンプレート変更不可)。
  本体の入口は3つ: 左ペインのモデリング生成、HTTP API
  (POST /api/jobs、他の G-code 生成ツールとの連携用)、
  ブラウザからのファイル読み込み (POST /api/jobs/file)。

  GET  /                        ブラウザ UI
  GET  /MODEL_DSL.md            モデルソース言語の仕様書 (UI のリファレンス用)
  POST /api/generate            モデルソース (DSL / JSON) → 本体生成 → ジョブ
  GET  /api/jobs                ジョブ一覧 (新しい順)
  POST /api/jobs                本体 G-code をジョブとして投入 {name, body, ...}
                                合成済みは {name, wrapped_b64, filename}
  POST /api/jobs/file           ファイル読み込み {filename, content_b64}
  GET  /api/jobs/<id>           ジョブ詳細
  POST /api/jobs/<id>/wrap      テンプレートを選んで合成 {template}
  POST /api/jobs/<id>/delete    ジョブ削除
  GET  /api/jobs/<id>/file      合成済み .gcode.3mf のダウンロード
  GET  /api/jobs/<id>/path      WebGL プレビュー用のパス (押し出し区間+
                                各区間の元行番号と層番号)
  GET  /api/jobs/<id>/gcode     プレビュー対応表示用の G-code テキスト
                                (本体、無ければ合成済み plate)
  POST /api/jobs/<id>/upload    プリンタへアップロードのみ (FTPS)
  POST /api/jobs/<id>/print     アップロード + 印刷開始 (MQTT, confirm 必須)
  GET  /api/printer/status      プリンタ状態 (MQTT)
  GET  /api/camera/state        カメラポンプの状態
  GET  /api/camera/frame        カメラの最新フレーム (JPEG)
  GET  /api/camera/stream       カメラの MJPEG ストリーム
  POST /api/camera/power        カメラポンプの開始/停止 {on: bool}
  POST /api/printer/light       チャンバーライト {on: bool}
  POST /api/printer/stop        印刷中止 (MQTT, confirm 必須)
  POST /api/printer/resume      一時停止の再開 (MQTT)
  GET  /api/config              設定状態 (アクセスコードは返さない)

モデリング生成は engine/gcode_model.py をサブプロセスで呼び
(--emit-body で本体だけ受け取る)、合成は engine/gcode_wrap.py が行う。
ジョブは work/<id>/ に残り、サーバー再起動後も一覧に出る。
"""

from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import sys
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "engine"
TEMPLATE_DIR = ROOT / "templates"
DEFAULT_TEMPLATE = "PETG_lowhplate.gcode.3mf"
WORK = ROOT / "work"
sys.path.insert(0, str(ROOT / "server"))
sys.path.insert(0, str(ENGINE))
import camera as cam  # noqa: E402
import gcode_wrap as gw  # noqa: E402  (標準ライブラリのみ)
import sender as snd  # noqa: E402
try:
    import model_dsl  # noqa: E402
except Exception:  # noqa: BLE001  (shapely 未導入など。生成時のみ必要)
    model_dsl = None
from ui import UI_HTML  # noqa: E402

JOBS: dict[str, dict] = {}
PUMP = cam.CameraPump()


def camera_target() -> tuple[str, str] | None:
    """config からカメラ接続先 (host, access_code) を返す。未設定なら None。"""
    try:
        host, _serial, code = snd._printer(load_cfg())
    except snd.SenderError:
        return None
    return host, code


def load_cfg() -> dict:
    return snd.load_config()


def list_templates() -> list[str]:
    """templates/ フォルダ内の .gcode.3mf 一覧 (ファイル名のみ)。"""
    if not TEMPLATE_DIR.is_dir():
        return []
    return sorted(p.name for p in TEMPLATE_DIR.glob("*.gcode.3mf")
                  if p.is_file())


def default_template_name() -> str | None:
    names = list_templates()
    if DEFAULT_TEMPLATE in names:
        return DEFAULT_TEMPLATE
    return names[0] if names else None


def resolve_template(name) -> Path:
    names = list_templates()
    if not names:
        raise snd.SenderError(
            "templates フォルダに .gcode.3mf がありません。"
            "Studio でスライスしたファイルを templates/ に入れてください")
    if name:
        if name not in names:
            raise snd.SenderError(f"テンプレートが見つかりません: {name}")
        return TEMPLATE_DIR / name
    return TEMPLATE_DIR / default_template_name()


def job_dir(job_id: str) -> Path:
    return WORK / job_id


# 生成 (print:) パラメータの定義: (キー, 表示名, 既定値)。
# 既定値はエンジン CLI (gcode_model.py) の argparse 既定と一致させる。
# None はキーごとに意味が違う (mode=自動判定, pitch=テンプレートの
# 層高, speed_slope=無効) ため、表示は _fmt_gen_value で整える
GEN_PARAM_DEFS = [
    ("mode", "モード", None),
    ("pitch", "ピッチ", None),
    ("walls", "壁の周数", 1),
    ("infill", "インフィル", "none"),
    ("seam", "シーム", "back"),
    ("brim", "ブリム (mm)", 0),
    ("base_grid", "土台格子 間隔 (mm)", 0),
    ("speed_factor", "速度係数", 1),
    ("speed_slope", "斜面速度 下限", None),
    ("flow_factor", "流量係数", 1),
    ("fade_mm", "フェード (mm)", 10),
    ("no_base", "土台なし", False),
    ("absolute", "絶対座標", False),
]


def _fmt_gen_num(v) -> str:
    f = float(v)
    return str(int(f)) if f == int(f) else str(f)


def _fmt_gen_value(key: str, v) -> str:
    if key in ("no_base", "absolute"):
        return "オン" if v else "オフ"
    if key == "mode":
        return v if v in ("spiral", "layered") else "自動"
    if key == "pitch":
        return _fmt_gen_num(v) if v not in (None, "") else "テンプレートの層高"
    if key == "speed_slope":
        return _fmt_gen_num(v) if v else "なし"
    if isinstance(v, bool):
        return "オン" if v else "オフ"
    if isinstance(v, (int, float)):
        return _fmt_gen_num(v)
    return str(v)


def gen_param_state(options: dict, actual_mode: str | None = None) -> list[dict]:
    """生成結果表示用: print: パラメータの実効値と既定値を返す。
    specified はソースに明示されていたかどうか。モードが自動の
    ときは、エンジンが実際に使ったモードを actual に入れる。"""
    out = []
    for key, label, default in GEN_PARAM_DEFS:
        specified = key in options and options[key] not in (None, "")
        value = options[key] if specified else default
        entry = {"key": key, "label": label,
                 "value": _fmt_gen_value(key, value),
                 "default": _fmt_gen_value(key, default),
                 "specified": specified}
        if key == "mode" and not specified and actual_mode:
            entry["actual"] = actual_mode
        out.append(entry)
    return out


# ---------------------------------------------------------------- ジョブ管理
# ジョブ = 素の G-code 本体 + メタ情報。work/<id>/ に
#   meta.json / body.gcode / wrapped/<テンプレート名>/<名前>.gcode.3mf
# を持ち、サーバー再起動時に meta.json から復元する。
# 合成済み .gcode.3mf を直接受け取ったジョブ (source="wrapped") は
# body.gcode を持たず、テンプレート変更はできない。

def _slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", str(name)).strip("_") or "job"


def public_job(job: dict, full: bool = False) -> dict:
    out = {k: v for k, v in job.items() if not k.startswith("_")}
    if not full:
        out.pop("log", None)   # 一覧ではエンジン出力を持ち回らない
    return out


def save_meta(job: dict) -> None:
    (job["_dir"] / "meta.json").write_text(
        json.dumps(public_job(job, full=True), ensure_ascii=False, indent=2),
        encoding="utf-8")


def load_jobs() -> None:
    """work/ 以下の既存ジョブを読み込む (旧形式の meta も移行する)。"""
    if not WORK.is_dir():
        return
    for d in sorted(WORK.iterdir()):
        meta = d / "meta.json"
        if not d.is_dir() or not meta.exists():
            continue
        try:
            job = json.loads(meta.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        job["_dir"] = d
        if "source" not in job:
            # 旧形式: 生成と同時に合成済みファイルができていた時代の
            # ジョブ。本体が無いので合成済みジョブとして扱う
            job["source"] = "wrapped"
            job.setdefault("created", "")
            job.setdefault("spiral", False)
            job.setdefault("gen_config", None)
            job.setdefault("stats", None)
            job["wrapped"] = {"template": job.get("template"),
                              "file": job.get("file"),
                              "size": job.get("size"),
                              "z_check": job.get("z_check"),
                              "mismatch": []}
        JOBS[job["id"]] = job


def new_job(name: str, source: str) -> dict:
    slug = _slug(name)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    job_id = f"{stamp}_{slug}"
    n = 2
    while job_id in JOBS or job_dir(job_id).exists():
        job_id = f"{stamp}_{slug}-{n}"
        n += 1
    d = job_dir(job_id)
    d.mkdir(parents=True)
    job = {"id": job_id, "name": slug, "source": source,
           "created": time.strftime("%Y-%m-%d %H:%M:%S"),
           "template": None, "spiral": False, "gen_config": None,
           "stats": None, "bbox": None, "segments": None,
           "wrapped": None, "warnings": [], "_dir": d}
    JOBS[job_id] = job
    return job


def set_body(job: dict, body_text: str, stats: dict | None = None,
             gen_config: dict | None = None, spiral: bool = False) -> None:
    """ジョブに本体 G-code を登録し、統計とプレビュー情報を付ける。"""
    (job["_dir"] / "body.gcode").write_text(body_text, encoding="utf-8")
    st = gw.body_stats(body_text)
    if stats:
        # 生成側が正確な値 (層数・フィラメント長) を知っている場合は
        # そちらを優先する (合成ヘッダーの書き換えに使う)
        st.update({k: v for k, v in stats.items() if v is not None})
    job["stats"] = st
    job["gen_config"] = gen_config
    job["spiral"] = bool(spiral)
    pinfo = extract_path(job)
    job["bbox"] = pinfo["bbox"]
    job["segments"] = pinfo["count"]


def wrap_job(job: dict, template_name=None) -> dict:
    """本体をテンプレートと合成して印刷用 .gcode.3mf を作る。

    テンプレートファイルが差し替わっていても古い合成結果を
    使わないよう、呼ばれるたびに合成し直す (zip の詰め直しだけ
    なので速い)。
    """
    body_path = job["_dir"] / "body.gcode"
    if not body_path.exists():
        if template_name and template_name != job.get("template"):
            raise snd.SenderError(
                "合成済みファイルのジョブはテンプレートを変更できません")
        return job
    tpl = resolve_template(template_name or job.get("template"))
    body = body_path.read_text(encoding="utf-8", errors="replace")
    out = (job["_dir"] / "wrapped" / tpl.name.removesuffix(".gcode.3mf")
           / f"{job['name']}.gcode.3mf")
    out.parent.mkdir(parents=True, exist_ok=True)
    stats = job.get("stats") or {}
    gw.wrap_3mf(tpl, body, out,
                layer_count=stats.get("layers") or None,
                filament_mm=stats.get("filament_mm") or None,
                spiral_mode_patch=bool(job.get("spiral")),
                layer_height=(job.get("gen_config") or {}).get("layer_height"))
    info = snd.validate_3mf(out)
    with zipfile.ZipFile(out) as zf:
        plate = next(n for n in zf.namelist()
                     if n.lower().endswith("plate_1.gcode"))
        z_check = check_tail_z(zf.read(plate).decode("utf-8", "replace"))
    job["template"] = tpl.name
    job["wrapped"] = {
        "template": tpl.name,
        "file": str(out.relative_to(job["_dir"])),
        "size": out.stat().st_size,
        "z_check": z_check,
        "mismatch": gw.config_mismatch(job.get("gen_config"),
                                       gw.template_info(tpl)),
        **info}
    save_meta(job)
    return job


def wrapped_path(job: dict) -> Path:
    """印刷・送信に使う合成済みファイル (無ければ合成する)。"""
    w = job.get("wrapped")
    if not w or not (job["_dir"] / w["file"]).exists():
        wrap_job(job)
        w = job.get("wrapped")
    if not w:
        raise snd.SenderError("合成済みファイルがありません")
    return job["_dir"] / w["file"]


def create_body_job(name: str, body_text: str, source: str,
                    template_name=None, stats=None, gen_config=None,
                    spiral: bool = False) -> dict:
    # 合成済み全文 .gcode (各ツールの既定 .gcode 出力など) は
    # 本体として合成し直すと開始/終了コードが二重になるので、
    # そのまま印刷用ジョブとして取り込む
    if ("MACHINE_END_GCODE_START" in body_text
            or "MACHINE_START_GCODE" in body_text):
        return create_full_gcode_job(name, body_text, source)
    job = new_job(name, source)
    try:
        set_body(job, body_text, stats=stats, gen_config=gen_config,
                 spiral=spiral)
        wrap_job(job, template_name)
    except Exception:
        JOBS.pop(job["id"], None)
        shutil.rmtree(job["_dir"], ignore_errors=True)
        raise
    save_meta(job)
    return job


def create_full_gcode_job(name: str, text: str, source: str) -> dict:
    """合成済み全文 .gcode をそのまま印刷用ジョブにする。

    テンプレートの zip 構造だけ借りて梱包する。テンプレート切替は
    できない (切替したい場合は素の本体を読み込む)。
    """
    job = new_job(name, "wrapped")
    try:
        target = job["_dir"] / f"{job['name']}.gcode.3mf"
        gw.pack_full_gcode(resolve_template(None), text, target)
        info = snd.validate_3mf(target)
        job["stats"] = gw.body_stats(text)
        job["wrapped"] = {"template": None, "file": target.name,
                          "size": target.stat().st_size,
                          "z_check": check_tail_z(text),
                          "mismatch": [], **info}
        job["warnings"].append(
            "合成済み全文 G-code として取り込みました。"
            "テンプレートの切替はできません (切替したい場合は "
            "--body-out の本体 .gcode を読み込んでください)")
        pinfo = extract_path(job)
        job["bbox"] = pinfo["bbox"]
        job["segments"] = pinfo["count"]
    except Exception:
        JOBS.pop(job["id"], None)
        shutil.rmtree(job["_dir"], ignore_errors=True)
        raise
    save_meta(job)
    return job


def create_wrapped_job(name: str, data: bytes, source: str) -> dict:
    """合成済み .gcode.3mf をそのままジョブにする (印刷のみ)。"""
    job = new_job(name, "wrapped")
    try:
        target = job["_dir"] / f"{job['name']}.gcode.3mf"
        target.write_bytes(data)
        info = snd.validate_3mf(target)
        with zipfile.ZipFile(target) as zf:
            plate = next(n for n in zf.namelist()
                         if n.lower().endswith("plate_1.gcode"))
            text = zf.read(plate).decode("utf-8", "replace")
        job["wrapped"] = {"template": None, "file": target.name,
                          "size": target.stat().st_size,
                          "z_check": check_tail_z(text),
                          "mismatch": [], **info}
        pinfo = extract_path(job)
        job["bbox"] = pinfo["bbox"]
        job["segments"] = pinfo["count"]
    except Exception:
        JOBS.pop(job["id"], None)
        shutil.rmtree(job["_dir"], ignore_errors=True)
        raise
    save_meta(job)
    return job


def run_generate(model: dict, options: dict, name: str,
                 template_name=None, source_text: str | None = None,
                 gen_profile: dict | None = None) -> dict:
    """モデリング生成: エンジンから本体だけ受け取り、ジョブ化して合成する。

    テンプレートは生成時の設定 (温度・流量など) の取り込みに使う。
    層高・線幅は gen_profile で明示指定でき、その場合はテンプレート
    より優先する (モデリング側で決め、テンプレートとの一致は
    合成時・印刷時に確認する)。生成時設定はジョブに記録される。
    """
    tpl = resolve_template(template_name)
    job = new_job(name, "modeling")
    d = job["_dir"]
    try:
        inp = d / "input.json"
        body_path = d / "body.gcode"
        inp.write_text(json.dumps(model, ensure_ascii=False), encoding="utf-8")
        if source_text is not None:
            (d / "input.gmodel").write_text(source_text, encoding="utf-8")

        cmd = [sys.executable, str(ENGINE / "gcode_model.py"), str(inp),
               "--output", str(body_path), "--wrap", str(tpl), "--emit-body"]
        if gen_profile:
            if gen_profile.get("layer_height"):
                cmd += ["--layer-height", str(float(gen_profile["layer_height"]))]
            if gen_profile.get("line_width"):
                cmd += ["--line-width", str(float(gen_profile["line_width"]))]
        mode = options.get("mode")
        if mode in ("spiral", "layered"):
            cmd += ["--mode", mode]
        if options.get("pitch"):
            cmd += ["--pitch", str(float(options["pitch"]))]
        if options.get("speed_factor") not in (None, "", 1, 1.0):
            cmd += ["--speed-factor", str(float(options["speed_factor"]))]
        if options.get("speed_slope"):
            cmd += ["--speed-slope", str(float(options["speed_slope"]))]
        if options.get("flow_factor") not in (None, "", 1, 1.0):
            cmd += ["--flow-factor", str(float(options["flow_factor"]))]
        if options.get("fade_mm") not in (None, ""):
            cmd += ["--fade-mm", str(float(options["fade_mm"]))]
        if options.get("no_base"):
            cmd += ["--no-base"]
        if options.get("absolute"):
            cmd += ["--absolute"]
        if options.get("walls"):
            cmd += ["--walls", str(int(options["walls"]))]
        if options.get("infill") in ("none", "solid", "disk"):
            cmd += ["--infill", str(options["infill"])]
        if options.get("brim") not in (None, "", 0, 0.0):
            cmd += ["--brim", str(float(options["brim"]))]
        if options.get("base_grid") not in (None, "", 0, 0.0):
            cmd += ["--base-grid", str(float(options["base_grid"]))]
        if options.get("seam") in ("back", "corner"):
            cmd += ["--seam", str(options["seam"])]

        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180,
                              cwd=str(ENGINE))
        log = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode != 0 or not body_path.exists():
            raise snd.SenderError("生成に失敗しました:\n" + log.strip()[-3000:])

        def _machine_json(key):
            m = re.search(rf"^{key}: (\{{.*\}})$", log, re.M)
            return json.loads(m.group(1)) if m else None

        mm = re.search(r"^mode: (spiral|layered|script)$", log, re.M)
        body_text = body_path.read_text(encoding="utf-8", errors="replace")
        set_body(job, body_text, stats=_machine_json("body_stats"),
                 gen_config=_machine_json("body_config"),
                 spiral=bool(mm and mm.group(1) == "spiral"))
        job["log"] = log.strip()
        job["warnings"] = [ln for ln in log.splitlines()
                           if "warning" in ln.lower()]
        job["gen_params"] = gen_param_state(
            options, actual_mode=mm.group(1) if mm else None)
        wrap_job(job, tpl.name)
    except Exception:
        JOBS.pop(job["id"], None)
        shutil.rmtree(d, ignore_errors=True)
        raise
    save_meta(job)
    return job


_WORD_RE = re.compile(r"([A-Za-z])(-?\d+(?:\.\d+)?)")


def check_tail_z(gcode_text: str) -> dict:
    """終了コードで Z が本体の最高 Z 未満に戻る箇所がないか検査する。

    生成ファイルをシミュレーションし、本体の最後の押し出しより後ろで、
    本体の XY 範囲 (5mm マージン) 内へ入る移動が最高 Z + 0.4 未満の
    高さで行われていたら危険として返す。E のみの動作や相対モード
    (G91) の移動は対象外。
    """
    x = y = z = e = 0.0
    abs_e = False
    rel = False
    last_ext = -1
    body_max = 0.0
    bx = [float("inf"), float("inf"), float("-inf"), float("-inf")]
    recs = []
    lines = gcode_text.splitlines()
    marker = -1
    for i, raw in enumerate(lines):
        if "MACHINE_END_GCODE_START" in raw:
            marker = i
        if not raw or raw[0] == ";":
            continue
        line = raw.split(";", 1)[0].strip()
        if not line:
            continue
        cmd = line.split(None, 1)[0].upper()
        w = {k.upper(): float(v) for k, v in _WORD_RE.findall(line)}
        if cmd == "M83":
            abs_e = False
            continue
        if cmd == "M82":
            abs_e = True
            continue
        if cmd == "G90":
            rel = False
            continue
        if cmd == "G91":
            rel = True
            continue
        if cmd == "G92":
            if "E" in w:
                e = w["E"]
            continue
        if cmd not in ("G0", "G1", "G2", "G3"):
            continue
        if rel:
            nx = x + w.get("X", 0.0)
            ny = y + w.get("Y", 0.0)
            nz = z + w.get("Z", 0.0)
        else:
            nx, ny, nz = w.get("X", x), w.get("Y", y), w.get("Z", z)
        de = 0.0
        if "E" in w:
            de = (w["E"] - e) if abs_e else w["E"]
            e = w["E"] if abs_e else e + w["E"]
        ext = cmd == "G1" and de > 0 and (nx, ny, nz) != (x, y, z)
        recs.append((i, nx, ny, nz, rel, "Z" in w or (nx, ny) != (x, y)))
        if ext:
            last_ext = i
            body_max = max(body_max, nz)
            bx = [min(bx[0], nx), min(bx[1], ny),
                  max(bx[2], nx), max(bx[3], ny)]
        x, y, z = nx, ny, nz
    start = max(marker, last_ext + 1)
    hazards = []
    for (i, nx, ny, nz, r, acts) in recs:
        if i <= start or r or not acts:
            continue
        if (bx[0] - 5 <= nx <= bx[2] + 5 and bx[1] - 5 <= ny <= bx[3] + 5
                and nz < body_max + 0.4):
            hazards.append({"line": i + 1, "x": round(nx, 1),
                            "y": round(ny, 1), "z": round(nz, 2)})
    return {"ok": not hazards, "body_max_z": round(body_max, 2),
            "hazards": hazards[:10]}
_PATH_MAX_SEGMENTS = 150_000


def job_gcode_text(job: dict) -> str:
    """プレビュー/ダンプの元になる G-code テキスト。

    本体があれば本体、無ければ合成済み .gcode.3mf の plate。
    extract_path の行番号はこのテキストに対するもの。
    """
    body_path = job["_dir"] / "body.gcode"
    if body_path.exists():
        return body_path.read_text(encoding="utf-8", errors="replace")
    with zipfile.ZipFile(wrapped_path(job)) as z:
        names = [n for n in z.namelist() if n.endswith("plate_1.gcode")]
        if not names:
            raise snd.SenderError("3MF 内に G-code が見つかりません")
        return z.read(names[0]).decode("utf-8", "replace")


def extract_path(job: dict) -> dict:
    """押し出し区間を取り出して WebGL プレビュー用に返す。

    本体 G-code があればそれを、無ければ合成済み .gcode.3mf の
    plate_1.gcode を読む。開始/終了 G-code の押し出し (フラッシュや
    キャリブレーション線) はベッド外 (X<0 / Y<0) か E のみの動き
    なので、ベッド内側で実際に移動する G1 区間だけを拾うと本体
    パスだけが残る。結果は path.json にキャッシュする (本体は
    ジョブごとに不変)。
    """
    d = job["_dir"]
    cache = d / "path.json"
    if cache.exists():
        cached = json.loads(cache.read_text(encoding="utf-8"))
        if "lines" in cached:   # 旧キャッシュ (行番号なし) は作り直す
            return cached
    text = job_gcode_text(job)

    segs: list[float] = []
    seg_lines: list[int] = []   # 区間ごとの元 G-code 行番号 (1始まり)
    seg_layers: list[int] = []  # 区間ごとの層番号
    layer = 0
    x = y = z = e = 0.0
    absolute_e = True   # 既定は絶対 E (M83 で相対に切り替わる)
    relative_xyz = False
    for lineno, raw in enumerate(text.splitlines(), 1):
        if raw.startswith("; CHANGE_LAYER"):
            layer += 1
            continue
        if not raw or raw[0] in "; ":
            continue
        line = raw.split(";", 1)[0].strip()
        if not line:
            continue
        words = {k.upper(): float(v) for k, v in _WORD_RE.findall(line)}
        cmd = line.split(None, 1)[0].upper()
        if cmd == "M82":
            absolute_e = True
            continue
        if cmd == "M83":
            absolute_e = False
            continue
        if cmd == "G90":
            relative_xyz = False
            continue
        if cmd == "G91":
            relative_xyz = True
            continue
        if cmd == "G92":
            if "E" in words:
                e = words["E"]
            continue
        if cmd not in ("G0", "G1", "G2", "G3"):
            continue
        if relative_xyz:
            nx = x + words.get("X", 0.0)
            ny = y + words.get("Y", 0.0)
            nz = z + words.get("Z", 0.0)
        else:
            nx = words.get("X", x)
            ny = words.get("Y", y)
            nz = words.get("Z", z)
        de = 0.0
        if "E" in words:
            de = (words["E"] - e) if absolute_e else words["E"]
            e = words["E"] if absolute_e else e + words["E"]
        if (cmd == "G1" and de > 0 and (nx, ny, nz) != (x, y, z)
                and 0.0 <= x <= 180.0 and 0.0 <= y <= 180.0
                and 0.0 <= nx <= 180.0 and 0.0 <= ny <= 180.0
                and 0.0 <= z <= 250.0 and 0.0 <= nz <= 250.0):
            segs += [round(x, 2), round(y, 2), round(z, 2),
                     round(nx, 2), round(ny, 2), round(nz, 2)]
            seg_lines.append(lineno)
            seg_layers.append(max(layer, 1))
        x, y, z = nx, ny, nz

    nseg = len(segs) // 6
    if nseg > _PATH_MAX_SEGMENTS:
        stride = -(-nseg // _PATH_MAX_SEGMENTS)
        segs = [v for i in range(0, nseg, stride)
                for v in segs[i * 6:(i + 1) * 6]]
        seg_lines = seg_lines[::stride]
        seg_layers = seg_layers[::stride]
        nseg = len(segs) // 6
    if nseg:
        xs, ys, zs = segs[0::3], segs[1::3], segs[2::3]
        bbox = [min(xs), min(ys), min(zs), max(xs), max(ys), max(zs)]
    else:
        bbox = [0, 0, 0, 0, 0, 0]
    result = {"segments": segs, "count": nseg, "bbox": bbox,
              "lines": seg_lines, "layers": seg_layers,
              "layer_count": max(seg_layers) if seg_layers else 0}
    cache.write_text(json.dumps(result), encoding="utf-8")
    return result


class Handler(BaseHTTPRequestHandler):
    server_version = "GcodePrinterMac/1.0"

    def log_message(self, fmt, *args):  # 静かにする
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    # ---------------------------------------------------------- helpers
    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8"))

    def fail(self, msg, status=400):
        self.send_json({"ok": False, "error": str(msg)}, status)

    # ---------------------------------------------------------- GET
    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path == "/" or path == "/index.html":
                body = UI_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/MODEL_DSL.md":
                doc = ROOT / "MODEL_DSL.md"
                if not doc.exists():
                    return self.fail("MODEL_DSL.md がありません", 404)
                body = doc.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/config":
                cfg = load_cfg()
                p = cfg.get("printer", {})
                tpl_info = {}
                for n in list_templates():
                    try:
                        tpl_info[n] = gw.template_info(TEMPLATE_DIR / n)
                    except Exception:
                        pass
                self.send_json({"ok": True, "configured": cfg["_configured"],
                                "host": p.get("host", ""), "serial": p.get("serial", ""),
                                "templates": list_templates(),
                                "template_info": tpl_info,
                                "template": default_template_name(),
                                "print_params": snd.print_param_state(cfg)})
                return
            if path == "/api/printer/status":
                self.send_json({"ok": True, "status": snd.status(load_cfg())})
                return
            if path == "/api/camera/state":
                tgt = camera_target()
                self.send_json({"ok": True, "configured": tgt is not None,
                                **PUMP.state()})
                return
            if path == "/api/camera/frame":
                tgt = camera_target()
                if tgt is None:
                    return self.fail("プリンタが未設定です")
                PUMP.start(*tgt)
                _seq, frame = PUMP.latest()
                if frame is None:
                    return self.fail("カメラのフレームがまだ届いていません", 503)
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(frame)))
                self.end_headers()
                self.wfile.write(frame)
                return
            if path == "/api/camera/stream":
                self._serve_camera_stream()
                return
            if path == "/api/jobs":
                jobs = sorted(JOBS.values(),
                              key=lambda j: (j.get("created") or "", j["id"]),
                              reverse=True)
                self.send_json({"ok": True,
                                "jobs": [public_job(j) for j in jobs]})
                return
            m = re.fullmatch(r"/api/jobs/([^/]+)", path)
            if m:
                job = JOBS.get(m.group(1))
                if not job:
                    return self.fail("ジョブが見つかりません", 404)
                self.send_json({"ok": True, "job": public_job(job, full=True)})
                return
            m = re.fullmatch(r"/api/jobs/([^/]+)/(file|path|gcode)", path)
            if m:
                job = JOBS.get(m.group(1))
                if not job:
                    return self.fail("ジョブが見つかりません", 404)
                if m.group(2) == "path":
                    self.send_json({"ok": True, **extract_path(job)})
                    return
                if m.group(2) == "gcode":
                    body = job_gcode_text(job).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type",
                                     "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                target = wrapped_path(job)
                body = target.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header(
                    "Content-Disposition",
                    f'attachment; filename="{job["name"]}.gcode.3mf"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.fail("not found", 404)
        except snd.SenderError as e:
            self.fail(e)
        except Exception as e:  # noqa: BLE001
            self.fail(f"サーバーエラー: {e}", 500)

    def _serve_camera_stream(self):
        tgt = camera_target()
        if tgt is None:
            return self.fail("プリンタが未設定です")
        PUMP.start(*tgt)
        self.send_response(200)
        self.send_header("Content-Type",
                         "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        seq = 0
        try:
            while True:
                seq, frame = PUMP.wait_frame(seq, timeout=20.0)
                if frame is None:
                    continue
                self.wfile.write(
                    b"--frame\r\nContent-Type: image/jpeg\r\n"
                    b"Content-Length: " + str(len(frame)).encode()
                    + b"\r\n\r\n" + frame + b"\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return

    # ---------------------------------------------------------- POST
    def do_POST(self):
        path = urlparse(self.path).path
        try:
            body = self.read_json()
            if path == "/api/camera/power":
                if body.get("on"):
                    tgt = camera_target()
                    if tgt is None:
                        return self.fail("プリンタが未設定です")
                    PUMP.start(*tgt)
                else:
                    PUMP.stop()
                self.send_json({"ok": True, **PUMP.state()})
                return
            if path == "/api/printer/light":
                result = snd.set_light(load_cfg(), bool(body.get("on")),
                                       dry_run=bool(body.get("dry_run", False)))
                self.send_json({"ok": True, "result": result})
                return
            if path == "/api/printer/resume":
                result = snd.resume_print(
                    load_cfg(), dry_run=bool(body.get("dry_run", False)))
                self.send_json({"ok": True, "result": result})
                return
            if path == "/api/printer/stop":
                dry = bool(body.get("dry_run", True))
                if not dry and body.get("confirm") is not True:
                    return self.fail("印刷中止には confirm が必要です")
                result = snd.stop_print(load_cfg(), dry_run=dry)
                self.send_json({"ok": True, "result": result})
                return
            if path == "/api/generate":
                source = body.get("source")
                if isinstance(source, str) and source.strip():
                    if model_dsl is None:
                        return self.fail("DSL 変換器を読み込めませんでした"
                                         " (shapely が必要です)")
                    try:
                        model, options = model_dsl.parse_source(source)
                    except Exception as e:  # noqa: BLE001 (文法エラーを行番号つきで返す)
                        return self.fail(f"モデルソースのエラー: {e}")
                    job = run_generate(model, options,
                                       str(body.get("name") or "model"),
                                       body.get("template"),
                                       source_text=source,
                                       gen_profile=body.get("gen_profile"))
                else:
                    model = body.get("model")
                    if not isinstance(model, (dict, list)):
                        return self.fail("source (モデルソース) が必要です")
                    job = run_generate(model, body.get("options") or {},
                                       str(body.get("name") or "model"),
                                       body.get("template"),
                                       gen_profile=body.get("gen_profile"))
                self.send_json({"ok": True, "job": public_job(job, full=True)})
                return
            if path == "/api/jobs":
                # 他の G-code 生成ツールからの投入口。本体テキストか
                # 合成済み .gcode.3mf (base64) のどちらかを受ける
                name = str(body.get("name") or "job")
                source = body.get("source")
                if source not in ("api", "file"):
                    source = "api"
                if body.get("wrapped_b64"):
                    data = base64.b64decode(body["wrapped_b64"])
                    job = create_wrapped_job(name, data, source)
                elif isinstance(body.get("body"), str) and body["body"].strip():
                    job = create_body_job(
                        name, body["body"], source,
                        template_name=body.get("template"),
                        stats=body.get("stats"),
                        gen_config=body.get("gen_config"),
                        spiral=bool(body.get("spiral")))
                else:
                    return self.fail("body (本体 G-code) か wrapped_b64 が必要です")
                self.send_json({"ok": True, "job": public_job(job, full=True)})
                return
            if path == "/api/jobs/file":
                # ブラウザからのファイル読み込み。.gcode.3mf は合成済み
                # ジョブ、それ以外は本体 G-code として扱う
                filename = str(body.get("filename") or "job.gcode")
                data = base64.b64decode(body.get("content_b64") or "")
                if not data:
                    return self.fail("ファイルが空です")
                name = re.sub(r"(\.(gcode|3mf|txt))+$", "", filename,
                              flags=re.I) or "job"
                if filename.lower().endswith((".gcode.3mf", ".3mf")):
                    job = create_wrapped_job(name, data, "file")
                else:
                    job = create_body_job(
                        name, data.decode("utf-8", "replace"), "file",
                        template_name=body.get("template"))
                self.send_json({"ok": True, "job": public_job(job, full=True)})
                return
            m = re.fullmatch(r"/api/jobs/([^/]+)/(wrap|delete)", path)
            if m:
                job = JOBS.get(m.group(1))
                if not job:
                    return self.fail("ジョブが見つかりません", 404)
                if m.group(2) == "wrap":
                    wrap_job(job, body.get("template"))
                    self.send_json({"ok": True,
                                    "job": public_job(job, full=True)})
                else:
                    JOBS.pop(job["id"], None)
                    shutil.rmtree(job["_dir"], ignore_errors=True)
                    self.send_json({"ok": True, "deleted": job["id"]})
                return
            m = re.fullmatch(r"/api/jobs/([^/]+)/(upload|print)", path)
            if m:
                job = JOBS.get(m.group(1))
                if not job:
                    return self.fail("ジョブが見つかりません", 404)
                cfg = load_cfg()
                target = wrapped_path(job)
                dry = bool(body.get("dry_run", True))
                if m.group(2) == "upload":
                    # dest="root" でカードのルートに置く (プリンタの
                    # 画面から選んで印刷できる)。既定は /cache
                    dest_dir = "/" if body.get("dest") == "root" else "/cache"
                    result = snd.upload(cfg, target, dry_run=dry,
                                        dest_dir=dest_dir)
                else:
                    if not dry and body.get("confirm") is not True:
                        return self.fail("印刷開始には confirm が必要です")
                    opts = {}
                    raw_opts = body.get("options") or {}
                    for key in ("bed_levelling", "flow_cali", "vibration_cali",
                                "timelapse", "layer_inspect", "use_ams"):
                        if key in raw_opts:
                            opts[key] = bool(raw_opts[key])
                    result = snd.start_print(cfg, target, options=opts,
                                             dry_run=dry)
                self.send_json({"ok": True, "result": result})
                return
            self.fail("not found", 404)
        except snd.SenderError as e:
            self.fail(e)
        except Exception as e:  # noqa: BLE001
            self.fail(f"サーバーエラー: {e}", 500)


def main():
    cfg_path = ROOT / "config.json"
    port, bind = 8765, "0.0.0.0"
    if cfg_path.exists():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            port = int(data.get("server", {}).get("port", port))
            bind = str(data.get("server", {}).get("bind", bind))
        except ValueError:
            pass
    WORK.mkdir(exist_ok=True)
    load_jobs()
    httpd = ThreadingHTTPServer((bind, port), Handler)
    print(f"G-code プリンタサーバー起動: http://localhost:{port}/ "
          f"(LAN 内の他端末からは http://<このMacのIP>:{port}/ )")
    print("終了は Ctrl+C")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
