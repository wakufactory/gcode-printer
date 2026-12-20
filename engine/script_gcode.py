#!/usr/bin/env python3
"""script: ブロックのインタプリタ (状態機械型 G-code 生成)。

宣言型モデル (revolve / layers 等) と違い、手順をそのまま書く。
状態として現在位置・速度・ビード厚・流量・ファン・リトラクトを
持ち、move / line / rect / ring 等のコマンドで本体 G-code を
直接組み立てる。格子ブリッジのような実験はこちらの方が素直に
書ける。

文法 (DSL の script: ブロック内、インデントでブロック):
  name = 式            変数代入 (+= -= *= /= も可)
  for i in range(...): 繰り返し (range の引数は式)
  if 式: / else:       条件分岐
  def name(args):      サブルーチン定義 (呼び出しは name(...) の行)
  speed: 式            状態設定 (speed / bead / flow / fan / temp /
                       bed / hop / retract_len)
  raw: <行>            G-code をそのまま出す
  move(x, y[, z])      トラベル (長い移動は自動リトラクト+ホップ)
  line(x, y[, z])      押し出し移動 (speed=/bead=/flow= で一時上書き)
  move_rel / line_rel  相対移動
  rect(w, h[, walls=, cx=, cy=])   現在の z で矩形の壁を描く
  ring(r[, walls=, cx=, cy=, seg=]) 現在の z で円の壁を描く
  pause()              M400 U1 (手動色変え等)
  retract() / unretract()
  dwell(sec)           G4

座標はモデル座標 (中心原点)。absolute 指定時だけベッド座標。
式では変数に加えて x / y / z (現在位置)、lw (線幅)、lh (層高)、
flh (初層高) と数学関数・noise が使える。z への代入は現在高さの
設定になる (次の移動で反映)。
"""

from __future__ import annotations

import math
import re

import contour_to_gcode as base
import onestroke_gcode as ost
from contour_to_gcode import Settings

_IDENT = r"[A-Za-z_]\w*"
STATE_KEYS = ("speed", "bead", "flow", "fan", "temp", "bed",
              "hop", "retract_len")
MAX_STEPS = 2_000_000       # 実行文数の上限 (無限ループ防止)
MAX_SEGMENTS = 500_000
MAX_CALL_DEPTH = 32


class ScriptError(ValueError):
    """行番号つきの script エラー。"""


def _err(lineno: int, msg: str) -> ScriptError:
    return ScriptError(f"{lineno}行目: {msg}")


# ---------------------------------------------------------------- 文の木
def _parse_block(lines, i, parent_indent):
    """lines[i:] から parent_indent より深い文の列を読む。

    戻り値 (stmts, 次の i)。stmt は dict:
      {kind: "line", lineno, text}
      {kind: "for", lineno, var, args_text, body}
      {kind: "if", lineno, cond, body, else_body}
      {kind: "def", lineno, name, params, body}
    """
    stmts = []
    indent = None
    while i < len(lines):
        lineno, ind, text = lines[i]
        if ind <= parent_indent:
            break
        if indent is None:
            indent = ind
        if ind < indent:
            raise _err(lineno, "インデントが揃っていません")
        if ind > indent:
            raise _err(lineno, "予期しないインデントです "
                               "(for / if / def の次の行だけ深くできます)")
        i += 1
        m = re.fullmatch(rf"for\s+({_IDENT})\s+in\s+range\((.*)\)\s*:", text)
        if m:
            body, i = _parse_block(lines, i, ind)
            if not body:
                raise _err(lineno, "for の本体がありません")
            stmts.append({"kind": "for", "lineno": lineno,
                          "var": m.group(1), "args": m.group(2),
                          "body": body})
            continue
        m = re.fullmatch(r"if\s+(.+):", text)
        if m:
            body, i = _parse_block(lines, i, ind)
            if not body:
                raise _err(lineno, "if の本体がありません")
            else_body = []
            if i < len(lines) and lines[i][1] == ind \
                    and lines[i][2] == "else:":
                i += 1
                else_body, i = _parse_block(lines, i, ind)
                if not else_body:
                    raise _err(lineno, "else の本体がありません")
            stmts.append({"kind": "if", "lineno": lineno,
                          "cond": m.group(1), "body": body,
                          "else_body": else_body})
            continue
        if text == "else:":
            raise _err(lineno, "対応する if がありません")
        m = re.fullmatch(rf"def\s+({_IDENT})\s*\(([^)]*)\)\s*:", text)
        if m:
            params = [p.strip() for p in m.group(2).split(",") if p.strip()]
            for p in params:
                if not re.fullmatch(_IDENT, p):
                    raise _err(lineno, f"引数名が不正です: {p}")
            body, i = _parse_block(lines, i, ind)
            if not body:
                raise _err(lineno, "def の本体がありません")
            stmts.append({"kind": "def", "lineno": lineno,
                          "name": m.group(1), "params": params,
                          "body": body})
            continue
        stmts.append({"kind": "line", "lineno": lineno, "text": text})
    return stmts, i


def _split_top(text: str, sep: str = ",") -> list[str]:
    out, depth, cur = [], 0, ""
    for ch in text:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == sep and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    out.append(cur)
    return out


def _split_kw(arg: str):
    depth = 0
    for i, ch in enumerate(arg):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "=" and depth == 0:
            # == / <= / >= / != はキーワード引数ではない
            if arg[i + 1:i + 2] == "=" or (i > 0 and arg[i - 1] in "<>!"):
                return None, arg
            name = arg[:i].strip()
            if re.fullmatch(_IDENT, name):
                return name, arg[i + 1:].strip()
            return None, arg
    return None, arg


# ---------------------------------------------------------------- 本体
class ScriptMachine:
    def __init__(self, s: Settings, absolute: bool = False,
                 speed_factor: float = 1.0):
        self.s = s
        self.absolute = absolute
        self.speed_factor = speed_factor
        self.lines: list[str] = []
        self.warnings: list[str] = []
        self._warned: set[str] = set()
        # 状態
        self.pos: tuple[float, float, float] | None = None  # モデル座標
        self.prev_xy: tuple[float, float] | None = None
        self.z_set: float | None = None   # z 代入で指定された高さ
        self.speed: float | None = None   # None = 層高さで自動
        self.bead = s.layer_height
        self.flow = 1.0
        self.hop = s.z_hop
        self.retract_len = s.retract_len
        self.retracted = False
        self.fan_explicit = False
        self.temp_explicit = False
        # 集計
        self.e = 0.0
        self.e_emitted = 0.0
        self.segments = 0
        self.path_mm = 0.0
        self.max_vol = 0.0
        self.z_min = None
        self.z_max = 0.0
        self.layer_count = 0
        self.layer_z: float | None = None
        self.prev_fan = None
        self.temp_switched = False
        self.steps = 0
        self.call_depth = 0
        # 衝突チェック用: 堆積済み区間と空間グリッド (セル4mm)
        self.deposited: list[tuple] = []
        self.dep_grid: dict[tuple[int, int], list[int]] = {}
        self.collision_warnings = 0
        # 進捗表示 (M73 P/R) 用の推定時間とチェックポイント
        self.est_time = 0.0
        self.checkpoints: list[tuple[int, float]] = []
        self._last_checkpoint_t = 0.0
        self.env: dict[str, float] = {}
        self.funcs: dict[str, tuple[list[str], str]] = {}
        self.subs: dict[str, tuple[list[str], list, int]] = {}

    # ---- 警告 (同じ種類は1回だけ)
    def warn(self, key: str, msg: str):
        if key not in self._warned:
            self._warned.add(key)
            self.warnings.append(msg)

    # ---- 式評価
    def eval_expr(self, text: str, lineno: int):
        ns = dict(ost._EXPR_NS)
        x, y, z = self.pos if self.pos else (0.0, 0.0,
                                             self.z_set or 0.0)
        # x / y は現在位置だが、同名の変数を代入したらそちらが優先
        # (ループ変数に y を使うような書き方を妨げないため)
        ns.update({"x": x, "y": y,
                   "z": self.z_set if self.z_set is not None else z})
        ns.update(self.env)
        for fname, (params, body) in self.funcs.items():
            ns[fname] = self._make_func(fname, params, body, lineno)
        ns.update({"lw": self.s.line_width, "lh": self.s.layer_height,
                   "flh": self.s.first_layer_height})
        t = ost._translate_ternary(text) if "?" in text else text
        try:
            return eval(t, {"__builtins__": {}}, ns)  # noqa: S307
        except NameError as e:
            raise _err(lineno, f"未定義の名前があります: {e}") from e
        except ScriptError:
            raise
        except Exception as e:  # noqa: BLE001
            raise _err(lineno, f"式を評価できません ({text}): {e}") from e

    def _make_func(self, fname, params, body, lineno):
        def call(*args):
            if len(args) != len(params):
                raise ValueError(
                    f"{fname} の引数は {len(params)} 個です "
                    f"(実際 {len(args)})")
            saved = {p: self.env.get(p) for p in params}
            self.env.update(zip(params, args))
            try:
                return self.eval_num(body, lineno)
            finally:
                for p, v in saved.items():
                    if v is None:
                        self.env.pop(p, None)
                    else:
                        self.env[p] = v
        return call

    def eval_num(self, text: str, lineno: int) -> float:
        v = self.eval_expr(text, lineno)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise _err(lineno, f"数値が必要です: {text}")
        return float(v)

    def _tick(self, seconds: float):
        """推定時間を進め、30秒ごとに M73 P/R の挿入点を記録する。

        層番号と時間は比例しない造形 (下層ほど柱が多い等) でも
        プリンタ側で進捗と残り時間が分かるように、生成後に
        全体時間で割って M73 P<進捗%> R<残り分> を挿入する。
        """
        self.est_time += seconds
        if self.est_time - self._last_checkpoint_t >= 30.0:
            self.checkpoints.append((len(self.lines), self.est_time))
            self._last_checkpoint_t = self.est_time

    def _insert_progress(self):
        total = self.est_time
        if total <= 0:
            return
        points = self.checkpoints + [(len(self.lines), total)]
        for idx, t in reversed(points):
            pct = min(100, round(100 * t / total))
            remain = 0 if t >= total else math.ceil((total - t) / 60)
            self.lines.insert(idx, f"M73 P{pct} R{remain} "
                                   "; progress (script)")

    # ---- G-code 出力の下請け
    def _e_str(self) -> str:
        if self.s.native_style:
            delta = self.e - self.e_emitted
            self.e_emitted = self.e
            return f"E{delta:.5f}"
        return f"E{self.e:.5f}"

    def _bed_xy(self, x: float, y: float):
        if self.absolute:
            return x, y
        return x + self.s.center_x, y + self.s.center_y

    def _check_bounds(self, x: float, y: float, z: float, lineno: int):
        half = self.s.bed_size / 2
        if self.absolute:
            ok = 0 <= x <= self.s.bed_size and 0 <= y <= self.s.bed_size
        else:
            ok = abs(x) <= half and abs(y) <= half
        if not ok:
            self.warn("bounds",
                      f"warning: {lineno}行目: ベッド範囲外の座標 "
                      f"({x:g}, {y:g}) があります")
        if z < 0.05:
            self.warn("zlow",
                      f"warning: {lineno}行目: z={z:g} が低すぎます "
                      "(ベッドに当たります)")

    # ---- 既存造形との衝突チェック
    # script では z が下がる手順も書けるため、移動・押し出しの
    # 経路が既に堆積したビード (上面高さ = 区間の z) より下を
    # 通らないか調べる。水平距離が線幅未満で、既存上面が経路の
    # 高さより 0.05mm 以上高い場合に警告する。始点で接続して
    # いる区間 (直前の区間など) は対象外
    _CELL = 4.0

    def _record_segment(self, x1, y1, z1, x2, y2, z2):
        idx = len(self.deposited)
        self.deposited.append((x1, y1, z1, x2, y2, z2))
        pad = self.s.line_width
        cx0 = int((min(x1, x2) - pad) // self._CELL)
        cx1 = int((max(x1, x2) + pad) // self._CELL)
        cy0 = int((min(y1, y2) - pad) // self._CELL)
        cy1 = int((max(y1, y2) + pad) // self._CELL)
        for cx in range(cx0, cx1 + 1):
            for cy in range(cy0, cy1 + 1):
                self.dep_grid.setdefault((cx, cy), []).append(idx)

    @staticmethod
    def _seg_closest(p1, p2, p3, p4):
        """2D区間同士の最接近点パラメータ (t, u) と距離。"""
        d1 = (p2[0] - p1[0], p2[1] - p1[1])
        d2 = (p4[0] - p3[0], p4[1] - p3[1])
        r = (p1[0] - p3[0], p1[1] - p3[1])
        a = d1[0] * d1[0] + d1[1] * d1[1]
        e = d2[0] * d2[0] + d2[1] * d2[1]
        f = d2[0] * r[0] + d2[1] * r[1]
        if a <= 1e-12 and e <= 1e-12:
            t = u = 0.0
        elif a <= 1e-12:
            t = 0.0
            u = max(0.0, min(1.0, f / e))
        elif e <= 1e-12:
            u = 0.0
            t = max(0.0, min(1.0, -(d1[0] * r[0] + d1[1] * r[1]) / a))
        else:
            c = d1[0] * r[0] + d1[1] * r[1]
            b = d1[0] * d2[0] + d1[1] * d2[1]
            denom = a * e - b * b
            t = max(0.0, min(1.0, (b * f - c * e) / denom)) \
                if denom > 1e-12 else 0.0
            u = (b * t + f) / e
            if u < 0.0:
                u = 0.0
                t = max(0.0, min(1.0, -c / a))
            elif u > 1.0:
                u = 1.0
                t = max(0.0, min(1.0, (b - c) / a))
        q1 = (p1[0] + d1[0] * t, p1[1] + d1[1] * t)
        q2 = (p3[0] + d2[0] * u, p3[1] + d2[1] * u)
        return t, u, math.hypot(q1[0] - q2[0], q1[1] - q2[1])

    def _check_collision(self, pts, lineno: int, kind: str):
        if not self.deposited or self.collision_warnings >= 20:
            return
        pad = self.s.line_width
        for (x1, y1, z1), (x2, y2, z2) in zip(pts, pts[1:]):
            cand: set[int] = set()
            cx0 = int((min(x1, x2) - pad) // self._CELL)
            cx1 = int((max(x1, x2) + pad) // self._CELL)
            cy0 = int((min(y1, y2) - pad) // self._CELL)
            cy1 = int((max(y1, y2) + pad) // self._CELL)
            for cx in range(cx0, cx1 + 1):
                for cy in range(cy0, cy1 + 1):
                    cand.update(self.dep_grid.get((cx, cy), ()))
            for idx in cand:
                ax, ay, az, bx, by, bz = self.deposited[idx]
                if max(az, bz) <= min(z1, z2) + 0.05:
                    continue
                # 始点で接続している区間は対象外 (直前の区間など)
                if (math.hypot(ax - x1, ay - y1) < 0.01
                        or math.hypot(bx - x1, by - y1) < 0.01):
                    continue
                t, u, dist = self._seg_closest((x1, y1), (x2, y2),
                                               (ax, ay), (bx, by))
                if dist >= pad * 0.9:
                    continue
                z_new = z1 + (z2 - z1) * t
                z_old = az + (bz - az) * u
                if z_old > z_new + 0.05:
                    self.collision_warnings += 1
                    self.warnings.append(
                        f"warning: {lineno}行目: {kind} が既存造形に"
                        f"ぶつかる可能性があります "
                        f"({x1 + (x2 - x1) * t:.1f}, "
                        f"{y1 + (y2 - y1) * t:.1f}) 付近で経路高さ "
                        f"{z_new:.2f}mm < 既存上面 {z_old:.2f}mm")
                    return

    def _layer_marker(self, z: float):
        """z の段差で層を数えて層マーカーと環境切替を出す。

        層番号は実際の段差で数えた連番にする。z / 層高 で計算
        すると、script の段差 (例 0.3mm) がテンプレート層高
        (0.2mm) と違うときに番号が飛び、ファームウェアが層
        progress を進めなくなる。ブリッジの微小な z オフセット
        (0.03mm 程度) で層が増えないよう、段差が層高の 3/4
        以上で新層とする。z が下がる手順では層は増えない
        (単調増加のみ)。
        """
        s = self.s
        if self.layer_z is not None:
            if z - self.layer_z < s.layer_height * 0.75 - 1e-9:
                return
            step = z - self.layer_z
        else:
            step = z
        self.layer_z = z
        self.layer_count += 1
        layer_num = self.layer_count
        self.lines.append("; CHANGE_LAYER")
        self.lines.append(f"; Z_HEIGHT: {base._fmt_num(z)}")
        self.lines.append(f"; LAYER_HEIGHT: {base._fmt_num(step)}")
        self.lines.append(f"M73 L{layer_num}")
        self.lines.append(f"M991 S0 P{layer_num - 1} ;notify layer change")
        if layer_num >= 2 and not self.temp_switched:
            if not self.temp_explicit:
                if (s.nozzle_temp_other is not None
                        and s.nozzle_temp_other != s.nozzle_temp):
                    self.lines.append(
                        f"M104 S{s.nozzle_temp_other} ; nozzle temp "
                        "(other layers, from config)")
                if (s.bed_temp_other is not None
                        and s.bed_temp_other != s.bed_temp):
                    self.lines.append(
                        f"M140 S{s.bed_temp_other} ; bed temp "
                        "(other layers, from config)")
            self.temp_switched = True
        if s.fan_percent is not None and not self.fan_explicit:
            fan = 0.0 if (layer_num - 1) < s.fan_off_layers \
                else s.fan_percent
            if fan != self.prev_fan:
                self.lines.append(
                    f"M106 S{round(255 * fan / 100):d} ; fan {fan:g}% "
                    "(from config)")
                self.prev_fan = fan

    def _retract(self):
        if self.retracted or self.retract_len <= 0:
            return
        self.e -= self.retract_len
        self.lines.append(
            f"G1 {self._e_str()} F{self.s.retract_speed * 60:.0f} ; retract")
        self.retracted = True
        self._tick(self.retract_len / self.s.retract_speed)

    def _unretract(self):
        if not self.retracted:
            return
        self.e += self.retract_len
        self.lines.append(
            f"G1 {self._e_str()} F{self.s.retract_speed * 60:.0f} "
            "; unretract")
        self.retracted = False
        self._tick(self.retract_len / self.s.retract_speed)

    def _travel(self, x: float, y: float, z: float, lineno: int):
        self._check_bounds(x, y, z, lineno)
        bx, by = self._bed_xy(x, y)
        cmd = f"{'G1' if self.s.native_style else 'G0'} " \
              f"X{bx:.3f} Y{by:.3f} Z{z:.3f} F{self.s.travel_speed * 60:.0f}"
        self.lines.append(cmd)
        if self.pos:
            self.prev_xy = (self.pos[0], self.pos[1])
            self._tick(math.dist(self.pos, (x, y, z))
                       / self.s.travel_speed)
        self.pos = (x, y, z)
        self.z_set = None

    def move(self, x: float, y: float, z: float | None, lineno: int):
        if z is None:
            z = self.z_set if self.z_set is not None else \
                (self.pos[2] if self.pos else self.s.first_layer_height)
        if self.pos is None:
            self._layer_marker(z)
            self._travel(x, y, z, lineno)
            return
        dist = math.hypot(x - self.pos[0], y - self.pos[1])
        long_move = dist > base.RETRACT_MIN_TRAVEL_LW * self.s.line_width
        if long_move and self.hop > 0:
            hop_z = max(self.pos[2], z) + self.hop
            self._check_collision(
                [self.pos, (self.pos[0], self.pos[1], hop_z),
                 (x, y, hop_z), (x, y, z)], lineno, "移動")
        else:
            self._check_collision([self.pos, (x, y, z)], lineno, "移動")
        if long_move:
            self._retract()
        if long_move and self.hop > 0:
            # ホップして移動し、目的高さへ降ろす
            hop_z = max(self.pos[2], z) + self.hop
            bx, by = self._bed_xy(self.pos[0], self.pos[1])
            self.lines.append(f"G1 X{bx:.3f} Y{by:.3f} Z{hop_z:.3f} "
                              f"F{self.s.travel_speed * 60:.0f} ; hop")
            self._travel(x, y, hop_z, lineno)
            self._travel(x, y, z, lineno)
        else:
            self._travel(x, y, z, lineno)
        self._layer_marker(z)
        if long_move:
            self._unretract()

    def line(self, x: float, y: float, z: float | None, lineno: int,
             speed=None, bead=None, flow=None):
        if self.pos is None:
            raise _err(lineno, "line の前に move で開始位置へ行ってください")
        if z is None:
            z = self.z_set if self.z_set is not None else self.pos[2]
        self._unretract()
        self._check_bounds(x, y, z, lineno)
        self._layer_marker(z)
        dist = math.hypot(x - self.pos[0], y - self.pos[1],
                          z - self.pos[2])
        if dist < 1e-9:
            self.pos = (x, y, z)
            self.z_set = None
            return
        self._check_collision([self.pos, (x, y, z)], lineno, "押し出し")
        thick = self.bead if bead is None else bead
        fl = self.flow if flow is None else flow
        self.e += dist * self.s.line_width * thick \
            / self.s.filament_area * self.s.flow_ratio * fl
        if speed is None:
            speed = self.speed
        if speed is None:
            speed = (self.s.first_layer_speed
                     if z <= self.s.first_layer_height
                     + self.s.layer_height + 1e-9
                     else self.s.print_speed)
        speed = self.s.speed_for(speed, thick) * self.speed_factor
        vol = speed * self.s.line_width * thick
        self.max_vol = max(self.max_vol, vol)
        bx, by = self._bed_xy(x, y)
        self.lines.append(f"G1 X{bx:.3f} Y{by:.3f} Z{z:.3f} "
                          f"{self._e_str()} F{speed * 60:.0f}")
        self._tick(dist / speed)
        self._record_segment(self.pos[0], self.pos[1], self.pos[2],
                             x, y, z)
        self.prev_xy = (self.pos[0], self.pos[1])
        self.pos = (x, y, z)
        self.z_set = None
        self.segments += 1
        self.path_mm += dist
        self.z_min = z if self.z_min is None else min(self.z_min, z)
        self.z_max = max(self.z_max, z)
        if self.segments > MAX_SEGMENTS:
            raise _err(lineno, "セグメント数が多すぎます")

    def _loop(self, pts, lineno: int):
        """閉ループ点列 (始点=終点) を現在の z で描く。"""
        z = self.z_set if self.z_set is not None else \
            (self.pos[2] if self.pos else self.s.first_layer_height)
        # 現在位置に一番近い点を始点にしてトラベルを短くする
        if self.pos is not None:
            k = min(range(len(pts) - 1),
                    key=lambda i: (pts[i][0] - self.pos[0]) ** 2
                    + (pts[i][1] - self.pos[1]) ** 2)
            pts = pts[k:-1] + pts[:k] + [pts[k]]
        self.move(pts[0][0], pts[0][1], z, lineno)
        for px, py in pts[1:]:
            self.line(px, py, z, lineno)

    def rect(self, w: float, h: float, walls: int, cx: float, cy: float,
             lineno: int):
        for k in range(walls):
            inset = k * self.s.line_width
            hw, hh = w / 2 - inset, h / 2 - inset
            if hw <= 0 or hh <= 0:
                raise _err(lineno, "rect が壁の数に対して小さすぎます")
            pts = [(cx - hw, cy - hh), (cx + hw, cy - hh),
                   (cx + hw, cy + hh), (cx - hw, cy + hh),
                   (cx - hw, cy - hh)]
            self._loop(pts, lineno)

    def ring(self, r: float, walls: int, cx: float, cy: float, seg: int,
             lineno: int):
        for k in range(walls):
            rr = r - k * self.s.line_width
            if rr <= 0:
                raise _err(lineno, "ring が壁の数に対して小さすぎます")
            pts = [(cx + rr * math.cos(2 * math.pi * i / seg),
                    cy + rr * math.sin(2 * math.pi * i / seg))
                   for i in range(seg + 1)]
            self._loop(pts, lineno)

    # ---- 状態設定
    def set_state(self, key: str, value: float, lineno: int):
        if key == "speed":
            if value <= 0:
                raise _err(lineno, "speed は正の値にしてください")
            self.speed = value
        elif key == "bead":
            if value <= 0:
                raise _err(lineno, "bead は正の値にしてください")
            self.bead = value
        elif key == "flow":
            self.flow = value
        elif key == "fan":
            self.fan_explicit = True
            pct = max(0.0, min(100.0, value))
            self.lines.append(f"M106 S{round(255 * pct / 100):d} "
                              f"; fan {pct:g}% (script)")
            self.prev_fan = pct
        elif key == "temp":
            self.temp_explicit = True
            self.lines.append(f"M104 S{value:g} ; nozzle temp (script)")
        elif key == "bed":
            self.temp_explicit = True
            self.lines.append(f"M140 S{value:g} ; bed temp (script)")
        elif key == "hop":
            self.hop = value
        elif key == "retract_len":
            self.retract_len = value
        else:  # pragma: no cover
            raise AssertionError(key)

    # ---- コマンド呼び出し
    def call_command(self, name: str, inner: str, lineno: int):
        pos_texts, kw_texts = [], {}
        if inner.strip():
            for arg in _split_top(inner):
                k, v = _split_kw(arg.strip())
                if k is None:
                    if kw_texts:
                        raise _err(lineno, "キーワード引数の後に"
                                           "位置引数は書けません")
                    pos_texts.append(v)
                else:
                    kw_texts[k] = v
        pos = [self.eval_num(t, lineno) for t in pos_texts]
        kw = {k: self.eval_num(v, lineno) for k, v in kw_texts.items()}

        def need(n_min, n_max, kw_ok=()):
            if not n_min <= len(pos) <= n_max:
                raise _err(lineno, f"{name} の引数は {n_min}〜{n_max} 個"
                                   f"です (実際 {len(pos)})")
            for k in kw:
                if k not in kw_ok:
                    raise _err(lineno, f"{name} に未知の引数 '{k}' です")

        if name in ("move", "line", "move_rel", "line_rel"):
            need(2, 3, ("speed", "bead", "flow") if "line" in name else ())
            x, y = pos[0], pos[1]
            z = pos[2] if len(pos) == 3 else None
            if name.endswith("_rel"):
                if self.pos is None:
                    raise _err(lineno, f"{name} の前に move が必要です")
                x += self.pos[0]
                y += self.pos[1]
                if z is not None:
                    z += self.pos[2]
            if name.startswith("move"):
                self.move(x, y, z, lineno)
            else:
                self.line(x, y, z, lineno, speed=kw.get("speed"),
                          bead=kw.get("bead"), flow=kw.get("flow"))
        elif name == "rect":
            need(2, 2, ("walls", "cx", "cy"))
            self.rect(pos[0], pos[1], int(kw.get("walls", 1)),
                      kw.get("cx", 0.0), kw.get("cy", 0.0), lineno)
        elif name == "ring":
            need(1, 1, ("walls", "cx", "cy", "seg"))
            self.ring(pos[0], int(kw.get("walls", 1)),
                      kw.get("cx", 0.0), kw.get("cy", 0.0),
                      int(kw.get("seg", 128)), lineno)
        elif name == "pause":
            need(0, 0)
            self._retract()
            self.lines.append("M400 U1 ; pause (script)")
        elif name == "retract":
            need(0, 0)
            self._retract()
        elif name == "unretract":
            need(0, 0)
            self._unretract()
        elif name == "dwell":
            need(1, 1)
            self.lines.append(f"G4 S{pos[0]:g} ; dwell (script)")
            self._tick(pos[0])
        else:
            raise _err(lineno, f"未知のコマンド '{name}' です "
                               "(move / line / rect / ring / pause / "
                               "retract / unretract / dwell)")

    # ---- 文の実行
    def exec_block(self, stmts):
        for st in stmts:
            self.steps += 1
            if self.steps > MAX_STEPS:
                raise _err(st["lineno"], "実行文数が多すぎます "
                                         "(ループの上限?)")
            kind = st["kind"]
            if kind == "for":
                args = [self.eval_num(t.strip(), st["lineno"])
                        for t in _split_top(st["args"]) if t.strip()]
                if not 1 <= len(args) <= 3:
                    raise _err(st["lineno"], "range の引数は1〜3個です")
                for v in range(*[int(a) for a in args]):
                    self.env[st["var"]] = float(v)
                    self.exec_block(st["body"])
            elif kind == "if":
                if self.eval_expr(st["cond"], st["lineno"]):
                    self.exec_block(st["body"])
                elif st["else_body"]:
                    self.exec_block(st["else_body"])
            elif kind == "def":
                self.subs[st["name"]] = (st["params"], st["body"],
                                         st["lineno"])
            else:
                self.exec_line(st["text"], st["lineno"])

    def exec_line(self, text: str, lineno: int):
        # raw: G-code をそのまま
        m = re.fullmatch(r"raw\s*:\s*(.+)", text)
        if m:
            self.lines.append(m.group(1) + " ; raw (script)")
            return
        # 状態設定 key: 式
        m = re.fullmatch(rf"({_IDENT})\s*:\s*(.+)", text)
        if m and m.group(1) in STATE_KEYS:
            self.set_state(m.group(1),
                           self.eval_num(m.group(2), lineno), lineno)
            return
        # 代入 (z は現在高さの設定)
        m = re.fullmatch(rf"({_IDENT})\s*(\+|-|\*|/)?=\s*(.+)", text)
        if m and not m.group(3).startswith("="):
            name, op, expr = m.group(1), m.group(2), m.group(3)
            if name in ("lw", "lh", "flh"):
                raise _err(lineno, f"'{name}' には代入できません "
                                   "(現在位置は move / line で動かします)")
            value = self.eval_num(expr, lineno)
            if op:
                cur = (self.z_set if name == "z" and self.z_set is not None
                       else self.pos[2] if name == "z" and self.pos
                       else self.env.get(name))
                if cur is None:
                    raise _err(lineno, f"'{name}' が未定義です")
                value = {"+" : cur + value, "-": cur - value,
                         "*": cur * value, "/": cur / value}[op]
            if name == "z":
                self.z_set = value
            else:
                if name in ost._EXPR_NS:
                    raise _err(lineno, f"'{name}' は組み込みの名前です")
                self.env[name] = value
            return
        # コマンド / サブルーチン呼び出し
        m = re.match(rf"({_IDENT})\s*\(", text)
        if m:
            open_at = m.end() - 1
            depth = 0
            close_at = -1
            for i in range(open_at, len(text)):
                if text[i] == "(":
                    depth += 1
                elif text[i] == ")":
                    depth -= 1
                    if depth == 0:
                        close_at = i
                        break
            if close_at < 0 or text[close_at + 1:].strip():
                raise _err(lineno, f"呼び出しの形が不正です: {text}")
            name, inner = m.group(1), text[open_at + 1:close_at]
            if name in self.subs:
                self.call_sub(name, inner, lineno)
            else:
                self.call_command(name, inner, lineno)
            return
        raise _err(lineno, f"解釈できません: {text}")

    def call_sub(self, name: str, inner: str, lineno: int):
        params, body, _defline = self.subs[name]
        arg_texts = [a.strip() for a in _split_top(inner)] \
            if inner.strip() else []
        if len(arg_texts) != len(params):
            raise _err(lineno, f"{name} の引数は {len(params)} 個です "
                               f"(実際 {len(arg_texts)})")
        values = [self.eval_num(t, lineno) for t in arg_texts]
        if self.call_depth >= MAX_CALL_DEPTH:
            raise _err(lineno, "サブルーチンの再帰が深すぎます")
        saved = {p: self.env.get(p) for p in params}
        self.env.update(zip(params, values))
        self.call_depth += 1
        try:
            self.exec_block(body)
        finally:
            self.call_depth -= 1
            for p, v in saved.items():
                if v is None:
                    self.env.pop(p, None)
                else:
                    self.env[p] = v

    # ---- 全体
    def run(self, lines, env: dict | None = None,
            funcs: dict | None = None):
        """lines: [(lineno, indent, text), ...] → (body, stats)。"""
        self.env.update(env or {})
        for name, spec in (funcs or {}).items():
            self.funcs[name] = (list(spec[0]), str(spec[1]))
        stmts, i = _parse_block(lines, 0, -1)
        if i != len(lines):
            raise _err(lines[i][0], "インデントが不正です")
        s = self.s
        self.lines.append("; === BODY generated by script_gcode.py ===")
        self.lines.append("G90 ; absolute XYZ")
        self.lines.append("M83 ; relative E (Bambu native style)"
                          if s.native_style else "M82 ; absolute E")
        self.lines.append("G92 E0")
        if s.native_style:
            if s.object_id is not None:
                self.lines.append(f"; OBJECT_ID: {s.object_id}")
            self.lines.append("; FEATURE: Outer wall")
            self.lines.append(f"; LINE_WIDTH: {base._fmt_num(s.line_width)}")
        self.checkpoints.append((len(self.lines), 0.0))
        self.exec_block(stmts)
        if self.segments == 0:
            raise ScriptError("押し出しが1つもありません "
                              "(line / rect / ring を書いてください)")
        self._insert_progress()
        self._finish()
        if not s.native_style:
            self.lines.append("M83 ; restore relative E "
                              "(Bambu convention, for the end gcode)")
        filament = self.e + (self.retract_len if self.retracted else 0.0)
        stats = {"segments": self.segments, "path_mm": self.path_mm,
                 "filament_mm": filament,
                 "filament_g": filament * s.filament_area
                 * s.filament_density / 1000.0,
                 "z_min": self.z_min or 0.0, "z_max": self.z_max,
                 "layers": self.layer_count,
                 "max_volumetric_mm3s": self.max_vol,
                 "est_time_sec": self.est_time,
                 "warnings": self.warnings}
        return "\n".join(self.lines) + "\n", stats

    def _finish(self):
        """終了シーケンス (ワイプ+らせんホップ、onestroke と同じ方式)。"""
        s = self.s
        ex, ey, ez = self.pos
        dx = dy = 0.0
        if self.prev_xy is not None:
            dx, dy = ex - self.prev_xy[0], ey - self.prev_xy[1]
        dl = math.hypot(dx, dy)
        speed = self.speed if self.speed is not None else s.print_speed
        if not self.retracted:
            wipe_total = min(0.6, self.retract_len)
            wiped = False
            if dl > 1e-6:
                ux, uy = dx / dl, dy / dl
                wx, wy = ex, ey
                for _ in range(3):
                    wx += ux * 1.2
                    wy += uy * 1.2
                    self.e -= wipe_total / 3
                    bx, by = self._bed_xy(wx, wy)
                    self.lines.append(
                        f"G1 X{bx:.3f} Y{by:.3f} Z{ez:.3f} "
                        f"{self._e_str()} F{speed * 60:.0f} ; wipe (end)")
                ex, ey = wx, wy
                wiped = True
            rest = self.retract_len - (wipe_total if wiped else 0.0)
            if rest > 1e-9:
                self.e -= rest
                self.lines.append(
                    f"G1 {self._e_str()} F{s.retract_speed * 60:.0f} "
                    "; retract (end)")
            self.retracted = True
        a0 = math.atan2(dy, dx) if dl > 1e-6 else 0.0
        cxh, cyh = ex - math.cos(a0), ey - math.sin(a0)
        for k in range(1, 9):
            a = a0 + k * math.pi / 4
            bx, by = self._bed_xy(cxh + math.cos(a), cyh + math.sin(a))
            self.lines.append(
                f"G1 X{bx:.3f} Y{by:.3f} Z{ez + 2.0 * k / 8:.3f} "
                "F3000 ; spiral lift (end)")


def build_script_body(model: dict, s: Settings, absolute: bool = False,
                      speed_factor: float = 1.0):
    """model {"type":"script","lines":[[lineno,indent,text],...],
    "vars":{...}} → (body, stats)。"""
    lines = [(int(ln), int(ind), str(t)) for ln, ind, t in model["lines"]]
    machine = ScriptMachine(s, absolute=absolute,
                            speed_factor=speed_factor)
    return machine.run(lines, env=model.get("vars") or {},
                       funcs=model.get("funcs") or {})
