#!/usr/bin/env python3
"""gcode_wrap.py — 素の G-code 本体とテンプレートの合成 (汎用部)。

モデリングエンジン (contour_to_gcode / gcode_model) から独立した、
「本体 G-code の読み込み → テンプレート (.gcode.3mf) の開始/終了
コードと合成 → 印刷用 .gcode.3mf」という汎用フローの部品。
標準ライブラリのみで動作する (shapely 不要) ので、他の G-code
生成ツールからもそのまま使える。

本体 G-code の約束:
  - 開始/終了コードを含まない本体だけ (層タグ '; CHANGE_LAYER' /
    '; Z_HEIGHT' つき、相対 E、ベッド座標系)
  - 合成時にテンプレートの開始コード (先頭〜最初の CHANGE_LAYER
    直前) と終了コード (MACHINE_END_GCODE_START 以降) を前後に付け、
    終了コードの Z 退避が本体最高 Z + 0.4 未満にならないよう
    引き上げる

使い方 (CLI):
    # 本体 + テンプレート → 印刷用 .gcode.3mf
    python3 gcode_wrap.py body.gcode --template templates/PLA-04-35.gcode.3mf \
        --out job.gcode.3mf

    # 本体を印刷サーバーへジョブとして送る (右ペインに現れる)
    python3 gcode_wrap.py body.gcode --post http://localhost:8765 \
        --name myjob --template-name PLA-04-35.gcode.3mf

    # 合成済み .gcode.3mf をそのままサーバーへ送る
    python3 gcode_wrap.py job.gcode.3mf --post http://localhost:8765
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path


# ---------------------------------------------------------------- CONFIG_BLOCK
_CONFIG_KV_RE = re.compile(r"^;\s*([A-Za-z0-9_]+)\s*=\s*(.+?)\s*$")


def parse_config_block(text: str) -> dict[str, str]:
    """Bambu の G-code から CONFIG_BLOCK を読む。

    '; CONFIG_BLOCK_START' 〜 '; CONFIG_BLOCK_END' の間の
    '; key = value' 行を集める。マーカーがない場合はファイル全体の
    コメント行から拾う (フォールバック)。
    """
    cfg: dict[str, str] = {}
    start = text.find("; CONFIG_BLOCK_START")
    end = text.find("; CONFIG_BLOCK_END")
    section = text[start:end] if (start != -1 and end != -1 and end > start) else text
    for line in section.splitlines():
        m = _CONFIG_KV_RE.match(line)
        if m and m.group(1) not in cfg:
            cfg[m.group(1)] = m.group(2)
    return cfg


def _cfg_raw(cfg: dict, key: str, index: int = 0) -> str | None:
    if key not in cfg:
        return None
    parts = [p.strip() for p in cfg[key].split(",")]
    if index < len(parts):
        value = parts[index]
    else:
        value = parts[0] if parts else ""
    if value.lower() in ("nil", "", "null"):
        return None
    return value


def cfg_float(cfg: dict, key: str, index: int = 0) -> float | None:
    raw = _cfg_raw(cfg, key, index)
    if raw is None:
        return None
    try:
        return float(raw.rstrip("%"))
    except ValueError:
        return None


def cfg_int(cfg: dict, key: str, index: int = 0) -> int | None:
    value = cfg_float(cfg, key, index)
    return int(round(value)) if value is not None else None



def _fmt_num(v: float) -> str:
    """0.2 / 6.0 のような Bambu 式の数値表記 (末尾ゼロを落とし小数点は残す)。"""
    s = f"{v:.4f}".rstrip("0")
    if s.endswith("."):
        s += "0"
    return s


_LAYER_CHANGE_RE = re.compile(r"^; (?:CHANGE_LAYER|LAYER_CHANGE)", re.M)
_EXTRUDE_RE = re.compile(r"^G[123]\s.*\bE-?(?:\d|\.\d)", re.M)
_END_MARKER = "MACHINE_END_GCODE_START"


def split_template(dummy_text: str) -> tuple[str, str]:
    """ダミー G-code から開始コードと終了コードを切り出す。

    実物の Bambu Studio 出力 (02.09 で確認) の境界マーカー:
      開始コード: 先頭から最初の '; CHANGE_LAYER' の直前まで
                  ('; LAYER_CHANGE' の流派にもフォールバックする)
      終了コード: 'MACHINE_END_GCODE_START' の行以降
                  (無ければ最後の押し出し移動より後ろ)
    """
    m = _LAYER_CHANGE_RE.search(dummy_text)
    if not m:
        raise ValueError("ダミーに層マーカー (CHANGE_LAYER) が見つかりません。"
                         "Bambu Studio でスライスした .gcode を使ってください")
    head = dummy_text[:m.start()]
    end_at = dummy_text.find(_END_MARKER, m.start())
    if end_at >= 0:
        tail_start = dummy_text.rfind("\n", 0, end_at) + 1
        # 直前の '; FEATURE: Custom' 行も終了コード側に含める
        prev_start = dummy_text.rfind("\n", 0, tail_start - 1) + 1
        if "FEATURE: Custom" in dummy_text[prev_start:tail_start]:
            tail_start = prev_start
        return head, dummy_text[tail_start:]
    last_e = None
    for mm in _EXTRUDE_RE.finditer(dummy_text):
        last_e = mm
    if last_e is None:
        raise ValueError("ダミーに押し出し移動 (G1 ... E) が見つかりません")
    tail_start = dummy_text.find("\n", last_e.start()) + 1
    tail = dummy_text[tail_start:]
    return head, tail


def _body_max_z(body: str) -> float:
    """本体 G-code 中の最大 Z (絶対座標前提)。"""
    top = 0.0
    for m in re.finditer(r"(?m)^[ \t]*G[0123]\b[^;\n]*?\bZ(-?\d+(?:\.\d+)?)",
                         body):
        top = max(top, float(m.group(1)))
    return top


def _lift_tail_z(tail: str, min_z: float) -> str:
    """終了コードの絶対 Z 移動が min_z 未満にならないよう引き上げる。

    終了コード冒頭の退避 (G1 Z<ダミーの max_layer_z + 0.4>) はダミーの
    高さ基準なので、ダミーより高いモデルでは印刷直後にヘッドが
    生成物の高さまで降りてきて横移動で衝突する。本体の最高 Z + 0.4 を
    下限にして防ぐ。相対モード (G91) 区間の Z は触らない。
    """
    def fmt(v: float) -> str:
        return f"{v:.3f}".rstrip("0").rstrip(".")

    out = []
    absolute = True
    for line in tail.split("\n"):
        s = line.strip()
        if s.startswith("G90"):
            absolute = True
        elif s.startswith("G91"):
            absolute = False
        if absolute and re.match(r"G[0123]\b", s):
            code, sep, comment = line.partition(";")
            zm = re.search(r"\bZ(-?\d+(?:\.\d+)?)", code)
            if zm and float(zm.group(1)) < min_z:
                code = code[:zm.start(1)] + fmt(min_z) + code[zm.end(1):]
                line = code + sep + comment
        out.append(line)
    return "\n".join(out)


def assemble(head: str, body: str, tail: str) -> str:
    """head + body + tail を連結する (終了コードの Z 引き上げ込み)。"""
    top = _body_max_z(body)
    if top > 0:
        tail = _lift_tail_z(tail, top + 0.4)
    return head + body + tail


# ---------------------------------------------------------------- .gcode.3mf
def read_plate_gcode(template_path: Path) -> tuple[str, str]:
    """ダミー .gcode.3mf から (plate_1.gcode の中身, そのエントリ名) を返す。"""
    with zipfile.ZipFile(template_path) as z:
        plate_name = next((n for n in z.namelist()
                           if n.lower().endswith("plate_1.gcode")), None)
        if plate_name is None:
            raise ValueError("テンプレート .gcode.3mf に plate_1.gcode がありません")
        return z.read(plate_name).decode("utf-8", errors="replace"), plate_name


def _patch_head(head: str, dummy: str,
                layer_count: int | None = None,
                filament_mm: float | None = None,
                spiral_mode_patch: bool = False,
                layer_height: float | None = None):
    """開始コードのヘッダー表示値を本体の実物に合わせる。

    層数・フィラメント長はダミーの値のままだと表示が実物と
    食い違うので、分かっている範囲で書き換える。層高も
    テンプレートと違うときだけ合わせる (同じ値・未指定なら
    バイト単位で変えない)。(head, lh_patch, lh_text) を返す。
    """
    if layer_count is not None:
        head = re.sub(r"^; total layer number: .*$",
                      f"; total layer number: {layer_count}",
                      head, count=1, flags=re.M)
    if filament_mm is not None:
        head = re.sub(r"^; total filament length \[mm\] : .*$",
                      f"; total filament length [mm] : {filament_mm:.2f}",
                      head, count=1, flags=re.M)
    if spiral_mode_patch:
        # スパイラル本体用: spiral_mode を 1 にしておくと Bambu Studio が
        # Z刻みではなく層タグで層数を数える (コメントなので印刷には無影響)
        head = re.sub(r"^; spiral_mode = 0$",
                      "; spiral_mode = 1", head, count=1, flags=re.M)
    tpl_lh = cfg_float(parse_config_block(dummy), "layer_height")
    lh_patch = (layer_height is not None and float(layer_height) > 0
                and (tpl_lh is None
                     or abs(float(layer_height) - tpl_lh) > 1e-9))
    lh_text = _fmt_num(float(layer_height)) if lh_patch else None
    if lh_patch:
        head = re.sub(r"^; layer_height = .*$",
                      f"; layer_height = {lh_text}",
                      head, count=1, flags=re.M)
    return head, lh_patch, lh_text


def assemble_full(dummy: str, body: str,
                  layer_count: int | None = None,
                  filament_mm: float | None = None,
                  spiral_mode_patch: bool = False,
                  layer_height: float | None = None) -> str:
    """テンプレート全文と本体から合成済み全文 G-code を作る。

    wrap_3mf が .gcode.3mf の中に入れる plate と同じ内容。
    ツールが素の .gcode ファイルを書くときはこちらを使うと
    ヘッダーの層数・フィラメント長も実物に合う。
    """
    head, tail = split_template(dummy)
    head, _, _ = _patch_head(head, dummy, layer_count, filament_mm,
                             spiral_mode_patch, layer_height)
    return assemble(head, body, tail)


def wrap_3mf(template_path: Path, body: str, out_path: Path,
             dummy: str | None = None, layer_count: int | None = None,
             filament_mm: float | None = None,
             spiral_mode_patch: bool = False,
             layer_height: float | None = None) -> dict:
    with zipfile.ZipFile(template_path) as z:
        names = z.namelist()
        plate_name = next((n for n in names
                           if n.lower().endswith("plate_1.gcode")), None)
        if plate_name is None:
            raise ValueError("テンプレート .gcode.3mf に plate_1.gcode がありません")
        if dummy is None:
            dummy = z.read(plate_name).decode("utf-8", errors="replace")
        head, tail = split_template(dummy)
        head, lh_patch, lh_text = _patch_head(
            head, dummy, layer_count, filament_mm,
            spiral_mode_patch, layer_height)
        full = assemble(head, body, tail)
        md5 = hashlib.md5(full.encode("utf-8")).hexdigest().upper()
        md5_name = plate_name + ".md5"
        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zo:
            for item in z.infolist():
                data = z.read(item.filename)
                if item.filename == plate_name:
                    data = full.encode("utf-8")
                elif item.filename == md5_name:
                    data = md5.encode("ascii")
                elif ((spiral_mode_patch or lh_patch)
                      and item.filename == "Metadata/project_settings.config"):
                    text = data.decode("utf-8", errors="replace")
                    if spiral_mode_patch:
                        text = re.sub(r'"spiral_mode":\s*"0"',
                                      '"spiral_mode": "1"', text, count=1)
                    if lh_patch:
                        text = re.sub(r'"layer_height":\s*"[^"]*"',
                                      f'"layer_height": "{lh_text}"',
                                      text, count=1)
                    data = text.encode("utf-8")
                elif lh_patch and item.filename == "Metadata/plate_1.json":
                    text = data.decode("utf-8", errors="replace")
                    text = re.sub(r'"layer_height":\s*-?\d+(?:\.\d+)?',
                                  f'"layer_height":{lh_text}',
                                  text, count=1)
                    data = text.encode("utf-8")
                zo.writestr(item, data)
            if md5_name not in names:
                zo.writestr(md5_name, md5.encode("ascii"))
    return {"plate": plate_name, "md5": md5, "bytes": len(full.encode("utf-8"))}


def pack_full_gcode(template_path: Path, full_text: str,
                    out_path: Path) -> dict:
    """合成済み全文 G-code をそのまま .gcode.3mf に梱包する。

    開始/終了コード入りの .gcode (各ツールの既定出力など) を
    サーバーへ読み込んだとき用。テンプレートの zip 構造だけ借りて
    plate の中身を全文で置き換え、MD5 を合わせる。合成はしないので
    開始/終了コードは二重にならない。
    """
    data = full_text.encode("utf-8")
    md5 = hashlib.md5(data).hexdigest().upper()
    with zipfile.ZipFile(template_path) as z:
        names = z.namelist()
        plate_name = next((n for n in names
                           if n.lower().endswith("plate_1.gcode")), None)
        if plate_name is None:
            raise ValueError("テンプレート .gcode.3mf に plate_1.gcode がありません")
        md5_name = plate_name + ".md5"
        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zo:
            for item in z.infolist():
                chunk = z.read(item.filename)
                if item.filename == plate_name:
                    chunk = data
                elif item.filename == md5_name:
                    chunk = md5.encode("ascii")
                zo.writestr(item, chunk)
            if md5_name not in names:
                zo.writestr(md5_name, md5.encode("ascii"))
    return {"plate": plate_name, "md5": md5, "bytes": len(data)}


# ---------------------------------------------------------------- 本体の統計
_WORD_RE = re.compile(r"([A-Za-z])(-?\d+(?:\.\d+)?)")


def body_stats(body: str) -> dict:
    """本体 G-code から層数・フィラメント長・最高 Z を数える。

    層数は '; CHANGE_LAYER' (または '; LAYER_CHANGE') タグの数、
    フィラメント長は押し出し E の合計 (M82/M83 を追跡する)。
    テンプレート合成時のヘッダー書き換えとジョブ表示に使う。
    """
    layers = len(_LAYER_CHANGE_RE.findall(body))
    filament = 0.0
    e = 0.0
    abs_e = False   # 本体は相対 E が約束。M82 が来たら絶対として追う
    x = y = z = 0.0
    rel = False
    for raw in body.splitlines():
        if not raw or raw[0] == ";":
            continue
        line = raw.split(";", 1)[0].strip()
        if not line:
            continue
        cmd = line.split(None, 1)[0].upper()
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
        w = {k.upper(): float(v) for k, v in _WORD_RE.findall(line)}
        if cmd == "G92":
            if "E" in w:
                e = w["E"]
            continue
        if cmd not in ("G0", "G1", "G2", "G3"):
            continue
        if rel:
            nx, ny, nz = x + w.get("X", 0.0), y + w.get("Y", 0.0), z + w.get("Z", 0.0)
        else:
            nx, ny, nz = w.get("X", x), w.get("Y", y), w.get("Z", z)
        if "E" in w:
            de = (w["E"] - e) if abs_e else w["E"]
            # E だけの動き (リトラクト戻し) は数えない。移動を伴う
            # 押し出しだけが実フィラメント消費
            if de > 0 and (nx, ny, nz) != (x, y, z):
                filament += de
            e = w["E"] if abs_e else e + w["E"]
        x, y, z = nx, ny, nz
    return {"layers": layers, "filament_mm": round(filament, 1),
            "max_z": round(_body_max_z(body), 2)}


def template_info(template_path: Path) -> dict:
    """テンプレートの CONFIG から、本体との整合チェックに使う値を読む。

    本体の押し出し量は生成時の線幅・層高で決まっているため、違う
    ノズルのテンプレートで合成すると流量がずれる。サーバーは
    ジョブの生成時設定とこの値を比べて警告を出す。
    """
    text, _ = read_plate_gcode(template_path)
    cfg = parse_config_block(text)
    return {
        "line_width": cfg_float(cfg, "line_width")
                      or cfg_float(cfg, "outer_wall_line_width"),
        "layer_height": cfg_float(cfg, "layer_height"),
        "nozzle_diameter": cfg_float(cfg, "nozzle_diameter"),
        "filament_type": _cfg_raw(cfg, "filament_type"),
    }


def config_mismatch(gen_config: dict | None, tpl_info: dict) -> list[str]:
    """生成時設定とテンプレート設定の食い違いを警告文のリストで返す。

    テンプレートが決めるのはノズル径 (と線幅・温度) で、層高は
    モデリング側で任意に決めてよい。本体の押し出し量は生成時の
    層高で計算済みなので、テンプレートの layer_height と違っても
    流量は狂わない。チェックするのは線幅 (ノズル径に連動) と
    フィラメント種別、それと層高がノズル径に対して無理な範囲に
    なっていないかだけ。
    """
    if not gen_config:
        return []
    out = []
    g, t = gen_config.get("line_width"), tpl_info.get("line_width")
    if g and t and abs(float(g) - float(t)) > 0.005:
        out.append(f"線幅が生成時 {g}mm / テンプレート {t}mm で"
                   "食い違っています (流量がずれます)")
    g, t = gen_config.get("filament_type"), tpl_info.get("filament_type")
    if g and t and str(g).upper() != str(t).upper():
        out.append(f"フィラメントが生成時 {g} / テンプレート {t} で"
                   "食い違っています (温度設定がずれます)")
    lh = gen_config.get("layer_height")
    nz = tpl_info.get("nozzle_diameter")
    if lh and nz:
        if float(lh) > float(nz):
            out.append(f"層高 {lh}mm がノズル径 {nz}mm を超えています "
                       "(層が潰れず密着しません)")
        elif float(lh) > float(nz) * 0.8:
            out.append(f"層高 {lh}mm はノズル径 {nz}mm の8割を超えています "
                       "(推奨上限超え)")
    return out


# ---------------------------------------------------------------- CLI
def _post_job(server: str, payload: dict) -> dict:
    req = urllib.request.Request(
        server.rstrip("/") + "/api/jobs",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as res:
        return json.loads(res.read().decode("utf-8"))


def post_job(server: str, name: str, body: str,
             template_name: str | None = None,
             gen_config: dict | None = None) -> dict:
    """素の本体 G-code を印刷サーバーへジョブとして投入し、ジョブを返す。

    他の生成ツール (レース/地形/二色など) が自分で合成せず、サーバー
    右ペインの汎用印刷フロー (テンプレート合成→プレビュー→印刷) に
    乗せるための入口。template_name はサーバー templates/ 内の
    ファイル名 (例 PLA-04-35.gcode.3mf)。gen_config は生成時設定
    {line_width, layer_height, first_layer_height, filament_type} で、
    サーバー側の整合チェックに使う。印刷の実行はサーバー UI 側で
    人が承認する。失敗時は RuntimeError。
    """
    payload = {"name": name, "body": body, "source": "api",
               "template": template_name, "gen_config": gen_config}
    try:
        result = _post_job(server, payload)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        try:
            detail = json.loads(detail).get("error", detail)
        except Exception:
            pass
        raise RuntimeError(f"サーバー投入失敗 ({e.code}): {detail}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(
            f"サーバーに接続できません ({server}): {e.reason}") from e
    if not result.get("ok"):
        raise RuntimeError(f"サーバー投入失敗: {result.get('error')}")
    return result["job"]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="素の G-code 本体とテンプレートの合成 / サーバーへの投入")
    ap.add_argument("input", type=Path,
                    help="本体 .gcode (合成済み .gcode.3mf は --post のみ)")
    ap.add_argument("--template", type=Path,
                    help="テンプレート .gcode.3mf (合成する場合)")
    ap.add_argument("--out", type=Path, help="合成結果の出力先 .gcode.3mf")
    ap.add_argument("--post", metavar="URL",
                    help="印刷サーバーへジョブとして送る (例 http://localhost:8765)")
    ap.add_argument("--name", help="ジョブ名 (既定: 入力ファイル名)")
    ap.add_argument("--template-name",
                    help="サーバー側で使うテンプレート名 (templates/ 内の名前)")
    ap.add_argument("--spiral", action="store_true",
                    help="スパイラル本体 (Studio の層数表示用パッチを入れる)")
    ap.add_argument("--gen-config", metavar="JSON",
                    help='生成時設定 {"line_width":0.42,"layer_height":0.2,'
                         '"filament_type":"PLA"} (整合チェック用)')
    args = ap.parse_args(argv)

    name = args.name or args.input.name
    for suf in (".gcode.3mf", ".gcode", ".3mf"):
        if name.lower().endswith(suf):
            name = name[:-len(suf)]
            break
    gen_config = json.loads(args.gen_config) if args.gen_config else None

    if args.input.suffix == ".3mf" or args.input.name.endswith(".gcode.3mf"):
        if not args.post:
            print("error: 合成済み .gcode.3mf は --post でのみ扱えます",
                  file=sys.stderr)
            return 2
        import base64
        payload = {"name": name, "source": "api",
                   "wrapped_b64": base64.b64encode(
                       args.input.read_bytes()).decode("ascii"),
                   "filename": args.input.name}
        result = _post_job(args.post, payload)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1

    body = args.input.read_text(encoding="utf-8", errors="replace")
    stats = body_stats(body)
    print(f"body: layers={stats['layers']} "
          f"filament={stats['filament_mm']}mm max_z={stats['max_z']}mm")
    if args.template:
        out = args.out or args.input.with_suffix(".gcode.3mf")
        info = wrap_3mf(args.template, body, out,
                        layer_count=stats["layers"] or None,
                        filament_mm=stats["filament_mm"] or None,
                        spiral_mode_patch=args.spiral,
                        layer_height=(gen_config or {}).get("layer_height"))
        print(f"wrap: md5={info['md5']} gcode_bytes={info['bytes']}")
        print(f"output: {out}")
    if args.post:
        payload = {"name": name, "body": body, "source": "api",
                   "template": args.template_name, "spiral": args.spiral,
                   "gen_config": gen_config}
        result = _post_job(args.post, payload)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1
    if not args.template and not args.post:
        print("error: --template (合成) か --post (サーバー投入) が必要です",
              file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
