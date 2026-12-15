#!/usr/bin/env python3
"""統合フロントエンド: 入力 × 生成方式 × 出力形式を直交に選べる CLI。

入力 (JSON の内容から自動判別、"type" で明示も可):
  points   {"points": [[x,y,z], ...]}        3D 点列 (一筆書きパス)
  layers   {"layers": [{"points": [[x,y],...]}, ...]}  層ごとの輪郭
  revolve  {"r": "式", "h_max": mm, ...}      回転体 (tube 形式)
  parts    {"parts": [revolve + "at"/"h0", ...]} 配置つき回転体の集合 (layered 専用)
  strand   {"x": "式", "y": "式", "h_max": mm} 1本の上昇曲線
  curve    {"x": "式", "y": "式", "turns": n}  層レベル z の x(z), y(z)
  script   {"lines": [[行番号, インデント, 文], ...]} 状態機械型の手順記述

生成方式 (--mode):
  spiral   スパイラル一筆書き
  layered  積層型 (層ごとに輪郭を描く)

  組合せの可否:
    points  : spiral のみ (点列はパスそのもの)
    layers  : 両方 (spiral は輪郭間を補間して螺旋化。穴は無視)
    revolve : 両方 (layered は層ごとに断面をサンプル)
    strand  : spiral のみ (断面を持たない)
    curve   : 両方 (layered は層ごとに [n, n+1) の閉曲線をサンプル)

出力 (本体 G-code の生成と、ファイルへの出し方は分離している):
  --output out.gcode            そのまま .gcode で書く
  --template dummy.gcode        開始/終了コードと設定をテンプレートから流用
  --wrap dummy.gcode.3mf        テンプレートの plate_1.gcode を差し替えて
                                .gcode.3mf として書く (MD5 再計算)
  テンプレートなしの .gcode は最小構成の開始/終了コードになる。

エンジン本体は contour_to_gcode.py (積層) と onestroke_gcode.py
(スパイラル) で、このファイルは入力の判別・変換と出力の振り分けだけを行う。
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

import contour_to_gcode as base
import onestroke_gcode as ost
import script_gcode
from contour_to_gcode import Settings


# ---------------------------------------------------------------- 入力判別
def detect_type(data) -> str:
    if isinstance(data, list):
        return "layers"
    if "type" in data:
        return str(data["type"])
    if "layers" in data:
        return "layers"
    if "parts" in data:
        return "parts"
    if "points" in data:
        pts = data["points"]
        if pts and len(pts[0]) >= 3:
            return "points"
        return "layers"  # 2D 点列は1層分の輪郭とみなす
    if "r" in data:
        return "revolve"
    if "x" in data and "y" in data:
        return "curve" if "turns" in data else "strand"
    raise ValueError("入力形式を判別できません (points / layers / r / x,y のいずれかが必要)")


# ---------------------------------------------------------------- 変換器
def _revolve_at(spec: dict, s: Settings, z: float, n: int,
                state: dict) -> dict:
    """回転体 spec を高さ z (その part のローカル座標) でサンプルした
    1層分の断面を返す。state は合流警告を1回だけ出すための保持用。

    式が theta (円周方向の角) を使う場合は _revolve_at_theta へ
    回す。使わない場合は従来どおり層ごとに1回だけ評価する。"""
    h_max = float(spec["h_max"])
    t = z / h_max if h_max else 0.0
    if any(ost._uses_theta(spec.get(k)) for k in
           ("r", "r_in", "exp", "exp_in", "cx", "cy", "rot")):
        return _revolve_at_theta(spec, s, z, n, state, t)
    # 式の z は層レベル (高さ / 層高)、h が高さ mm (全形式で共通)
    level = z / s.layer_height
    env = {"h": z}
    r = ost._eval_expr(spec["r"], level, t, env)
    cx = ost._eval_expr(spec.get("cx", 0), level, t, env)
    cy = ost._eval_expr(spec.get("cy", 0), level, t, env)
    rot = ost._eval_expr(spec.get("rot", 0), level, t, env)
    exp = ost._eval_expr(spec.get("exp", 2), level, t, env)
    # r が 0 に潰れる先端は、内側オフセットで消えない最小の円にする
    r = max(r, 0.3)
    pts = base.superellipse_points(r, r, exp, rot, n)
    layer = {"points": [(x + cx, y + cy) for x, y in pts]}
    if "r_in" in spec:
        r_in = ost._eval_expr(spec["r_in"], level, t, env)
        if r_in > 0:
            # 合流 (r_in >= r) と、帯が薄すぎてオフセットが潰れる
            # 場合をまとめて、厚みの下限でクランプする
            r_in_max = r - 1.2 * s.line_width
            if r_in > r_in_max:
                if not state.get("warned_pinch"):
                    print("warning: r_in が r に近い/超える層があるため、"
                          "帯の厚みを 1.2×線幅にクランプしました "
                          "(外壁と内壁が合流する層として扱います)")
                    state["warned_pinch"] = True
                r_in = r_in_max
            if r_in > 0:
                exp_in = ost._eval_expr(spec.get("exp_in", spec.get("exp", 2)), level, t, env)
                hole = base.superellipse_points(r_in, r_in, exp_in, rot, n)
                layer["holes"] = [[(x + cx, y + cy) for x, y in hole]]
    return layer


def _revolve_at_theta(spec: dict, s: Settings, z: float, n: int,
                      state: dict, t: float) -> dict:
    """theta を使う式がある場合の断面サンプル (点ごとに式を評価)。

    theta は断面内の角 (ラジアン、0 = +X 方向、反時計回り、
    0..2π)。rot は従来どおり断面全体の回転として、各点の
    superellipse 計算の中で theta の後に効く。r_in の合流
    クランプも点ごとに適用する (r_in <= 0 の点では穴の境界が
    中心に来る)。
    """
    def ev(key, default, theta):
        return ost._eval_expr(spec.get(key, default), z / s.layer_height, t,
                              {"theta": theta, "h": z})

    pts = []
    hole = []
    any_hole = False
    for k in range(n):
        theta = 2 * math.pi * k / n
        r = max(ev("r", 0, theta), 0.3)
        ex = ev("exp", 2, theta)
        rot = ev("rot", 0, theta)
        cx = ev("cx", 0, theta)
        cy = ev("cy", 0, theta)
        x, y = ost.superellipse_point(r, r, ex, rot, theta)
        pts.append((x + cx, y + cy))
        if "r_in" in spec:
            r_in = ev("r_in", 0, theta)
            hp = (cx, cy)
            if r_in > 0:
                any_hole = True
                r_in_max = r - 1.2 * s.line_width
                if r_in > r_in_max:
                    if not state.get("warned_pinch"):
                        print("warning: r_in が r に近い/超える層があるため、"
                              "帯の厚みを 1.2×線幅にクランプしました "
                              "(外壁と内壁が合流する層として扱います)")
                        state["warned_pinch"] = True
                    r_in = r_in_max
                if r_in > 0:
                    ex_in = ev("exp_in", spec.get("exp", 2), theta)
                    hx, hy = ost.superellipse_point(r_in, r_in, ex_in,
                                                    rot, theta)
                    hp = (hx + cx, hy + cy)
            hole.append(hp)
    layer = {"points": pts}
    if "r_in" in spec and any_hole:
        layer["holes"] = [hole]
    return layer


def revolve_to_layers(spec: dict, s: Settings, n: int = 128):
    """回転体パラメータ → 層ごとの断面ポリゴン列 (layered 用)。

    円周方向の分割数は spec の "seg" で変更できる (既定 128、
    外側・穴とも同じ分割数)。

    任意の "r_in" 式を与えると内側の穴つき断面になる (中心・回転は
    外側と共有、指数は "exp_in" で別にでき、既定は外側の exp と同じ)。
      r_in <= 0        : 穴なし (円盤の層。底の層をこれにすると底が付く)
      0 < r_in < r     : 穴つき (筒・リング)
      r_in >= r        : 外壁と内壁の合流として扱う。断面積 0 の
                         ポリゴンは作れないため、帯の厚みが
                         1.2 × 線幅になるよう r_in をクランプする。
                         オフセット後の2ループがほぼ重なり、実質
                         1本の壁としてつながる (警告を1回出す)
    """
    h_max = float(spec["h_max"])
    n = int(float(spec.get("seg") or n))
    count = max(1, round(h_max / s.layer_height))
    state: dict = {}
    layers = []
    for i in range(count):
        z = s.first_layer_height + i * s.layer_height
        layers.append(_revolve_at(spec, s, z, n, state))
    return layers


def parts_to_layers(spec: dict, s: Settings):
    """配置つき回転体の集合 (parts) → 層ごとの断面列 (layered 専用)。

    各 part は revolve と同じキーに加えて "at": [x, y] (配置、
    既定は原点) と "h0" (開始高さ、既定 0) を持つ。式の z と
    t は part のローカル座標 (z は h0 からの層レベル、t は
    その h_max での正規化)。
    層ごとに、各 part の断面を集めて1層にする: 図形が1つなら
    通常の層、複数なら {"shapes": [...]} の複合層 (エンジン側で
    union され、離れた図形は MultiPolygon として描かれる)。
    どの part も無い高さは空の複合層になる。
    """
    parts = spec["parts"]
    total = max(float(p.get("h0", 0)) + float(p["h_max"]) for p in parts)
    count = max(1, round(total / s.layer_height))
    states = [dict() for _ in parts]
    ns = [int(float(p.get("seg") or 128)) for p in parts]
    layers = []
    for i in range(count):
        z = s.first_layer_height + i * s.layer_height
        shapes = []
        for p, state, n in zip(parts, states, ns):
            h0 = float(p.get("h0", 0))
            lz = z - h0
            # 層の z はその層の上面。上面が h0 ちょうどの層はまだ
            # part の下側なので含めない (lz > 0 の層から)
            if lz < 1e-9 or lz > float(p["h_max"]) + 1e-9:
                continue
            layer = _revolve_at(p, s, lz, n, state)
            at = list(p.get("at") or (0, 0))
            ax = float(at[0]) if at else 0.0
            ay = float(at[1]) if len(at) > 1 else 0.0
            shape = {"points": [(x + ax, y + ay)
                                for x, y in layer["points"]]}
            if "holes" in layer:
                shape["holes"] = [[(x + ax, y + ay) for x, y in hole]
                                  for hole in layer["holes"]]
            shapes.append(shape)
        if len(shapes) == 1:
            layers.append(shapes[0])
        else:
            layers.append({"shapes": shapes})
    return layers


def curve_to_layers(spec: dict, s: Settings, dense: int = 360):
    """curve 形式 → 層ごとの閉曲線ポリゴン列 (layered 用)。

    層 n の輪郭は ζ ∈ [n, n+1) の曲線そのもの。ピッチは層高に合わせる。
    """
    turns = int(float(spec["turns"]))
    p = s.layer_height
    layers = []
    for n in range(turns):
        pts = []
        for j in range(dense):
            zeta = n + j / dense
            theta = 2 * math.pi * (j / dense)
            extra = {"theta": theta, "h": zeta * p}
            pts.append((ost._eval_expr(spec["x"], zeta, zeta / turns, extra),
                        ost._eval_expr(spec["y"], zeta, zeta / turns, extra)))
        layers.append({"points": pts})
    return layers


def _signed_area(pts) -> float:
    return 0.5 * sum(a[0] * b[1] - b[0] * a[1]
                     for a, b in zip(pts, pts[1:] + pts[:1]))


def _resample_closed(pts, n: int):
    """閉曲線を弧長等分で n 点にリサンプルする。"""
    cs = [(float(x), float(y)) for x, y in pts]
    if _signed_area(cs) < 0:
        cs.reverse()
    seg = [math.hypot(b[0] - a[0], b[1] - a[1])
           for a, b in zip(cs, cs[1:] + cs[:1])]
    total = sum(seg)
    if total <= 0:
        raise ValueError("輪郭の長さが 0 です")
    out = []
    j = 0
    acc = 0.0
    for k in range(n):
        target = total * k / n
        while j < len(cs) - 1 and acc + seg[j] < target:
            acc += seg[j]
            j += 1
        f = (target - acc) / seg[j] if seg[j] > 0 else 0.0
        a, b = cs[j], cs[(j + 1) % len(cs)]
        out.append((a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f))
    return out


def spiralize_layers(layers, s: Settings, pitch: float, n: int = 240):
    """層ごとの輪郭列 → スパイラル一筆書きパス (輪郭間を線形補間)。

    土台リングは付かない。最初の1周は z 一定で引いて通常の
    初層にし、2周目から輪郭間を補間しながら上昇する。
    穴 (holes) は螺旋化できないので無視する。
    """
    if any(layer.get("holes") for layer in layers):
        print("warning: spiral モードでは穴 (holes) は無視されます")
    contours = [_resample_closed(layer["points"], n) for layer in layers]
    # 開始点を前層の開始点に最も近い点へ回して、補間のねじれを抑える
    for i in range(1, len(contours)):
        px, py = contours[i - 1][0]
        k = min(range(n), key=lambda j: (contours[i][j][0] - px) ** 2
                + (contours[i][j][1] - py) ** 2)
        contours[i] = contours[i][k:] + contours[i][:k]
    zs = [float(layer["z"]) if "z" in layer
          else s.first_layer_height + i * pitch
          for i, layer in enumerate(layers)]
    # 最初の1周は z 一定 (初層)。続く補間ループの開始点と同一点に
    # なるが、距離 0 の区間は本体生成側で読み飛ばされる
    points = [(x, y, zs[0]) for x, y in contours[0]]
    for i in range(len(contours) - 1):
        for k in range(n):
            u = k / n
            x = contours[i][k][0] + (contours[i + 1][k][0] - contours[i][k][0]) * u
            y = contours[i][k][1] + (contours[i + 1][k][1] - contours[i][k][1]) * u
            points.append((x, y, zs[i] + (zs[i + 1] - zs[i]) * u))
    points.append((contours[-1][0][0], contours[-1][0][1], zs[-1]))
    return points, None, {}


def _trim_path_above(points, thicknesses, z_base: float):
    """スパイラルパスを z_base より上だけに切り取る。

    土台 (格子つきの下層) を layered で別生成するときに使う。
    境界を横切る区間は z_base の位置で線形補間して切り取り、
    thicknesses も区間に合わせて並べ直す。z は単調増加前提。
    """
    out_pts: list = []
    out_th: list = []
    for i in range(1, len(points)):
        x0, y0, z0 = points[i - 1]
        x1, y1, z1 = points[i]
        if z1 <= z_base:
            continue
        if not out_pts:
            if z0 < z_base:
                u = (z_base - z0) / (z1 - z0)
                out_pts.append((x0 + (x1 - x0) * u,
                                y0 + (y1 - y0) * u, z_base))
            else:
                out_pts.append(points[i - 1])
        out_pts.append(points[i])
        if thicknesses:
            out_th.append(thicknesses[i - 1])
    return out_pts, (out_th if thicknesses else None)


# ---------------------------------------------------------------- 出力
def emit(body: str, s: Settings, args, dummy_text, layer_count: int,
         filament_mm: float, spiral: bool) -> None:
    """本体 G-code をファイルへ出す (生成と packaging の分離点)。

    --emit-body のときは合成せず本体だけを書く (テンプレートは
    設定の取り込みにだけ使う)。合成はサーバー側の汎用フロー
    (gcode_wrap) が後から行う。
    """
    # 合成時のヘッダー書き換えに使う値を機械可読な1行で出す
    # (サーバーが本体だけ受け取って後から合成するとき用)
    print("body_stats: " + json.dumps({
        "layers": layer_count, "filament_mm": round(filament_mm, 2),
        "spiral": spiral}))
    if args.emit_body:
        args.output.write_text(body, encoding="utf-8")
    elif args.wrap:
        info = base.wrap_3mf(args.wrap, body, args.output, dummy=dummy_text,
                             layer_count=layer_count,
                             filament_mm=filament_mm,
                             spiral_mode_patch=spiral,
                             layer_height=s.layer_height)
        print(f"wrap: md5={info['md5']} gcode_bytes={info['bytes']}")
    elif args.template:
        head, tail = base.split_template(dummy_text)
        if spiral:
            head = re.sub(r"^; spiral_mode = 0$", "; spiral_mode = 1",
                          head, count=1, flags=re.M)
        args.output.write_text(base.assemble(head, body, tail),
                               encoding="utf-8")
    else:
        args.output.write_text(base.standalone_header(s) + body
                               + base.standalone_footer(s), encoding="utf-8")
    print(f"output: {args.output}")


def setup_settings(args):
    """テンプレートがあれば設定 (CONFIG) と純正スタイルを取り込む。"""
    s = Settings()
    dummy_text = None
    notes: list[str] = []
    cfg: dict = {}
    if args.template or args.wrap:
        if args.wrap:
            dummy_text, _ = base.read_plate_gcode(args.wrap)
        else:
            dummy_text = args.template.read_text(encoding="utf-8",
                                                 errors="replace")
        s.native_style = True
        m = re.search(r"^; OBJECT_ID: (\d+)", dummy_text, re.M)
        if m:
            s.object_id = int(m.group(1))
        cfg = base.parse_config_block(dummy_text)
        if not args.no_config:
            notes = base.apply_config(s, cfg, filament_index=args.filament_index)
    base._center_flag["needed"] = not args.absolute
    return s, dummy_text, notes, cfg


def run_script(data: dict, args) -> int:
    """script 入力: 状態機械インタプリタで本体を直接生成する。

    mode / pitch / walls 等の宣言型オプションは効かない
    (速度やビードは script 内の状態で決まる)。
    """
    print("mode: script")
    s, dummy_text, notes, cfg = setup_settings(args)
    if args.layer_height:
        s.layer_height = args.layer_height
    if args.line_width:
        s.line_width = args.line_width
    print("body_config: " + json.dumps({
        "line_width": s.line_width,
        "layer_height": s.layer_height,
        "first_layer_height": s.first_layer_height,
        "filament_type": base._cfg_raw(cfg, "filament_type",
                                       args.filament_index),
    }))
    if args.flow_factor != 1.0:
        s.flow_ratio *= args.flow_factor
        print(f"flow factor: {args.flow_factor:.2f} "
              f"(flow ratio {s.flow_ratio:.3f})")
    try:
        body, stats = script_gcode.build_script_body(
            data, s, absolute=args.absolute,
            speed_factor=args.speed_factor)
    except script_gcode.ScriptError as e:
        print(f"error: script {e}", file=sys.stderr)
        return 2
    for w in stats.pop("warnings", []):
        print(w)
    if (s.max_volumetric_speed
            and stats["max_volumetric_mm3s"] > s.max_volumetric_speed * 1.05):
        print(f"warning: 最大体積流量 {stats['max_volumetric_mm3s']:.1f}mm3/s"
              f" がキャップ {s.max_volumetric_speed:.1f}mm3/s を超えています")
    emit(body, s, args, dummy_text, stats["layers"],
         stats["filament_mm"], spiral=False)
    print(f"segments={stats['segments']} path={stats['path_mm']:.1f}mm "
          f"Z {stats['z_min']:.2f}..{stats['z_max']:.2f}mm "
          f"filament={stats['filament_mm']:.1f}mm "
          f"({stats['filament_g']:.2f}g)")
    if notes:
        print("config applied:")
        for n in notes:
            print(f"  {n}")
    return 0


# ---------------------------------------------------------------- 本体
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="入力 × 生成方式 × 出力形式を直交に選べる G-code 生成")
    ap.add_argument("input", type=Path, help="入力 JSON (形式は自動判別)")
    ap.add_argument("--mode", choices=["spiral", "layered"], default=None,
                    help="生成方式 (既定: 入力の自然な方式)")
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--preview", type=Path)
    ap.add_argument("--export-path", type=Path)
    ap.add_argument("--pitch", type=float, default=None,
                    help="スパイラルの1周あたりの上昇量 (既定: 層高)")
    ap.add_argument("--no-base", action="store_true",
                    help="スパイラルの土台リングを付けない (param 系のみ)")
    ap.add_argument("--fade-mm", type=float, default=10.0)
    ap.add_argument("--speed-factor", type=float, default=1.0,
                    help="基本速度への倍率 (全体一律、実験用)")
    ap.add_argument("--speed-slope", type=float, default=None, metavar="MIN",
                    help="斜面適応減速 (spiral のみ): 横ずれが保守基準に"
                         "達する区間で速度倍率を MIN まで下げる")
    ap.add_argument("--flow-factor", type=float, default=1.0,
                    help="流量 (フロー比) への倍率 (全体一律、実験用)")
    ap.add_argument("--walls", type=int, default=1, help="layered の壁の周数")
    ap.add_argument("--seam", choices=["back", "corner"], default="back",
                    help="layered のシーム位置 (back: -Y 方向 / corner: 左下の角)")
    ap.add_argument("--infill", default="none",
                    help="layered の中埋め (solid で全層45°ハッチ、"
                         "disk で穴のない円盤層だけ)")
    ap.add_argument("--brim", type=float, default=0.0,
                    help="layered のブリム幅 mm (初層のみ、0 でなし)")
    ap.add_argument("--base-grid", type=float, default=0.0,
                    help="土台格子の間隔 mm (初めの2層・外形いっぱい、"
                         "0 でなし)。spiral では下の2層だけ layered で"
                         "生成してその上を一筆書きにする (revolve / "
                         "layers のみ)")
    ap.add_argument("--absolute", action="store_true",
                    help="座標をベッド中心へ寄せず、そのまま使う")
    tpl = ap.add_mutually_exclusive_group()
    tpl.add_argument("--template", type=Path, help="ダミー .gcode")
    tpl.add_argument("--wrap", type=Path, help="ダミー .gcode.3mf")
    ap.add_argument("--emit-body", action="store_true",
                    help="合成せず素の本体 G-code だけを出力する "
                         "(テンプレートは設定の取り込みにだけ使う)")
    ap.add_argument("--layer-height", type=float, default=None,
                    help="層高 mm の上書き (テンプレートの CONFIG より優先。"
                         "モデリング側で層高を指定し、テンプレートとの"
                         "一致は印刷時に確認する運用用)")
    ap.add_argument("--line-width", type=float, default=None,
                    help="線幅 mm の上書き (テンプレートの CONFIG より優先)")
    ap.add_argument("--filament-index", type=int, default=0)
    ap.add_argument("--no-config", action="store_true")
    args = ap.parse_args(argv)

    data = json.loads(args.input.read_text(encoding="utf-8"))
    itype = detect_type(data)
    if itype == "script":
        return run_script(data, args)
    # r_in (穴) がある revolve は spiral では扱えないため、方式が
    # 未指定なら layered を既定にする。parts は layered 専用
    mode = args.mode or ("layered" if itype in ("layers", "parts")
                         or (itype == "revolve" and isinstance(data, dict)
                             and data.get("r_in")) else "spiral")
    if mode == "layered" and itype in ("points", "strand"):
        print(f"error: {itype} 入力は断面を持たないため layered では出せません"
              f" (spiral を使ってください)", file=sys.stderr)
        return 2
    if mode == "spiral" and itype == "parts":
        print("error: parts 入力は layered 専用です", file=sys.stderr)
        return 2
    # サーバーが生成結果に実効モードを表示するため、解決後の
    # モードを機械可読な1行で出す (app.py が ^mode: で拾う)
    print(f"mode: {mode}")

    s, dummy_text, notes, cfg = setup_settings(args)
    # 層高・線幅の明示指定はテンプレート CONFIG より優先する
    # (初層高はテンプレートのまま)。pitch の既定はこの後の層高に従う
    if args.layer_height:
        s.layer_height = args.layer_height
    if args.line_width:
        s.line_width = args.line_width
    # 本体の生成時設定を機械可読な1行で出す。サーバーがジョブに
    # 記録し、後から別テンプレートで合成するときの整合チェックに使う
    print("body_config: " + json.dumps({
        "line_width": s.line_width,
        "layer_height": s.layer_height,
        "first_layer_height": s.first_layer_height,
        "filament_type": base._cfg_raw(cfg, "filament_type",
                                       args.filament_index),
    }))
    if args.flow_factor != 1.0:
        s.flow_ratio *= args.flow_factor
        print(f"flow factor: {args.flow_factor:.2f} "
              f"(flow ratio {s.flow_ratio:.3f})")
    # ピッチは層高と独立に指定できる (例: 0.1 で横ずれ半減・周回数2倍)。
    # 未指定ならテンプレート/既定の層高に一致させる
    pitch = args.pitch if args.pitch is not None else s.layer_height

    if mode == "spiral":
        meta: dict = {}
        thicknesses = None
        # 土台格子 (spiral 版): 下の2層だけ layered で通常生成し
        # (格子 + 壁ループ)、その上を一筆書きにする。断面積のある
        # revolve / layers でのみ使える
        base_layers = None
        base_z = None
        grid_on = args.base_grid > 0
        if itype == "points":
            raw = [tuple(map(float, p)) for p in data["points"]]
            if grid_on:
                print("warning: 土台格子は points では使えないため無視します")
        elif itype == "layers":
            layers = base.load_layers(args.input)
            raw, thicknesses, meta = spiralize_layers(layers, s, pitch)
            if grid_on:
                if len(layers) >= 2:
                    # z は spiralize_layers と同じ決め方でそろえる
                    base_layers = []
                    for i, l in enumerate(layers[:2]):
                        z = float(l["z"]) if "z" in l else \
                            s.first_layer_height + i * pitch
                        ll = dict(l)
                        ll["z"] = z
                        base_layers.append(ll)
                    base_z = base_layers[1]["z"]
                else:
                    print("warning: 層が2層未満のため土台格子は使えません")
        else:  # revolve / strand / curve は onestroke 側の param として読む
            if itype == "revolve" and isinstance(data, dict) and data.get("r_in"):
                if grid_on:
                    print("warning: r_in (穴) は土台の2層にのみ反映され、"
                          "スパイラル部では無視されます")
                else:
                    print("warning: r_in (穴) は spiral では扱えないため無視されます。"
                          "穴つきにするには layered を使ってください")
            if grid_on and itype == "revolve":
                base_layers = revolve_to_layers(data, s)[:2]
                for i, l in enumerate(base_layers):
                    l.setdefault("z", s.first_layer_height
                                 + i * s.layer_height)
                base_z = s.first_layer_height + s.layer_height
            elif grid_on:
                print(f"warning: 土台格子は {itype} では使えないため無視します")
            raw, thicknesses, meta = ost.load_param(
                args.input, s, pitch,
                base=not args.no_base and base_layers is None)
        if base_layers is not None:
            trimmed, th_trimmed = _trim_path_above(raw, thicknesses, base_z)
            if len(trimmed) >= 2:
                raw, thicknesses = trimmed, th_trimmed
            else:
                print("warning: モデルが土台より低いため土台格子は使えません")
                base_layers = None
        if args.absolute:
            points = raw
        else:
            points = [(x + s.center_x, y + s.center_y, z) for x, y, z in raw]
        if args.export_path:
            args.export_path.write_text(json.dumps(
                {"points": [[round(float(x), 4), round(float(y), 4),
                             round(float(z), 4)] for x, y, z in raw]},
                ensure_ascii=False, indent=1), encoding="utf-8")
        speeds = ost.build_speed_factors(points, pitch, s,
                                         args.speed_factor, args.speed_slope)
        if speeds:
            print(f"speed factor: {min(speeds):.2f}..{max(speeds):.2f}")
        body, stats = ost.build_onestroke_body(
            points, s, pitch, thicknesses=thicknesses, fade_mm=args.fade_mm,
            speeds=speeds,
            initial_layer=(int(round(base_z / s.layer_height))
                           if base_layers is not None else None))
        if (s.max_volumetric_speed
                and stats["max_volumetric_mm3s"] > s.max_volumetric_speed * 1.05):
            print(f"warning: 最大体積流量 {stats['max_volumetric_mm3s']:.1f}mm3/s"
                  f" がキャップ {s.max_volumetric_speed:.1f}mm3/s を超えています")
        total_filament = stats["filament_mm"]
        total_g = stats["filament_g"]
        preview_points = points
        if base_layers is not None:
            # 土台の2層を layered で生成して本体の前に付ける
            grid_body, grid_stats = base.build_body(
                base_layers, s, 1, "none", args.seam,
                base_grid_mm=args.base_grid, finish=False)
            body = grid_body + body
            total_filament += grid_stats["filament_mm"]
            total_g += grid_stats["filament_g"]
            print(f"base grid: spacing {args.base_grid:g}mm (2 layers), "
                  f"filament={grid_stats['filament_mm']:.1f}mm")
            cx, cy = (0.0, 0.0) if args.absolute else (s.center_x, s.center_y)
            preview_points = [(x + cx, y + cy, float(l["z"]))
                              for l in base_layers
                              for x, y in l["points"]] + points
        layer_count = max(1, int(stats["z_max"] / s.layer_height))
        emit(body, s, args, dummy_text, layer_count,
             total_filament, spiral=True)
        if meta.get("base_segments"):
            contact = meta["base_length_mm"] * s.line_width
            print(f"base: {meta['base_segments']} segments, "
                  f"path={meta['base_length_mm']:.0f}mm, "
                  f"contact area ~{contact:.0f}mm2")
        print(f"segments={stats['segments']} path={stats['path_mm']:.1f}mm "
              f"Z {stats['z_min']:.2f}..{stats['z_max']:.2f}mm "
              f"filament={total_filament:.1f}mm ({total_g:.2f}g)")
    else:  # layered
        if itype == "layers":
            layers = base.load_layers(args.input)
        elif itype == "revolve":
            layers = revolve_to_layers(data, s)
        elif itype == "parts":
            layers = parts_to_layers(data, s)
        elif itype == "curve":
            layers = curve_to_layers(data, s)
        else:
            print(f"error: {itype} は layered 非対応です", file=sys.stderr)
            return 2
        if args.speed_factor != 1.0:
            # layered は層単位の速度設定に倍率を掛ける (キャップは別途効く)
            s.print_speed *= args.speed_factor
            s.first_layer_speed *= args.speed_factor
            print(f"speed factor: {args.speed_factor:.2f} (layered)")
        if args.speed_slope is not None:
            print("warning: --speed-slope は spiral のみ対応のため無視します")
        body, stats = base.build_body(layers, s, args.walls, args.infill,
                                      args.seam, brim_mm=args.brim,
                                      base_grid_mm=args.base_grid)
        emit(body, s, args, dummy_text, stats["layers"],
             stats["filament_mm"], spiral=False)
        print(f"layers={stats['layers']} loops={stats['loops']} "
              f"filament={stats['filament_mm']:.1f}mm ({stats['filament_g']:.2f}g)")
        preview_points = []
        for i, layer in enumerate(layers):
            z = float(layer["z"]) if "z" in layer else \
                s.first_layer_height + i * s.layer_height
            if "shapes" in layer:
                for sh in layer["shapes"]:
                    preview_points += [(x, y, z) for x, y in sh["points"]]
            else:
                preview_points += [(x, y, z) for x, y in layer["points"]]

    if notes:
        print("config applied:")
        for n in notes:
            print(f"  {n}")
    if args.preview:
        ost.make_preview(preview_points, args.preview)
    return 0


if __name__ == "__main__":
    sys.exit(main())
