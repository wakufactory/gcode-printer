#!/usr/bin/env python3
"""ピクセルアート画像 -> lace_gcode 用ドットパターンテキスト変換。

昨日の羊 (IMG_8707) の一回限りの抽出を汎用化したもの。
元画像が拡大・縮小されて格子が整数ピクセルに乗っていない場合
(小数ピッチ) でも当たるように、ピッチとオフセットを小数で探索する。

方法:
  1. 色を --colors 色に量子化する (決定的 k-means)。
     最も多い色を背景 = 0、残りを頻度順に 1..n とする。
  2. ピッチ候補ごとに、色の変わり目の列/行プロファイルから
     オフセット候補を出し、「セル内の均一さ」(多数派の割合の平均)
     で採点する。粗い探索はセルの縁を除いて測り (JPEG のぼやけと
     0.1px 単位のずれに鈍くするため)、候補を全セル採点で精密化する。
     格子の外に塗りが残る分は減点する。約数ピッチ (p/2 等) も
     同じ点になるので、最高点に近い中で一番大きいピッチを採用する。
  3. 各セルは多数派の色で判定し、周囲の空行・空列を切り取る。

使い方:
  python3 image_to_dots.py photo.jpg --out patterns/photo.txt
  python3 image_to_dots.py art.png --colors 3 --preview art_recon.png
  python3 image_to_dots.py art.png --cols 114        # 列数が分かっている場合
  python3 image_to_dots.py art.png --pitch 7.3 --offset 3.1,5.7

依存: numpy, Pillow
"""
import argparse
import os
import sys
from pathlib import Path

# 依存は numpy / Pillow。システム python3 に無い環境 (Mac 等) では、
# サーバー起動用にリポジトリ直下へ作られる .venv の python で
# 自分自身を実行し直す。lace_gcode.py と同じ流儀
# (.venv には start.sh が numpy / Pillow も入れる)
try:
    import numpy as np
    from PIL import Image
except ImportError:
    _venv_py = Path(__file__).resolve().parent.parent / ".venv" / "bin" / "python"
    # .venv/bin/python は実体がシステム python への symlink なので、
    # resolve() せずパス文字列で比べる
    if (_venv_py.exists()
            and Path(sys.executable).absolute() != _venv_py.absolute()
            and not os.environ.get("IMAGE_TO_DOTS_REEXEC")):
        os.environ["IMAGE_TO_DOTS_REEXEC"] = "1"
        os.execv(str(_venv_py), [str(_venv_py), *sys.argv])
    sys.exit("error: numpy / Pillow がありません。リポジトリ直下で一度 "
             "./start.sh を実行して .venv を作るか、"
             "pip install numpy Pillow してください")


# ---------- 色の量子化 ----------

def quantize(img, n_colors):
    """決定的 k-means で n_colors 色に量子化し、ラベル画像とパレットを返す。"""
    h, w, _ = img.shape
    px = img.reshape(-1, 3).astype(np.float64)
    # 初期中心: 輝度順に等間隔サンプル (決定的)
    order = np.argsort(px.mean(axis=1))
    idx = order[np.linspace(0, len(px) - 1, n_colors * 40).astype(int)]
    centers = []
    for i in idx:  # 離れた色を順に拾う
        c = px[i]
        if all(np.sum((c - o) ** 2) > 30 ** 2 for o in centers):
            centers.append(c)
        if len(centers) == n_colors:
            break
    while len(centers) < n_colors:  # 足りなければ末尾から補う
        centers.append(px[order[-1 - len(centers)]])
    centers = np.array(centers)
    # 学習はサブサンプルで、全画素への割当ては最後に一度だけ
    sample = px[:: max(1, len(px) // 60000)]
    for _ in range(50):
        d = ((sample[:, None, :] - centers[None]) ** 2).sum(axis=2)
        lab = d.argmin(axis=1)
        new = centers.copy()
        for k in range(n_colors):
            if np.any(lab == k):
                new[k] = sample[lab == k].mean(axis=0)
        if np.allclose(new, centers):
            centers = new
            break
        centers = new
    d = ((px[:, None, :] - centers[None]) ** 2).sum(axis=2)
    labels = d.argmin(axis=1).reshape(h, w)
    return labels, centers


# ---------- 格子探索 ----------

class GridScorer:
    def __init__(self, labels, n_colors):
        self.labels = labels
        self.h, self.w = labels.shape
        self.n = n_colors
        # 色ごとの積分画像
        self.integrals = []
        for k in range(n_colors):
            m = (labels == k).astype(np.float64)
            ii = np.zeros((self.h + 1, self.w + 1))
            ii[1:, 1:] = m.cumsum(0).cumsum(1)
            self.integrals.append(ii)
        # 背景 (最頻色) 以外の積分画像: 格子外に残る塗りの減点用
        bg = int(np.bincount(labels.ravel(), minlength=n_colors).argmax())
        m = (labels != bg).astype(np.float64)
        self.nonbg_total = m.sum()
        self.nonbg_integral = np.zeros((self.h + 1, self.w + 1))
        self.nonbg_integral[1:, 1:] = m.cumsum(0).cumsum(1)
        # 色の変わり目プロファイル (列/行ごとの変化率)
        self.edge_x = np.zeros(self.w)
        self.edge_x[1:] = (labels[:, 1:] != labels[:, :-1]).mean(axis=0)
        self.edge_y = np.zeros(self.h)
        self.edge_y[1:] = (labels[1:] != labels[:-1]).mean(axis=1)

    def _bounds(self, length, p, off):
        n = int(np.floor((length - off) / p)) + 1
        b = np.round(off + np.arange(n) * p).astype(int)
        return np.clip(b, 0, length)

    def score(self, p, ox, oy, inset=0.0):
        """セル均一さ = 各セルの多数派割合の平均。

        inset > 0 だとセルの縁を除いて測る。粗い探索では縁の JPEG
        ぼやけと 0.1px 単位のずれに鈍くするため inset を使い、
        候補の精密化と最終判定では全セル (inset=0) で測る
        (内側だけだとピッチを少し大きく外しても満点になる)。
        """
        nx = int(np.floor((self.w - ox) / p))
        ny = int(np.floor((self.h - oy) / p))
        if nx < 3 or ny < 3:
            return -1.0
        xs0 = np.clip(np.round(ox + (np.arange(nx) + inset) * p).astype(int), 0, self.w)
        xs1 = np.clip(np.round(ox + (np.arange(nx) + 1 - inset) * p).astype(int), 0, self.w)
        ys0 = np.clip(np.round(oy + (np.arange(ny) + inset) * p).astype(int), 0, self.h)
        ys1 = np.clip(np.round(oy + (np.arange(ny) + 1 - inset) * p).astype(int), 0, self.h)
        area = (ys1 - ys0)[:, None] * (xs1 - xs0)[None, :]
        best = np.zeros(area.shape)
        for ii in self.integrals:
            s = (ii[np.ix_(ys1, xs1)] - ii[np.ix_(ys0, xs1)]
                 - ii[np.ix_(ys1, xs0)] + ii[np.ix_(ys0, xs0)])
            best = np.maximum(best, s)
        purity = float((best / np.maximum(area, 1)).mean())
        # 格子の外に塗りが残る分を減点する (端の行・列を落として
        # 満点になる格子を防ぐ。余白だけが外なら減点なし)
        if self.nonbg_total > 0:
            x0 = int(np.clip(round(ox), 0, self.w))
            x1 = int(np.clip(round(ox + nx * p), 0, self.w))
            y0 = int(np.clip(round(oy), 0, self.h))
            y1 = int(np.clip(round(oy + ny * p), 0, self.h))
            ii = self.nonbg_integral
            covered = ii[y1, x1] - ii[y0, x1] - ii[y1, x0] + ii[y0, x0]
            purity -= 1.0 - covered / self.nonbg_total
        return purity

    def _best_offset(self, edge, length, p):
        """変わり目プロファイルでオフセット候補を 1 つ出す。"""
        offs = np.arange(0, p, 0.25)
        vals = []
        for off in offs:
            b = self._bounds(length, p, off)
            b = b[(b > 0) & (b < length)]
            vals.append(edge[b].mean() if len(b) else 0.0)
        return float(offs[int(np.argmax(vals))])

    def _refine(self, p, ox, oy):
        """全セル均一さでピッチとオフセットを山登り精密化する。"""
        s = self.score(p, ox, oy)
        for step_p, step_o in ((0.02, 0.2), (0.005, 0.05), (0.001, 0.01)):
            improved = True
            while improved:
                improved = False
                for dp in (-step_p, 0.0, step_p):
                    for dx in (-step_o, 0.0, step_o):
                        for dy in (-step_o, 0.0, step_o):
                            if dp == dx == dy == 0:
                                continue
                            ns = self.score(p + dp, ox + dx, oy + dy)
                            if ns > s + 1e-9:
                                s, p, ox, oy = ns, p + dp, ox + dx, oy + dy
                                improved = True
        return s, p, ox, oy

    def search(self, p_min=3.0, p_max=40.0):
        # 粗い探索: 縁を除いた均一さで候補ピッチを集める
        results = []
        for p in np.arange(p_min, p_max + 1e-9, 0.05):
            ox = self._best_offset(self.edge_x, self.w, p)
            oy = self._best_offset(self.edge_y, self.h, p)
            best = (-1.0, ox, oy)
            for dx in (-0.5, 0.0, 0.5):
                for dy in (-0.5, 0.0, 0.5):
                    s = self.score(p, ox + dx, oy + dy, inset=0.18)
                    if s > best[0]:
                        best = (s, ox + dx, oy + dy)
            results.append((best[0], float(p), best[1], best[2]))
        # 点の高い順に、近すぎない候補を拾って全セル採点で精密化する
        candidates = []
        for r in sorted(results, reverse=True):
            if all(abs(r[1] - c[1]) > 0.15 for c in candidates):
                candidates.append(r)
            if len(candidates) >= 20:
                break
        refined = [self._refine(p, ox, oy) for _, p, ox, oy in candidates]
        top = max(r[0] for r in refined)
        # 約数ピッチ (p/2 等) も同点になるので、最高点に近い中で一番大きいピッチ
        s, p, ox, oy = max((r for r in refined if r[0] >= top - 0.0015),
                           key=lambda r: r[1])
        return s, p, ox % p, oy % p

    def extract(self, p, ox, oy):
        """各セルの多数派ラベルを返す。"""
        xs = self._bounds(self.w, p, ox)
        ys = self._bounds(self.h, p, oy)
        counts = []
        for ii in self.integrals:
            counts.append(ii[np.ix_(ys[1:], xs[1:])] - ii[np.ix_(ys[:-1], xs[1:])]
                          - ii[np.ix_(ys[1:], xs[:-1])] + ii[np.ix_(ys[:-1], xs[:-1])])
        return np.argmax(np.stack(counts), axis=0)


# ---------- メイン ----------

def main():
    ap = argparse.ArgumentParser(description="ピクセルアート画像をドットパターンに変換")
    ap.add_argument("image")
    ap.add_argument("--out", help="出力テキスト (省略時は標準出力)")
    ap.add_argument("--colors", type=int, default=2, help="色数 (背景込み、既定 2)")
    ap.add_argument("--pitch", type=float, help="ピッチ px を直接指定 (探索しない)")
    ap.add_argument("--offset", help="オフセット 'ox,oy' px (--pitch と併用)")
    ap.add_argument("--cols", type=int, help="列数を指定 (ピッチ = 画像幅 / 列数)")
    ap.add_argument("--no-trim", action="store_true", help="周囲の空行・空列を残す")
    ap.add_argument("--preview", help="再構成プレビュー PNG の出力先")
    args = ap.parse_args()

    img = np.asarray(Image.open(args.image).convert("RGB"))
    labels, centers = quantize(img, args.colors)
    scorer = GridScorer(labels, args.colors)

    if args.pitch:
        p = args.pitch
        ox, oy = (float(v) for v in args.offset.split(",")) if args.offset else (0.0, 0.0)
        s = scorer.score(p, ox, oy)
    elif args.cols:
        p = img.shape[1] / args.cols
        ox = scorer._best_offset(scorer.edge_x, scorer.w, p)
        oy = scorer._best_offset(scorer.edge_y, scorer.h, p)
        s = scorer.score(p, ox, oy)
    else:
        s, p, ox, oy = scorer.search()

    cells = scorer.extract(p, ox, oy)
    # 背景 = 最頻色 -> 0、残りは頻度順に 1..n
    freq = np.bincount(cells.ravel(), minlength=args.colors)
    order = np.argsort(-freq)
    remap = {int(order[0]): 0}
    for i, k in enumerate(order[1:], start=1):
        remap[int(k)] = i
    grid = np.vectorize(remap.get)(cells)

    if not args.no_trim:
        rows = np.where(grid.any(axis=1))[0]
        cols = np.where(grid.any(axis=0))[0]
        if len(rows) and len(cols):
            grid = grid[rows[0]:rows[-1] + 1, cols[0]:cols[-1] + 1]

    print(f"pitch={p:.3f}px offset=({ox:.2f},{oy:.2f}) 均一さ={s:.4f} "
          f"格子={grid.shape[1]}x{grid.shape[0]} 塗り={int((grid > 0).sum())}",
          file=sys.stderr)
    for k in order:
        c = centers[k].round().astype(int)
        print(f"  {remap[int(k)]}: rgb({c[0]},{c[1]},{c[2]}) {freq[k]}セル",
              file=sys.stderr)
    if s < 0.98:
        print("警告: 均一さが低いので、格子が当たっていない可能性があります。"
              "--cols / --pitch の指定を試してください。", file=sys.stderr)

    if grid.max() <= 9:
        lines = ["".join(str(v) for v in row) for row in grid]
    else:
        lines = [",".join(str(v) for v in row) for row in grid]
    text = "\n".join(lines) + "\n"
    if args.out:
        with open(args.out, "w") as f:
            f.write(text)
        print(f"-> {args.out}", file=sys.stderr)
    else:
        sys.stdout.write(text)

    if args.preview:
        palette = np.zeros((args.colors, 3), dtype=np.uint8)
        for k in range(args.colors):
            palette[remap[k]] = centers[k].round()
        small = palette[grid]
        scale = max(1, 1024 // max(grid.shape))
        Image.fromarray(small).resize(
            (grid.shape[1] * scale, grid.shape[0] * scale),
            Image.NEAREST).save(args.preview)
        print(f"-> {args.preview}", file=sys.stderr)


if __name__ == "__main__":
    main()
