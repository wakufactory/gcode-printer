#!/usr/bin/env python3
"""レース柄 G-code 直生成ツール (汎用版)。

ドット絵テキストを入力にして、スライサーを使わずに G-code を直接作る。

入力パターン (1行 = 1段、最初の行が奥側 = 図案の上):
    000010000          <- 数字を詰めた書き方
    0,0,0,1,0,0        <- カンマ区切り (10色以上はこちら)
    . . # . .          <- 空白区切りも可 ('.' = 0, '#' = 1)
  0 は空き、1..n が色番号。その色のドットだけが模様層に載る。

構成 (下から):
  ベース層  --base grid|solid|none, --base-layers 1..2
    grid : ドット単位の格子 (縦横とも一直線に描く。交点は重なって
           結び目になる)。模様セルはベース層でもベタで埋める
           (フィレ編みの埋めた目と同じで、模様が格子の穴の上に
           浮かない)。ベース層の埋めは壁ループを引かず、格子バーに
           突き当たるハッチだけで塗る (壁を引くと格子と二重の縁になる)
    solid: 全面ベタ (壁1周 + ±45°ハッチ)
    none : ベースなし (模様層だけ)
  ベース層が終わった時点でも一時停止する (次の色がベースと違う場合は
  直後の色変えポーズと同一点なので、そちらに統合される)。
  模様層    --pattern-layers 1..2
    色ごとにドット四角を union して壁+ベタハッチで塗る。
    ハッチは DEM 地形ツールで採用した方式: 線分を現在位置から
    近い順に描き、近くの破片へはホップせず同じ高さで引きずる
    (ドラッグステップ) ので、頭の周りからローカルに、
    なるべく一度に塗り進める。
    層ごとに色の順序を反転するので、次の層は前の層の最後の色から
    始まり、交換は「1層あたり色数-1回」が下限どおりになる。

色変え:
  色が変わる所で M400 U1 (手動交換ポーズ) を入れ、再開後に前面の
  パージパッド (層ごとに積む小さなタワー) で前色を出し切ってから
  本体に戻る。パッドの置き場所は層内の交換順にスロットを割り当て、
  ベース層のうちに土台を印刷しておくので上の層でも宙に浮かない。
  --no-purge でパッドなし (プリンタ側の排出だけで済ませる) にできる。

ドット:
  --dot-size mm がドットのピッチ兼一辺 (既定 3.0)。
  --dot-gap mm を付けるとドット四角がその分小さくなり、隙間が開く。

枠:
  --frame-width mm (既定 0 = なし) で、柄の外側に枠を付ける。
  枠はベース層・模様層の全層に描くので、高さは合計層数ぶん
  (= 作品全体の厚み) になる。模様層ではその層で最初に刷る色で
  描くため、枠のために余分な色変えは入らない。

テンプレート:
  既定は PLA-04-35 (PLA / 0.4mmノズル / 低温プレート35℃ /
  層高0.2 / 線幅0.42)。レースは小さい造形なので PLA は低温
  プレート、という使い分け。開始/終了コードと CONFIG を流用する
  ので、ノズルや層高を変えたいときは --template PLA-02-35 の
  ように名前で差し替える (共有テンプレートフォルダを探す)。

使い方:
  python3 lace_gcode.py --input patterns/flower2.txt --out flower2
  python3 lace_gcode.py --demo --base solid --pattern-layers 2
  python3 lace_gcode.py --pattern "00100/01110/00100" --dot-size 4

出力: <out>.gcode.3mf / <out>.gcode / <out>_preview.png / <out>_report.json
依存: shapely (プレビュー PNG は matplotlib、無ければ省略)。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

# 依存は shapely。システム python3 に無い環境 (Mac 等) では、
# サーバー起動用にリポジトリ直下へ作られる .venv の python で
# 自分自身を実行し直す。start.sh と同じ流儀
try:
    import shapely  # noqa: F401
except ImportError:
    _venv_py = HERE.parent / ".venv" / "bin" / "python"
    # .venv/bin/python は実体がシステム python への symlink なので、
    # resolve() せずパス文字列で比べる
    if (_venv_py.exists()
            and Path(sys.executable).absolute() != _venv_py.absolute()
            and not os.environ.get("LACE_GCODE_REEXEC")):
        os.environ["LACE_GCODE_REEXEC"] = "1"
        os.execv(str(_venv_py), [str(_venv_py), *sys.argv])
    sys.exit("error: shapely がありません。リポジトリ直下で一度 "
             "./start.sh を実行して .venv を作るか、"
             "pip install shapely してください")
# エンジンの場所は置き場所に依存しないよう候補から探す。
# 本体は gcode-printer リポジトリの lace_gcode/ サブフォルダで、
# エンジンは兄弟フォルダ ../engine、テンプレートは ../templates。
# 旧配置 (your_files 直下 / goal 配下 + シンボリックリンク) も残す
_ENGINE_CANDIDATES = [
    HERE.parent / "engine",
    HERE.parent / "gcode_printer_mac" / "engine",
    Path.home() / "workspace/your_files/gcode_printer_mac/engine",
]
ENGINE = next((p for p in _ENGINE_CANDIDATES
               if (p / "contour_to_gcode.py").exists()),
              _ENGINE_CANDIDATES[0])
sys.path.insert(0, str(ENGINE))

import contour_to_gcode as base  # noqa: E402
from contour_to_gcode import (  # noqa: E402
    GcodeBuilder, Settings, _cfg_raw, _fmt_num, _point_along_loop,
    RETRACT_MIN_TRAVEL_LW, assemble_full, apply_config,
    offset_loops, parse_config_block, post_job, read_plate_gcode,
    split_template, wrap_3mf,
)
from shapely.affinity import translate  # noqa: E402
from shapely.geometry import LineString, Polygon, box  # noqa: E402
from shapely.ops import unary_union  # noqa: E402


def safe_hatch(poly, s: Settings, walls: int, angle_deg: float):
    """hatch_lines の安全版。

    エンジン側 hatch_lines は、ハッチ線が内側ポリゴンの角にちょうど
    接すると交差が Point になって落ちる (矩形ドット+45°で踏む)。
    ここでは LineString 以外の交差を捨てる以外は同じ計算にする。
    """
    inner = poly.buffer(-s.line_width * walls, join_style=1)
    if inner.is_empty:
        return []
    ang = math.radians(angle_deg)
    dx, dy = math.cos(ang), math.sin(ang)
    nx, ny = -dy, dx
    minx, miny, maxx, maxy = inner.bounds
    cx, cy = (minx + maxx) / 2, (miny + maxy) / 2
    diag = math.hypot(maxx - minx, maxy - miny)
    spacing = s.line_width * 0.98
    segments = []
    off = -diag / 2
    while off <= diag / 2:
        px, py = cx + nx * off, cy + ny * off
        line = LineString([(px - dx * diag, py - dy * diag),
                           (px + dx * diag, py + dy * diag)])
        inter = line.intersection(inner)
        if not inter.is_empty:
            geoms = ([inter] if inter.geom_type == "LineString"
                     else list(getattr(inter, "geoms", [])))
            for g in geoms:
                if g.geom_type == "LineString" and g.length > 0.1:
                    segments.append(list(g.coords))
        off += spacing
    return segments

# レースは小さい造形なので PLA は低温プレート側を既定にする
DEFAULT_TEMPLATE = ENGINE.parent / "templates" / "PLA-04-35.gcode.3mf"


def resolve_template(p: Path) -> Path:
    """--template の解決。パスが実在すればそのまま、ファイル名だけ
    (例: PLA-04-65 / PLA-04-65.gcode.3mf) なら共有テンプレート
    フォルダを探す。"""
    if p.exists():
        return p
    name = p.name
    if not name.endswith(".gcode.3mf"):
        name += ".gcode.3mf"
    for cand in (ENGINE.parent / "templates" / name,
                 Path.home() / "workspace/your_files/templates" / name,
                 Path.home() / "workspace/user/files" / name):
        if cand.exists():
            return cand
    return p

DEMO_PATTERN = """\
000000000
001111100
011222110
012222210
012222210
011222110
001111100
000111000
000010000
"""

# パージパッドのスロット寸法 (ベッド座標 mm)
PAD_W, PAD_H, PAD_GAP_X, PAD_GAP_Y = 20.0, 7.0, 6.0, 5.0
PAD_MARGIN = 5.0


# ---------------------------------------------------------------- パターン
def _token(tok: str) -> int:
    tok = tok.strip()
    if tok in (".", ""):
        return 0
    if tok == "#":
        return 1
    if tok in ("x", "X", "*"):
        return 1
    v = int(tok)  # ValueError はそのまま上げる
    if v < 0:
        raise ValueError(f"負の色番号: {tok}")
    return v


def parse_pattern(text: str) -> tuple[list[list[int]], list[str]]:
    """パターンテキスト → (行列 [上段→下段], 警告リスト)。"""
    warnings: list[str] = []
    rows: list[list[int]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(";"):
            continue
        if "," in line:
            toks = [t for t in line.split(",")]
            if toks and toks[-1].strip() == "":
                toks.pop()
            row = [_token(t) for t in toks]
        elif any(ch.isspace() for ch in line):
            row = [_token(t) for t in line.split()]
        else:
            row = [_token(ch) for ch in line]
        rows.append(row)
    if not rows:
        raise ValueError("パターンが空です")
    w = max(len(r) for r in rows)
    for i, r in enumerate(rows):
        if len(r) != w:
            warnings.append(f"{i + 1}行目が {len(r)} セル (最長 {w})、"
                            "右を 0 で埋めました")
            r.extend([0] * (w - len(r)))
    return rows, warnings


# ---------------------------------------------------------------- 生成本体
class LaceGen:
    def __init__(self, s: Settings, grid, opt):
        self.s = s
        self.grid = grid                      # [上段→下段][左→右]
        self.rows = len(grid)
        self.cols = len(grid[0])
        self.opt = opt
        self.pitch = opt.dot_size
        self.dot = opt.dot_size - opt.dot_gap  # ドット四角の一辺
        self.W = self.cols * self.pitch
        self.H = self.rows * self.pitch
        self.ox = s.center_x - self.W / 2     # セル領域の左下 (ベッド座標)
        self.oy = s.center_y - self.H / 2
        self.colors = sorted({v for row in grid for v in row if v > 0})
        self.b = GcodeBuilder(s)
        self.segments: list[tuple] = []       # プレビュー用 (x0,y0,x1,y1,label)
        self.label = "base"
        self.retracted = False
        self.cur_z: float | None = None       # ヘッドの現在 Z (ドラッグ判定用)
        self.drag_steps = 0
        self.filament: dict[str, float] = {}
        self.pauses = 0
        self.base_pause_done = False
        self.warnings: list[str] = []
        self.pad_slots: list[tuple] = []      # [(x0,y0,x1,y1), ...]
        self.pad_ok = False

    # --- 低レベル描画 -------------------------------------------------
    def _ext(self, x, y, thickness, speed):
        if self.b.cur is not None:
            self.segments.append((self.b.cur[0], self.b.cur[1], x, y,
                                  self.label))
        self.b.extrude_to(x, y, thickness, speed)

    def move_to(self, x, y, z, layer_idx, drag_feed=None, drag_limit=None):
        b, s = self.b, self.s
        if b.cur is None:
            b.travel(x, y, z)
            self.cur_z = z
            return
        d = math.hypot(x - b.cur[0], y - b.cur[1])
        if d < 1e-9:
            if self.cur_z != z:
                b.add(f"G1 Z{z:.3f} F{s.travel_speed * 60:.0f}")
                self.cur_z = z
            return
        # ドラッグステップ (DEM地形ツールで採用した方式): 同じ高さの
        # 近距離移動ではホップもリトラクトもせず、そのまま横へ
        # 引きずる。ハッチの折り返し (隣の線への線幅1本弱のステップ)
        # で毎回上下すると線端に樹脂が盛り上がるため。ステップ自体
        # では押し出さない (隣のビード同士は間隔 0.98×線幅で触れる)。
        # ハッチ内では drag_limit (ドット間隔×1.5) まで広げ、空き
        # ドット1個分の破片の隙間も引きずってつなぐ
        limit = (drag_limit if drag_limit is not None
                 else RETRACT_MIN_TRAVEL_LW * s.line_width)
        if (self.cur_z == z and not self.retracted and d <= limit):
            f = (drag_feed if drag_feed is not None
                 else s.travel_speed) * 60
            b.add(f"G1 X{x:.3f} Y{y:.3f} F{f:.0f} ; drag step (no hop)")
            b.prev = b.cur
            b.cur = (x, y)
            self.drag_steps += 1
            return
        long_travel = (layer_idx > 0 and not self.retracted
                       and d > RETRACT_MIN_TRAVEL_LW * s.line_width)
        if long_travel:
            b.retract()
            self.retracted = True
        b.add(f"G1 Z{z + s.z_hop:.3f} F{s.travel_speed * 60:.0f}")
        b.travel(x, y, z)
        self.cur_z = z
        if self.retracted:
            b.unretract()
            self.retracted = False

    def draw_path(self, coords, z, thickness, speed, layer_idx,
                  drag_feed=None, drag_limit=None):
        self.move_to(coords[0][0], coords[0][1], z, layer_idx,
                     drag_feed=drag_feed, drag_limit=drag_limit)
        for (x, y) in coords[1:]:
            self._ext(x, y, thickness, speed)

    def draw_segments(self, segments, z, thickness, speed, layer_idx):
        """線分列を現在位置から近い順に貪欲に描く (ハッチ用)。

        DEM地形ツールの環ハッチと同じ方式。スイープ順 (端から
        線ごとに塗る) だと、塗れた範囲が斜めの前線になって
        広がり、離れた破片へのジャンプも増える。近い順だと
        頭の周りからローカルに塗り進むので、隣の破片へは
        ドラッグステップでつながり、ホップは別の塊へ移るとき
        だけになる = なるべく一度に塗る形になる。
        """
        segs = list(segments)
        if not segs:
            return
        try:
            import numpy as np
        except ImportError:
            np = None
        if np is not None:
            pts = np.array([[sg[0][0], sg[0][1], sg[-1][0], sg[-1][1]]
                            for sg in segs], dtype=float)
            remaining = list(range(len(segs)))
            if self.b.cur is not None:
                cur = np.array(self.b.cur, dtype=float)
            else:
                cur = pts[0, :2].copy()
            while remaining:
                cand = pts[remaining]
                d0 = (cand[:, 0] - cur[0]) ** 2 \
                    + (cand[:, 1] - cur[1]) ** 2
                d1 = (cand[:, 2] - cur[0]) ** 2 \
                    + (cand[:, 3] - cur[1]) ** 2
                j = int(np.argmin(np.minimum(d0, d1)))
                i = remaining.pop(j)
                seg = segs[i]
                if d1[j] < d0[j]:
                    seg = [seg[-1], seg[0]]
                self.draw_path([seg[0], seg[-1]], z, thickness, speed,
                               layer_idx, drag_feed=speed,
                               drag_limit=self.pitch * 1.5)
                if self.b.cur is not None:
                    cur = np.array(self.b.cur, dtype=float)
            return
        # numpy が無い環境向けの素朴な実装 (結果は同じ方式)
        while segs:
            cur = self.b.cur
            best_i, best_d, best_flip = 0, None, False
            for i, seg in enumerate(segs):
                (x0, y0), (x1, y1) = seg[0], seg[-1]
                if cur is None:
                    best_i = 0
                    break
                d0 = (x0 - cur[0]) ** 2 + (y0 - cur[1]) ** 2
                d1 = (x1 - cur[0]) ** 2 + (y1 - cur[1]) ** 2
                d, flip = (d0, False) if d0 <= d1 else (d1, True)
                if best_d is None or d < best_d:
                    best_i, best_d, best_flip = i, d, flip
            seg = segs.pop(best_i)
            if best_flip:
                seg = [seg[-1], seg[0]]
            self.draw_path([seg[0], seg[-1]], z, thickness, speed,
                           layer_idx, drag_feed=speed,
                           drag_limit=self.pitch * 1.5)

    def draw_filled(self, poly, z, thickness, speed, layer_idx, angle):
        """ポリゴン (ベッド座標) を壁1周 + ベタハッチで塗る。"""
        s = self.s
        b = self.b
        loops = offset_loops(poly, s, 1)
        if not loops:
            self.warnings.append("壁ループが作れない図形がありました "
                                 "(ドットが線幅より小さい可能性)")
            return
        b.add("; FEATURE: Outer wall")
        b.add(f"; LINE_WIDTH: {_fmt_num(s.line_width)}")
        for loop in loops:
            self.move_to(loop[0][0], loop[0][1], z, layer_idx)
            for (x, y) in loop[1:] + [loop[0]]:
                self._ext(x, y, thickness, speed)
            overlap = s.line_width * 0.75
            self._ext(*_point_along_loop(loop, overlap), thickness, speed)
        segs = safe_hatch(poly, s, 1, angle)
        if segs:
            b.add("; FEATURE: Internal solid infill")
            b.add(f"; LINE_WIDTH: {_fmt_num(s.line_width)}")
            self.draw_segments(segs, z, thickness, speed, layer_idx)

    # --- ベース ---------------------------------------------------------
    def draw_base_solid(self, z, thickness, speed, layer_idx):
        poly = translate(box(0, 0, self.W, self.H), xoff=self.ox, yoff=self.oy)
        angle = 45.0 if layer_idx % 2 == 0 else -45.0
        self.draw_filled(poly, z, thickness, speed, layer_idx, angle)

    def draw_base_grid(self, z, thickness, speed, layer_idx):
        """格子: 縦横とも一直線に描く (交点は重なって結び目になる)。"""
        s = self.s
        lw = s.line_width
        b = self.b
        b.add("; FEATURE: Inner wall")
        b.add(f"; LINE_WIDTH: {_fmt_num(lw)}")
        x_lo, x_hi = self.ox - lw / 2, self.ox + self.W + lw / 2
        y_lo, y_hi = self.oy - lw / 2, self.oy + self.H + lw / 2
        # 横バー (下→上)
        for j in range(self.rows + 1):
            y = self.oy + j * self.pitch
            self.draw_path([(x_lo, y), (x_hi, y)], z, thickness, speed,
                           layer_idx)
        # 縦バー (左→右)。横バーとの交点では重ねて描く
        for i in range(self.cols + 1):
            x = self.ox + i * self.pitch
            self.draw_path([(x, y_lo), (x, y_hi)], z, thickness, speed,
                           layer_idx)

    def draw_fill_on_grid(self, poly, z, thickness, speed, layer_idx,
                          angle):
        """格子ベース層での模様の塗り: 壁ループなしのハッチのみ。

        壁ループを引くと格子バーの内側に二重の縁になるので、
        ハッチの範囲を線幅の半分だけ内側に取り、バーの内面に
        突き当てて終わらせる。
        """
        b = self.b
        segs = safe_hatch(poly, self.s, 0.5, angle)
        if segs:
            b.add("; FEATURE: Internal solid infill")
            b.add(f"; LINE_WIDTH: {_fmt_num(self.s.line_width)}")
            self.draw_segments(segs, z, thickness, speed, layer_idx)

    # --- パージパッド ---------------------------------------------------
    def plan_pads(self, max_slots: int):
        """前面 (ダメなら背面) の帯にスロットを割り当てる。"""
        if max_slots <= 0 or self.opt.no_purge:
            return
        per_row = max(1, int((180 - 2 * PAD_MARGIN + PAD_GAP_X)
                             // (PAD_W + PAD_GAP_X)))
        n_rows = math.ceil(max_slots / per_row)
        fw = self.opt.frame_width
        model = (self.ox - fw - 1, self.oy - fw - 1,
                 self.ox + self.W + fw + 1, self.oy + self.H + fw + 1)

        def build(y_front: bool):
            rects = []
            for k in range(max_slots):
                r, c = divmod(k, per_row)
                x0 = PAD_MARGIN + c * (PAD_W + PAD_GAP_X)
                if y_front:
                    y0 = PAD_MARGIN + r * (PAD_H + PAD_GAP_Y)
                else:
                    y0 = 180 - PAD_MARGIN - PAD_H - r * (PAD_H + PAD_GAP_Y)
                rects.append((x0, y0, x0 + PAD_W, y0 + PAD_H))
            return rects

        def overlaps(rects):
            return any(not (rx1 <= model[0] or rx0 >= model[2]
                            or ry1 <= model[1] or ry0 >= model[3])
                       for (rx0, ry0, rx1, ry1) in rects)

        for front in (True, False):
            rects = build(front)
            if rects[-1][3] <= 180 and rects[0][1] >= 0 and not overlaps(rects):
                self.pad_slots = rects
                self.pad_ok = True
                return
        self.warnings.append("パージパッドの置き場所がモデルと重なるため、"
                             "パッドなしにしました (プリンタ側の排出のみ)")

    def draw_pad(self, slot_idx, z, thickness, speed, layer_idx):
        if not self.pad_ok:
            return
        x0, y0, x1, y1 = self.pad_slots[slot_idx]
        lw = self.s.line_width
        step = lw * 0.98
        pts = []
        k = 0
        y = y0 + lw / 2
        while y <= y1 - lw / 2 + 1e-9:
            pts += [(x0, y), (x1, y)] if k % 2 == 0 else [(x1, y), (x0, y)]
            y += step
            k += 1
        prev, self.label = self.label, "purge"
        self.draw_path(pts, z, thickness, speed, layer_idx)
        self.label = prev

    def base_pause(self):
        """ベース層終了時点の一時停止 (色変えなし、確認用)。"""
        b = self.b
        if not self.retracted:
            b.retract()
            self.retracted = True
        b.add("")
        b.add("; ===== BASE COMPLETE - pause =====")
        b.add("; ベース層が終わりました。確認して再開してください")
        b.add("M400 U1 ; pause after base layers")
        self.pauses += 1
        self.base_pause_done = True

    # --- 色変え ---------------------------------------------------------
    def color_change(self, z, thickness, speed, layer_idx, slot_idx,
                     to_label: str):
        b = self.b
        if not self.retracted:
            b.retract()
            self.retracted = True
        b.add("")
        b.add(f"; ===== COLOR CHANGE -> {to_label} "
              f"(layer {layer_idx + 1}) =====")
        b.add("; フィラメントを交換して再開してください")
        b.add("M400 U1 ; pause for manual filament change")
        self.pauses += 1
        e0 = b.e
        prev, self.label = self.label, to_label
        self.draw_pad(slot_idx, z, thickness, speed, layer_idx)
        self.label = prev
        self.filament[to_label] = (self.filament.get(to_label, 0.0)
                                   + (b.e - e0))

    # --- 全体 ------------------------------------------------------------
    def run(self) -> tuple[str, dict]:
        s, b, opt = self.s, self.b, self.opt
        base_layers = 0 if opt.base == "none" else opt.base_layers
        total_layers = base_layers + opt.pattern_layers
        base_color = opt.base_color  # 0 = ベース専用フィラメント
        base_label = f"color{base_color}" if base_color > 0 else "base"

        # 色変え回数の見込みからパッドのスロット数を決める
        n_colors = len(self.colors)
        transitions = max(0, n_colors - 1)
        first_layer_extra = 1 if (base_layers > 0 and base_color == 0
                                  and n_colors > 0) else 0
        max_slots = transitions + first_layer_extra if n_colors else 0
        self.plan_pads(max_slots)

        loaded = base_label if base_layers > 0 else None

        b.add("; === BODY generated by lace_gcode.py ===")
        b.add(f"; pattern {self.cols}x{self.rows} dot {self.pitch}mm "
              f"base {opt.base}x{base_layers} pattern layers "
              f"{opt.pattern_layers} colors {self.colors}")
        if base_layers > 0:
            b.add(f"; 最初にセットするフィラメント: {base_label}")
        elif self.colors:
            b.add(f"; 最初にセットするフィラメント: color{self.colors[0]}")
        b.add("G90 ; absolute XYZ")
        b.add("M83 ; relative E (Bambu native style)")
        b.add("G92 E0")

        prev_fan = None
        last_z = s.first_layer_height
        for gi in range(total_layers):
            z = s.first_layer_height + gi * s.layer_height
            last_z = z
            thickness = s.first_layer_height if gi == 0 else s.layer_height
            speed = s.speed_for(
                s.first_layer_speed if gi == 0 else s.print_speed, thickness)
            is_base = gi < base_layers
            b.add("")
            b.add("; CHANGE_LAYER")
            b.add(f"; Z_HEIGHT: {_fmt_num(z)}")
            b.add(f"; LAYER_HEIGHT: {_fmt_num(thickness)}")
            b.add(f"; layer num/total_layer_count: {gi + 1}/{total_layers}")
            b.add("; update layer progress")
            b.add(f"M73 L{gi + 1}")
            b.add(f"M991 S0 P{gi} ;notify layer change")
            if s.object_id is not None:
                b.add(f"; OBJECT_ID: {s.object_id}")
            if gi == 1:
                if (s.nozzle_temp_other is not None
                        and s.nozzle_temp_other != s.nozzle_temp):
                    b.add(f"M104 S{s.nozzle_temp_other} "
                          "; nozzle temp (other layers)")
                if (s.bed_temp_other is not None
                        and s.bed_temp_other != s.bed_temp):
                    b.add(f"M140 S{s.bed_temp_other} ; bed temp (other layers)")
            if s.fan_percent is not None:
                fan = 0.0 if gi < s.fan_off_layers else s.fan_percent
                if fan != prev_fan:
                    b.add(f"M106 S{round(255 * fan / 100):d} ; fan {fan:g}%")
                    prev_fan = fan

            if is_base:
                self.label = base_label
                e0 = b.e
                if opt.base == "solid":
                    self.draw_base_solid(z, thickness, speed, gi)
                else:
                    self.draw_base_grid(z, thickness, speed, gi)
                    # 格子ベースでは模様セルをベース層でも塗りつぶす。
                    # 壁ループは格子と二重の縁になるので引かず、
                    # ハッチだけでバーの内面まで塗る
                    fill = self.all_pattern_poly()
                    if fill is not None:
                        angle = 45.0 if gi % 2 == 0 else -45.0
                        self.draw_fill_on_grid(fill, z, thickness, speed,
                                               gi, angle)
                # 枠 (ベース層分): 全層に描くので高さは合計層数ぶん
                if opt.frame_width > 0:
                    b.add(f"; FRAME base layer {gi + 1}")
                    angle = 45.0 if gi % 2 == 0 else -45.0
                    self.draw_filled(self.frame_poly(), z, thickness,
                                     speed, gi, angle)
                # パッドの土台/維持: ベース層では全スロットを描いておく
                if self.pad_ok and opt.pattern_layers > 0 and max_slots > 0:
                    for k in range(max_slots):
                        self.draw_pad(k, z, thickness, speed, gi)
                self.filament[base_label] = (
                    self.filament.get(base_label, 0.0) + (b.e - e0))
                loaded = base_label
                # ベース終了ポーズ: 模様の最初の色がベースと同色なら
                # ここで止める。色が変わる場合は直後の色変えポーズと
                # 同一点になるので、そちらに統合して二重に止めない
                if (gi == base_layers - 1 and opt.pattern_layers > 0
                        and self.colors
                        and base_label == f"color{self.colors[0]}"):
                    self.base_pause()
                continue

            p = gi - base_layers  # 模様層の番号 (0始まり)
            order = self.colors if p % 2 == 0 else list(reversed(self.colors))
            if loaded is None:
                loaded = f"color{order[0]}"
            slot = 0
            first_block = True
            for color in order:
                label = f"color{color}"
                if label != loaded:
                    self.color_change(z, thickness, speed, gi, slot, label)
                    slot += 1
                    loaded = label
                self.label = label
                e0 = b.e
                # 枠 (模様層分): その層で最初に刷る色で描くので、
                # 枠のための追加の色変えは入らない
                if first_block and opt.frame_width > 0:
                    b.add(f"; FRAME pattern layer {p + 1}")
                    angle = 45.0 if p % 2 == 0 else -45.0
                    self.draw_filled(self.frame_poly(), z, thickness,
                                     speed, gi, angle)
                first_block = False
                b.add(f"; COLOR_BLOCK {label} pattern layer {p + 1}")
                poly = self.color_poly(color)
                angle = 45.0 if p % 2 == 0 else -45.0
                self.draw_filled(poly, z, thickness, speed, gi, angle)
                self.filament[label] = (self.filament.get(label, 0.0)
                                        + (b.e - e0))
        b.finish(last_z)
        body = "\n".join(b.lines) + "\n"
        stats = {
            "layers": total_layers,
            "pauses_m400_u1": self.pauses,
            "base_pause": self.base_pause_done,
            "drag_steps": self.drag_steps,
            "extrude_path_mm": round(b.total_extrude_len, 1),
            "filament_total_mm": round(b.e + s.retract_len, 1),
        }
        return body, stats

    def all_pattern_poly(self):
        """全色まとめた模様セルの union (フルピッチ四角、ベッド座標)。

        格子ベースのベース層で模様部分を塗りつぶすために使う。
        模様層のドットと違い --dot-gap は効かせない (セル全面)。
        """
        shapes = []
        for i, row in enumerate(self.grid):
            r = self.rows - 1 - i  # 入力の上段が奥 (+Y)
            for c, v in enumerate(row):
                if v > 0:
                    shapes.append(box(c * self.pitch, r * self.pitch,
                                      (c + 1) * self.pitch,
                                      (r + 1) * self.pitch))
        if not shapes:
            return None
        return translate(unary_union(shapes), xoff=self.ox, yoff=self.oy)

    def frame_poly(self):
        """枠のリング (ベッド座標)。内側 = セル領域、外側 = 幅ぶん外。"""
        fw = self.opt.frame_width
        outer = box(-fw, -fw, self.W + fw, self.H + fw)
        inner = box(0, 0, self.W, self.H)
        return translate(outer.difference(inner), xoff=self.ox, yoff=self.oy)

    def color_poly(self, color: int):
        """その色のドット四角 (ベッド座標) の union。"""
        gap = self.opt.dot_gap
        shapes = []
        for i, row in enumerate(self.grid):
            r = self.rows - 1 - i  # 入力の上段が奥 (+Y)
            for c, v in enumerate(row):
                if v == color:
                    x0 = c * self.pitch + gap / 2
                    y0 = r * self.pitch + gap / 2
                    shapes.append(box(x0, y0, x0 + self.dot, y0 + self.dot))
        return translate(unary_union(shapes), xoff=self.ox, yoff=self.oy)


# ---------------------------------------------------------------- プレビュー
def write_preview(path: Path, gen: LaceGen, title: str):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:
        return False
    palette = ["#888888", "#e4572e", "#2e86e4", "#28a745", "#9333ea",
               "#e4b02e", "#e42e9c", "#2ee4d8", "#7a4a21", "#5555ff"]
    fig, ax = plt.subplots(figsize=(6, 6))
    ax.add_patch(plt.Rectangle((0, 0), 180, 180, fill=False,
                               edgecolor="#cccccc"))
    by_label: dict[str, list] = {}
    for seg in gen.segments:
        by_label.setdefault(seg[4], []).append(seg)
    for label, segs in by_label.items():
        if label == "purge":
            color, lw_, alpha = "#bbbbbb", 0.4, 0.7
        elif label.startswith("color"):
            color = palette[int(label[5:]) % len(palette)]
            lw_, alpha = 0.7, 0.9
        else:
            color, lw_, alpha = "#888888", 0.7, 0.9
        for (x0, y0, x1, y1, _) in segs:
            ax.plot([x0, x1], [y0, y1], color=color, lw=lw_, alpha=alpha)
    ax.set_aspect("equal")
    ax.set_xlim(0, 180)
    ax.set_ylim(0, 180)
    ax.set_title(title, fontsize=9)
    ax.tick_params(labelsize=7)
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)
    return True


# ---------------------------------------------------------------- main
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="レース柄テキスト → G-code 直生成")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--input", type=Path, help="パターンテキストファイル")
    src.add_argument("--pattern", help="パターンを直接指定 (行区切りは /)")
    src.add_argument("--demo", action="store_true", help="組み込みデモ柄")
    ap.add_argument("--out", default=None,
                    help="出力名 (拡張子なし)。既定は入力名。パス無しなら "
                         "output/ フォルダへ")
    ap.add_argument("--dot-size", type=float, default=3.0,
                    help="ドットのピッチ兼一辺 mm (既定 3.0)")
    ap.add_argument("--dot-gap", type=float, default=0.0,
                    help="ドット間の隙間 mm (既定 0 = ドット同士が接する)")
    ap.add_argument("--base", choices=["grid", "solid", "none"],
                    default="grid")
    ap.add_argument("--base-layers", type=int, default=1,
                    help="ベースの層数 1..2 (既定 1)")
    ap.add_argument("--pattern-layers", type=int, default=1,
                    help="模様の層数 1..2 (既定 1)")
    ap.add_argument("--base-color", type=int, default=1,
                    help="ベースを刷る色番号 (既定 1)。0 = ベース専用の"
                         "フィラメント (模様の前に色変えが入る)")
    ap.add_argument("--frame-width", type=float, default=0.0,
                    help="外枠の幅 mm (既定 0 = 枠なし)。枠は全層に"
                         "描くので高さは合計層数ぶんになる")
    ap.add_argument("--template", type=Path, default=DEFAULT_TEMPLATE,
                    help="テンプレート .gcode.3mf。PLA-04-65 のような"
                         "名前だけでも可 (共有テンプレートフォルダを探す)")
    ap.add_argument("--post", nargs="?", const="http://localhost:8765",
                    default=None, metavar="URL",
                    help="生成した本体を印刷サーバーへジョブとして投入する "
                         "(既定 http://localhost:8765)。印刷はサーバー UI "
                         "の右ペインで承認して開始する")
    ap.add_argument("--body-out", type=Path, default=None, metavar="PATH",
                    help="素の本体 G-code だけをこのファイルに書く "
                         "(サーバー右ペインのファイル読み込み用。"
                         "直接送らずに後から投入できる)")
    ap.add_argument("--no-purge", action="store_true",
                    help="色変え後のパージパッドを描かない")
    ap.add_argument("--no-preview", action="store_true")
    args = ap.parse_args(argv)

    if not (1 <= args.base_layers <= 2 and 1 <= args.pattern_layers <= 2):
        ap.error("--base-layers / --pattern-layers は 1..2 で指定してください")
    if args.dot_size <= 0 or args.dot_gap < 0 or args.dot_gap >= args.dot_size:
        ap.error("--dot-size > --dot-gap >= 0 で指定してください")
    if args.frame_width < 0:
        ap.error("--frame-width は 0 以上で指定してください")
    args.template = resolve_template(args.template)
    if not args.template.exists():
        ap.error(f"テンプレートがありません: {args.template}")

    if args.demo:
        text, stem = DEMO_PATTERN, "lace_demo"
    elif args.pattern:
        text = args.pattern.replace("/", "\n")
        stem = "lace_pattern"
    else:
        text = args.input.read_text(encoding="utf-8")
        stem = args.input.stem
    grid, warnings = parse_pattern(text)

    if args.out:
        out_base = Path(args.out)
        if out_base.parent == Path("."):
            out_base = HERE / "output" / out_base.name
    else:
        out_base = HERE / "output" / stem
    out_base.parent.mkdir(parents=True, exist_ok=True)
    out_3mf = out_base.with_suffix(".gcode.3mf")
    out_gcode = out_base.with_suffix(".gcode")
    out_png = out_base.parent / (out_base.name + "_preview.png")
    out_json = out_base.parent / (out_base.name + "_report.json")

    dummy_text, _ = read_plate_gcode(args.template)
    s = Settings()
    s.native_style = True
    m = re.search(r"^; OBJECT_ID: (\d+)", dummy_text, re.M)
    if m:
        s.object_id = int(m.group(1))
    cfg = parse_config_block(dummy_text)
    # 層高 (初層含む)・線幅も apply_config が CONFIG から取り込む
    # (エンジン側で共通化済み)。ここで上書きすると初層だけ違う
    # テンプレートで初層高さが潰れるので、上書きしない
    notes = apply_config(s, cfg)

    gen = LaceGen(s, grid, args)
    gen.warnings.extend(warnings)
    if args.dot_size < s.line_width * 2 and args.base == "grid":
        gen.warnings.append(
            f"ドット {args.dot_size}mm が線幅の2倍未満です。格子の穴は "
            f"{args.dot_size - s.line_width:.2f}mm しか残りません")
    if gen.dot < s.line_width:
        gen.warnings.append(
            f"ドット四角 {gen.dot:.2f}mm が線幅 {s.line_width}mm 未満です。"
            "塗りが壁ループだけになります")
    # 斜めにしか接していないドット (ベースが無いと弱い) の数え上げ
    cells = {(c, len(grid) - 1 - i): v
             for i, row in enumerate(grid) for c, v in enumerate(row) if v}
    diag_only = 0
    for (c, r), v in cells.items():
        ortho = any(cells.get(p) == v for p in
                    ((c + 1, r), (c - 1, r), (c, r + 1), (c, r - 1)))
        diag = any(cells.get(p) == v for p in
                   ((c + 1, r + 1), (c + 1, r - 1), (c - 1, r + 1),
                    (c - 1, r - 1)))
        if diag and not ortho:
            diag_only += 1
    if diag_only:
        gen.warnings.append(
            f"同色と斜めにしか接していないドットが {diag_only} 個あります"
            " (つながりはベース頼みです)")

    body, stats = gen.run()
    if args.body_out:
        args.body_out.parent.mkdir(parents=True, exist_ok=True)
        args.body_out.write_text(body, encoding="utf-8")
    total_mm = stats["filament_total_mm"]
    info = wrap_3mf(args.template, body, out_3mf, dummy=dummy_text,
                    layer_count=stats["layers"], filament_mm=total_mm,
                    layer_height=s.layer_height)
    out_gcode.write_text(
        assemble_full(dummy_text, body, layer_count=stats["layers"],
                      filament_mm=total_mm,
                      layer_height=s.layer_height),
        encoding="utf-8")

    fil = {}
    for label, e_mm in sorted(gen.filament.items()):
        fil[label] = {
            "mm": round(e_mm, 1),
            "g": round(e_mm * s.filament_area * s.filament_density / 1000.0, 2),
        }
    if 0 < args.frame_width < s.line_width:
        gen.warnings.append(
            f"枠幅 {args.frame_width}mm が線幅 {s.line_width}mm 未満です。"
            "枠の内壁と外壁が重なって太ります")
    size_x = gen.W + (s.line_width if args.base == "grid" else 0.0) \
        + 2 * args.frame_width
    size_y = gen.H + (s.line_width if args.base == "grid" else 0.0) \
        + 2 * args.frame_width
    report = {
        "input": {"cols": gen.cols, "rows": gen.rows,
                  "colors": gen.colors},
        "dot_size_mm": args.dot_size,
        "dot_gap_mm": args.dot_gap,
        "base": args.base,
        "base_layers": 0 if args.base == "none" else args.base_layers,
        "pattern_layers": args.pattern_layers,
        "base_color": args.base_color,
        "frame_width_mm": args.frame_width,
        "size_mm": [round(size_x, 2), round(size_y, 2)],
        "template": str(args.template),
        "config_notes": notes,
        "line_width_mm": s.line_width,
        "layer_height_mm": s.layer_height,
        "layers": stats["layers"],
        "pauses_m400_u1": stats["pauses_m400_u1"],
        "base_pause": stats["base_pause"],
        "drag_steps": stats["drag_steps"],
        "purge_slots": len(gen.pad_slots) if gen.pad_ok else 0,
        "extrude_path_mm": stats["extrude_path_mm"],
        "filament_total_mm": total_mm,
        "filament_total_g": round(
            total_mm * s.filament_area * s.filament_density / 1000.0, 2),
        "filament_by_label": fil,
        "warnings": gen.warnings,
        "wrap": info,
        "outputs": [str(out_3mf), str(out_gcode)],
    }
    if not args.no_preview:
        title = (f"{gen.cols}x{gen.rows} dot {args.dot_size}mm "
                 f"base {args.base} colors {gen.colors}")
        if write_preview(out_png, gen, title):
            report["outputs"].append(str(out_png))
    if args.post:
        try:
            job = post_job(
                args.post, out_base.name, body,
                template_name=args.template.name,
                gen_config={"line_width": s.line_width,
                            "layer_height": s.layer_height,
                            "first_layer_height": s.first_layer_height,
                            "filament_type": _cfg_raw(cfg, "filament_type")})
        except RuntimeError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        report["posted_job"] = {"server": args.post, "id": job["id"],
                                "name": job["name"],
                                "template": job.get("template"),
                                "mismatch": (job.get("wrapped") or {})
                                .get("mismatch", [])}
        print(f"posted: {args.post} job {job['id']} ({job['name']}) "
              f"template {job.get('template')}", file=sys.stderr)
        for m in report["posted_job"]["mismatch"]:
            print(f"警告: {m}", file=sys.stderr)
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
