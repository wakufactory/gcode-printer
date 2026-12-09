#!/usr/bin/env python3
"""
contour_to_gcode.py — 輪郭スライスデータから直接 G-code を生成する試作

ポリゴン (STL/3MF) をスライサーで切るのではなく、
「XYの輪郭ポリゴンが Z 方向に積み重なったデータ」を入力にして、
ノズルの中心軌跡 (オフセット済み輪郭) と押し出し量 E を計算し、
そのまま G-code を書き出す。

入力形式 (JSON):
    {
      "layers": [
        {"points": [[x, y], [x, y], ...]},          // 1層分の外周輪郭 (mm, モデル座標)
        {"points": [...], "holes": [[[x,y],...]]}   // 穴つきも可
      ]
    }
  z は層番号 × layer_height で決まる ("z" キーを付けた層だけはその値を使う)。
  座標は既定ではモデル原点がプレート中心に来るよう平行移動する (--absolute で無効化)。

使い方の例:
    # 組み込みデモ形状 (四角→円にモーフィングしながら 60° ねじれる単壁チューブ)
    python3 contour_to_gcode.py --demo --output twister.gcode \
        --export-contours twister_contours.json

    # 自分の輪郭 JSON から
    python3 contour_to_gcode.py --input my_layers.json --output my.gcode

    # Bambu Studio でスライスしたダミー .gcode の開始/終了コードを流用する
    python3 contour_to_gcode.py --input my_layers.json --template dummy.gcode \
        --output my.gcode

    # ダミーの .gcode.3mf に包んでリモート送信できる形にする
    # (開始/終了コードもダミーの plate_1.gcode から流用し、MD5 を再計算する)
    python3 contour_to_gcode.py --input my_layers.json \
        --wrap dummy.gcode.3mf --output my.gcode.3mf

ダミー (--template / --wrap) を渡すと、その CONFIG_BLOCK を読んで
フィラメント設定を自動反映する: ノズル温度 (初層/他層)、ベッド温度
(curr_bed_type に対応するプレート種別キー、初層/他層)、フィラメント径・
密度・フロー比・最大体積流量 (速度キャップ)、リトラクション、ファン
(最初の X 層オフ → fan_max_speed)。本体には層ごとの切替コマンド
(2層目の M104/M140、ファンの M106) が入る。優先順位は
CLI 明示指定 > CONFIG > 組み込み既定値。--no-config で無効化、
--filament-index で AMS スロット列の選択ができる。

依存: shapely (pip install shapely)
対象の目安: Bambu Lab A1 mini / 0.4mm ノズル / PLA (値は引数で変更可)

注意: スタンドアロン出力の開始コードは最小構成 (加熱・ホーミング・
プライムラインのみ) で、Bambu 純正の開始シーケンス (ベッドレベリング、
フローキャリブレーション等) は含まない。実機で回す本命は
--template / --wrap でダミーから開始/終了コードを流用する経路。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path

from shapely.geometry import LineString, Polygon
from shapely.ops import unary_union


# ---------------------------------------------------------------- 設定
@dataclass
class Settings:
    layer_height: float = 0.2
    first_layer_height: float = 0.2
    line_width: float = 0.42
    filament_diameter: float = 1.75
    filament_density: float = 1.24  # g/cm^3 (PLA)
    flow_ratio: float = 1.0
    nozzle_temp: int = 220  # 初層ノズル温度 (PLA)
    nozzle_temp_other: int | None = None  # 2層目以降。None なら初層と同じ
    bed_temp: int = 65  # 初層ベッド温度 (PLA / テクスチャードPEI)
    bed_temp_other: int | None = None  # 2層目以降。None なら初層と同じ
    fan_off_layers: int = 0  # ファンを切る初めの層数 (close_fan_the_first_x_layers)
    fan_percent: float | None = None  # それ以降のファン %。None なら層ごとの指示なし
    max_volumetric_speed: float | None = None  # mm^3/s 上限 (速度を自動で絞る)
    first_layer_speed: float = 20.0  # mm/s
    print_speed: float = 35.0  # mm/s
    travel_speed: float = 150.0  # mm/s
    center_x: float = 90.0  # A1 mini: 180x180 の中心
    center_y: float = 90.0
    bed_size: float = 180.0
    retract_len: float = 0.8
    retract_speed: float = 30.0  # mm/s
    z_hop: float = 0.4
    # Bambu 純正スタイル (テンプレート使用時に有効化): 相対E・G1移動・
    # FEATURE/LINE_WIDTH/OBJECT_ID タグ。これがないと Bambu Studio の
    # プレビューが全層を1層に潰して表示する (実機 twist1 テンプレートで検証)
    native_style: bool = False
    object_id: int | None = None  # テンプレートの '; OBJECT_ID:' から取得

    def speed_for(self, base: float, thickness: float) -> float:
        """最大体積流量を超えないよう速度を絞る。"""
        if self.max_volumetric_speed:
            cap = self.max_volumetric_speed / (self.line_width * thickness)
            return min(base, cap)
        return base

    @property
    def filament_area(self) -> float:
        return math.pi * (self.filament_diameter / 2) ** 2

    def e_for_length(self, length: float, thickness: float) -> float:
        """移動距離 length (mm) に対する押し出し量 E (mm)。"""
        volume = length * self.line_width * thickness
        return volume / self.filament_area * self.flow_ratio


# ---------------------------------------------------------------- 輪郭の用意
def superellipse_points(a: float, b: float, exponent: float,
                        rot_deg: float, n: int = 96):
    """スーパー楕円の点列。exponent=2 で楕円、大きいほど四角に近づく。"""
    p = 2.0 / exponent
    rot = math.radians(rot_deg)
    pts = []
    for i in range(n):
        t = 2 * math.pi * i / n
        c, s = math.cos(t), math.sin(t)
        x = a * math.copysign(abs(c) ** p, c)
        y = b * math.copysign(abs(s) ** p, s)
        pts.append((x * math.cos(rot) - y * math.sin(rot),
                    x * math.sin(rot) + y * math.cos(rot)))
    return pts


def demo_layers(num_layers: int):
    """デモ形状: 四角→円にモーフィングしながら 60° ねじれる輪郭スタック。"""
    layers = []
    for i in range(num_layers):
        t = i / max(1, num_layers - 1)
        exponent = 5.0 + (2.2 - 5.0) * t       # 四角寄り → 円
        scale = 1.0 + (0.85 - 1.0) * t          # 少し細くなる
        rot = 60.0 * t                          # 60° ねじれ
        pts = superellipse_points(16 * scale, 16 * scale, exponent, rot)
        layers.append({"points": pts})
    return layers


def load_layers(path: Path):
    data = json.loads(path.read_text(encoding="utf-8"))
    layers = data["layers"] if isinstance(data, dict) else data
    if not layers:
        raise ValueError("layers が空です")
    return layers


# ---------------------------------------------------------------- 軌跡計算
def rotate_to_seam(coords, cx: float, cy: float, seam: str = "back"):
    """シーム (継ぎ目) が毎層そろうよう、開始点を寄せる。

    seam="back": 重心から -Y 方向の点 (従来の既定)。
    seam="corner": ループのバウンディングボックスの左下の角に最も近い点。
    """
    if seam == "corner":
        target = (min(p[0] for p in coords), min(p[1] for p in coords))
    else:
        target = (cx, cy - 1e6)
    idx = min(range(len(coords)),
              key=lambda i: (coords[i][0] - target[0]) ** 2
              + (coords[i][1] - target[1]) ** 2)
    return coords[idx:] + coords[:idx]


def offset_loops(poly: Polygon, s: Settings, walls: int):
    """壁の中心軌跡ループ (外側→内側の順) を返す。各要素は [(x,y), ...]。"""
    loops = []
    for w in range(walls):
        inset = s.line_width / 2 + w * s.line_width
        off = poly.buffer(-inset, join_style=1)  # 1 = round
        if off.is_empty:
            break
        geoms = [off] if off.geom_type == "Polygon" else list(off.geoms)
        for g in geoms:
            if g.geom_type != "Polygon":
                continue
            loops.append(list(g.exterior.coords)[:-1])
            for interior in g.interiors:  # 穴の壁
                loops.append(list(interior.coords)[:-1])
    return loops


def _outer_filled(poly):
    """穴を埋めた外形だけのジオメトリ (土台格子用)。

    複数ポリゴン (MultiPolygon) の場合は各ポリゴンの外形を
    union する。
    """
    if poly.geom_type == "Polygon":
        return Polygon(list(poly.exterior.coords))
    return unary_union([Polygon(list(g.exterior.coords))
                        for g in poly.geoms if g.geom_type == "Polygon"])


def hatch_lines(poly: Polygon, s: Settings, walls: int, angle_deg: float,
                spacing: float | None = None):
    """内側をハッチングで埋める線分列 (ソリッドインフィル用)。

    spacing を省略すると線幅×0.98 (ベタ)。広い間隔を指定すると
    格子状の粗いハッチになる (土台格子用)。
    """
    inner = poly.buffer(-s.line_width * walls, join_style=1)
    if inner.is_empty:
        return []
    ang = math.radians(angle_deg)
    dx, dy = math.cos(ang), math.sin(ang)   # 線の方向
    nx, ny = -dy, dx                        # 線を並べる方向
    minx, miny, maxx, maxy = inner.bounds
    cx, cy = (minx + maxx) / 2, (miny + maxy) / 2
    diag = math.hypot(maxx - minx, maxy - miny)
    if spacing is None:
        spacing = s.line_width * 0.98
    segments = []
    off = -diag / 2
    while off <= diag / 2:
        px, py = cx + nx * off, cy + ny * off
        line = LineString([(px - dx * diag, py - dy * diag),
                           (px + dx * diag, py + dy * diag)])
        inter = line.intersection(inner)
        if not inter.is_empty:
            # ハッチ線が内側ポリゴンの角にちょうど接すると交差が
            # Point になり .geoms を持たない。LineString 以外は捨てる
            geoms = ([inter] if inter.geom_type == "LineString"
                     else list(getattr(inter, "geoms", [])))
            for g in geoms:
                if g.geom_type == "LineString" and g.length > 0.1:
                    segments.append(list(g.coords))
        off += spacing
    return segments


# ---------------------------------------------------------------- G-code 生成
class GcodeBuilder:
    def __init__(self, s: Settings):
        self.s = s
        self.lines: list[str] = []
        self.e = 0.0
        self.e_emitted = 0.0  # 相対Eモードで最後に出力した時点の累積E
        self.total_extrude_len = 0.0  # mm (軌跡の長さ合計)
        self.cur = None  # 現在位置 (x, y)
        self.prev = None  # 直前の位置 (終了ワイプの方向決め用)

    def add(self, line: str = ""):
        self.lines.append(line)

    def _e_str(self) -> str:
        """現在の累積Eを、絶対/相対モードに応じた出力文字列にする。"""
        if self.s.native_style:
            delta = self.e - self.e_emitted
            self.e_emitted = self.e
            return f"E{delta:.5f}"
        return f"E{self.e:.5f}"

    def travel(self, x: float, y: float, z: float | None = None):
        cmd = f"{'G1' if self.s.native_style else 'G0'} X{x:.3f} Y{y:.3f}"
        if z is not None:
            cmd += f" Z{z:.3f}"
        cmd += f" F{self.s.travel_speed * 60:.0f}"
        self.add(cmd)
        self.prev = self.cur
        self.cur = (x, y)

    def extrude_to(self, x: float, y: float, thickness: float, speed: float):
        if self.cur is None:
            raise RuntimeError("travel の前に extrude はできません")
        dist = math.hypot(x - self.cur[0], y - self.cur[1])
        if dist < 1e-9:
            return
        self.e += self.s.e_for_length(dist, thickness)
        self.total_extrude_len += dist
        self.add(f"G1 X{x:.3f} Y{y:.3f} {self._e_str()} F{speed * 60:.0f}")
        self.prev = self.cur
        self.cur = (x, y)

    def retract(self):
        self.e -= self.s.retract_len
        self.add(f"G1 {self._e_str()} F{self.s.retract_speed * 60:.0f} ; retract")

    def unretract(self):
        self.e += self.s.retract_len
        self.add(f"G1 {self._e_str()} F{self.s.retract_speed * 60:.0f} ; unretract")

    def finish(self, z: float):
        """終了シーケンス (spiral 本体と同じ方式)。

        最後の進行方向へワイプしながらリトラクトし、残りを
        その場でリトラクトしてから、半径1mmの円を描きながら
        +2mm 上昇するらせんホップで糸をねじ切る。その場
        リトラクトだけだと、終了コードの遅い上昇の間に溶けた
        フィラメントが垂れて排出されて見える。
        """
        s = self.s
        wipe_total = min(0.6, s.retract_len)
        wiped = False
        a0 = 0.0
        if self.cur is not None and self.prev is not None:
            dx = self.cur[0] - self.prev[0]
            dy = self.cur[1] - self.prev[1]
            dl = math.hypot(dx, dy)
            if dl > 1e-6:
                a0 = math.atan2(dy, dx)
                ux, uy = dx / dl, dy / dl
                x, y = self.cur
                for _ in range(3):
                    x += ux * 1.2
                    y += uy * 1.2
                    self.e -= wipe_total / 3
                    self.add(f"G1 X{x:.3f} Y{y:.3f} {self._e_str()} "
                             f"F{s.print_speed * 60:.0f} ; wipe (end)")
                self.prev = self.cur
                self.cur = (x, y)
                wiped = True
        rest = s.retract_len - (wipe_total if wiped else 0.0)
        if rest > 1e-9:
            self.e -= rest
            self.add(f"G1 {self._e_str()} "
                     f"F{s.retract_speed * 60:.0f} ; retract (end)")
        if self.cur is not None:
            cxh = self.cur[0] - math.cos(a0)
            cyh = self.cur[1] - math.sin(a0)
            for k in range(1, 9):
                a = a0 + k * math.pi / 4
                self.add(f"G1 X{cxh + math.cos(a):.3f} "
                         f"Y{cyh + math.sin(a):.3f} "
                         f"Z{z + 2.0 * k / 8:.3f} F3000 ; spiral lift (end)")
            self.prev = self.cur
            self.cur = (cxh + math.cos(a0), cyh + math.sin(a0))


# リトラクトするかは「線幅の何倍のトラベルか」で決める。
# 同心ループ間 (線幅1つ分) や合流層のループ間 (線幅未満) は
# 対象外にし、部品を横切るような移動だけを切る。線幅は
# テンプレートの CONFIG 由来なので、ノズルが変われば
# (例: 0.2mm ノズル → 線幅 0.22) 閾値も自動で追随する
RETRACT_MIN_TRAVEL_LW = 2.4


def _point_along_loop(loop, dist: float):
    """閉ループの開始点から、ループ方向へ dist だけ進んだ点。"""
    remaining = dist
    for k in range(len(loop)):
        x0, y0 = loop[k]
        x1, y1 = loop[(k + 1) % len(loop)]
        seg = math.hypot(x1 - x0, y1 - y0)
        if seg < 1e-12:
            continue
        if remaining <= seg:
            t = remaining / seg
            return (x0 + (x1 - x0) * t, y0 + (y1 - y0) * t)
        remaining -= seg
    return loop[0]


def build_body(layers, s: Settings, walls: int, infill: str,
               seam: str = "back", brim_mm: float = 0.0,
               base_grid_mm: float = 0.0,
               finish: bool = True) -> tuple[str, dict]:
    """輪郭スタック → 層ごとの G-code 本体 (開始/終了コードなし)。

    finish=False は spiral の土台として前に付ける場合で、終了
    シーケンス (ワイプ+らせんホップ) を付けず従来どおり
    リトラクトだけで終える (本体が後ろに続くため)。
    """
    b = GcodeBuilder(s)
    b.add("; === BODY generated by contour_to_gcode.py ===")
    b.add("G90 ; absolute XYZ")
    if s.native_style:
        b.add("M83 ; relative E (Bambu native style)")
    else:
        b.add("M82 ; absolute E")
    b.add("G92 E0")
    stats = {"layers": 0, "loops": 0}
    prev_z = 0.0
    prev_fan: float | None = None
    prev_starts: list[tuple[float, float]] = []
    retract_min_travel = RETRACT_MIN_TRAVEL_LW * s.line_width
    for i, layer in enumerate(layers):
        if "z" in layer:
            z = float(layer["z"])
            thickness = z - prev_z if i > 0 else s.first_layer_height
        else:
            z = s.first_layer_height + i * s.layer_height
            thickness = s.first_layer_height if i == 0 else s.layer_height
        prev_z = z
        base_speed = s.first_layer_speed if i == 0 else s.print_speed
        speed = s.speed_for(base_speed, thickness)

        if "shapes" in layer:
            # 複合層 (parts 由来): 複数の図形を union して1層にする。
            # 離れた図形同士なら MultiPolygon のまま扱う
            geoms = [Polygon(sh["points"], holes=sh.get("holes"))
                     for sh in layer["shapes"]]
            poly = unary_union(geoms) if geoms else Polygon()
        else:
            poly = Polygon(layer["points"],
                           holes=layer.get("holes"))
        if not poly.is_valid:
            poly = unary_union(poly)
        if s_center_needed(layer):
            poly = _translate(poly, s.center_x, s.center_y)

        b.add("")
        # Bambu Studio のプレビューはこのマーカー群で層を数える
        # (実物テンプレートの層ブロックと同じ形式にする)
        b.add("; CHANGE_LAYER")
        b.add(f"; Z_HEIGHT: {_fmt_num(z)}")
        b.add(f"; LAYER_HEIGHT: {_fmt_num(thickness)}")
        b.add(f"; layer num/total_layer_count: {i + 1}/{len(layers)}")
        b.add("; update layer progress")
        b.add(f"M73 L{i + 1}")
        b.add(f"M991 S0 P{i} ;notify layer change")
        if s.native_style:
            # 純正スタイルのタグ (プレビューの層・役割認識に必要)
            if s.object_id is not None:
                b.add(f"; OBJECT_ID: {s.object_id}")
            b.add("; FEATURE: Outer wall")
            b.add(f"; LINE_WIDTH: {_fmt_num(s.line_width)}")

        # --- CONFIG_BLOCK 由来の環境切替 (温度・ベッド・ファン) ---
        if i == 1:
            if s.nozzle_temp_other is not None and s.nozzle_temp_other != s.nozzle_temp:
                b.add(f"M104 S{s.nozzle_temp_other} ; nozzle temp (other layers, from config)")
            if s.bed_temp_other is not None and s.bed_temp_other != s.bed_temp:
                b.add(f"M140 S{s.bed_temp_other} ; bed temp (other layers, from config)")
        if s.fan_percent is not None:
            fan = 0.0 if i < s.fan_off_layers else s.fan_percent
            if fan != prev_fan:
                b.add(f"M106 S{round(255 * fan / 100):d} ; fan {fan:g}% (from config)")
                prev_fan = fan

        hop_cmd = "G1" if s.native_style else "G0"

        if poly.is_empty:
            # 図形のない層 (parts の高さの隙間など)。層マーカーと
            # 環境切替だけ出して、押し出しはしない
            prev_starts = []
            continue

        def draw_segments(segments) -> None:
            """ハッチ系の線分列を描く (土台格子とインフィルで共用)。"""
            for seg in segments:
                (x0, y0), (x1, y1) = seg[0], seg[-1]
                # 現在位置に近い端から描く (往復順序)。1本ごとの
                # トラベルが間隔分だけになり、リトラクトも不要になる
                if b.cur is not None and (
                        math.hypot(x1 - b.cur[0], y1 - b.cur[1])
                        < math.hypot(x0 - b.cur[0], y0 - b.cur[1])):
                    (x0, y0), (x1, y1) = (x1, y1), (x0, y0)
                long_travel = (i > 0 and b.cur is not None
                               and math.hypot(x0 - b.cur[0], y0 - b.cur[1])
                               > retract_min_travel)
                if long_travel:
                    b.retract()
                b.add(f"{hop_cmd} Z{z + s.z_hop:.3f} F{s.travel_speed * 60:.0f}")
                b.travel(x0, y0, z)
                if long_travel:
                    b.unretract()
                b.extrude_to(x1, y1, thickness, speed)

        # 土台格子: 初めの2層だけ、外側の形状いっぱいに格子を引く。
        # 穴のある層でも穴をまたいで引くので、筒やコップの底に
        # 格子の蓋が付く。インフィル扱いではなく土台への付加。
        # 壁ループより先に引く (格子と壁の交差部は壁が上に乗る)
        if i < 2 and base_grid_mm > 0:
            if s.native_style:
                b.add("; FEATURE: Internal solid infill")
                b.add(f"; LINE_WIDTH: {_fmt_num(s.line_width)}")
            # 外形は移動済みの poly から取る (層データは原点中心で、
            # ベッド中心への移動は poly 側でだけ行われている)
            outer_poly = _outer_filled(poly)
            for angle in (45.0, -45.0):
                draw_segments(hatch_lines(outer_poly, s, 1, angle,
                                          base_grid_mm))
        # ブリム: 初層だけ、本体の外側に同心ループを広げて定着を
        # 稼ぐ。面で固まる底 (円盤底など) は収縮応力で縁から
        # 剥がれやすいので、その対策。外側のループから描き、
        # 最後のループが壁に接して終わる
        if i == 0 and brim_mm > 0:
            n_brim = max(1, round(brim_mm / s.line_width))
            for k in range(n_brim - 1, -1, -1):
                ring_poly = poly.buffer(
                    s.line_width / 2 + k * s.line_width, join_style=1)
                if ring_poly.is_empty:
                    continue
                geoms = ([ring_poly] if ring_poly.geom_type == "Polygon"
                         else list(ring_poly.geoms))
                for g in geoms:
                    if g.geom_type != "Polygon":
                        continue
                    ring = list(g.exterior.coords)[:-1]
                    rcx = sum(p[0] for p in ring) / len(ring)
                    rcy = sum(p[1] for p in ring) / len(ring)
                    ring = rotate_to_seam(ring, rcx, rcy, seam)
                    sx, sy = ring[0]
                    if b.cur is not None:
                        b.add(f"{hop_cmd} Z{z + s.z_hop:.3f} "
                              f"F{s.travel_speed * 60:.0f}")
                    b.travel(sx, sy, z)
                    for (x, y) in ring[1:] + [ring[0]]:
                        b.extrude_to(x, y, thickness, speed)
                    stats["loops"] += 1
        loops = offset_loops(poly, s, walls)
        stats["layers"] += 1
        stats["loops"] += len(loops)
        cur_starts: list[tuple[float, float]] = []
        for loop in loops:
            cx = sum(p[0] for p in loop) / len(loop)
            cy = sum(p[1] for p in loop) / len(loop)
            loop = rotate_to_seam(loop, cx, cy, seam)
            sx, sy = loop[0]
            # 前層の対応ループの開始点との距離 = シーム位置での
            # 壁の横ずれ量。斜面ではこの分だけ下のビードとの
            # 接触が減り、描き始めの痩せた区間が顔を出すので、
            # シーム重ねを横ずれの分だけ伸ばして埋める
            j = len(cur_starts)
            if j < len(prev_starts):
                shift = math.hypot(sx - prev_starts[j][0],
                                   sy - prev_starts[j][1])
            elif prev_starts:
                shift = min(math.hypot(sx - px, sy - py)
                            for px, py in prev_starts)
            else:
                shift = 0.0
            cur_starts.append((sx, sy))
            if b.cur is not None:
                # 長いトラベルはリトラクトで切る。無リトラクトだと
                # 糸引きがそのまま橋になり、外壁と内壁がシーム位置で
                # つながって見える (プレビューは押し出ししか描かない
                # ので差が分からない)。近い移動 (同心ループ間や合流層)
                # は従来どおり連続させる。初層だけは例外: 定着優先で
                # リトラクトしない (再開直後の痩せが内壁の初層を
                # 切って剥がれの起点になる。初層の糸引きは底面に
                # 残るだけで害が少ない)
                long_travel = (i > 0
                               and math.hypot(sx - b.cur[0], sy - b.cur[1])
                               > retract_min_travel)
                if long_travel:
                    b.retract()
                b.add(f"{hop_cmd} Z{z + s.z_hop:.3f} F{ s.travel_speed * 60:.0f}")
                b.travel(sx, sy, z)
                if long_travel:
                    b.unretract()
            else:
                b.travel(sx, sy, z)
            for (x, y) in loop[1:] + [loop[0]]:
                b.extrude_to(x, y, thickness, speed)
            # シーム重ね: 開始点を少し通り過ぎる。リトラクトで
            # 痩せる終端と、再開直後の立ち上がりの両方がシームに
            # 集まるので、重ねて埋めないと一周のつなぎ目が切れて
            # 見える。重ね量は線幅の 0.75 倍を基本に、斜面では
            # 横ずれ (shift) の分だけ伸ばす (上限は線幅の 2.5 倍)。
            # 穴側リングは開始点付近に微小な区間が連なることが
            # あるので、最初の区間長ではなくループ方向へ指定距離
            # 進んだ点まで引く (弦で近似してもずれはミクロン単位)
            if len(loop) > 1:
                overlap = min(s.line_width * 0.75 + shift,
                              s.line_width * 2.5)
                b.extrude_to(*_point_along_loop(loop, overlap),
                             thickness, speed)
        prev_starts = cur_starts

        # infill: "solid" は全層ベタ、"disk" は穴のない層 (円盤層)
        # だけベタ。円盤底 + 上は中空の二重壁、という形のための
        # 選択肢で、底の層だけを面にして内壁の足場にする
        hatch = (infill == "solid"
                 or (infill == "disk" and not layer.get("holes")))
        if hatch:
            if s.native_style:
                b.add("; FEATURE: Internal solid infill")
                b.add(f"; LINE_WIDTH: {_fmt_num(s.line_width)}")
            angle = 45.0 if i % 2 == 0 else -45.0
            draw_segments(hatch_lines(poly, s, walls, angle))

    if finish:
        b.finish(prev_z)
    else:
        b.retract()
    if not s.native_style:
        b.add("M83 ; restore relative E (Bambu convention, for the end gcode)")
    stats["extrude_path_mm"] = b.total_extrude_len
    stats["filament_mm"] = b.e + s.retract_len
    stats["filament_g"] = (stats["filament_mm"] * s.filament_area
                            * s.filament_density / 1000.0)
    return "\n".join(b.lines) + "\n", stats


_center_flag = {"needed": True}


def s_center_needed(_layer) -> bool:
    return _center_flag["needed"]


def _translate(poly: Polygon, dx: float, dy: float) -> Polygon:
    from shapely.affinity import translate
    return translate(poly, xoff=dx, yoff=dy)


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


# curr_bed_type の表示名 → ベッド温度キーの接頭辞
_BED_PREFIX = {
    "Textured PEI Plate": "textured_plate_temp",
    "Cool Plate": "cool_plate_temp",
    "Cool Plate SuperTack": "supertack_plate_temp",
    "SuperTack Plate": "supertack_plate_temp",
    "Engineering Plate": "eng_plate_temp",
    "High Temp Plate": "hot_plate_temp",
    "Smooth PEI Plate": "hot_plate_temp",
}


def apply_config(s: Settings, cfg: dict, filament_index: int = 0) -> list[str]:
    """CONFIG の値を Settings に反映し、反映内容のメモ (文字列) を返す。

    呼び出し側で CLI 指定を後から上書きする前提で、ここでは CONFIG の値を
    無条件にセットする。CLI が優先される項目は main 側で再上書きされる。
    """
    notes: list[str] = []
    idx = filament_index

    name = _cfg_raw(cfg, "filament_settings_id", idx)
    ftype = _cfg_raw(cfg, "filament_type", idx)
    if name or ftype:
        notes.append(f"filament: {name or '?'} ({ftype or '?'})")

    value = cfg_int(cfg, "nozzle_temperature_initial_layer", idx)
    if value is not None:
        s.nozzle_temp = value
        notes.append(f"nozzle initial layer: {value}C")
    value = cfg_int(cfg, "nozzle_temperature", idx)
    if value is not None:
        s.nozzle_temp_other = value
        notes.append(f"nozzle other layers: {value}C")

    bed_type = _cfg_raw(cfg, "curr_bed_type")
    # プレート名は表記ゆれがある (例: "Supertack Plate" vs "SuperTack
    # Plate") ので、大文字小文字を無視して照合する。ここを取り違えると
    # 別プレートの温度行 (hot_plate_temp 等) を拾ってしまう
    prefix = next(
        (v for k, v in _BED_PREFIX.items()
         if k.casefold() == (bed_type or "").casefold()),
        "hot_plate_temp")
    value = cfg_int(cfg, f"{prefix}_initial_layer", idx)
    if value is None:
        value = cfg_int(cfg, "hot_plate_temp_initial_layer", idx)
    if value is not None:
        s.bed_temp = value
        notes.append(f"bed initial layer: {value}C ({bed_type or prefix})")
    value = cfg_int(cfg, prefix, idx)
    if value is None:
        value = cfg_int(cfg, "hot_plate_temp", idx)
    if value is not None:
        s.bed_temp_other = value
        notes.append(f"bed other layers: {value}C")

    value = cfg_float(cfg, "filament_diameter", idx)
    if value:
        s.filament_diameter = value
        notes.append(f"filament diameter: {value}mm")
    value = cfg_float(cfg, "filament_density", idx)
    if value:
        s.filament_density = value
        notes.append(f"filament density: {value} g/cm3")
    value = cfg_float(cfg, "filament_flow_ratio", idx)
    if value:
        s.flow_ratio = value
        notes.append(f"flow ratio: {value}")
    value = cfg_float(cfg, "filament_max_volumetric_speed", idx)
    if value:
        s.max_volumetric_speed = value
        notes.append(f"max volumetric speed: {value} mm3/s (speed cap)")

    value = cfg_float(cfg, "filament_retraction_length", idx)
    if value is None:
        value = cfg_float(cfg, "retraction_length", idx)
    if value is not None:
        s.retract_len = value
        notes.append(f"retraction length: {value}mm")
    value = cfg_float(cfg, "filament_retraction_speed", idx)
    if value is None:
        value = cfg_float(cfg, "retraction_speed", idx)
    if value:
        s.retract_speed = value
        notes.append(f"retraction speed: {value}mm/s")

    value = cfg_int(cfg, "close_fan_the_first_x_layers", idx)
    if value is not None:
        s.fan_off_layers = value
    value = cfg_float(cfg, "fan_max_speed", idx)
    if value is not None:
        s.fan_percent = value
        notes.append(f"fan: off for first {s.fan_off_layers} layer(s), "
                     f"then {value:g}%")

    # 層高と線幅はエンジンの寸法判断 (警告の閾値、ハッチ間隔、
    # ピンチ幅など) の基準になるので、テンプレートから必ず拾う。
    # 以前は contour_to_gcode の main だけが拾っていて、
    # gcode_model / onestroke 経由では既定値 (0.2 / 0.42) の
    # ままだった (2026-12-09 修正)
    value = cfg_float(cfg, "layer_height")
    if value:
        s.layer_height = value
        s.first_layer_height = value
        notes.append(f"layer height: {value}mm")
    value = cfg_float(cfg, "initial_layer_print_height")
    if value:
        s.first_layer_height = value
        notes.append(f"first layer height: {value}mm")
    value = cfg_float(cfg, "line_width") or cfg_float(cfg, "outer_wall_line_width")
    if value:
        s.line_width = value
        notes.append(f"line width: {value}mm")
    return notes


# ---------------------------------------------------------------- 開始/終了コード
def standalone_header(s: Settings) -> str:
    return f"""; === HEADER (standalone, minimal) ===
; contour_to_gcode.py  A1 mini / PLA assumed
; WARNING: minimal start sequence - no Bambu bed-level / flow calibration.
; For real prints prefer --template / --wrap with a Bambu Studio dummy.
M140 S{s.bed_temp}
M104 S{s.nozzle_temp}
M190 S{s.bed_temp} ; wait bed
M109 S{s.nozzle_temp} ; wait nozzle
G90
M82
G28 ; home
G92 E0
; prime line (front edge)
G1 Z{s.first_layer_height:.3f} F600
G1 X20.000 Y2.000 F{s.travel_speed * 60:.0f}
G1 X80.000 Y2.000 E3.000 F1200
G1 X80.000 Y2.600 E3.400 F1200
G92 E0
M106 S255 ; part fan on (PLA)
"""


def standalone_footer(s: Settings) -> str:
    return f"""; === FOOTER (standalone, minimal) ===
M400
M104 S0
M140 S0
M106 S0
G91
G1 Z10 F600 ; lift
G90
G1 X10 Y{s.bed_size - 10:.0f} F{s.travel_speed * 60:.0f} ; present
M84 X Y E ; disable steppers (keep Z)
"""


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


def wrap_3mf(template_path: Path, body: str, out_path: Path,
             dummy: str | None = None, layer_count: int | None = None,
             filament_mm: float | None = None,
             spiral_mode_patch: bool = False) -> dict:
    with zipfile.ZipFile(template_path) as z:
        names = z.namelist()
        plate_name = next((n for n in names
                           if n.lower().endswith("plate_1.gcode")), None)
        if plate_name is None:
            raise ValueError("テンプレート .gcode.3mf に plate_1.gcode がありません")
        if dummy is None:
            dummy = z.read(plate_name).decode("utf-8", errors="replace")
        head, tail = split_template(dummy)
        # ヘッダーの層数・フィラメント長はダミーの値のままだと表示が
        # 実物と食い違うので、分かっている範囲で本体の値に書き換える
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
                elif (spiral_mode_patch
                      and item.filename == "Metadata/project_settings.config"):
                    text = data.decode("utf-8", errors="replace")
                    text = re.sub(r'"spiral_mode":\s*"0"',
                                  '"spiral_mode": "1"', text, count=1)
                    data = text.encode("utf-8")
                zo.writestr(item, data)
            if md5_name not in names:
                zo.writestr(md5_name, md5.encode("ascii"))
    return {"plate": plate_name, "md5": md5, "bytes": len(full.encode("utf-8"))}


# ---------------------------------------------------------------- main
def main(argv=None):
    ap = argparse.ArgumentParser(description="輪郭スタック → G-code 直生成 (試作)")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--demo", action="store_true", help="組み込みデモ形状を使う")
    src.add_argument("--input", type=Path, help="輪郭 JSON ファイル")
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--export-contours", type=Path,
                    help="使用した輪郭スタックを JSON で書き出す")
    ap.add_argument("--layers", type=int, default=30, help="デモ形状の層数")
    ap.add_argument("--layer-height", type=float, default=None,
                    help="既定: CONFIG の layer_height、なければ 0.2")
    ap.add_argument("--line-width", type=float, default=None,
                    help="既定: CONFIG の line_width、なければ 0.42")
    ap.add_argument("--walls", type=int, default=1)
    ap.add_argument("--seam", choices=["back", "corner"], default="back",
                    help="シーム位置 (back: -Y 方向 / corner: 左下の角)")
    ap.add_argument("--infill", choices=["none", "solid", "disk"],
                    default="none",
                    help="disk は穴のない層 (円盤層) だけを埋める")
    ap.add_argument("--brim", type=float, default=0.0,
                    help="ブリム幅 mm (初層のみ、0 でなし)")
    ap.add_argument("--base-grid", type=float, default=0.0,
                    help="土台格子の間隔 mm (初めの2層・外形いっぱい、"
                         "0 でなし)")
    ap.add_argument("--nozzle-temp", type=int, default=None,
                    help="初層ノズル温度。CONFIG より優先")
    ap.add_argument("--bed-temp", type=int, default=None,
                    help="初層ベッド温度。CONFIG より優先")
    ap.add_argument("--filament-index", type=int, default=0,
                    help="CONFIG のフィラメント列の何番目を使うか (AMS スロット順)")
    ap.add_argument("--no-config", action="store_true",
                    help="ダミーの CONFIG_BLOCK を読まない")
    ap.add_argument("--absolute", action="store_true",
                    help="入力座標をプレート絶対座標として扱う (中心寄せしない)")
    ap.add_argument("--template", type=Path,
                    help="開始/終了コードを流用するダミー .gcode")
    ap.add_argument("--wrap", type=Path,
                    help="包み込みに使うダミー .gcode.3mf (--output は .gcode.3mf)")
    args = ap.parse_args(argv)

    # ダミーがあれば先に読み、CONFIG_BLOCK を設定へ反映する。
    # 優先順位: CLI 明示指定 > CONFIG > 組み込み既定値
    dummy_text: str | None = None
    if args.template:
        dummy_text = args.template.read_text(encoding="utf-8", errors="replace")
    elif args.wrap:
        dummy_text, _ = read_plate_gcode(args.wrap)

    s = Settings()
    if dummy_text is not None:
        # テンプレート流用時は Bambu 純正スタイルで本体を書く
        s.native_style = True
        m_oid = re.search(r"^; OBJECT_ID: (\d+)", dummy_text, re.M)
        if m_oid:
            s.object_id = int(m_oid.group(1))
    if dummy_text is not None and not args.no_config:
        cfg = parse_config_block(dummy_text)
        if cfg:
            notes = apply_config(s, cfg, args.filament_index)
            print("config applied from dummy:")
            for note in notes:
                print(f"  - {note}")
        else:
            print("config: no CONFIG_BLOCK found in dummy; built-in defaults used")
    if args.layer_height is not None:
        s.layer_height = s.first_layer_height = args.layer_height
    if args.line_width is not None:
        s.line_width = args.line_width
    if args.nozzle_temp is not None:
        s.nozzle_temp = args.nozzle_temp
    if args.bed_temp is not None:
        s.bed_temp = args.bed_temp
    _center_flag["needed"] = not args.absolute

    layers = demo_layers(args.layers) if args.demo else load_layers(args.input)

    if args.export_contours:
        exportable = [{"points": [[round(float(x), 4), round(float(y), 4)]
                                  for x, y in layer["points"]],
                       **({"holes": layer["holes"]} if "holes" in layer else {})}
                      for layer in layers]
        args.export_contours.write_text(
            json.dumps({"layers": exportable}, ensure_ascii=False, indent=1),
            encoding="utf-8")

    body, stats = build_body(layers, s, args.walls, args.infill, args.seam,
                             brim_mm=args.brim, base_grid_mm=args.base_grid)

    if args.wrap:
        info = wrap_3mf(args.wrap, body, args.output, dummy=dummy_text,
                        layer_count=stats["layers"],
                        filament_mm=stats["filament_mm"])
        print(f"wrapped: {args.output}  plate={info['plate']}  "
              f"gcode_bytes={info['bytes']}  md5={info['md5']}")
    elif args.template:
        head, tail = split_template(dummy_text)
        args.output.write_text(assemble(head, body, tail), encoding="utf-8")
        print(f"template head {len(head.splitlines())} lines / "
              f"tail {len(tail.splitlines())} lines reused from {args.template}")
    else:
        args.output.write_text(standalone_header(s) + body + standalone_footer(s),
                               encoding="utf-8")

    print(f"layers={stats['layers']} loops={stats['loops']} "
          f"extrude_path={stats['extrude_path_mm']:.1f}mm "
          f"filament={stats['filament_mm']:.1f}mm ({stats['filament_g']:.2f}g)")
    print(f"output: {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
