#!/usr/bin/env python3
"""
onestroke_gcode.py — 一筆書き (連続3Dパス) から G-code を生成する

contour_to_gcode.py が「層ごとの閉じた輪郭」を扱うのに対し、こちらは
(X, Y, Z) の点列を1本の連続パスとしてそのまま押し出す。
本体にはトラベル移動・リトラクト・LAYER_CHANGE が一切入らない
(始点への移動1回と、最後のリトラクト1回だけ)。

デモ形状: スパイラルタワー (土台つき)
  まず土台として、タワー初層の輪郭に沿う帯状スパイラル (リング) を
  一筆で描く。輪郭からのオフセットが -線幅 → +線幅 と 3周かけて移動し、
  線3本分の帯になる (接地面積 ~130mm^2、全面ディスク版より剥がしやすい)。
  リング外周からタワーへ切れ目なく移り (最初の1周でオフセットを
  +線幅 → 0 にブレンド)、最初の数周はピッチを 0 から徐々に上げる
  (ピッチランプ) ので1周目が土台にベタッと乗る。タワー部は twister と
  同じ「四角→円モーフィング + 60°ねじれ」で、Z が連続的に上がる。
  シームなし。土台なしは --no-base、ランプ周数は --ramp-turns (既定 3)。

入力形式 (JSON, --input):
    {"points": [[x, y, z], [x, y, z], ...]}   // モデル座標 mm
  座標は既定でプレート中心に配置する (--absolute で無効化)。
  E は連続する点間の XY 距離 × 線幅 × pitch (1周あたりの上昇量) で計算する。
  pitch は --pitch で指定 (Zが単調でないパスでは層高として --layer-height)。

使い方:
    python3 onestroke_gcode.py --demo --output onestroke_spiral.gcode \
        --export-path onestroke_path.json --preview onestroke_preview.png
    python3 onestroke_gcode.py --input my_path.json --output my.gcode
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

import contour_to_gcode as base
from contour_to_gcode import Settings


def superellipse_point(a: float, b: float, exponent: float,
                       rot_deg: float, theta: float):
    p = 2.0 / exponent
    c, s = math.cos(theta), math.sin(theta)
    x = a * math.copysign(abs(c) ** p, c)
    y = b * math.copysign(abs(s) ** p, s)
    rot = math.radians(rot_deg)
    return (x * math.cos(rot) - y * math.sin(rot),
            x * math.sin(rot) + y * math.cos(rot))


def _smoothstep(u: float) -> float:
    u = max(0.0, min(1.0, u))
    return u * u * (3 - 2 * u)


def demo_path(turns: int, steps_per_turn: int, pitch: float,
              s: Settings, base: bool = True, ramp_turns: float = 3.0,
              morph: bool = False, texture: str = "none",
              texture_amp: float = 0.18, texture_count: int = 24,
              texture_wave: float = 2.0):
    """土台スパイラル + ピッチランプつきタワーの点列 (中心原点)。

    戻り値: (points, thicknesses, meta, flows)
      thicknesses[i] は点 i から出る区間の有効層厚 (E計算用)。
      flows[i] は同じ区間の流量倍率 (テクスチャ用、土台は常に 1.0)。
      タワー部では「1周後の自分の高さ - 現在の高さ」を使う。
    """
    pts: list[tuple[float, float, float]] = []
    th: list[float] = []
    flows: list[float] = []
    meta = {"base_segments": 0, "base_length_mm": 0.0}
    theta0 = 0.0

    if base:
        # 土台: タワー初層の輪郭に沿うリング (帯状スパイラル)。
        # 輪郭からのオフセットが -line_width → +line_width と 3周かけて
        # 移動し、線3本分の帯になる。全面ディスクより接触面積が小さく
        # 剥がしやすい。タワー側は最初の1周でオフセット +lw → 0 に
        # ブレンドして接続する。
        ring_turns = 3
        base_steps = ring_turns * steps_per_turn
        prev = None
        for step in range(base_steps + 1):
            theta = 2 * math.pi * step / steps_per_turn
            d = -s.line_width + 2 * s.line_width * step / base_steps
            bx, by = superellipse_point(16.0, 16.0, 5.0, 0.0, theta)
            r = math.hypot(bx, by)
            f = (r + d) / r if r > 1e-9 else 1.0
            p = (f * bx, f * by, s.first_layer_height)
            if prev is not None:
                meta["base_length_mm"] += math.hypot(p[0] - prev[0],
                                                     p[1] - prev[1])
            prev = p
            pts.append(p)
            th.append(s.layer_height)
            flows.append(1.0)
        meta["base_segments"] = base_steps
        theta0 = 2 * math.pi * ring_turns

    # タワー部の Z を先に積算する (ピッチランプ: 最初の ramp_turns 周で
    # smoothstep 的に 0 → pitch へ)
    total = turns * steps_per_turn
    z_start = s.first_layer_height + (s.layer_height if base else 0.0)
    zs = [z_start]
    z = z_start
    for step in range(total):
        turn = step / steps_per_turn
        if ramp_turns > 0:
            # 土台なしでは最初の1周を z 一定にし、ランプは2周目から
            factor = _smoothstep(turn / ramp_turns) if base \
                else _smoothstep((turn - 1.0) / ramp_turns)
        else:
            factor = 1.0
        z += pitch / steps_per_turn * factor
        zs.append(z)

    tower = []
    for step in range(total + 1):
        t = step / total
        theta = theta0 + 2 * math.pi * step / steps_per_turn
        if morph:
            # □→◯→□: 指数が 5→2→5 と sin^2 で往復 (両端と中点で変化率0)。
            # 縮小もねじれもなし。
            exponent = 5.0 - 3.0 * math.sin(math.pi * t) ** 2
            scale = 1.0
            rot = 0.0
        else:
            exponent = 5.0 + (2.2 - 5.0) * t
            scale = 1.0 + (0.85 - 1.0) * t
            rot = 60.0 * t
        x, y = superellipse_point(16 * scale, 16 * scale, exponent, rot, theta)
        if base and step < steps_per_turn:
            # リング外周 (+lw) から壁の中心線へ最初の1周で寄せる
            r = math.hypot(x, y)
            if r > 1e-9:
                d = s.line_width * (1.0 - step / steps_per_turn)
                f = (r + d) / r
                x, y = f * x, f * y
        tower.append((x, y, zs[step]))
    for i in range(len(tower)):
        if i + steps_per_turn < len(zs):
            thick = zs[i + steps_per_turn] - zs[i]
        elif i - steps_per_turn >= 0:
            thick = zs[i] - zs[i - steps_per_turn]
        else:
            thick = pitch
        if not base and i < steps_per_turn:
            # 平らな最初の1周は通常の初層として引く
            thick = s.layer_height
        th.append(max(thick, 0.02))  # ランプ初期の過少押し出しを避ける下限
        # テクスチャ: 区間開始点の角度と高さで流量を揺らす。
        # 流量を増やすと線が横に膨らみ、減らすと細くなる = 壁の凹凸になる。
        theta_i = theta0 + 2 * math.pi * i / steps_per_turn
        if texture == "ribs":        # 縦リブ (角度方向の正弦)
            f = 1.0 + texture_amp * math.sin(texture_count * theta_i)
        elif texture == "rings":     # 横リング (高さ方向の正弦)
            f = 1.0 + texture_amp * math.sin(2 * math.pi * zs[i] / texture_wave)
        elif texture == "knurl":     # ダイヤ目 (両者の積)
            f = 1.0 + texture_amp * math.sin(texture_count * theta_i) \
                * math.cos(2 * math.pi * zs[i] / texture_wave)
        else:
            f = 1.0
        flows.append(f)
    pts.extend(tower)
    return pts, th, meta, flows


def build_onestroke_body(points, s: Settings, pitch: float,
                         thicknesses=None, fade_mm: float = 10.0,
                         flows=None, speeds=None, initial_layer=None):
    """連続点列 → 一筆書きの本体 G-code。統計も返す。

    thicknesses があれば区間ごとの有効層厚 (開始点の値) を E 計算に使う。
    なければ pitch を一律に使う。
    fade_mm > 0 のとき、最後の fade_mm 分は Z の上昇と押し出しを
    同じ割合で線形に 0 へ絞る (フェードアウト)。上昇が止まる分
    だけノズルと前周の隙間が閉じるので、絞られたビードが最後
    まで前周に押し付けられて定着する。E だけを絞るとビードが
    隙間より細くなって宙に引かれ、伸びて定着しない。止めの
    ない一筆書きの終端で内圧が残ると糸引き・玉になるのも防ぐ。
    speeds があれば区間ごとの速度倍率 (開始点の値) を、体積流量
    キャップ適用後の速度に掛ける。キャップを超える倍率も実験用に
    そのまま通し、実際の最大体積流量は stats に記録する。
    initial_layer は、このパスより前に既に層マーカーが出ている
    場合 (土台格子つき spiral で下の層を layered 生成したとき)
    に、その層番号を引き継ぐためのもの。層マーカーの重複を防ぐ。
    """
    total_len = 0.0
    for i in range(1, len(points)):
        total_len += math.hypot(points[i][0] - points[i - 1][0],
                                points[i][1] - points[i - 1][1])
    # フェード: 終端 fade_mm の区間では、区間開始位置の割合 u に
    # 対して倍率 (1-u) で Z 増分を絞った点列に作り替える。E も
    # 同じ倍率で絞る (下のループ)。倍率は区間ごとに保持する
    fade_scale = None
    if fade_mm > 0 and total_len > 0:
        fade_len = min(fade_mm, total_len)
        start_len = total_len - fade_len
        cum = [0.0]
        for i in range(1, len(points)):
            cum.append(cum[-1] + math.hypot(points[i][0] - points[i - 1][0],
                                            points[i][1] - points[i - 1][1]))
        fade_scale = []
        adj = [points[0]]
        z_run = points[0][2]
        for i in range(1, len(points)):
            u = min(1.0, max(0.0, (cum[i - 1] - start_len) / fade_len))
            sc = 1.0 - u
            fade_scale.append(sc)
            z_run += (points[i][2] - points[i - 1][2]) * sc
            adj.append((points[i][0], points[i][1], z_run))
        points = adj
    lines = ["; === BODY one-stroke (no travel / retract / layer change) ===",
             "G90 ; absolute XYZ",
             "M83 ; relative E (Bambu native style)" if s.native_style
             else "M82 ; absolute E",
             "G92 E0"]
    if s.native_style:
        # 純正スタイルのタグ (Bambu Studio プレビューの認識に必要)
        if s.object_id is not None:
            lines.append(f"; OBJECT_ID: {s.object_id}")
        lines.append("; FEATURE: Outer wall")
        lines.append(f"; LINE_WIDTH: {base._fmt_num(s.line_width)}")
    e = 0.0
    e_emitted = 0.0
    path_len = 0.0
    max_vol = 0.0
    x0, y0, z0 = points[0]
    lines.append(f"{'G1' if s.native_style else 'G0'} X{x0:.3f} Y{y0:.3f} Z{z0:.3f} "
                 f"F{s.travel_speed * 60:.0f} ; move to start (only travel)")
    prev = points[0]
    prev_layer = initial_layer
    prev_fan = None
    temp_switched = False
    for i, (x, y, z) in enumerate(points[1:], 1):
        dist_xy = math.hypot(x - prev[0], y - prev[1])
        if dist_xy < 1e-9:
            prev = (x, y, z)
            continue
        # --- 高さに応じた環境切替 (CONFIG適用時のみ効く) ---
        # Zが層境界を越えるたびに層進行を通知し、2層目で温度切替、
        # fan_off_layers を過ぎたらファンを回す (層版の層単位切替の高さ版)
        layer_num = max(1, int(z / s.layer_height)) if s.layer_height else 1
        if layer_num != prev_layer:
            # コメントだけの層マーカー (Bambu Studio のプレビューが層を
            # 数えるために必要。移動は一切増えないので一筆は保たれる)
            lines.append("; CHANGE_LAYER")
            lines.append(f"; Z_HEIGHT: {base._fmt_num(layer_num * s.layer_height)}")
            lines.append(f"; LAYER_HEIGHT: {base._fmt_num(s.layer_height)}")
            lines.append(f"M73 L{layer_num}")
            lines.append(f"M991 S0 P{layer_num - 1} ;notify layer change")
            prev_layer = layer_num
            if layer_num >= 2 and not temp_switched:
                if (s.nozzle_temp_other is not None
                        and s.nozzle_temp_other != s.nozzle_temp):
                    lines.append(f"M104 S{s.nozzle_temp_other} ; nozzle temp (other layers, from config)")
                if (s.bed_temp_other is not None
                        and s.bed_temp_other != s.bed_temp):
                    lines.append(f"M140 S{s.bed_temp_other} ; bed temp (other layers, from config)")
                temp_switched = True
            if s.fan_percent is not None:
                fan = 0.0 if (layer_num - 1) < s.fan_off_layers else s.fan_percent
                if fan != prev_fan:
                    lines.append(f"M106 S{round(255 * fan / 100):d} ; fan {fan:g}% (from config)")
                    prev_fan = fan
        thick = thicknesses[i - 1] if thicknesses else pitch
        seg_e = (dist_xy * s.line_width * thick
                 / s.filament_area * s.flow_ratio)
        if flows:
            seg_e *= flows[i - 1]
        if fade_scale is not None:
            seg_e *= fade_scale[i - 1]
        e += seg_e
        path_len += dist_xy
        # 土台と最初の1周は初層速度、それ以外は通常速度 (Fの変化だけ)
        speed = (s.first_layer_speed
                 if z <= s.first_layer_height + pitch + 1e-9
                 else s.print_speed)
        speed = s.speed_for(speed, thick)
        if speeds:
            speed *= speeds[i - 1]
        vol = speed * s.line_width * thick
        if vol > max_vol:
            max_vol = vol
        if s.native_style:
            e_out = e - e_emitted
            e_emitted = e
        else:
            e_out = e
        lines.append(f"G1 X{x:.3f} Y{y:.3f} Z{z:.3f} E{e_out:.5f} F{speed * 60:.0f}")
        prev = (x, y, z)
    # 終了シーケンス: 最後の進行方向へワイプしながらリトラクトし、
    # 残りをその場でリトラクトしてから、半径1mmの円を描きながら
    # +2mm 上昇するらせんホップで糸をねじ切る。その場リトラクト
    # だけだと、終了コードの遅い上昇の間に溶けたフィラメントが
    # 垂れて排出されて見える (Studio は WIPE + G3 リフトで回避)
    ex, ey, ez = points[-1]
    dx = dy = 0.0
    if len(points) >= 2:
        dx = ex - points[-2][0]
        dy = ey - points[-2][1]
    dl = math.hypot(dx, dy)
    wipe_total = min(0.6, s.retract_len)
    wiped = False
    if dl > 1e-6:
        ux, uy = dx / dl, dy / dl
        wx, wy = ex, ey
        for _ in range(3):
            wx += ux * 1.2
            wy += uy * 1.2
            e -= wipe_total / 3
            eo = (e - e_emitted) if s.native_style else e
            if s.native_style:
                e_emitted = e
            lines.append(f"G1 X{wx:.3f} Y{wy:.3f} Z{ez:.3f} E{eo:.5f} "
                         f"F{speed * 60:.0f} ; wipe (end)")
        ex, ey = wx, wy
        wiped = True
    e -= s.retract_len - (wipe_total if wiped else 0.0)
    e_final = (e - e_emitted) if s.native_style else e
    lines.append(f"G1 E{e_final:.5f} F{s.retract_speed * 60:.0f} ; retract (end)")
    a0 = math.atan2(dy, dx) if dl > 1e-6 else 0.0
    cxh = ex - math.cos(a0)
    cyh = ey - math.sin(a0)
    for k in range(1, 9):
        a = a0 + k * math.pi / 4
        lines.append(f"G1 X{cxh + math.cos(a):.3f} Y{cyh + math.sin(a):.3f} "
                     f"Z{ez + 2.0 * k / 8:.3f} F3000 ; spiral lift (end)")
    if not s.native_style:
        lines.append("M83 ; restore relative E (Bambu convention, for the end gcode)")
    stats = {"segments": len(points) - 1, "path_mm": path_len,
             "filament_mm": e + s.retract_len,
             "filament_g": (e + s.retract_len) * s.filament_area
             * s.filament_density / 1000.0,
             "z_min": points[0][2], "z_max": points[-1][2],
             "max_volumetric_mm3s": max_vol}
    return "\n".join(lines) + "\n", stats


def slope_speed_factors(points, pitch: float, s: Settings,
                        min_factor: float) -> list[float]:
    """斜面適応減速のための速度倍率列を返す。

    各点について、Z が pitch 分だけ低い点 (≒1周前の同位相の点) との
    横ずれを測り、横ずれ 0 → 倍率 1.0、保守基準 (線幅の半分) 以上 →
    min_factor、その間は線形に補間する。Z は単調増加を前提とし、
    対応点が無い最初の1周は 1.0。
    """
    n = len(points)
    factors = [1.0] * n
    limit = 0.5 * s.line_width
    if limit <= 0 or n == 0:
        return factors
    j = 0
    for i in range(n):
        target_z = points[i][2] - pitch
        if target_z < points[0][2] - 1e-9:
            continue
        while j + 1 < i and points[j + 1][2] <= target_z:
            j += 1
        shift = math.hypot(points[i][0] - points[j][0],
                           points[i][1] - points[j][1])
        u = min(1.0, shift / limit)
        factors[i] = 1.0 - (1.0 - min_factor) * u
    return factors


def build_speed_factors(points, pitch: float, s: Settings,
                        factor: float = 1.0,
                        slope_min: float | None = None):
    """速度倍率列を組み立てる (倍率も斜面減速も無ければ None)。

    factor は全体一律の倍率、slope_min があれば斜面適応減速を重ねる。
    土台と初層 (Z が初層高+ピッチ以下) には factor を掛けない
    (定着優先。斜面減速の方はそちらでも効く)。
    """
    if factor == 1.0 and slope_min is None:
        return None
    speeds = [factor] * len(points)
    z_lim = s.first_layer_height + pitch + 1e-9
    for i, p in enumerate(points):
        if p[2] <= z_lim:
            speeds[i] = 1.0
    if slope_min is not None:
        fac = slope_speed_factors(points, pitch, s, slope_min)
        speeds = [a * b for a, b in zip(speeds, fac)]
    return speeds


def _noise_hash01(ix: int, iy: int) -> float:
    """格子点 (ix, iy) の決定的なハッシュ値 (0..1)。"""
    n = (ix * 374761393 + iy * 668265263) & 0xFFFFFFFF
    n = ((n ^ (n >> 13)) * 1274126177) & 0xFFFFFFFF
    return ((n ^ (n >> 16)) & 0xFFFFFFFF) / 4294967295.0


def _noise(u: float, v: float) -> float:
    """2次元バリューノイズ (-1..1)。

    格子点のハッシュ値を smoothstep で補間するので滑らかで、
    同じ入力には常に同じ値を返す (生成が再現可能)。
    """
    ix = math.floor(u)
    iy = math.floor(v)
    fx = u - ix
    fy = v - iy
    sx = fx * fx * (3 - 2 * fx)
    sy = fy * fy * (3 - 2 * fy)
    a = _noise_hash01(ix, iy)
    b = _noise_hash01(ix + 1, iy)
    c = _noise_hash01(ix, iy + 1)
    d = _noise_hash01(ix + 1, iy + 1)
    return 2.0 * (a + (b - a) * sx + (c - a) * sy
                  + (a - b - c + d) * sx * sy) - 1.0


def _noise_hash01_3(ix: int, iy: int, iz: int) -> float:
    """格子点 (ix, iy, iz) の決定的なハッシュ値 (0..1)。"""
    n = (ix * 374761393 + iy * 668265263
         + iz * 1440662683) & 0xFFFFFFFF
    n = ((n ^ (n >> 13)) * 1274126177) & 0xFFFFFFFF
    return ((n ^ (n >> 16)) & 0xFFFFFFFF) / 4294967295.0


def _noise3(u: float, v: float, w: float) -> float:
    """3次元バリューノイズ (-1..1)。noise の3次元版で、性質は同じ。"""
    ix = math.floor(u)
    iy = math.floor(v)
    iz = math.floor(w)
    fx = u - ix
    fy = v - iy
    fz = w - iz
    sx = fx * fx * (3 - 2 * fx)
    sy = fy * fy * (3 - 2 * fy)
    sz = fz * fz * (3 - 2 * fz)
    c000 = _noise_hash01_3(ix, iy, iz)
    c100 = _noise_hash01_3(ix + 1, iy, iz)
    c010 = _noise_hash01_3(ix, iy + 1, iz)
    c110 = _noise_hash01_3(ix + 1, iy + 1, iz)
    c001 = _noise_hash01_3(ix, iy, iz + 1)
    c101 = _noise_hash01_3(ix + 1, iy, iz + 1)
    c011 = _noise_hash01_3(ix, iy + 1, iz + 1)
    c111 = _noise_hash01_3(ix + 1, iy + 1, iz + 1)
    x00 = c000 + (c100 - c000) * sx
    x10 = c010 + (c110 - c010) * sx
    x01 = c001 + (c101 - c001) * sx
    x11 = c011 + (c111 - c011) * sx
    y0 = x00 + (x10 - x00) * sy
    y1 = x01 + (x11 - x01) * sy
    return 2.0 * (y0 + (y1 - y0) * sz) - 1.0


_EXPR_NS = {name: getattr(math, name) for name in
            ("sin", "cos", "tan", "asin", "acos", "atan", "atan2",
             "sqrt", "exp", "log", "floor", "ceil", "fabs")}
_EXPR_NS.update({"pi": math.pi, "abs": abs, "min": min, "max": max,
                 "fract": lambda v: v - math.floor(v),
                 "spow": lambda v, p: math.copysign(abs(v) ** p, v) if v else 0.0,
                 "pow": math.pow,
                 "noise": _noise,
                 "noise3": _noise3})


def _match_bracket(s: str, open_at: int) -> int:
    pairs = {"(": ")", "[": "]", "{": "}"}
    open_ch = s[open_at]
    close_ch = pairs[open_ch]
    depth = 0
    for i in range(open_at, len(s)):
        if s[i] == open_ch:
            depth += 1
        elif s[i] == close_ch:
            depth -= 1
            if depth == 0:
                return i
    return -1


def _translate_ternary(expr: str) -> str:
    """C 式の三項演算子 `条件 ? 真 : 偽` を Python の条件式に直す。

    括弧の中、入れ子、連鎖 (右結合)、関数引数の中 (カンマ区切り)
    に対応する。式の中では ':' は三項の区切りとしてだけ現れる
    前提 (辞書やスライスは式に書かない)。Python 式の
    `真 if 条件 else 偽` もそのまま使える。
    """
    depth = 0
    q = -1
    cond_start = 0
    for i, ch in enumerate(expr):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif depth == 0 and ch in ",;":
            cond_start = i + 1  # 条件は直前の区切りの直後から
        elif ch == "?" and depth == 0:
            q = i
            break
    if q >= 0:
        # 対応する ':' を探す (入れ子の '?' を数える)
        depth = 0
        pending = 1
        colon = -1
        for i in range(q + 1, len(expr)):
            ch = expr[i]
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
            elif depth == 0 and ch == "?":
                pending += 1
            elif depth == 0 and ch == ":":
                pending -= 1
                if pending == 0:
                    colon = i
                    break
        if colon < 0:
            raise ValueError(f"三項演算子の ':' がありません: {expr}")
        # 偽の側は次の区切り (カンマ等) の手前まで
        depth = 0
        pending = 0
        false_end = len(expr)
        for i in range(colon + 1, len(expr)):
            ch = expr[i]
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
            elif depth == 0 and ch == "?":
                pending += 1
            elif depth == 0 and ch == ":" and pending > 0:
                pending -= 1
            elif depth == 0 and ch in ",;" and pending == 0:
                false_end = i
                break
        cond = _translate_ternary(expr[cond_start:q])
        yes = _translate_ternary(expr[q + 1:colon])
        no = _translate_ternary(expr[colon + 1:false_end])
        return (_translate_ternary(expr[:cond_start])
                + f"({yes} if {cond} else {no})"
                + _translate_ternary(expr[false_end:]))
    # 最上位に '?' が無ければ、括弧の中だけ直して戻す
    out = []
    i = 0
    while i < len(expr):
        ch = expr[i]
        if ch in "([{":
            j = _match_bracket(expr, i)
            if j < 0:
                return expr  # 括弧が合わない式はそのまま (eval が文句を言う)
            out.append(ch + _translate_ternary(expr[i + 1:j]) + expr[j])
            i = j + 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _uses_theta(expr) -> bool:
    """式が変数 theta を使っているか (文字列でない式は使わない)。"""
    return isinstance(expr, str) and re.search(r"\btheta\b", expr) is not None


def _eval_expr(expr, z: float, t: float, extra: dict | None = None) -> float:
    """z (層レベル = 高さ / pitch) と t (0..1 正規化) を変数とする数式。

    第2引数が式の中での z。呼び出し側は全形式で「層レベル」を
    渡し、高さ mm は extra の h で渡す約束。extra で追加変数も可。
    """
    if isinstance(expr, (int, float)):
        return float(expr)
    if "?" in expr:
        expr = _translate_ternary(expr)
    ns = dict(_EXPR_NS)
    ns.update({"z": z, "t": t})
    if extra:
        ns.update(extra)
    try:
        return float(eval(expr, {"__builtins__": {}}, ns))  # noqa: S307 (自分の式のみ)
    except NameError as e:
        if "'zeta'" in str(e):
            raise ValueError(
                "式の変数 zeta は廃止されました "
                "(z = 層レベル、h = 高さ mm を使ってください)") from e
        raise


def _load_param_curve(spec: dict, s: Settings, pitch: float, base: bool):
    """curve 形式: パラメータ z を「層レベル」とする x(z), y(z)。

    z の整数部が周回番号、小数部 fract(z) がその周内の進行 (角度) を
    表し、実際の高さは z * pitch (層の厚さ)。[z, z+1] でちょうど
    一周するように x, y を定義すれば、断面は fract(z) の任意関数、
    形状変化は floor(z) や z 自体の任意関数で書ける。
    式で使える変数: z (= 層レベル), theta (= 2π*fract(z)), h (= z*pitch, mm),
    t (= z/turns)。関数: fract, floor, spow (符号つき累乗) ほか。

    座標分割は弧長ベース: まず細かく (既定720/周) サンプルして
    周ごとの弧長を測り、目標区間長 seg_len (既定 0.8mm) ごとに
    リサンプルする。分割数は形状の大きさ・周長から決まる。
    高さには最初の3周のピッチランプ (ワープ) が入る。
    土台なしのときは、最初の1周を z 一定で引いて通常の初層
    (層高分の押し出し) にし、ランプは2周目から始める。素の
    ランプのままだと最初の1周は「1周先との間隔」分しか
    押し出されず、ベッドに乗る量が極端に少なくなるため。
    """
    turns = float(spec["turns"])
    dense = int(spec.get("dense_per_turn", 720))
    seg_len = float(spec.get("seg_len", 0.8))
    p = float(spec.get("pitch", pitch))
    ramp_turns = 3.0
    n_dense = int(round(turns * dense))

    # --- 密サンプルとワープ高さ H (ζ の関数, mm) ---
    dense_xy = []
    for j in range(n_dense + 1):
        zeta = j / dense
        theta = 2 * math.pi * (zeta - math.floor(zeta))
        extra = {"theta": theta, "h": zeta * p}
        dense_xy.append((_eval_expr(spec["x"], zeta, zeta / turns, extra),
                         _eval_expr(spec["y"], zeta, zeta / turns, extra)))
    H = [0.0]
    for j in range(n_dense):
        factor = _smoothstep((j / dense) / ramp_turns)
        H.append(H[-1] + p / dense * factor)

    def height(zeta: float) -> float:
        u = min(max(zeta, 0.0), turns) * dense
        j = int(u)
        if j >= n_dense:
            return H[-1]
        return H[j] + (H[j + 1] - H[j]) * (u - j)

    # --- オーバーハングチェック (密グリッド上で1周ずれを測る) ---
    max_shift = 0.0
    for j in range(dense, n_dense + 1):
        max_shift = max(max_shift, math.hypot(
            dense_xy[j][0] - dense_xy[j - dense][0],
            dense_xy[j][1] - dense_xy[j - dense][1]))
    if max_shift > 0.5 * s.line_width:
        print(f"warning: 1周あたりの最大横ずれ {max_shift:.2f}mm が保守基準 "
              f"(線幅の半分 {0.5 * s.line_width:.2f}mm) を超えています。"
              f"斜面で層間剥離する恐れがあります")

    # --- 周ごとに弧長リサンプル ---
    turn_points: list[list[tuple[float, float, float]]] = []
    for n in range(int(math.ceil(turns))):
        j0 = n * dense
        j1 = min(j0 + dense, n_dense)
        if j0 >= n_dense:
            break
        pts_n = [(dense_xy[j0][0], dense_xy[j0][1], j0 / dense)]
        acc = 0.0
        target = seg_len
        for j in range(j0 + 1, j1 + 1):
            seg = math.hypot(dense_xy[j][0] - dense_xy[j - 1][0],
                             dense_xy[j][1] - dense_xy[j - 1][1])
            while acc + seg >= target and seg > 0:
                u = (target - acc) / seg
           	    # 線形補間で目標弧長位置の点を出す
                x = dense_xy[j - 1][0] + (dense_xy[j][0] - dense_xy[j - 1][0]) * u
                y = dense_xy[j - 1][1] + (dense_xy[j][1] - dense_xy[j - 1][1]) * u
                pts_n.append((x, y, (j - 1 + u) / dense))
                target += seg_len
            acc += seg
        turn_points.append(pts_n)

    meta = {"base_segments": 0, "base_length_mm": 0.0}
    pts: list[tuple[float, float, float]] = []
    th: list[float] = []
    # 土台リング用: 最初の1周ループの真オフセット (内/外) を用意する。
    # 重心からの放射オフセットは星型でない断面では自己交差するので、
    # shapely の buffer で内外オフセット曲線を作り、弧長位置で対応づける。
    outer_at = None  # u (0..1 弧長位置) -> 外側オフセット点
    blend_cum = None  # ループの累積弧長 (ブレンド用)
    if base and turn_points:
        from shapely.geometry import Polygon as _Poly
        loop_xy = [(q[0], q[1]) for q in turn_points[0]]
        m0 = len(loop_xy)
        poly = _Poly(loop_xy)

        def _exterior(pol):
            if pol.is_empty:
                return None
            if pol.geom_type == "MultiPolygon":
                pol = max(pol.geoms, key=lambda g: g.area)
            return [(float(x), float(y)) for x, y in pol.exterior.coords[:-1]]

        def _cumlen(cs):
            cum = [0.0]
            for a, b in zip(cs, cs[1:] + cs[:1]):
                cum.append(cum[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
            return cum  # len = len(cs)+1, cum[-1] = 周長

        def _point_at(cs, cum, u):
            target = u * cum[-1]
            j = 0
            while j < len(cs) - 1 and cum[j + 1] < target:
                j += 1
            seg = cum[j + 1] - cum[j]
            f = (target - cum[j]) / seg if seg > 0 else 0.0
            a, b = cs[j], cs[(j + 1) % len(cs)]
            return (a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f)

        inner_c = _exterior(poly.buffer(-s.line_width)) if poly.is_valid else None
        outer_c = _exterior(poly.buffer(s.line_width)) if poly.is_valid else None

        def _rotate_to(cs, ref):
            # オフセット曲線の始点をループ始点に最も近い頂点へ回し、
            # 弧長位置 u の対応を3曲線で揃える
            if not cs:
                return cs
            k = min(range(len(cs)),
                    key=lambda i: (cs[i][0] - ref[0]) ** 2 + (cs[i][1] - ref[1]) ** 2)
            return cs[k:] + cs[:k]

        def _signed_area(cs):
            return 0.5 * sum(a[0] * b[1] - b[0] * a[1]
                             for a, b in zip(cs, cs[1:] + cs[:1]))

        loop_ccw = _signed_area(loop_xy) > 0
        if inner_c and (_signed_area(inner_c) > 0) != loop_ccw:
            inner_c.reverse()  # buffer の exterior は向きが逆になる
        if outer_c and (_signed_area(outer_c) > 0) != loop_ccw:
            outer_c.reverse()
        if inner_c:
            inner_c = _rotate_to(inner_c, loop_xy[0])
        if outer_c:
            outer_c = _rotate_to(outer_c, loop_xy[0])
        if inner_c and outer_c:
            loop_cum = _cumlen(loop_xy)
            inner_cum, outer_cum = _cumlen(inner_c), _cumlen(outer_c)

            def outer_at(u, _oc=outer_c, _cum=outer_cum):
                return _point_at(_oc, _cum, u)

            ring_turns = 3
            base_steps = ring_turns * m0
            prev = None
            for j in range(base_steps + 1):
                u = (j % m0) / m0
                b = j / base_steps  # 帯の位置 0 (内) → 1 (外)
                if b < 0.5:
                    a = _point_at(inner_c, inner_cum, u)
                    c = _point_at(loop_xy, loop_cum, u)
                    f = b * 2
                else:
                    a = _point_at(loop_xy, loop_cum, u)
                    c = _point_at(outer_c, outer_cum, u)
                    f = (b - 0.5) * 2
                pt = (a[0] + (c[0] - a[0]) * f, a[1] + (c[1] - a[1]) * f,
                      s.first_layer_height)
                if prev is not None:
                    meta["base_length_mm"] += math.hypot(pt[0] - prev[0],
                                                         pt[1] - prev[1])
                prev = pt
                pts.append(pt)
                th.append(s.layer_height)
            meta["base_segments"] = base_steps
            # タワー1周目のブレンド用にループの累積弧長を保持 (local)
            blend_cum = loop_cum
        else:
            print("warning: 土台リングのオフセットが作れない断面のため、"
                  "土台なしで生成します")
            base = False
    z_off = s.first_layer_height + (s.layer_height if base else 0.0)
    # 土台なしでは最初の1周を平らにする (heff が高さの実効関数)。
    # 土台ありでは従来どおり height そのまま
    flat_first = not base

    def heff(zeta: float) -> float:
        if flat_first:
            return 0.0 if zeta <= 1.0 else height(zeta - 1.0)
        return height(zeta)

    for n, pts_n in enumerate(turn_points):
        for i, (x, y, zeta) in enumerate(pts_n):
            if base and n == 0 and outer_at is not None and blend_cum is not None:
                # リング外周 (+lw オフセット) から中心線へ最初の1周で寄せる
                u = blend_cum[i] / blend_cum[-1] if blend_cum[-1] > 0 else 0.0
                ox, oy = outer_at(u)
                f = 1.0 - zeta  # zeta=0 で外周、1 で中心線
                x, y = ox + (x - ox) * (1.0 - f), oy + (y - oy) * (1.0 - f)
            pts.append((x, y, z_off + heff(zeta)))
            if zeta + 1.0 <= turns:
                thick = heff(zeta + 1.0) - heff(zeta)
            else:
                thick = heff(zeta) - heff(zeta - 1.0)
            if flat_first and zeta < 1.0:
                # 平らな最初の1周は通常の初層として引く (間隔分では
                # なく層高分を押し出す)
                thick = s.layer_height
            th.append(max(thick, 0.02))
    return pts, th, meta


def load_param(path: Path, s: Settings, pitch: float, base: bool = True):
    """parametric 定義 JSON → (points, thicknesses, meta)。

    strand 形式: {"x": "式", "y": "式", "h_max": mm, "dz": mm}
        x=f(z), y=g(z) の1本の上昇曲線 (らせん・波線など)。
        式の z は層レベル (高さ / 層高)、h が高さ mm。
        strand は1本線なので土台リングは付けない。
    curve 形式: {"x": "式", "y": "式", "turns": 周数, "steps_per_turn": n}
        z を層レベルとする定義 (整数部=周回、小数部=周内進行、
        高さ = z*pitch)。断面を任意形状にできる一般形。
        _load_param_curve を参照。
    tube 形式: {"r": "式", "cx": "式", "cy": "式", "rot": "式(度)",
                "exp": "式", "h_max": mm, "steps_per_turn": n}
        断面 (超楕円) のパラメータを z の関数で与え、角度方向に
        1周 = pitch でらせん化する。式の z は層レベル
        (高さ / pitch)、h が高さ mm、t は 0..1 の進行度。
        base=True (既定) のとき、demo と同じ3周のリング土台を
        最初の断面に沿って先に描き、タワー最初の1周でオフセットを
        +線幅 → 0 にブレンドして接続する。土台なしは --no-base。
        土台なしのときは、最初の1周を z 一定で引いて通常の初層
        (層高分の押し出し) にし、ピッチランプは2周目から始める
        (curve 形式も同じ)。
    """
    spec = json.loads(path.read_text(encoding="utf-8"))
    if "x" in spec and "y" in spec and "turns" in spec:
        return _load_param_curve(spec, s, pitch, base)
    h_max = float(spec["h_max"])
    if "x" in spec and "y" in spec:
        dz = float(spec.get("dz", 0.02))
        h_min = float(spec.get("h_min", s.first_layer_height))
        n = max(2, int(round((h_max - h_min) / dz)) + 1)
        pts = []
        for i in range(n):
            z = h_min + (h_max - h_min) * i / (n - 1)
            t = i / (n - 1)
            pts.append((_eval_expr(spec["x"], z / s.layer_height, t, {"h": z}),
                        _eval_expr(spec["y"], z / s.layer_height, t, {"h": z}), z))
        # 自由曲線のビードは断面がほぼ円形とみなし、有効厚 = 0.8 * 線幅
        bead = 0.8 * s.line_width
        th = [bead] * (n - 1)
        # 支えチェック: 各点が下のビードに乗っているかを見る。
        # (a) 局所の傾き |(dx,dy)/dz| <= 1 なら、斜めの積み重ね
        #     として自分の直前の区間に乗る
        # (b) 傾きが大きい区間 (コイルなど) は、前の周が真下に
        #     ある (横ずれ <= 線幅/2、真下 0.25〜1.5 ビード厚)
        #     ときに乗る
        # 傾きだけを見ると、前の周に乗って積層できる細かいコイル
        # でも警告が出てしまう。どちらでも支えられない区間が
        # 2 mm 以上続いたときだけ警告する
        tol_xy = 0.5 * s.line_width
        cum = [0.0] * n
        for i in range(1, n):
            cum[i] = cum[i - 1] + math.dist(pts[i - 1], pts[i])
        grid: dict = {}
        worst = 0.0
        run_from = None
        for i in range(n):
            x, y, z = pts[i]
            sup = z <= s.first_layer_height + bead
            if not sup and i > 0:
                dz_j = pts[i][2] - pts[i - 1][2]
                if dz_j > 0 and math.hypot(pts[i][0] - pts[i - 1][0],
                                           pts[i][1] - pts[i - 1][1]) <= dz_j:
                    sup = True
            if not sup:
                gx, gy = math.floor(x / tol_xy), math.floor(y / tol_xy)
                for ax in (gx - 1, gx, gx + 1):
                    for ay in (gy - 1, gy, gy + 1):
                        for (j, jx, jy, jz) in reversed(grid.get((ax, ay), [])):
                            if z - jz > 1.5 * bead:
                                break
                            if (cum[i] - cum[j] >= 1.5
                                    and z - jz >= 0.25 * bead
                                    and math.hypot(x - jx, y - jy) <= tol_xy):
                                sup = True
                                break
                        if sup:
                            break
                    if sup:
                        break
            if sup:
                if run_from is not None:
                    worst = max(worst, cum[i] - cum[run_from])
                    run_from = None
            elif run_from is None:
                run_from = i
            grid.setdefault((math.floor(x / tol_xy),
                             math.floor(y / tol_xy)),
                            []).append((i, x, y, z))
        if run_from is not None:
            worst = max(worst, cum[n - 1] - cum[run_from])
        if worst > 2.0:
            print(f"warning: strand に下の支えがない区間が最大 "
                  f"{worst:.1f}mm あります。垂れる恐れがあります")
        return pts, th, {}
    # tube 形式
    spt = int(spec.get("steps_per_turn", 120))
    p = float(spec.get("pitch", pitch))
    ramp_turns = 3.0
    meta = {"base_segments": 0, "base_length_mm": 0.0}
    pts: list[tuple[float, float, float]] = []
    th: list[float] = []
    if base:
        # 土台リング: 最初の断面 (z = first_layer_height での値) に沿う
        # 3周の帯状スパイラル。オフセット -lw → +lw で線3本分の帯。
        z0 = s.first_layer_height
        t0 = 0.0
        # 式が theta を使う場合は、リングの点ごとに評価し直す
        # (その場合はここでの一括評価はしない: theta が未定義になる)
        theta_base = any(_uses_theta(spec.get(k))
                         for k in ("r", "exp", "rot", "cx", "cy"))
        if theta_base:
            r0 = ex0 = rot0 = cx0 = cy0 = 0.0
        else:
            r0 = _eval_expr(spec.get("r", 16), z0 / pitch, t0, {"h": z0})
            ex0 = _eval_expr(spec.get("exp", 2), z0 / pitch, t0, {"h": z0})
            rot0 = _eval_expr(spec.get("rot", 0), z0 / pitch, t0, {"h": z0})
            cx0 = _eval_expr(spec.get("cx", 0), z0 / pitch, t0, {"h": z0})
            cy0 = _eval_expr(spec.get("cy", 0), z0 / pitch, t0, {"h": z0})
        ring_turns = 3
        base_steps = ring_turns * spt
        prev = None
        for step in range(base_steps + 1):
            theta = 2 * math.pi * step / spt
            d = -s.line_width + 2 * s.line_width * step / base_steps
            if theta_base:
                env = {"theta": theta, "h": z0}
                rb = _eval_expr(spec.get("r", 16), z0 / pitch, t0, env)
                exb = _eval_expr(spec.get("exp", 2), z0 / pitch, t0, env)
                rotb = _eval_expr(spec.get("rot", 0), z0 / pitch, t0, env)
                cxb = _eval_expr(spec.get("cx", 0), z0 / pitch, t0, env)
                cyb = _eval_expr(spec.get("cy", 0), z0 / pitch, t0, env)
            else:
                rb, exb, rotb, cxb, cyb = r0, ex0, rot0, cx0, cy0
            bx, by = superellipse_point(rb, rb, exb, rotb, theta)
            r = math.hypot(bx, by)
            f = (r + d) / r if r > 1e-9 else 1.0
            pt = (cxb + f * bx, cyb + f * by, z0)
            if prev is not None:
                meta["base_length_mm"] += math.hypot(pt[0] - prev[0],
                                                     pt[1] - prev[1])
            prev = pt
            pts.append(pt)
        th.extend([s.layer_height] * base_steps)
        meta["base_segments"] = base_steps
    z_start = s.first_layer_height + (s.layer_height if base else 0.0)
    zs = [z_start]
    z = z_start
    step = 0
    while z < h_max:
        turn = step / spt
        if base:
            factor = _smoothstep(turn / ramp_turns)
        else:
            # 土台なし: 最初の1周は z 一定 (初層として平らに引く)、
            # ランプは2周目から始める
            factor = _smoothstep((turn - 1.0) / ramp_turns)
        z += p / spt * factor
        zs.append(z)
        step += 1
    total = len(zs) - 1
    tower = []
    for k in range(total + 1):
        zk = zs[k]
        t = (zk - z_start) / (h_max - z_start) if h_max > z_start else 0.0
        theta = 2 * math.pi * k / spt
        env = {"theta": theta, "h": zk}
        r = _eval_expr(spec.get("r", 16), zk / pitch, t, env)
        ex = _eval_expr(spec.get("exp", 2), zk / pitch, t, env)
        rot = _eval_expr(spec.get("rot", 0), zk / pitch, t, env)
        cx = _eval_expr(spec.get("cx", 0), zk / pitch, t, env)
        cy = _eval_expr(spec.get("cy", 0), zk / pitch, t, env)
        x, y = superellipse_point(r, r, ex, rot, theta)
        if base and k < spt:
            # リング外周 (+lw) から壁の中心線へ最初の1周で寄せる
            rr = math.hypot(x, y)
            if rr > 1e-9:
                d = s.line_width * (1.0 - k / spt)
                f = (rr + d) / rr
                x, y = f * x, f * y
        tower.append((cx + x, cy + y, zk))
    pts.extend(tower)
    for k in range(total + 1):
        if k + spt < len(zs):
            thick = zs[k + spt] - zs[k]
        elif k - spt >= 0:
            thick = zs[k] - zs[k - spt]
        else:
            thick = p
        if not base and k < spt:
            # 平らな最初の1周は通常の初層として引く
            thick = s.layer_height
        th.append(max(thick, 0.02))
    # オーバーハングチェック: 1周下の同じ角度の点との横ずれ
    # (土台リング同士の比較は除き、タワー部だけで見る)。
    # 線幅以内なら「触れる」が、実印刷では横ずれ 0.377mm (線幅の90%)
    # でも斜面で層間剥離した (2026-11-26 竹節チューブ)。保守基準は
    # 線幅の半分 (重なり 50%、slope ≲ 1 = 45° の古典則と一致)。
    max_shift = 0.0
    for j in range(2 * spt, len(tower)):  # 最初の1周は土台ブレンド分を除く
        max_shift = max(max_shift, math.hypot(tower[j][0] - tower[j - spt][0],
                                              tower[j][1] - tower[j - spt][1]))
    if max_shift > 0.5 * s.line_width:
        print(f"warning: 1周あたりの最大横ずれ {max_shift:.2f}mm が保守基準 "
              f"(線幅の半分 {0.5 * s.line_width:.2f}mm) を超えています。"
              f"斜面で層間剥離する恐れがあります")
    return pts, th, meta


def make_preview(points, out: Path, bed: float = 180.0):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    xs = [p[0] for p in points]; ys = [p[1] for p in points]; zs = [p[2] for p in points]
    fig = plt.figure(figsize=(11, 5))
    ax1 = fig.add_subplot(1, 2, 1)
    ax2 = fig.add_subplot(1, 2, 2, projection="3d")
    zmax = max(zs)
    for i in range(len(points) - 1):
        c = plt.cm.viridis(zs[i] / zmax if zmax else 0)
        ax1.plot(xs[i:i + 2], ys[i:i + 2], color=c, lw=0.7)
        ax2.plot(xs[i:i + 2], ys[i:i + 2], zs[i:i + 2], color=c, lw=0.7)
    ax1.set_aspect("equal"); ax1.set_xlim(0, bed); ax1.set_ylim(0, bed)
    ax1.set_title("top view (colour = Z)"); ax1.set_xlabel("X mm"); ax1.set_ylabel("Y mm")
    ax2.set_title("3D one-stroke path"); ax2.set_xlabel("X"); ax2.set_ylabel("Y"); ax2.set_zlabel("Z")
    fig.tight_layout(); fig.savefig(out, dpi=150)


def main(argv=None):
    ap = argparse.ArgumentParser(description="一筆書き (連続3Dパス) → G-code")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--demo", action="store_true")
    src.add_argument("--input", type=Path, help="パス JSON {points: [[x,y,z],...]}")
    src.add_argument("--param", type=Path,
                     help="parametric 定義 JSON (x=f(z),y=g(z) の strand 形式、"
                          "または r/exp/rot を z の式で与える tube 形式)")
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--export-path", type=Path)
    ap.add_argument("--preview", type=Path)
    ap.add_argument("--turns", type=int, default=30, help="デモの周数")
    ap.add_argument("--steps-per-turn", type=int, default=120)
    ap.add_argument("--pitch", type=float, default=None, help="1周あたりのZ上昇量 mm (既定: テンプレートの層高、なければ0.2)")
    ap.add_argument("--no-base", action="store_true", help="土台リングを付けない")
    ap.add_argument("--morph-demo", action="store_true",
                    help="デモ形状を □→◯→□ モーフィングにする (ねじれ・縮小なし)")
    ap.add_argument("--texture", choices=["none", "ribs", "rings", "knurl"],
                    default="none",
                    help="流量変調テクスチャ (ribs=縦リブ, rings=横リング, knurl=ダイヤ目)")
    ap.add_argument("--texture-amp", type=float, default=0.18,
                    help="流量変調の振幅 (既定 0.18 = ±18%%)")
    ap.add_argument("--texture-count", type=int, default=24,
                    help="縦リブの本数 (1周あたり)")
    ap.add_argument("--texture-wave", type=float, default=2.0,
                    help="横リング/ダイヤ目の波長 mm")
    ap.add_argument("--fade-mm", type=float, default=10.0,
                    help="終端フェードアウトの長さ mm (0で無効、既定10)")
    ap.add_argument("--speed-factor", type=float, default=1.0,
                    help="基本速度への倍率 (全体一律、実験用)")
    ap.add_argument("--speed-slope", type=float, default=None, metavar="MIN",
                    help="斜面適応減速: 横ずれが保守基準 (線幅の半分) に"
                         "達する区間で速度倍率を MIN まで下げる (例 0.5)")
    ap.add_argument("--flow-factor", type=float, default=1.0,
                    help="流量 (フロー比) への倍率 (全体一律、実験用)")
    ap.add_argument("--ramp-turns", type=float, default=3.0,
                    help="ピッチランプの周数 (0 でランプなし)")
    ap.add_argument("--absolute", action="store_true")
    tpl = ap.add_mutually_exclusive_group()
    tpl.add_argument("--template", type=Path, help="ダミー .gcode (開始/終了コードと設定を流用)")
    tpl.add_argument("--wrap", type=Path, help="ダミー .gcode.3mf (plate_1.gcode を差し替え)")
    ap.add_argument("--filament-index", type=int, default=0)
    ap.add_argument("--no-config", action="store_true", help="CONFIG_BLOCK を読まない")
    args = ap.parse_args(argv)

    s = Settings()
    dummy_text = None
    notes: list[str] = []
    if args.template or args.wrap:
        if args.wrap:
            dummy_text, _ = base.read_plate_gcode(args.wrap)
        else:
            dummy_text = args.template.read_text(encoding="utf-8", errors="replace")
        # テンプレート流用時は Bambu 純正スタイルで本体を書く
        s.native_style = True
        m_oid = base.re.search(r"^; OBJECT_ID: (\d+)", dummy_text, base.re.M)
        if m_oid:
            s.object_id = int(m_oid.group(1))
        if not args.no_config:
            cfg = base.parse_config_block(dummy_text)
            notes = base.apply_config(s, cfg, filament_index=args.filament_index)
            # ピッチ未指定ならテンプレートの層高に合わせる
            # (明示指定があれば層高と独立に使う: 例 0.1で横ずれ半減)
            if args.pitch is None:
                args.pitch = s.layer_height
    if args.pitch is None:
        args.pitch = 0.2
    if args.flow_factor != 1.0:
        s.flow_ratio *= args.flow_factor
        print(f"flow factor: {args.flow_factor:.2f} "
              f"(flow ratio {s.flow_ratio:.3f})")
    thicknesses = None
    flows = None
    meta = {}
    if args.demo:
        raw, thicknesses, meta, flows = demo_path(
            args.turns, args.steps_per_turn, args.pitch, s,
            base=not args.no_base, ramp_turns=args.ramp_turns,
            morph=args.morph_demo, texture=args.texture,
            texture_amp=args.texture_amp, texture_count=args.texture_count,
            texture_wave=args.texture_wave)
    elif args.param:
        raw, thicknesses, meta = load_param(args.param, s, args.pitch,
                                            base=not args.no_base)
    else:
        data = json.loads(args.input.read_text(encoding="utf-8"))
        raw = [tuple(map(float, p)) for p in data["points"]]

    if args.absolute:
        points = raw
    else:
        points = [(x + s.center_x, y + s.center_y, z) for x, y, z in raw]

    if args.export_path:
        args.export_path.write_text(json.dumps(
            {"points": [[round(float(x), 4), round(float(y), 4), round(float(z), 4)]
                        for x, y, z in raw]}, ensure_ascii=False, indent=1),
            encoding="utf-8")

    speeds = build_speed_factors(points, args.pitch, s,
                                 args.speed_factor, args.speed_slope)
    if speeds:
        print(f"speed factor: {min(speeds):.2f}..{max(speeds):.2f}")
    body, stats = build_onestroke_body(points, s, args.pitch,
                                       thicknesses=thicknesses,
                                       fade_mm=args.fade_mm,
                                       flows=flows, speeds=speeds)
    if (s.max_volumetric_speed
            and stats["max_volumetric_mm3s"] > s.max_volumetric_speed * 1.05):
        print(f"warning: 最大体積流量 {stats['max_volumetric_mm3s']:.1f}mm3/s が"
              f"キャップ {s.max_volumetric_speed:.1f}mm3/s を超えています"
              f" (押し出し不足の実験域)")
    if args.wrap:
        layer_count = max(1, int(stats["z_max"] / s.layer_height))
        info = base.wrap_3mf(args.wrap, body, args.output, dummy=dummy_text,
                             layer_count=layer_count,
                             filament_mm=stats["filament_mm"],
                             spiral_mode_patch=True)
        print(f"wrap: md5={info['md5']} gcode_bytes={info['bytes']}")
    elif args.template:
        head, tail = base.split_template(dummy_text)
        head = base.re.sub(r"^; spiral_mode = 0$", "; spiral_mode = 1",
                           head, count=1, flags=base.re.M)
        args.output.write_text(base.assemble(head, body, tail),
                               encoding="utf-8")
    else:
        args.output.write_text(base.standalone_header(s) + body
                               + base.standalone_footer(s), encoding="utf-8")
    if notes:
        print("config applied:")
        for n in notes:
            print(f"  {n}")
    if args.preview:
        make_preview(points, args.preview)

    if meta.get("base_segments"):
        contact = meta["base_length_mm"] * s.line_width
        print(f"base: {meta['base_segments']} segments, "
              f"path={meta['base_length_mm']:.0f}mm, "
              f"contact area ~{contact:.0f}mm2 (line-only was ~43mm2)")
    print(f"segments={stats['segments']} path={stats['path_mm']:.1f}mm "
          f"Z {stats['z_min']:.2f}..{stats['z_max']:.2f}mm "
          f"filament={stats['filament_mm']:.1f}mm ({stats['filament_g']:.2f}g)")
    print(f"output: {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
