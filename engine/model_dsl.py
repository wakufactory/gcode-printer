#!/usr/bin/env python3
"""モデルソース言語 (DSL) → JSON 変換器。

人間が手で書くための小さな言語を、エンジン (gcode_model.py) が
読む JSON 形式に変換する。文法は MODEL_DSL.md を参照。
エンジン側は従来どおり JSON だけを受ける。

使い方 (CLI):
  python3 model_dsl.py model.gmodel            # {"model":..., "options":...} を表示
  python3 model_dsl.py model.gmodel --out m.json
"""

from __future__ import annotations

import json
import math
import re
import sys
from pathlib import Path

import contour_to_gcode as base
import onestroke_gcode as ost

RESERVED = {"z", "t", "theta", "h"}
MAX_EXPAND_DEPTH = 10

# キーの種類: "formula" (式として渡す), "num" (その場で評価),
# "str" (裸の単語), "bool" (true/false)
MODEL_KEYS = {
    "revolve": {"h_max": "num", "seg": "num", "steps_per_turn": "num",
                "r": "formula", "r_in": "formula", "exp": "formula",
                "exp_in": "formula", "cx": "formula", "cy": "formula",
                "rot": "formula"},
    "curve": {"turns": "num", "dense_per_turn": "num", "seg_len": "num",
              "x": "formula", "y": "formula"},
    "strand": {"h_max": "num", "dz": "num", "h_min": "num",
               "x": "formula", "y": "formula"},
}
REQUIRED_KEYS = {"revolve": ("h_max", "r"), "curve": ("turns", "x", "y"),
                 "strand": ("h_max", "x", "y")}
PRINT_KEYS = {"mode": "str", "infill": "str", "seam": "str",
              "pitch": "num", "walls": "num", "brim": "num",
              "base_grid": "num", "speed_factor": "num",
              "speed_slope": "num", "flow_factor": "num",
              "fade_mm": "num", "no_base": "bool", "absolute": "bool"}
STR_CHOICES = {"mode": ("spiral", "layered"),
               "infill": ("none", "solid", "disk"),
               "seam": ("back", "corner")}
BLOCK_KINDS = ("revolve", "curve", "strand", "points", "layers", "parts",
               "script", "print")

_IDENT = r"[A-Za-z_]\w*"
_NUM_RE = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")


class DslError(ValueError):
    """行番号つきの文法エラー。"""


def _err(lineno: int, msg: str) -> DslError:
    return DslError(f"{lineno}行目: {msg}")


# ---------------------------------------------------------------- 式まわり
class Context:
    def __init__(self):
        self.vars: dict[str, float] = {}
        self.funcs: dict[str, tuple[list[str], str, int]] = {}
        self.macros: dict[str, tuple[list[str], list, int]] = {}
        self._call_depth = 0

    def check_name(self, name: str, lineno: int):
        if name in RESERVED:
            raise _err(lineno, f"'{name}' は式の変数として予約されています")
        if name in ost._EXPR_NS:
            raise _err(lineno, f"'{name}' は組み込みの名前です")

    def eval_num(self, text: str, lineno: int) -> float:
        ns = dict(ost._EXPR_NS)
        ns.update(self.vars)
        for fname, (params, body, _ln) in self.funcs.items():
            ns[fname] = self._make_callable(fname, params, body)
        if "?" in text:
            text = ost._translate_ternary(text)
        try:
            v = eval(text, {"__builtins__": {}}, ns)  # noqa: S307 (自分の式のみ)
        except NameError as e:
            raise _err(lineno, f"未定義の名前があります: {e}") from e
        except Exception as e:  # noqa: BLE001
            raise _err(lineno, f"式を評価できません ({text}): {e}") from e
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise _err(lineno, f"数値が必要です: {text}")
        return float(v)

    def _make_callable(self, fname, params, body):
        def call(*args):
            if len(args) != len(params):
                raise ValueError(
                    f"{fname} の引数は {len(params)} 個です (実際 {len(args)})")
            self._call_depth += 1
            try:
                if self._call_depth > MAX_EXPAND_DEPTH:
                    raise ValueError("式マクロの再帰が深すぎます")
                ns = dict(ost._EXPR_NS)
                ns.update(self.vars)
                ns.update(dict(zip(params, args)))
                for n2, (p2, b2, _l) in self.funcs.items():
                    if n2 != fname:
                        ns[n2] = self._make_callable(n2, p2, b2)
                b = ost._translate_ternary(body) if "?" in body else body
                return float(eval(b, {"__builtins__": {}}, ns))
            finally:
                self._call_depth -= 1
        return call

    def expand_formula(self, text: str, lineno: int) -> str:
        """式キー用: 式マクロと定数変数をテキスト展開する。"""
        out = text
        for _ in range(MAX_EXPAND_DEPTH):
            new = self._expand_funcs_once(out, lineno)
            new = self._expand_vars(new)
            if new == out:
                break
            out = new
        else:
            raise _err(lineno, "式マクロの展開が終わりません (再帰?)")
        return out.strip()

    def _expand_vars(self, text: str) -> str:
        for name, value in self.vars.items():
            # 後ろに単語文字が続く場合は別の名前の一部なので置換しない
            # (a と a1 が両方あるとき a1 の a を置換してしまうため)
            text = re.sub(rf"(?<![\w]){re.escape(name)}(?![\w]|\s*\()",
                          repr(value), text)
        return text

    def _expand_funcs_once(self, text: str, lineno: int) -> str:
        for fname, (params, body, _ln) in self.funcs.items():
            pat = re.compile(rf"(?<![\w]){re.escape(fname)}\s*\(")
            pos = 0
            while True:
                m = pat.search(text, pos)
                if not m:
                    break
                open_at = m.end() - 1
                close_at = _match_paren(text, open_at)
                if close_at < 0:
                    raise _err(lineno, f"{fname}(...) の括弧が閉じていません")
                inner = text[open_at + 1:close_at]
                args = [a.strip() for a in _split_top(inner)] if inner.strip() else []
                if len(args) != len(params):
                    raise _err(lineno, f"{fname} の引数は {len(params)} 個です"
                                       f" (実際 {len(args)})")
                expanded = body
                for p, a in zip(params, args):
                    expanded = re.sub(rf"(?<![\w]){re.escape(p)}(?![\w])",
                                      f"({a})", expanded)
                text = text[:m.start()] + f"({expanded})" + text[close_at + 1:]
                pos = m.start() + len(expanded) + 2
        return text


def _match_paren(text: str, open_at: int) -> int:
    depth = 0
    for i in range(open_at, len(text)):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _split_top(text: str, sep: str = ",") -> list[str]:
    """括弧の深さ 0 の区切りで分割する。"""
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
    """`名前=式` なら (名前, 式)、そうでなければ (None, 式全体)。"""
    depth = 0
    for i, ch in enumerate(arg):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "=" and depth == 0:
            name = arg[:i].strip()
            if re.fullmatch(_IDENT, name):
                return name, arg[i + 1:].strip()
            return None, arg
    return None, arg


# ---------------------------------------------------------------- 行の処理
def _logical_lines(text: str):
    """物理行 → 論理行 (行番号, インデント, 内容) の列。

    コメント (# 以降) は物理行ごとに先に除く。内容が空の行は
    無視する。行末が \\ の行は次の行に継続する (継続行の
    インデントは無視され、論理行の行番号とインデントは
    最初の行のものになる)。空行は継続を妨げない。
    """
    lines = []
    buf = None  # (lineno, indent, content) 継続中の論理行
    for lineno, raw in enumerate(text.splitlines(), 1):
        no_comment = raw.split("#", 1)[0]
        if not no_comment.strip():
            continue
        expanded = no_comment.expandtabs(4)
        indent = len(expanded) - len(expanded.lstrip(" "))
        content = expanded.strip()
        if content.endswith("\\"):
            part = content[:-1]
            if buf is None:
                buf = (lineno, indent, part)
            else:
                buf = (buf[0], buf[1], buf[2] + part)
            continue
        if buf is not None:
            lines.append((buf[0], buf[1], buf[2] + content))
            buf = None
        else:
            lines.append((lineno, indent, content))
    if buf is not None:
        raise _err(buf[0], "行末の \\ の後に続く行がありません")
    return lines


def _collect_body(lines, i, parent_indent):
    body = []
    while i < len(lines) and lines[i][1] > parent_indent:
        body.append(lines[i])
        i += 1
    return body, i


# ---------------------------------------------------------------- ブロック解釈
def _convert_value(kind_of: str, raw: str, ctx: Context, lineno: int,
                   key: str):
    if kind_of == "formula":
        expanded = ctx.expand_formula(raw, lineno)
        if _NUM_RE.fullmatch(expanded):
            return float(expanded)
        return expanded
    if kind_of == "num":
        return ctx.eval_num(raw, lineno)
    if kind_of == "str":
        choices = STR_CHOICES.get(key)
        if choices and raw not in choices:
            raise _err(lineno, f"{key} は {' / '.join(choices)} のいずれかです"
                               f" (実際: {raw})")
        return raw
    if kind_of == "bool":
        low = raw.lower()
        if low in ("true", "yes", "1"):
            return True
        if low in ("false", "no", "0"):
            return False
        raise _err(lineno, f"{key} は true / false で書いてください")
    raise AssertionError(kind_of)


def _parse_fields(kind: str, body, ctx: Context, table: dict) -> dict:
    out = {}
    for lineno, _ind, text in body:
        m = re.fullmatch(rf"({_IDENT})\s*:\s*(.+)", text)
        if not m:
            raise _err(lineno, f"'キー: 値' の形で書いてください: {text}")
        key, raw = m.group(1), m.group(2).strip()
        if key not in table:
            raise _err(lineno, f"{kind} に未知のキー '{key}' です")
        out[key] = _convert_value(table[key], raw, ctx, lineno, key)
    for req in REQUIRED_KEYS.get(kind, ()):
        if req not in out:
            raise _err(body[0][0] if body else 1,
                       f"{kind} には '{req}' が必要です")
    return out


def _parse_points(body, ctx: Context) -> dict:
    pts = []
    for lineno, _ind, text in body:
        row = text[1:].strip() if text.startswith("-") else text
        parts = [p.strip() for p in _split_top(row)]
        if len(parts) not in (2, 3):
            raise _err(lineno, f"点は 'x, y' または 'x, y, z' です: {text}")
        pts.append([ctx.eval_num(p, lineno) for p in parts])
    if not pts:
        raise _err(body[0][0] if body else 1, "points が空です")
    return {"type": "points", "points": pts}


def _parse_call(text: str, lineno: int):
    """`名前(...)` と、続く ` hole(...)` などを切り分ける。"""
    m = re.match(rf"({_IDENT})\s*\(", text)
    if not m:
        raise _err(lineno, f"図形の呼び出しで書いてください: {text}")
    open_at = m.end() - 1
    close_at = _match_paren(text, open_at)
    if close_at < 0:
        raise _err(lineno, "括弧が閉じていません")
    return m.group(1), text[open_at + 1:close_at], text[close_at + 1:].strip()


def _call_args(inner: str, ctx: Context, lineno: int):
    pos, kw = [], {}
    if inner.strip():
        for arg in _split_top(inner):
            name, value = _split_kw(arg.strip())
            if name is None:
                pos.append(ctx.eval_num(value, lineno))
            else:
                kw[name] = ctx.eval_num(value, lineno)
    return pos, kw


def _rotate(pts, deg: float):
    if not deg:
        return pts
    a = math.radians(deg)
    c, s = math.cos(a), math.sin(a)
    return [[x * c - y * s, x * s + y * c] for x, y in pts]


def _parse_layers(body, ctx: Context) -> dict:
    layers = []
    seg_default = 128
    for lineno, _ind, text in body:
        fm = re.fullmatch(rf"({_IDENT})\s*:\s*(.+)", text)
        if fm and fm.group(1) == "seg":
            seg_default = int(ctx.eval_num(fm.group(2), lineno))
            continue
        name, inner, rest = _parse_call(text, lineno)
        hole_pts = None
        if rest:
            hname, hinner, hrest = _parse_call(rest, lineno)
            if hname != "hole" or hrest:
                raise _err(lineno, f"後ろに書けるのは hole(...) だけです: {rest}")
            hole_pts = _poly_points(hinner, ctx, lineno)
        if name == "ring":
            pos, kw = _call_args(inner, ctx, lineno)
            r = kw.get("r", pos[0] if pos else None)
            if r is None:
                raise _err(lineno, "ring には半径 r が必要です")
            exp = kw.get("exp", 2.0)
            rot = kw.get("rot", 0.0)
            seg = int(kw.get("seg", seg_default))
            pts = [[float(x), float(y)] for x, y in
                   base.superellipse_points(r, r, exp, rot, seg)]
            layer = {"points": pts}
            hole_r = kw.get("hole")
            if hole_r is not None:
                exp_in = kw.get("exp_in", exp)
                layer["holes"] = [[[float(x), float(y)] for x, y in
                                   base.superellipse_points(
                                       hole_r, hole_r, exp_in, rot, seg)]]
            if hole_pts is not None:
                layer.setdefault("holes", []).append(hole_pts)
            layers.append(layer)
        elif name == "rect":
            pos, kw = _call_args(inner, ctx, lineno)
            w = kw.get("w", pos[0] if len(pos) > 0 else None)
            h = kw.get("h", pos[1] if len(pos) > 1 else None)
            if w is None or h is None:
                raise _err(lineno, "rect には w と h が必要です")
            rot = kw.get("rot", 0.0)
            pts = _rotate([[-w / 2, -h / 2], [w / 2, -h / 2],
                           [w / 2, h / 2], [-w / 2, h / 2]], rot)
            layer = {"points": pts}
            if "hole_w" in kw or "hole_h" in kw:
                hw = kw.get("hole_w", w)
                hh = kw.get("hole_h", h)
                layer["holes"] = [_rotate(
                    [[-hw / 2, -hh / 2], [hw / 2, -hh / 2],
                     [hw / 2, hh / 2], [-hw / 2, hh / 2]], rot)]
            if hole_pts is not None:
                layer.setdefault("holes", []).append(hole_pts)
            layers.append(layer)
        elif name == "poly":
            layer = {"points": _poly_points(inner, ctx, lineno)}
            if hole_pts is not None:
                layer["holes"] = [hole_pts]
            layers.append(layer)
        else:
            raise _err(lineno, f"未知の図形 '{name}' です (ring / rect / poly)")
    if not layers:
        raise _err(body[0][0] if body else 1, "layers が空です")
    return {"type": "layers", "layers": layers}


def _poly_points(inner: str, ctx: Context, lineno: int):
    pts = []
    for pair in _split_top(inner, ";"):
        xy = [p.strip() for p in _split_top(pair)]
        if len(xy) != 2:
            raise _err(lineno, f"点は 'x, y' の組で書いてください: {pair}")
        pts.append([ctx.eval_num(xy[0], lineno), ctx.eval_num(xy[1], lineno)])
    if len(pts) < 3:
        raise _err(lineno, "多角形には3点以上が必要です")
    return pts


def _parse_parts(body, ctx: Context) -> dict:
    """parts: の本体。各 part は1段深い revolve: ブロックで、
    revolve のキーに加えて at (配置 x, y) と z0 (開始高さ) を持てる。"""
    if not body:
        raise _err(1, "parts が空です")
    head_indent = min(ind for _ln, ind, _t in body)
    groups: list[tuple[int, list]] = []
    cur = None
    for lineno, ind, text in body:
        if ind == head_indent:
            if not re.fullmatch(r"revolve\s*:", text):
                raise _err(lineno, "parts の中には revolve: ブロックだけ"
                                   "書けます (フィールドはもう1段深く)")
            cur = (lineno, [])
            groups.append(cur)
        else:
            if cur is None:
                raise _err(lineno, "parts の先頭は revolve: ブロックです")
            cur[1].append((lineno, ind, text))
    table = dict(MODEL_KEYS["revolve"])
    table["h0"] = "num"
    parts = []
    for _head_lineno, fields in groups:
        part: dict = {}
        rest = []
        for lineno, ind, text in fields:
            m = re.fullmatch(rf"({_IDENT})\s*:\s*(.+)", text)
            if m and m.group(1) == "at":
                xy = [p.strip() for p in _split_top(m.group(2))]
                if len(xy) != 2:
                    raise _err(lineno, "at は 'x, y' で書いてください")
                part["at"] = [ctx.eval_num(xy[0], lineno),
                              ctx.eval_num(xy[1], lineno)]
            else:
                rest.append((lineno, ind, text))
        part.update(_parse_fields("revolve", rest, ctx, table))
        parts.append(part)
    return {"type": "parts", "parts": parts}


def _parse_script(body, ctx: Context) -> dict:
    """script: 本体は文の列としてそのまま渡す (実行はエンジン側)。

    トップレベルの定数と式マクロは初期環境として一緒に渡す。
    インデントはブロック内最小値を 0 に正規化する。
    """
    if not body:
        raise _err(1, "script が空です")
    base_indent = min(ind for _ln, ind, _t in body)
    lines = [[ln, ind - base_indent, text] for ln, ind, text in body]
    return {"type": "script", "lines": lines,
            "vars": dict(ctx.vars),
            "funcs": {n: [p, b] for n, (p, b, _ln) in ctx.funcs.items()}}


def _parse_model_block(kind: str, body, ctx: Context) -> dict:
    if kind == "script":
        return _parse_script(body, ctx)
    if kind == "points":
        return _parse_points(body, ctx)
    if kind == "layers":
        return _parse_layers(body, ctx)
    if kind == "parts":
        return _parse_parts(body, ctx)
    out = _parse_fields(kind, body, ctx, MODEL_KEYS[kind])
    out["type"] = kind
    return out


def _expand_macro(name: str, arg_texts: list[str], ctx: Context,
                  lineno: int) -> dict:
    if name not in ctx.macros:
        raise _err(lineno, f"未定義のマクロ '{name}' です")
    params, body, _defline = ctx.macros[name]
    if len(arg_texts) != len(params):
        raise _err(lineno, f"{name} の引数は {len(params)} 個です"
                           f" (実際 {len(arg_texts)})")
    pairs = list(zip(params, arg_texts))

    def sub_all(t: str) -> str:
        for p, a in pairs:
            t = re.sub(rf"(?<![\w]){re.escape(p)}(?![\w])", f"({a})", t)
        return t

    substituted = []
    for blineno, bind, btext in body:
        # 'キー: 値' の行はキー側を置換しない (引数名が r のとき
        # 'r: r' の左辺まで書き換えてしまうため)
        fm = re.match(rf"^({_IDENT})(\s*:)(.*)$", btext)
        if fm:
            t = fm.group(1) + fm.group(2) + sub_all(fm.group(3))
        else:
            t = sub_all(btext)
        substituted.append((blineno, bind, t))
    if not substituted:
        raise _err(lineno, f"マクロ '{name}' の本体が空です")
    hm = re.fullmatch(r"(revolve|curve|strand|points|layers|parts|script)\s*:", substituted[0][2])
    if not hm:
        raise _err(lineno, f"マクロ '{name}' の本体はモデルブロックで"
                           "始めてください")
    return _parse_model_block(hm.group(1), substituted[1:], ctx)


# ---------------------------------------------------------------- 本体
def parse(text: str):
    """DSL テキスト → (model dict, options dict)。"""
    ctx = Context()
    lines = _logical_lines(text)
    model = None
    options: dict = {}
    i = 0
    while i < len(lines):
        lineno, indent, content = lines[i]
        if indent != 0:
            raise _err(lineno, "トップレベルの行にインデントは付きません")
        i += 1
        m = re.fullmatch(r"def\s+(" + _IDENT + r")\s*\(([^)]*)\)\s*:", content)
        if m:
            name = m.group(1)
            ctx.check_name(name, lineno)
            params = [p.strip() for p in m.group(2).split(",") if p.strip()]
            body, i = _collect_body(lines, i, 0)
            if not body:
                raise _err(lineno, f"マクロ '{name}' の本体がありません")
            ctx.macros[name] = (params, body, lineno)
            continue
        m = re.fullmatch(r"(" + _IDENT + r")\s*\(([^)]*)\)\s*=\s*(.+)", content)
        if m:
            name = m.group(1)
            ctx.check_name(name, lineno)
            params = [p.strip() for p in m.group(2).split(",") if p.strip()]
            for p in params:
                if not re.fullmatch(_IDENT, p):
                    raise _err(lineno, f"引数名が不正です: {p}")
            ctx.funcs[name] = (params, m.group(3).strip(), lineno)
            continue
        m = re.fullmatch(r"(" + _IDENT + r")\s*=\s*(.+)", content)
        if m:
            name = m.group(1)
            ctx.check_name(name, lineno)
            ctx.vars[name] = ctx.eval_num(m.group(2), lineno)
            continue
        m = re.fullmatch(r"(revolve|curve|strand|points|layers|parts|script|print)\s*:", content)
        if m:
            kind = m.group(1)
            body, i = _collect_body(lines, i, 0)
            if kind == "print":
                options.update(_parse_fields("print", body, ctx, PRINT_KEYS))
            else:
                if model is not None:
                    raise _err(lineno, "モデルはファイルに1つだけです")
                model = _parse_model_block(kind, body, ctx)
            continue
        m = re.fullmatch(r"model\s*:\s*(" + _IDENT + r")\s*\((.*)\)", content)
        if m:
            if model is not None:
                raise _err(lineno, "モデルはファイルに1つだけです")
            inner = m.group(2)
            args = [a.strip() for a in _split_top(inner)] if inner.strip() else []
            model = _expand_macro(m.group(1), args, ctx, lineno)
            continue
        raise _err(lineno, f"解釈できません: {content}")
    if model is None:
        raise DslError("モデルがありません (revolve: などのブロックか "
                       "model: マクロ(...) が必要です)")
    return model, options


def parse_source(text: str):
    """テキストが JSON ならそのまま、そうでなければ DSL として読む。"""
    stripped = text.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        return json.loads(text), {}
    return parse(text)


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("usage: model_dsl.py <model.gmodel> [--out out.json]",
              file=sys.stderr)
        return 2
    src = Path(args[0]).read_text(encoding="utf-8")
    model, options = parse_source(src)
    payload = json.dumps({"model": model, "options": options},
                         ensure_ascii=False, indent=1)
    if "--out" in args:
        Path(args[args.index("--out") + 1]).write_text(payload,
                                                       encoding="utf-8")
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
