#!/usr/bin/env python3
"""ブラウザ UI (単一 HTML)。app.py がこの文字列をそのまま配信する。

左ペインがモデリング (DSL エディタ → 素の G-code 本体の生成)、
右ペインが汎用 G-code 印刷機 (ジョブ一覧・テンプレート合成・
プレビュー・送信・カメラ)。生成した本体はジョブとして右へ渡り、
他のツールから API / ファイル読み込みで入れた本体も同じ扱いになる。
"""

UI_HTML = r"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>G-codeモデリング & プリンタ送信 (Mac ローカル)</title>
<script type="importmap">
{"imports": {
  "three": "https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js",
  "three/addons/": "https://cdn.jsdelivr.net/npm/three@0.160.0/examples/jsm/"
}}
</script>
<style>
  :root { --bd:#3a3f47; --mut:#9aa3ad; --acc:#2f7fd0; --bg:#17181c; --panel:#1e2025; --field:#23252c; --pre:#101116; }
  * { box-sizing: border-box; }
  html, body { height:100%; }
  body { font-family: -apple-system, "Hiragino Sans", sans-serif; margin:0; color:#e6e8ea; background:var(--bg); color-scheme:dark;
         display:flex; flex-direction:column; height:100vh; }
  header { display:flex; align-items:center; gap:12px; padding:10px 16px; border-bottom:1px solid var(--bd); flex-wrap:wrap; background:var(--panel); flex:0 0 auto; }
  header h1 { font-size:16px; margin:0; }
  #printerPill { font-size:13px; line-height:1.7; white-space:pre-line; }
  /* 通知が使えないときの代替アラート。目立つように画面上部に
     固定して点滅させる。閉じるまで消えない */
  #alertBanner { position:fixed; top:0; left:0; right:0; z-index:999;
    padding:14px 16px; font-size:18px; font-weight:bold; text-align:center;
    color:#fff; animation:alertPulse 1s infinite; }
  #alertBanner.err { background:#e03131; }
  #alertBanner.warn { background:#f08c00; color:#1a1a1a; }
  #alertBanner.ok { background:#2f9e44; }
  #alertBanner button { margin-left:16px; font-weight:bold; }
  @keyframes alertPulse { 0%,100% { filter:brightness(1); } 50% { filter:brightness(1.4); } }
  main { display:grid; grid-template-columns: 380px 1fr; gap:0; flex:1 1 auto; min-height:0; }
  #left { padding:14px 16px; border-right:1px solid var(--bd); overflow-y:auto; }
  #right { min-width:0; min-height:0; display:flex; flex-direction:column; }
  #rightTop { flex:1 1 55%; min-height:0; overflow-y:auto; padding:14px 16px; }
  #rightBottom { flex:1 1 45%; min-height:0; overflow-y:auto; padding:14px 16px;
                 border-top:1px solid var(--bd); }
  @media (max-width: 899px) {
    main { display:block; overflow-y:auto; }
    #left { border-right:none; border-bottom:1px solid var(--bd); overflow:visible; }
    #right { display:block; }
    #rightTop, #rightBottom { overflow:visible; }
  }
  label { display:block; font-size:12px; color:var(--mut); margin:10px 0 3px; }
  input[type=text], input[type=number], select, textarea {
    width:100%; padding:7px 8px; border:1px solid var(--bd); border-radius:6px; font-size:14px; font-family:inherit;
    background:var(--field); color:#e6e8ea;
  }
  textarea { font-family: ui-monospace, Menlo, monospace; font-size:12.5px; }
  button { padding:8px 14px; border-radius:6px; border:1px solid var(--bd); background:#26282f; color:#e6e8ea; cursor:pointer; font-size:14px; }
  button.primary { background:var(--acc); border-color:var(--acc); color:#fff; }
  button.danger { background:#b03a2e; border-color:#b03a2e; color:#fff; }
  button:disabled { opacity:.45; cursor:default; }
  .row { display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
  .hint { font-size:11.5px; color:var(--mut); }
  pre { background:var(--pre); border:1px solid var(--bd); border-radius:6px; padding:10px; font-size:12px;
        white-space:pre-wrap; word-break:break-word; max-height:300px; overflow:auto; }
  #glView { width:100%; height:min(420px, 50vh); border:1px solid var(--bd); border-radius:6px; background:var(--pre); display:none; overflow:hidden; }
  #glView canvas { display:block; }
  #glView .glerr { padding:12px; font-size:12.5px; color:var(--mut); }
  #dumpView { height:220px; overflow:auto; position:relative; margin-top:6px;
    border:1px solid var(--bd); border-radius:6px; background:var(--pre);
    font-family:ui-monospace, Menlo, monospace; font-size:11.5px; }
  #dumpInner { position:relative; }
  .dumpLine { position:absolute; left:0; right:0; height:16px; line-height:16px;
    white-space:pre; cursor:pointer; padding:0 6px; }
  .dumpLine:hover { background:#23252c; }
  .dumpLine.cur { background:#7a4d00; color:#fff; }
  .dumpLine .ln { color:var(--mut); display:inline-block; width:52px;
    text-align:right; margin-right:10px; user-select:none; }
  .dumpLine.cur .ln { color:#ffd9a0; }
  fieldset { border:1px solid var(--bd); border-radius:6px; margin:12px 0; }
  legend { font-size:12px; color:var(--mut); padding:0 6px; }
  .chk { display:flex; gap:6px; align-items:center; font-size:13px; color:#e6e8ea; margin:6px 0; }
  .chk input { width:auto; }
  details.ref { margin-top:12px; border:1px solid var(--bd); border-radius:6px; padding:8px 12px 10px; }
  details.ref summary { cursor:pointer; font-size:13px; }
  .ref h4 { font-size:12.5px; margin:12px 0 4px; }
  .ref p, .ref li { font-size:12px; line-height:1.55; }
  .ref ul { margin:4px 0; padding-left:18px; }
  .ref code { font-family: ui-monospace, Menlo, monospace; font-size:11.5px; background:var(--field); padding:0 3px; border-radius:3px; }
  .ref pre { max-height:none; font-size:11.5px; }
  .ref table { border-collapse:collapse; font-size:11.5px; margin:4px 0; }
  .ref th, .ref td { border:1px solid var(--bd); padding:2px 6px; text-align:left; }
  .ref a { color:var(--acc); }
</style>
</head>
<body>
<div id="alertBanner" style="display:none"><span id="alertText"></span><button id="alertResume" type="button" style="display:none">印刷を再開</button><button id="alertClose" type="button">閉じる</button></div>
<header>
  <h1>G-codeモデリング &amp; 印刷</h1>
  <button id="notifyBtn" type="button">通知: オフ</button>
</header>
<main>
  <section id="left">
    <h2 style="font-size:15px;margin-top:0">モデリング</h2>
    <label>ジョブ名 (ファイル名になります)</label>
    <input type="text" id="jobName" value="model1">

    <label>サンプル</label>
    <select id="sampleSel"><option value="">(選ぶとソースに入ります)</option></select>

    <label>モデルソース</label>
    <textarea id="srcArea" rows="24" spellcheck="false" style="font-family: ui-monospace, Menlo, monospace; font-size: 12px"></textarea>
    <div class="hint">変数・式マクロ・ブロックマクロが使える小さな言語です。生成オプションは print: ブロックに書きます。文法はリポジトリの MODEL_DSL.md を参照。旧形式の JSON を貼っても読み込めます (モデル部分のみ)。</div>

    <fieldset>
      <legend>生成設定</legend>
      <label>層高 mm (空欄 = テンプレートに従う)</label>
      <input id="genLayerHeight" type="number" min="0.02" max="1" step="0.01"
             list="layerHeightPresets" placeholder="テンプレートに従う">
      <datalist id="layerHeightPresets">
        <option value="0.08"></option><option value="0.1"></option>
        <option value="0.12"></option><option value="0.16"></option>
        <option value="0.2"></option><option value="0.24"></option>
        <option value="0.28"></option><option value="0.3"></option>
      </datalist>
      <div id="genWarn" style="display:none;color:#f08c00;font-size:12.5px;margin-top:6px"></div>
      <div class="hint" id="genHint">層高は任意に決められます。テンプレートが決めるのはノズル径・線幅・温度で、層高がテンプレートと違っても流量は狂いません (押し出し量は生成時の層高で計算します)。</div>
    </fieldset>

    <div class="row" style="margin-top:10px">
      <button id="genBtn" type="button" class="primary" style="flex:1">生成する</button>
    </div>
    <div class="hint">生成すると素の G-code 本体がジョブとして右ペインに渡り、右で選んだテンプレートと合成されます。</div>

    <div class="row" style="margin-top:10px">
      <button id="saveSrcBtn" type="button">ソースを保存</button>
      <button id="loadSrcBtn" type="button">ソースを読み込む</button>
      <input type="file" id="loadSrcFile" accept=".gmodel,.txt,.json,text/plain,application/json" style="display:none">
    </div>

    <h3 style="font-size:13px">生成ログ</h3>
    <pre id="genLogPre" style="max-height:180px"></pre>

    <details class="ref">
      <summary>DSLリファレンス</summary>
      <p>1行1文。<code>#</code> 以降はコメント。ブロックはインデントで表します。行末に <code>\</code> を置くと次の行に継続できます。モデルはファイルに1つだけ。全文は <a href="/MODEL_DSL.md" target="_blank" rel="noopener">MODEL_DSL.md</a>。</p>
      <h4>変数とマクロ</h4>
      <pre>height = 20            # 定数変数 (その場で評価)
floor(v) = v &lt; 1 ? 0 : 8   # 式マクロ (1行関数)

def cup(r, rin, hgt):  # ブロックマクロ
  revolve:
    h_max: hgt
    r: r
    r_in: rin

model: cup(12, 8, height)   # マクロ呼び出し</pre>
      <h4>モデルブロック</h4>
      <table>
        <tr><th>種類</th><th>キー</th><th>式の変数</th></tr>
        <tr><td><code>revolve</code> 回転体</td><td>h_max (必須), r (式・必須), r_in, exp, exp_in, cx, cy, rot, seg (layered 用), steps_per_turn (spiral 用)</td><td>z, h, t, theta</td></tr>
        <tr><td><code>curve</code> 閉曲線</td><td>turns (必須), x, y (式・必須), dense_per_turn, seg_len</td><td>z, theta, h, t</td></tr>
        <tr><td><code>strand</code> 上昇曲線</td><td>h_max (必須), x, y (式・必須), dz (高さ刻み mm・任意), h_min (開始高さ・任意)</td><td>z, h, t</td></tr>
        <tr><td><code>points</code> 点列</td><td>本体に <code>x, y, z</code> の行 (z は省略可)</td><td>—</td></tr>
        <tr><td><code>layers</code> 層の輪郭</td><td>本体に図形の行 (1行 = 1層)</td><td>—</td></tr>
        <tr><td><code>parts</code> 配置つき回転体</td><td>中に <code>revolve:</code> を複数。各 part は revolve のキー + <code>at: x, y</code> (配置) + <code>h0</code> (開始高さ)</td><td>z, t (part ごと)</td></tr>
        <tr><td><code>script</code> 状態機械型</td><td>手順を文で書く (下記)。print の mode / pitch / walls 等は効かない</td><td>x, y, z (現在位置), lw, lh, flh</td></tr>
      </table>
      <h4>script ブロック</h4>
      <ul>
        <li>代入 <code>名前 = 式</code> (<code>z = 式</code> は現在高さの設定)、<code>for i in range(a, b):</code>、<code>if 式:</code> / <code>else:</code>、<code>def 名前(args):</code> サブルーチン</li>
        <li>状態: <code>speed:</code> 速度 mm/s、<code>bead:</code> ビード厚 mm (既定は層高、空中ストランドは 0.8*lw 程度)、<code>flow:</code> 流量倍率、<code>fan:</code> %、<code>temp:</code> / <code>bed:</code> ℃、<code>hop:</code> mm、<code>retract_len:</code> mm</li>
        <li>コマンド: <code>move(x, y[, z])</code> トラベル (長い移動は自動リトラクト+ホップ)、<code>line(x, y[, z])</code> 押し出し (speed=/bead=/flow= で区間上書き)、<code>move_rel</code> / <code>line_rel</code>、<code>rect(w, h, walls=, cx=, cy=)</code>、<code>ring(r, walls=, cx=, cy=, seg=)</code>、<code>pause()</code>、<code>retract()</code> / <code>unretract()</code>、<code>dwell(sec)</code>、<code>raw: 行</code></li>
        <li>層マーカーは z が層境界を跨いだとき自動。座標は中心原点。既存造形より下を通る移動・押し出しは衝突警告が出る</li>
      </ul>
      <p>layers の図形: <code>ring(12, hole=8, exp=2, rot=0, seg=128)</code> / <code>rect(20, 10, hole_w=10, hole_h=5, rot=0)</code> / <code>poly(-5, -5; 5, -5; 0, 8) hole(...)</code>。<code>seg: 64</code> の行で以降の ring の分割数を変えられます。</p>
      <h4>式</h4>
      <ul>
        <li>関数: <code>sin cos tan asin acos atan atan2 sqrt exp log floor ceil fabs fract spow pow noise noise3</code>、定数 <code>pi</code>、<code>min max abs</code>。pow(x, n) は累乗、noise(u, v) と noise3(u, v, w) は -1..1 の滑らかなノイズ (決定的)</li>
        <li>比較 <code>&lt; &lt;= &gt; &gt;= == !=</code>、論理 <code>and or not</code></li>
        <li>三項演算子: <code>条件 ? 真 : 偽</code> または <code>真 if 条件 else 偽</code> (入れ子・連鎖可)</li>
        <li><code>z, t, theta, h</code> は予約語で、変数名には使えません</li>
      </ul>
      <h4>式の変数</h4>
      <table>
        <tr><th>変数</th><th>意味</th><th>範囲</th></tr>
        <tr><td><code>z</code></td><td>層レベル (h / pitch)</td><td>layered: 整数 1〜層数 / spiral: 実数 (開始高/pitch 〜 h_max/pitch) / curve: 0〜turns / strand: 実数</td></tr>
        <tr><td><code>h</code></td><td>高さ mm</td><td>初層高〜h_max (curve は公称値で 0〜turns × pitch)</td></tr>
        <tr><td><code>t</code></td><td>進行度</td><td>layered: 0 &lt; t ≦ 1 / spiral・curve・strand: 0 ≦ t ≦ 1</td></tr>
        <tr><td><code>theta</code></td><td>円周角 (ラジアン、0 = +X、反時計回り)</td><td>layered・curve: 0 ≦ theta &lt; 2π / spiral: 累積角 (上限なし) / strand: なし</td></tr>
      </table>
      <p>pitch は spiral の1周の上昇量 (既定は層高)。layered と strand の z は層高で割った値です。layered の z は層の上面で評価するので 1 から始まります。</p>
      <h4>print ブロック (生成オプション)</h4>
      <table>
        <tr><th>キー</th><th>説明</th></tr>
        <tr><td><code>mode</code></td><td>生成方式: spiral = 一筆書き / layered = 層ごと。省略時は自動 (layers・parts と穴つき revolve は layered、それ以外は spiral)</td></tr>
        <tr><td><code>pitch</code></td><td>spiral の1周あたりの上昇量 mm (層高と独立。急な斜面では小さくすると横ずれが減る)。既定はテンプレートの層高</td></tr>
        <tr><td><code>walls</code></td><td>layered の壁の周数。既定 1</td></tr>
        <tr><td><code>infill</code></td><td>layered の中埋め: none = 壁のみ / solid = 全層 ±45° ハッチ / disk = 穴のない層だけハッチ (平らな底用)。既定 none</td></tr>
        <tr><td><code>seam</code></td><td>layered のシーム (つなぎ目) 位置: back = 奥 (-Y) / corner = 左下の角。既定 back</td></tr>
        <tr><td><code>brim</code></td><td>初層の外側に広げるブリム幅 mm (layered のみ)。既定 0 (なし)</td></tr>
        <tr><td><code>base_grid</code></td><td>土台格子の間隔 mm。初めの2層に外形いっぱいの格子を引く。spiral では下の2層だけ通常生成し、その上を一筆書きにする (revolve / layers のみ)。既定 0 (なし)</td></tr>
        <tr><td><code>speed_factor</code></td><td>速度全体への倍率。既定 1</td></tr>
        <tr><td><code>speed_slope</code></td><td>spiral の斜面適応減速の下限倍率。横ずれが大きい区間だけ速度をこの倍率まで落とす。省略時は無効</td></tr>
        <tr><td><code>flow_factor</code></td><td>流量 (フロー比) への倍率。既定 1</td></tr>
        <tr><td><code>fade_mm</code></td><td>spiral の終端で Z 上昇と押し出しを同じ割合で 0 へ絞る長さ mm。既定 10</td></tr>
        <tr><td><code>no_base</code></td><td>spiral の土台リングを付けない (true)。最初の1周は平らな初層になる。既定 false</td></tr>
        <tr><td><code>absolute</code></td><td>座標をベッド中心へ寄せず、モデルの座標をそのまま使う (true)。既定 false</td></tr>
      </table>
    </details>
  </section>

  <section id="right">
   <div id="rightTop">
    <h2 style="font-size:15px;margin-top:0">プレビュー</h2>
    <div id="glView"></div>
    <div class="hint" id="glHint" style="display:none;margin:4px 0 8px">ドラッグ: 回転 / ホイール・ピンチ: 拡縮 / 右ドラッグ: パン</div>
    <div id="scrubRow" style="display:none;margin:4px 0 8px">
      <div class="row">
        <button id="prevLayerBtn" type="button">前の層</button>
        <input type="range" id="scrub" min="0" max="0" value="0" style="flex:1;min-width:80px">
        <button id="nextLayerBtn" type="button">次の層</button>
        <button id="scrubAllBtn" type="button">全体</button>
        <button id="dumpBtn" type="button">G-code</button>
      </div>
      <div class="hint" id="scrubInfo"></div>
      <div id="dumpView" style="display:none"><div id="dumpInner"></div></div>
      <div class="hint" id="dumpHint" style="display:none">行をクリックするとプレビューがその位置まで進みます。スライダーを動かすと対応する行がハイライトされます。</div>
    </div>
    <fieldset>
      <legend>ジョブ</legend>
      <select id="jobSel"></select>
      <div class="row" style="margin-top:8px">
        <button id="loadGcodeBtn" type="button">G-code ファイルを読み込む</button>
        <input type="file" id="loadGcodeFile" accept=".gcode,.3mf,.txt" style="display:none">
        <button id="delJobBtn" type="button">ジョブを削除</button>
      </div>
      <div class="hint">素の G-code 本体 (.gcode) を読み込むと、テンプレートと合成して印刷できます。合成済み .gcode.3mf はそのまま印刷用ジョブになります。他の生成ツールからは HTTP API (POST /api/jobs) でも投入できます。ジョブはサーバー再起動後も残ります。</div>
    </fieldset>

    <fieldset>
      <legend>テンプレート合成</legend>
      <label>テンプレート (サーバーの templates/ フォルダ内)</label>
      <select id="optTemplate"></select>
      <div id="tplWarn" style="display:none;color:#f08c00;font-size:12.5px;margin-top:6px"></div>
      <div class="hint">選ぶと本体と合成し直します。Studio でスライスした .gcode.3mf を templates/ フォルダに入れると選択肢に出ます。本体の押し出し量は生成時の線幅・層高で決まっているので、違うノズルのテンプレートを選ぶと警告が出ます。</div>
    </fieldset>

    <pre id="statPre">ジョブがありません。左で生成するか、G-code ファイルを読み込んでください。</pre>
    <div class="row">
      <button id="dlBtn" type="button" disabled>.gcode.3mf をダウンロード</button>
    </div>
   </div>
   <div id="rightBottom">
    <fieldset style="margin-top:0">
      <legend>プリンタへ送る (LAN / Developer Mode)</legend>
      <label class="chk"><input type="checkbox" id="dryRun" checked> ドライラン (実際には送らない・内容確認のみ)</label>
      <label class="chk"><input type="checkbox" id="calBed" checked> ベッドレベリング <span class="hint" id="defCalBed"></span></label>
      <label class="chk"><input type="checkbox" id="calFlow" checked> ダイナミックフローキャリブレーション <span class="hint" id="defCalFlow"></span></label>
      <label class="chk"><input type="checkbox" id="calVib"> 振動補償キャリブレーション (Studio の送信時は常にオフ) <span class="hint" id="defCalVib"></span></label>
      <label class="chk"><input type="checkbox" id="calTimelapse"> タイムラプス <span class="hint" id="defCalTimelapse"></span></label>
      <div class="hint" id="printParamState"></div>
      <label class="chk"><input type="checkbox" id="confirmPlate"> プレートが空で、フィラメントとプレート種別が合っていることを確認しました</label>
      <div class="row">
        <button id="uploadBtn" type="button" disabled>アップロードのみ</button>
        <button id="uploadRootBtn" type="button" disabled>カードへ送る (ルート)</button>
        <button id="printBtn" type="button" class="danger" disabled>印刷開始</button>
      </div>
      <div class="hint">アップロード先はプリンタの microSD の /cache/ です。「カードへ送る (ルート)」はカードのルートに置くので、プリンタの画面のファイル一覧から選んで印刷できます (その場合は校正のチェックは効きません)。印刷開始は、プリンタが待機中のときだけ実行されます。</div>
      <div class="row" style="margin-top:8px">
        <button id="resumeBtn" type="button" disabled>一時停止を再開</button>
        <button id="stopBtn" type="button" class="danger">印刷を中止</button>
      </div>
      <div class="hint">実行中の印刷を止めます (生成ジョブを選んでいなくても使えます)。</div>
    </fieldset>

    <fieldset>
      <legend>プリンタ状態 / カメラ</legend>
      <div style="display:flex; gap:14px; align-items:flex-start; flex-wrap:wrap">
        <div style="flex:0 0 190px; display:flex; flex-direction:column; gap:8px">
          <div id="printerPill">プリンタ: 確認中…</div>
          <button id="statusBtn" type="button">状態を更新</button>
          <label style="display:flex; align-items:center; gap:6px; margin:0">
            <input type="checkbox" id="lightChk" style="width:auto"> チャンバーライト
          </label>
          <span id="lightState" class="hint"></span>
        </div>
        <div style="flex:1 1 260px; min-width:0">
          <div class="row">
            <button id="camBtn" type="button">カメラを表示</button>
            <span id="camState" class="hint"></span>
          </div>
          <img id="camImg" alt="プリンタのカメラ映像" style="width:100%; display:none; border-radius:6px; margin-top:8px">
          <div class="hint">A1 mini のカメラは 0.5〜1 fps 程度の静止画ストリームです。表示中はサーバーがプリンタのカメラに接続し続けます。</div>
        </div>
      </div>
    </fieldset>

    <h3 style="font-size:13px">印刷ログ</h3>
    <pre id="logPre"></pre>
   </div>
  </section>
</main>

<script>
"use strict";
const $ = id => document.getElementById(id);
let currentJob = null;
function helixPointsText() {
  const lines = ["points:"];
  for (let i = 0; i <= 220; i++) {
    const u = i / 220, a = 2 * Math.PI * 5 * u;
    lines.push("  " + (13 * Math.cos(a)).toFixed(3) + ", " +
               (13 * Math.sin(a)).toFixed(3) + ", " + (15 * u).toFixed(3));
  }
  return lines.join("\n");
}
function twistLayersText() {
  const lines = ["layers:"];
  for (let i = 0; i < 25; i++) {
    const rot = 90 * i / 24 * Math.PI / 180, pts = [];
    for (let k = 0; k < 4; k++) {
      const a = rot + k * Math.PI / 2 + Math.PI / 4;
      pts.push((11 * Math.SQRT2 * Math.cos(a)).toFixed(2) + ", " +
               (11 * Math.SQRT2 * Math.sin(a)).toFixed(2));
    }
    lines.push("  poly(" + pts.join("; ") + ")");
  }
  return lines.join("\n");
}
const SAMPLES = {
  "コップ (マクロ版)": [
    "# 変数とブロックマクロの例",
    "height = 20",
    "",
    "def cup(r, rin, hgt):",
    "  revolve:",
    "    h_max: hgt",
    "    r: r",
    "    r_in: rin",
    "",
    "model: cup(12, 8, height)",
    "",
    "print:",
    "  infill: disk",
    "  brim: 3"
  ].join("\n"),
  "竹 (curve)": [
    "curve:",
    "  turns: 150",
    "  x: (11 + 1.9*sin(2*pi*h/12))*cos(theta)",
    "  y: (11 + 1.9*sin(2*pi*h/12))*sin(theta)"
  ].join("\n"),
  "コップ (revolve)": [
    "revolve:",
    "  h_max: 30",
    "  r: 12 + 3*sin(t*pi)"
  ].join("\n"),
  "パイプ (revolve・穴つき)": [
    "revolve:",
    "  h_max: 20",
    "  r: 12",
    "  r_in: 8"
  ].join("\n"),
  "コップ (revolve・合流底)": [
    "revolve:",
    "  h_max: 20",
    "  r: 12",
    "  r_in: max(8, 12 - h)"
  ].join("\n"),
  "コップ (revolve・円盤底)": [
    "revolve:",
    "  h_max: 20",
    "  r: 12",
    "  r_in: 8*min(1, max(0, (h - 1)/0.2))",
    "",
    "print:",
    "  infill: disk"
  ].join("\n"),
  "ねじれ柱 (revolve)": [
    "revolve:",
    "  h_max: 25",
    "  r: 13",
    "  exp: 4",
    "  rot: 90*t"
  ].join("\n"),
  "らせん (strand)": [
    "strand:",
    "  h_max: 15",
    "  x: 13*cos(2*pi*h/3)",
    "  y: 13*sin(2*pi*h/3)"
  ].join("\n"),
  "らせん点列 (points)": helixPointsText(),
  "ツイストタワー (layers)": twistLayersText(),
  "2本のパイプ (parts)": [
    "# 回転体を任意の位置に配置し、高さも個別に指定する",
    "parts:",
    "  revolve:",
    "    at: 18, 0",
    "    h_max: 12",
    "    r: 7",
    "    r_in: 4",
    "  revolve:",
    "    at: -18, 0",
    "    h_max: 20",
    "    r: 9"
  ].join("\n"),
  "格子ブリッジ (script)": [
    "# 状態機械型: 手順をそのまま書く",
    "pitch = 2",
    "half = 10",
    "script:",
    "  speed: 25",
    "  for layer in range(12):",
    "    z = flh + lh * layer",
    "    rect(20, 20, walls=2)",
    "  for layer in range(2):",
    "    z = flh + lh * (12 + layer)",
    "    move(-half, half, z)",
    "    line(half, half, z)",
    "    move(half, -half, z)",
    "    line(-half, -half, z)",
    "  bead: 0.8 * lw",
    "  move(-half, -8, 2.57)",
    "  for i in range(9):",
    "    y = -8 + pitch * i",
    "    line(half if i % 2 == 0 else -half, y, 2.57)",
    "    if i < 8:",
    "      move(half if i % 2 == 0 else -half, y + pitch, 2.57)",
    "  move(half, half, 2.91)",
    "  move(-8, half, 2.91)",
    "  for i in range(9):",
    "    x = -8 + pitch * i",
    "    line(x, -half if i % 2 == 0 else half, 2.91)",
    "    if i < 8:",
    "      move(x + pitch, -half if i % 2 == 0 else half, 2.91)"
  ].join("\n")
};
Object.keys(SAMPLES).forEach(name => {
  const o = document.createElement("option"); o.value = name; o.textContent = name;
  $("sampleSel").appendChild(o);
});
$("sampleSel").addEventListener("change", () => {
  const s = SAMPLES[$("sampleSel").value];
  if (s) $("srcArea").value = s;
});

function logTo(id, msg) {
  const el = $(id);
  el.textContent += (el.textContent ? "\n" : "") + msg;
  el.scrollTop = el.scrollHeight;
}
// 生成まわり (生成・ソースの読み書き) は左ペインの生成ログへ、
// 印刷まわり (ジョブ・送信・中止・カメラ) は右ペイン下部の印刷ログへ分ける
function logGen(msg) { logTo("genLogPre", msg); }
function log(msg) { logTo("logPre", msg); }
async function api(path, body) {
  const res = await fetch(path, body ? {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body)
  } : {});
  const data = await res.json().catch(() => ({ ok: false, error: "応答が読めません" }));
  if (!data.ok) throw new Error(data.error || "エラー");
  return data;
}

// 印刷パラメータの既定値をサーバー (sender の定義 + config の
// print_defaults) から受けて表示する。チェックボックスの初期
// 状態も既定値に合わせるが、ポーリングのたびに上書きすると
// ユーザーの切り替えと競合するので、初期化は初回だけ
let printParamsInit = false;
function fillPrintParams(cfg) {
  const list = cfg.print_params || [];
  const boxes = { bed_levelling: ["calBed", "defCalBed"],
                  flow_cali: ["calFlow", "defCalFlow"],
                  vibration_cali: ["calVib", "defCalVib"],
                  timelapse: ["calTimelapse", "defCalTimelapse"] };
  const onoff = v => v ? "オン" : "オフ";
  for (const p of list) {
    const b = boxes[p.key];
    if (!b) continue;
    $(b[1]).textContent = "(既定: " + onoff(p.default) + ")";
    if (!printParamsInit) $(b[0]).checked = !!p.default;
  }
  printParamsInit = true;
  // チェックボックスの無いパラメータは状態行で出す
  const rest = list.filter(p => !(p.key in boxes));
  $("printParamState").textContent = rest.length
    ? "その他の送信パラメータ: " +
      rest.map(p => p.label + " " + onoff(p.default) + " (既定)").join(" / ")
    : "";
}

let templateInfo = {};
function updateGenCheck() {
  // 層高は任意。選択時点で見るのは、層高がテンプレートのノズル径に
  // 対して無理な範囲になっていないかだけ。生成してプレビューを
  // 見る前に気づけるようにする。
  const info = templateInfo[$("optTemplate").value];
  const warn = $("genWarn");
  if (info && info.layer_height) {
    $("genLayerHeight").placeholder =
      "テンプレートに従う (" + info.layer_height + "mm)";
  }
  const lh = parseFloat($("genLayerHeight").value);
  if (!info || !info.nozzle_diameter || !(lh > 0)) {
    warn.style.display = "none"; return;
  }
  const nz = info.nozzle_diameter;
  let msg = "";
  if (lh > nz)
    msg = "警告: 層高 " + lh + "mm がノズル径 " + nz +
          "mm を超えています (層が潰れず密着しません)。";
  else if (lh > nz * 0.8)
    msg = "警告: 層高 " + lh + "mm はノズル径 " + nz +
          "mm の8割を超えています (推奨上限超え)。";
  warn.style.display = msg ? "block" : "none";
  warn.textContent = msg;
}

function fillTemplates(cfg) {
  if (cfg.template_info) templateInfo = cfg.template_info;
  if (!cfg.templates) return;
  const sel = $("optTemplate");
  const key = cfg.templates.join("\n");
  if (sel.dataset.key === key) return;
  const cur = sel.value;
  sel.innerHTML = "";
  cfg.templates.forEach(n => {
    const o = document.createElement("option"); o.value = n; o.textContent = n;
    sel.appendChild(o);
  });
  if (currentJob && currentJob.template &&
      cfg.templates.includes(currentJob.template)) {
    sel.value = currentJob.template;
  } else if (cfg.templates.includes(cur)) sel.value = cur;
  else if (cfg.template) sel.value = cfg.template;
  sel.dataset.key = key;
  updateGenCheck();
}

// プリンタが報告する実行中ステージ (stg_cur) の名前。
// 番号は Bambu Studio の get_stage_string の表に対応する。
// -1 はステージなし (待機中・通常印刷中)
const STAGE_JA = {
  0: "積層中", 1: "ベッドレベリング", 2: "ベッド予熱",
  3: "振動補償", 4: "フィラメント交換", 5: "M400一時停止",
  6: "一時停止: フィラメント切れ", 7: "ノズル加熱",
  8: "ダイナミックフロー校正", 9: "ベッド面スキャン",
  10: "初層検査", 11: "ビルドプレート種別判定",
  12: "マイクロライダー校正", 13: "ツールヘッド原点復帰",
  14: "ノズル先端クリーニング", 15: "押出機温度チェック",
  16: "ユーザーによる一時停止", 17: "一時停止: 前カバー脱落",
  18: "マイクロライダー校正", 19: "フロー比校正",
  20: "一時停止: ノズル温度異常", 21: "一時停止: ベッド温度異常",
  22: "フィラメント排出", 23: "一時停止: ステップロス",
  24: "フィラメント装填", 25: "モーターノイズキャンセル",
  26: "一時停止: AMSオフライン", 27: "一時停止: ヒートブレイクファン低速",
  28: "一時停止: チャンバー温度制御異常", 29: "チャンバー冷却",
  30: "一時停止: ユーザーG-codeによる停止", 31: "モーターノイズデモ",
  32: "一時停止: ノズルの塊検知", 33: "一時停止: カッターエラー",
  34: "一時停止: 初層エラー", 35: "一時停止: ノズル詰まり",
  36: "動作精度測定", 37: "動作精度向上", 38: "動作精度測定",
  39: "ノズルオフセット校正", 40: "高温ベッドレベリング",
  41: "自動チェック: クイックリリースレバー",
  42: "自動チェック: ドア・上カバー", 43: "レーザー校正",
  44: "自動チェック: プラットフォーム", 45: "BirdsEyeカメラ位置確認",
  46: "BirdsEyeカメラ校正", 47: "ベッドレベリング (1/2)",
  48: "ベッドレベリング (2/2)", 49: "チャンバー加熱",
  50: "ベッド温度調整", 51: "校正ライン印刷",
  52: "自動チェック: 材料", 53: "ライブビューカメラ校正",
  54: "ベッド目標温度待ち", 55: "自動チェック: 材料位置",
  56: "カッターオフセット校正", 57: "表面測定",
  58: "初層の熱的条件付け", 59: "ブレードホルダー原点復帰",
  60: "カメラオフセット校正", 61: "ブレードホルダー位置校正",
  62: "ホットエンド着脱テスト", 63: "チャンバー温度均一化待ち",
  64: "ホットエンド準備", 65: "ノズル塊検知位置校正",
  66: "チャンバー空気清浄", 67: "ロータリーアタッチメント測定",
  68: "パージシュート上へ移動", 69: "ノズル冷却",
  70: "ベッド中央へ移動", 71: "円弧フィッティング",
  72: "ホットエンド種別検出", 73: "ビルドプレート位置合わせ検出",
  74: "ベッド表面の異物検出", 75: "ベッド裏面の異物検出",
  76: "印刷前押し出し", 77: "AMS準備"
};
const STATE_JA = { IDLE: "待機中", PREPARE: "準備中", RUNNING: "印刷中",
                   PAUSE: "一時停止中", FINISH: "完了", FAILED: "エラー" };
function stateLabel(st) {
  const base = STATE_JA[st.gcode_state] || st.gcode_state || "?";
  if (st.stg_cur == null || st.stg_cur === "") return base;
  const sc = Number(st.stg_cur);
  if (isNaN(sc) || sc < 0) return base;
  let name = STAGE_JA[sc] || ("ステージ" + sc);
  if (sc === 0) return base === "印刷中" ? "印刷中（積層中）" : base + ": " + name;
  // 一時停止の理由側にも「一時停止: 」が付いていると重なるので落とす
  if (base === "一時停止中" && name.startsWith("一時停止: ")) {
    name = name.slice("一時停止: ".length);
  }
  return base + ": " + name;
}

// 経過時間と残り時間の粗い予想。この UI から印刷を開始した
// 時刻 (t) と、積層が始まった時刻 (l1) を localStorage に
// 覚えておく。経過は「準備」(開始→積層開始) と「印刷」(積層
// 開始→現在) に分けて表示し、残り時間は印刷側の経過と層の
// 進み具合だけから比例配分する (準備時間のばらつきを予想に
// 混ぜないため。一時停止の時間は印刷側に含まれる目安)。
// 積層開始はステージ (stg_cur = 0「積層中」) で判定する。
// layer_num は準備段階でも 1 になるため、それで判定すると
// 準備時間が印刷側へ入ってしまう。
// Studio 等から始めた印刷では経過は出ないが、残り時間は
// 観測した層の進み具合から出す (etaText 参照)
let printStart = null;
try {
  printStart = JSON.parse(localStorage.getItem("gpPrintStart") || "null");
} catch (e) { printStart = null; }
function savePrintStart() {
  try {
    localStorage.setItem("gpPrintStart", JSON.stringify(printStart));
  } catch (e) { /* 保存できなくても表示は続ける */ }
}
function startMatches(st) {
  if (!printStart || !printStart.t) return false;
  // 別のジョブの開始時刻で計算しない
  if (st.subtask_name && printStart.name && st.subtask_name !== printStart.name) return false;
  return (Date.now() - printStart.t) <= 12 * 3600 * 1000;
}
// 積層の開始を検出して l1 に記録する (状態ポーリングから呼ぶ)
function noteLayerStart(st) {
  if (!["RUNNING", "PAUSE", "PREPARE"].includes(st.gcode_state || "")) return;
  if (!startMatches(st) || printStart.l1) return;
  // ステージが取れる報告では「積層中」(stg_cur = 0) への遷移で
  // 判定する。ステージが無い報告のときだけ layer_num で代用
  const hasStage = st.stg_cur != null && st.stg_cur !== "";
  const layering = hasStage ? Number(st.stg_cur) === 0
                            : Number(st.layer_num) >= 1;
  if (layering) {
    printStart.l1 = Date.now();
    savePrintStart();
  }
}
// 印刷ログへの状態変化の記録 (状態ポーリングから呼ぶ)。
// 前回の状態・ステージと比べて変化があったときだけ、時刻
// (HH:MM:SS) つきで印刷ログに出す。層は毎層ではなく
// 50 層ごとの節目だけ出す。ページを開いた直後の最初の観測は
// 記録だけにして出さない (待機中の表示でログが埋まらない
// ように)。ステージが取れない報告では前回のステージを
// 維持する (報告ごとの有無で表示が揺れないように)
let lastLogState = null;
let lastLogLayer50 = 0;
function logTime() {
  const d = new Date();
  const p = n => String(n).padStart(2, "0");
  return p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
}
function notePrintLog(st) {
  const state = st.gcode_state || "";
  const hasStage = st.stg_cur != null && st.stg_cur !== "";
  // 終了・待機の状態にステージは意味を持たないので付けない
  // (一時停止の理由などが完了表示に残ってしまうため)
  const terminal = ["IDLE", "FINISH", "FAILED"].includes(state);
  const stage = terminal ? null
                : hasStage ? Number(st.stg_cur)
                : (lastLogState ? lastLogState.stage : null);
  if (lastLogState &&
      (lastLogState.state !== state || lastLogState.stage !== stage)) {
    log(logTime() + " " + stateLabel({ ...st, stg_cur: stage }));
    // 状態そのものが変わったときだけ通知の対象にする
    if (lastLogState.state !== state) {
      notifyState({ ...st, stg_cur: stage });
    }
  }
  lastLogState = { state, stage };
  const cur = Number(st.layer_num), total = Number(st.total_layer_num);
  if (["RUNNING", "PAUSE"].includes(state) && cur && total) {
    const m = Math.floor(cur / 50) * 50;
    if (m >= 50 && m > lastLogLayer50) {
      lastLogLayer50 = m;
      log(logTime() + " 層 " + m + "/" + total);
    }
  }
  // 終わったら次のジョブのために層の節目をリセットする
  if (["IDLE", "FINISH", "FAILED"].includes(state)) lastLogLayer50 = 0;
}
// 状態変化のブラウザ通知 (完了・エラー・一時停止)。
// 監視はこのページのポーリングが行っているので、通知も
// その検出に相乗りする。許可はユーザーの操作でしか取れ
// ないため、ヘッダのボタンでオンにする (設定は localStorage
// に保存)。通知 API はセキュアな接続 (localhost など) で
// しか使えないブラウザが多い
let notifyEnabled = false;
try { notifyEnabled = localStorage.getItem("gpNotify") === "1"; } catch (e) {}
function updateNotifyBtn() {
  const b = $("notifyBtn");
  if (!("Notification" in window)) {
    // 通知 API が使えない環境 (LAN の http など) では画面
    // アラートで代替するので、ボタンは有効のままにする
    b.textContent = "通知: " + (notifyEnabled ? "オン (画面アラート)" : "オフ");
    return;
  }
  if (Notification.permission === "denied") {
    b.textContent = "通知: ブロックされています"; return;
  }
  b.textContent = "通知: " + (notifyEnabled ? "オン" : "オフ");
}
$("notifyBtn").addEventListener("click", async () => {
  const hasApi = "Notification" in window;
  if (hasApi && Notification.permission === "denied") {
    // ブロックされている場合は派手に知らせる
    showAlert("通知がブラウザにブロックされています。アドレスバーのサイト設定から通知を許可してください", "err");
    return;
  }
  if (notifyEnabled) {
    notifyEnabled = false;
  } else {
    if (hasApi && Notification.permission !== "granted") {
      const p = await Notification.requestPermission();
      if (p !== "granted") { updateNotifyBtn(); return; }
    }
    notifyEnabled = true;
  }
  try { localStorage.setItem("gpNotify", notifyEnabled ? "1" : "0"); } catch (e) {}
  updateNotifyBtn();
});
// 通知が使えない (ブロックされている・API 非対応) ときの
// 代替表示。画面上部のバナーを点滅させ、タブのタイトルも
// 交互に切り替える。閉じるボタンで止まる
const baseTitle = document.title;
let alertTimer = null;
let alertIsPause = false;
function showAlert(text, kind, withResume) {
  const b = $("alertBanner");
  $("alertText").textContent = text;
  b.className = kind || "";
  b.style.display = "block";
  alertIsPause = !!withResume;
  $("alertResume").style.display = withResume ? "" : "none";
  if (!alertTimer) {
    let on = false;
    alertTimer = setInterval(() => {
      on = !on;
      document.title = on ? "【" + text + "】" : baseTitle;
    }, 800);
  }
}
function hideAlert() {
  $("alertBanner").style.display = "none";
  alertIsPause = false;
  if (alertTimer) { clearInterval(alertTimer); alertTimer = null; }
  document.title = baseTitle;
}
$("alertClose").addEventListener("click", hideAlert);
async function resumePrint() {
  try {
    const data = await api("/api/printer/resume",
                           { dry_run: $("dryRun").checked });
    log("印刷再開: " + JSON.stringify(data.result));
    hideAlert();
    setTimeout(refreshStatus, 1500);
  } catch (e) { log("再開エラー: " + e.message); }
}
$("alertResume").addEventListener("click", resumePrint);
$("resumeBtn").addEventListener("click", resumePrint);
function notifyState(st) {
  const titles = { FINISH: "印刷が完了しました",
                   FAILED: "印刷エラーが発生しました",
                   PAUSE: "印刷が一時停止しました" };
  const title = titles[st.gcode_state];
  if (!title) return;
  const name = st.subtask_name || (printStart && printStart.name) || "";
  const body = (name ? name + " — " : "") + stateLabel(st);
  // 一時停止は色変え等の操作待ちなので、通知ではなく再開ボタン
  // つきアラートで知らせる (通知オフでも出す)
  if (st.gcode_state === "PAUSE") {
    showAlert(title + "（" + body + "）", "warn", true);
    return;
  }
  if (!notifyEnabled) return;
  if (("Notification" in window) && Notification.permission === "granted") {
    try {
      new Notification(title, { body, tag: "gp-printer-state" });
      return;
    } catch (e) { /* 作れなければアラートに切り替える */ }
  }
  // 通知がブロックされている・使えない場合は、派手な
  // アラートで代わりに知らせる
  showAlert(title + "（" + body + "）",
            st.gcode_state === "FAILED" ? "err" : "ok");
}
function fmtDur(sec) {
  if (sec < 60) return "1分未満";
  const m = Math.round(sec / 60);
  return m < 60 ? (m + "分")
    : (Math.floor(m / 60) + "時間" + (m % 60 ? (m % 60) + "分" : ""));
}
// 印刷終了を検出したら終了時刻と最終層を記録する。完了後も
// 経過時間の表示を消さず、終了時点の値で固定して出し続ける
// (次の印刷開始で上書きされるまで)
function notePrintEnd(st) {
  const state = st.gcode_state || "";
  if (!startMatches(st)) return;
  if (["FINISH", "FAILED"].includes(state) && !printStart.end) {
    printStart.end = Date.now();
    printStart.finalLayer = Number(st.layer_num) || null;
    printStart.finalTotal = Number(st.total_layer_num) || null;
    savePrintStart();
  }
  // 同名ジョブの再印刷が始まっていたら終了記録を消す
  if (["RUNNING", "PAUSE", "PREPARE"].includes(state) &&
      printStart.end && Number(st.layer_num) <= 1) {
    printStart.end = null;
    savePrintStart();
  }
}
function elapsedText(st) {
  const state = st.gcode_state || "";
  const active = ["RUNNING", "PAUSE", "PREPARE"].includes(state);
  if (!startMatches(st)) return "";
  // 完了・エラー・その後の待機中も、終了時刻で固定した経過を出す
  if (!active && !printStart.end) return "";
  const now = active ? Date.now() : printStart.end;
  if (printStart.l1) {
    return " 経過 準備" + fmtDur((printStart.l1 - printStart.t) / 1000) +
           "/印刷" + fmtDur((now - printStart.l1) / 1000);
  }
  return " 経過 準備" + fmtDur((now - printStart.t) / 1000);
}
// 開始を見ていない印刷 (Studio から始めた・途中からページを
// 開いた) でも残り時間だけは出せるよう、ポーリングで観測した
// 層の進み具合を記録する。一時停止中の時間を進みに含めない
// よう、RUNNING の間だけ進む時計で測る
let rateObs = null;
function noteRate(st) {
  const state = st.gcode_state || "";
  const cur = Number(st.layer_num), total = Number(st.total_layer_num);
  if (!["RUNNING", "PAUSE", "PREPARE"].includes(state) || !cur || !total) {
    rateObs = null;
    return;
  }
  const name = st.subtask_name || "";
  const now = Date.now();
  if (!rateObs || rateObs.name !== name ||
      cur < rateObs.samples[rateObs.samples.length - 1].layer) {
    rateObs = { name, runMs: 0, lastT: now, lastState: state,
                samples: [{ ms: 0, layer: cur }] };
    return;
  }
  if (rateObs.lastState === "RUNNING") rateObs.runMs += now - rateObs.lastT;
  rateObs.lastT = now;
  rateObs.lastState = state;
  const s = rateObs.samples;
  if (cur > s[s.length - 1].layer) {
    s.push({ ms: rateObs.runMs, layer: cur });
    // 直近10分ぶんだけ残す (層あたり時間が変わる区間に追従)
    while (s.length > 2 && rateObs.runMs - s[0].ms > 600000) s.shift();
  }
}
function observedRemainSec(st) {
  if (!rateObs || rateObs.samples.length < 2) return 0;
  const s = rateObs.samples, a = s[0], b = s[s.length - 1];
  const dl = b.layer - a.layer, dms = b.ms - a.ms;
  // 2層以上・20秒以上観測できてから出す (粗い推定を避ける)
  if (dl < 2 || dms < 20000) return 0;
  const total = Number(st.total_layer_num), cur = Number(st.layer_num);
  return (dms / 1000) / dl * (total - cur);
}
function etaText(st) {
  if (!["RUNNING", "PAUSE", "PREPARE"].includes(st.gcode_state || "")) return "";
  const total = Number(st.total_layer_num), cur = Number(st.layer_num);
  if (!total || !cur || cur >= total) return "";
  if (startMatches(st) && printStart.l1) {
    // 残り予想は積層開始以降の経過だけから出す (準備時間は混ぜない)
    const elapsed = (Date.now() - printStart.l1) / 1000;
    if (elapsed <= 0) return "";
    const remain = elapsed * (total - cur) / cur;
    if (remain <= 0) return "";
    return " 残り約" + fmtDur(remain);
  }
  // 開始を見ていない場合は観測した進み具合から残りだけ出す
  const remain = observedRemainSec(st);
  return remain > 0 ? " 残り約" + fmtDur(remain) : "";
}

let pollTimer = null;
function schedulePoll(state) {
  if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
  // 印刷中 (準備中・一時停止中を含む) は 5 秒ごとに自動更新する
  if (["RUNNING", "PAUSE", "PREPARE"].includes(state || "")) {
    pollTimer = setTimeout(refreshStatus, 5000);
  }
}

async function refreshStatus() {
  // 取得済みの表示がある間は「確認中…」で消さない (取得に数秒かかるため)
  if (!$("printerPill").textContent.includes("状態=")) {
    $("printerPill").textContent = "プリンタ: 確認中…";
  }
  try {
    const cfg = await api("/api/config");
    fillTemplates(cfg);
    fillPrintParams(cfg);
    if (!cfg.configured) {
      $("printerPill").textContent = "プリンタ: 未設定 (config.json を編集してください)";
      schedulePoll(null);
      return;
    }
    const s = await api("/api/printer/status");
    const st = s.status;
    // 進捗はレイヤー数ベースのみ (プリンタ側の進捗%はファイル内の
    // 時間見積もり基準で実態と合わないので出さない)。経過時間
    // (準備/印刷) と、印刷側の経過からの残り時間予想を添える
    noteLayerStart(st);
    notePrintEnd(st);
    notePrintLog(st);
    noteRate(st);
    // 再開ボタンは一時停止中だけ有効。一時停止を抜けたら
    // ポーズ用アラートも自動で閉じる
    $("resumeBtn").disabled = st.gcode_state !== "PAUSE";
    if (alertIsPause && st.gcode_state !== "PAUSE") hideAlert();
    const lines = ["プリンタ: " + cfg.host,
                   "状態=" + stateLabel(st)];
    // 完了後はプリンタ側の層数が消えても最終層を出し続ける
    const layerNum = st.layer_num != null ? st.layer_num
      : (printStart && printStart.end ? printStart.finalLayer : null);
    const layerTotal = st.total_layer_num
      || (printStart && printStart.end ? printStart.finalTotal : null);
    if (layerNum != null && layerTotal) {
      let pct = Math.round(100 * layerNum / layerTotal);
      // 最終層に入っても印刷終了までは完了扱いにしない
      // (四捨五入で 100% になる場合も含め 99% で止める)
      if (st.gcode_state !== "FINISH") pct = Math.min(pct, 99);
      lines.push("層=" + layerNum + "/" + layerTotal +
                 " (" + pct + "%)");
      const el = (elapsedText(st) + etaText(st)).trim();
      if (el) lines.push(el);
    }
    // 温度は小数点以下を四捨五入して整数で表示する
    const fmtTemp = v => (v == null || isNaN(Number(v))) ? "?" : String(Math.round(Number(v)));
    lines.push("ノズル=" + fmtTemp(st.nozzle_temper) + "℃");
    lines.push("ベッド=" + fmtTemp(st.bed_temper) + "℃");
    $("printerPill").textContent = lines.join("\n");
    // ライトの実状態をスイッチに同期 (操作直後は上書きしない)
    if (Array.isArray(st.lights_report) && Date.now() - lastLightToggle > 5000) {
      const cl = st.lights_report.find(v => v.node === "chamber_light");
      if (cl) {
        $("lightChk").checked = cl.mode === "on";
        $("lightState").textContent = cl.mode === "on" ? "点灯" : "消灯";
      }
    }
    schedulePoll(st.gcode_state);
  } catch (e) {
    $("printerPill").textContent = "プリンタ: 接続できません (" + e.message + ")";
    schedulePoll(null);
  }
}
$("statusBtn").addEventListener("click", refreshStatus);

// ---- ジョブ (右ペイン: 汎用 G-code 印刷) ----
// ジョブは本体 G-code + メタ情報。テンプレート合成は右ペインの
// 操作で、選び直すと合成し直す。合成済みジョブは変更不可
const SOURCE_JA = { modeling: "モデリング", api: "API投入",
                    file: "ファイル", wrapped: "合成済み" };
let jobList = [];

function jobLabel(j) {
  return j.name + " — " + (SOURCE_JA[j.source] || j.source) +
         (j.created ? " " + j.created : "");
}

async function refreshJobs(selectId) {
  try {
    const data = await api("/api/jobs");
    jobList = data.jobs || [];
  } catch (e) { log("ジョブ一覧の取得エラー: " + e.message); return; }
  const sel = $("jobSel");
  sel.innerHTML = "";
  if (!jobList.length) {
    const o = document.createElement("option");
    o.value = ""; o.textContent = "(ジョブなし)";
    sel.appendChild(o);
    currentJob = null;
    renderJob(null);
    return;
  }
  jobList.forEach(j => {
    const o = document.createElement("option");
    o.value = j.id; o.textContent = jobLabel(j);
    sel.appendChild(o);
  });
  const want = selectId || (currentJob && currentJob.id);
  const target = jobList.some(j => j.id === want) ? want : jobList[0].id;
  sel.value = target;
  await selectJob(target);
}

// ---- プレビュー対応表示 (スライダー + G-code ダンプ) ----
// 区間ごとに元 G-code の行番号と層番号を持ち、スライダー位置と
// ダンプのハイライト行、プレビューの描画範囲を同期させる
let segLines = [], segLayers = [], segCount = 0, segLayerCount = 0;
let curSeg = -1, dumpLines = null, dumpJobId = null, dumpOpen = false;
const DUMP_LINE_H = 16;

window.onPathMeta = (jobId, data) => {
  if (!currentJob || currentJob.id !== jobId) return;
  segLines = data.lines || [];
  segLayers = data.layers || [];
  segCount = data.count || 0;
  segLayerCount = data.layer_count || 0;
  const slider = $("scrub");
  slider.max = Math.max(segCount - 1, 0);
  $("scrubRow").style.display = segCount ? "block" : "none";
  setScrub(segCount - 1, false);
};

function setScrub(idx, scrollDump) {
  if (!segCount) return;
  curSeg = Math.max(0, Math.min(segCount - 1, idx));
  $("scrub").value = curSeg;
  $("scrubInfo").textContent =
    "区間 " + (curSeg + 1) + " / " + segCount +
    "　層 " + (segLayers[curSeg] || "-") + " / " + segLayerCount +
    "　G-code " + (segLines[curSeg] || "-") + " 行目";
  if (window.setPathProgress) {
    window.setPathProgress(curSeg >= segCount - 1 ? -1 : curSeg);
  }
  if (dumpOpen && dumpLines) {
    const line = segLines[curSeg];
    if (scrollDump && line) {
      const view = $("dumpView");
      view.scrollTop = Math.max(0, (line - 1) * DUMP_LINE_H -
                                view.clientHeight / 2);
    }
    renderDump();
  }
}

function escHtml(s) {
  return s.replace(/&/g, "&amp;").replace(/</g, "&lt;");
}

function renderDump() {
  if (!dumpLines) return;
  const view = $("dumpView"), inner = $("dumpInner");
  inner.style.height = dumpLines.length * DUMP_LINE_H + "px";
  const start = Math.max(0, Math.floor(view.scrollTop / DUMP_LINE_H) - 2);
  const count = Math.ceil(view.clientHeight / DUMP_LINE_H) + 5;
  const curLine = curSeg >= 0 ? segLines[curSeg] : -1;
  let html = "";
  for (let i = start; i < Math.min(dumpLines.length, start + count); i++) {
    html += '<div class="dumpLine' + (i + 1 === curLine ? " cur" : "") +
      '" data-line="' + (i + 1) + '" style="top:' + i * DUMP_LINE_H +
      'px"><span class="ln">' + (i + 1) + "</span>" +
      escHtml(dumpLines[i]) + "</div>";
  }
  inner.innerHTML = html;
}

async function loadDump() {
  if (!currentJob || dumpJobId === currentJob.id) return;
  const jobId = currentJob.id;
  dumpLines = ["読み込み中…"];
  renderDump();
  try {
    const res = await fetch("/api/jobs/" + jobId + "/gcode");
    if (!res.ok) throw new Error("HTTP " + res.status);
    const text = await res.text();
    if (!currentJob || currentJob.id !== jobId) return;
    dumpLines = text.split("\n");
    dumpJobId = jobId;
    setScrub(curSeg >= 0 ? curSeg : segCount - 1, true);
  } catch (e) {
    dumpLines = ["G-code の読み込みに失敗しました: " + e.message];
    renderDump();
  }
}

$("scrub").addEventListener("input", e => setScrub(Number(e.target.value), true));
$("scrubAllBtn").addEventListener("click", () => setScrub(segCount - 1, true));
function jumpLayer(delta) {
  if (!segCount) return;
  const cur = segLayers[curSeg] || 1;
  const target = cur + delta;
  let idx = segLayers.findIndex(l => l >= target);
  if (idx < 0) idx = segCount - 1;
  if (delta < 0 && segLayers[idx] > target) idx = Math.max(0, idx - 1);
  setScrub(idx, true);
}
$("prevLayerBtn").addEventListener("click", () => jumpLayer(-1));
$("nextLayerBtn").addEventListener("click", () => jumpLayer(1));
$("dumpBtn").addEventListener("click", () => {
  dumpOpen = !dumpOpen;
  $("dumpView").style.display = dumpOpen ? "block" : "none";
  $("dumpHint").style.display = dumpOpen ? "block" : "none";
  if (dumpOpen) { loadDump(); setScrub(curSeg, true); }
});
$("dumpView").addEventListener("scroll", renderDump);
$("dumpView").addEventListener("click", e => {
  const el = e.target.closest(".dumpLine");
  if (!el || !segCount) return;
  const line = Number(el.dataset.line);
  // その行以下で最後の区間へ (コメント行等は直前の区間)
  let lo = 0, hi = segCount - 1, ans = 0;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (segLines[mid] <= line) { ans = mid; lo = mid + 1; }
    else hi = mid - 1;
  }
  setScrub(ans, false);
});

async function selectJob(id) {
  if (!id) { currentJob = null; renderJob(null); return; }
  try {
    const data = await api("/api/jobs/" + id);
    currentJob = data.job;
  } catch (e) { log("ジョブ取得エラー: " + e.message); return; }
  renderJob(currentJob);
  segCount = 0; curSeg = -1;
  $("scrubRow").style.display = "none";
  if (dumpJobId !== currentJob.id) { dumpLines = null; dumpJobId = null; }
  if (dumpOpen) loadDump();
  $("glView").style.display = "block";
  $("glHint").style.display = "block";
  if (window.showJobPath) {
    window.showJobPath(currentJob.id);
  } else {
    $("glView").innerHTML = '<div class="glerr">3D プレビューを読み込めませんでした (three.js の CDN に接続できていません)。</div>';
  }
}

function renderJob(job) {
  const has = !!job;
  $("dlBtn").disabled = !has;
  $("uploadBtn").disabled = !has;
  $("uploadRootBtn").disabled = !has;
  $("printBtn").disabled = !has;
  $("delJobBtn").disabled = !has;
  const tplSel = $("optTemplate");
  tplSel.disabled = has && job.source === "wrapped";
  if (has && job.template) tplSel.value = job.template;
  updateGenCheck();
  const mismatch = (has && job.wrapped && job.wrapped.mismatch) || [];
  $("tplWarn").style.display = mismatch.length ? "block" : "none";
  $("tplWarn").textContent = mismatch.map(m => "警告: " + m).join("\n");
  if (!has) {
    $("statPre").textContent =
      "ジョブがありません。左で生成するか、G-code ファイルを読み込んでください。";
    return;
  }
  const bb = job.bbox;
  const bbTxt = bb ? "バウンディングボックス: X " + (bb[3] - bb[0]).toFixed(1) +
    " × Y " + (bb[4] - bb[1]).toFixed(1) + " × Z " + (bb[5] - bb[2]).toFixed(1) + " mm\n" : "";
  const zc = job.wrapped && job.wrapped.z_check;
  const zcTxt = !zc ? "" : zc.ok
    ? "終了Zチェック: OK (本体最高 Z " + zc.body_max_z + " mm、終了コードで Z が戻る箇所なし)\n"
    : "終了Zチェック: 警告! 終了コードで Z が戻る箇所が " + zc.hazards.length +
      " 件あります (行 " + zc.hazards.map(h => h.line).join(", ") + ")\n";
  const gp = job.gen_params || [];
  const gpTxt = gp.length ? "プリントパラメータ:\n" + gp.map(p =>
    "  " + p.label + ": " + p.value + (p.actual ? " → " + p.actual : "") +
    (p.value === p.default ? " (既定)" : " (既定: " + p.default + ")")).join("\n") + "\n" : "";
  const st = job.stats;
  const stTxt = st ? "層数: " + st.layers + " フィラメント: " + st.filament_mm + " mm\n" : "";
  const gc = job.gen_config;
  const gcTxt = gc ? "生成時設定: 線幅 " + gc.line_width + "mm / 層高 " + gc.layer_height +
    "mm" + (gc.filament_type ? " / " + gc.filament_type : "") + "\n" : "";
  $("statPre").textContent =
    "ジョブ: " + job.name + " (" + (SOURCE_JA[job.source] || job.source) +
    (job.created ? " " + job.created : "") + ")\n" +
    "テンプレート: " + (job.template || "(合成済みファイル)") +
    "\nファイル: " + job.name + ".gcode.3mf サイズ: " +
    ((job.wrapped && job.wrapped.size) ?? "-") + " bytes\n" +
    stTxt + gcTxt + bbTxt + zcTxt + gpTxt +
    (mismatch.length ? "整合警告:\n" + mismatch.join("\n") + "\n" : "") +
    ((job.warnings || []).length ? "警告:\n" + job.warnings.join("\n") + "\n" : "") +
    (job.log ? "\n--- エンジン出力 ---\n" + job.log : "");
}

$("jobSel").addEventListener("change", () => selectJob($("jobSel").value));
$("genLayerHeight").addEventListener("input", updateGenCheck);
$("optTemplate").addEventListener("change", async () => {
  updateGenCheck();
  if (!currentJob || currentJob.source === "wrapped") return;
  try {
    const data = await api("/api/jobs/" + currentJob.id + "/wrap",
                           { template: $("optTemplate").value });
    currentJob = data.job;
    renderJob(currentJob);
    log("テンプレート " + currentJob.template + " で合成しました");
    ((currentJob.wrapped || {}).mismatch || []).forEach(m => log("警告: " + m));
  } catch (e) { log("合成エラー: " + e.message); }
});
$("loadGcodeBtn").addEventListener("click", () => $("loadGcodeFile").click());
$("loadGcodeFile").addEventListener("change", async () => {
  const f = $("loadGcodeFile").files[0];
  if (!f) return;
  try {
    const buf = new Uint8Array(await f.arrayBuffer());
    let bin = "";
    for (let i = 0; i < buf.length; i += 0x8000) {
      bin += String.fromCharCode.apply(null, buf.subarray(i, i + 0x8000));
    }
    const data = await api("/api/jobs/file",
      { filename: f.name, content_b64: btoa(bin),
        template: $("optTemplate").value || null });
    log("読み込みました: " + f.name + " → ジョブ " + data.job.name);
    await refreshJobs(data.job.id);
  } catch (e) { log("読み込みエラー: " + e.message); }
  $("loadGcodeFile").value = "";
});
$("delJobBtn").addEventListener("click", async () => {
  if (!currentJob) return;
  if (!confirm("ジョブ「" + currentJob.name + "」を削除しますか?")) return;
  try {
    await api("/api/jobs/" + currentJob.id + "/delete", {});
    log("ジョブを削除しました: " + currentJob.name);
    currentJob = null;
    await refreshJobs();
  } catch (e) { log("削除エラー: " + e.message); }
});

async function doGenerate() {
  $("genBtn").disabled = true;
  logGen("生成中…");
  try {
    const lh = parseFloat($("genLayerHeight").value);
    const genProfile = lh > 0 ? { layer_height: lh } : null;
    const data = await api("/api/generate", { source: $("srcArea").value,
                                              name: $("jobName").value || "model",
                                              template: $("optTemplate").value || null,
                                              gen_profile: genProfile });
    (data.job.warnings || []).forEach(w => logGen("警告: " + w));
    const zc = data.job.wrapped && data.job.wrapped.z_check;
    if (zc && !zc.ok) {
      logGen("警告: 終了Zチェックで危険な箇所が見つかりました: " +
             JSON.stringify(zc.hazards));
    }
    logGen("生成完了: " + data.job.name + ".gcode.3mf (テンプレート " +
           data.job.template + ")");
    await refreshJobs(data.job.id);
  } catch (e) { logGen("生成エラー: " + e.message); }
  $("genBtn").disabled = false;
}
$("genBtn").addEventListener("click", doGenerate);

$("dlBtn").addEventListener("click", () => {
  if (currentJob) location.href = "/api/jobs/" + currentJob.id + "/file";
});

async function send(kind, dest) {
  if (!currentJob) return;
  const dry = $("dryRun").checked;
  if (kind === "print" && !dry && !$("confirmPlate").checked) {
    log("印刷開始にはプレート確認のチェックが必要です。");
    return;
  }
  if (kind === "print" && !dry) {
    // テンプレートと生成設定の食い違いは印刷開始時に最終確認する
    const mismatch = (currentJob.wrapped || {}).mismatch || [];
    const msg = mismatch.length
      ? "テンプレートと生成設定が食い違っています:\n" +
        mismatch.join("\n") + "\nこのまま印刷を開始しますか?"
      : "本当に印刷を開始しますか?";
    if (!confirm(msg)) return;
  }
  log((kind === "print" ? "印刷開始"
       : dest === "root" ? "カード (ルート) へアップロード" : "アップロード") +
      (dry ? " (ドライラン)" : "") + " …");
  try {
    const data = await api("/api/jobs/" + currentJob.id + "/" + kind,
      { dry_run: dry, confirm: true, dest: dest || undefined,
        options: { bed_levelling: $("calBed").checked, flow_cali: $("calFlow").checked,
                   vibration_cali: $("calVib").checked, timelapse: $("calTimelapse").checked } });
    log(JSON.stringify(data.result, null, 2));
    if (kind === "print" && !dry) {
      // 経過表示と残り時間予想の起点として開始時刻を覚える
      // (l1 は積層の開始を検出したときに記録する)
      printStart = { t: Date.now(), name: currentJob.name, l1: null };
      savePrintStart();
      // 状態変化ログの起点を空にしておき、最初のポーリングで
      // 準備中への遷移から記録されるようにする
      lastLogState = { state: "", stage: null };
      lastLogLayer50 = 0;
      setTimeout(refreshStatus, 3000);
    }
  } catch (e) { log("送信エラー: " + e.message); }
}
$("uploadBtn").addEventListener("click", () => send("upload"));
$("uploadRootBtn").addEventListener("click", () => send("upload", "root"));
$("printBtn").addEventListener("click", () => send("print"));

$("stopBtn").addEventListener("click", async () => {
  const dry = $("dryRun").checked;
  if (!dry && !confirm("印刷を中止しますか?")) return;
  log("印刷中止" + (dry ? " (ドライラン)" : "") + " …");
  try {
    const data = await api("/api/printer/stop", { dry_run: dry, confirm: true });
    log(JSON.stringify(data.result, null, 2));
    if (!dry) setTimeout(refreshStatus, 1500);
  } catch (e) { log("中止エラー: " + e.message); }
});

let lastLightToggle = 0;
$("lightChk").addEventListener("click", async () => {
  const on = $("lightChk").checked;
  lastLightToggle = Date.now();
  try {
    await api("/api/printer/light", { on });
    $("lightState").textContent = on ? "点灯" : "消灯";
  } catch (e) {
    $("lightChk").checked = !on;
    $("lightState").textContent = "エラー: " + e.message;
  }
});

let camOn = false;
let camPoll = null;
async function camStatePoll() {
  try {
    const st = await api("/api/camera/state");
    if (!st.configured) { $("camState").textContent = "プリンタ未設定"; return; }
    $("camState").textContent = st.connected
      ? "接続中 (" + st.frames + " フレーム)"
      : "接続待ち…" + (st.last_error ? " (" + st.last_error + ")" : "");
  } catch (e) { $("camState").textContent = "状態取得エラー"; }
}
$("camBtn").addEventListener("click", async () => {
  camOn = !camOn;
  $("camBtn").textContent = camOn ? "カメラを止める" : "カメラを表示";
  if (camOn) {
    try { await api("/api/camera/power", { on: true }); } catch (e) { log("カメラ開始エラー: " + e.message); }
    $("camImg").style.display = "block";
    $("camImg").src = "/api/camera/stream?t=" + Date.now();
    camStatePoll();
    camPoll = setInterval(camStatePoll, 5000);
  } else {
    clearInterval(camPoll);
    $("camImg").removeAttribute("src");
    $("camImg").style.display = "none";
    $("camState").textContent = "";
    try { await api("/api/camera/power", { on: false }); } catch (e) {}
  }
});

$("saveSrcBtn").addEventListener("click", () => {
  const blob = new Blob([$("srcArea").value], { type: "text/plain" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  // 拡張子は .gmodel.txt にする: 素の .gmodel は Chrome が
  // 「安全でないダウンロード」としてブロックするため
  a.download = ($("jobName").value || "model") + ".gmodel.txt";
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 5000);
  logGen("ソースを保存しました: " + a.download);
});
$("loadSrcBtn").addEventListener("click", () => $("loadSrcFile").click());
$("loadSrcFile").addEventListener("change", async () => {
  const f = $("loadSrcFile").files[0];
  if (!f) return;
  try {
    $("srcArea").value = await f.text();
    // .gmodel.txt の二重拡張子もまとめて落としてジョブ名にする
    const base = f.name.replace(/(\.(gmodel|txt|json))+$/i, "");
    if (base) $("jobName").value = base;
    logGen("ソースを読み込みました: " + f.name + " (自動生成します)");
    // 読み込んだらそのまま生成まで進める (エラーは生成側で表示)
    doGenerate();
  } catch (e) { logGen("ソースの読み込みに失敗: " + e.message); }
  $("loadSrcFile").value = "";
});

$("srcArea").value = SAMPLES["コップ (マクロ版)"];
updateNotifyBtn();
// 通知オンなのにブロックされていたら、開いた時点で知らせる
if (notifyEnabled && ("Notification" in window) &&
    Notification.permission === "denied") {
  showAlert("通知がブラウザにブロックされています。アドレスバーのサイト設定から通知を許可してください", "err");
}
refreshStatus();
refreshJobs();
</script>

<script type="module">
// 3D プレビュー (three.js / CDN)。G-code 座標 (X, Y, Z上) を
// three.js 座標 (X, Z上, -Y) に変換し、ベッド中心 (90, 90) を原点にする。
import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";

let renderer = null, scene = null, camera = null, controls = null, pathObj = null;
let pathPos = null, pathSegCount = 0, headMarker = null;

// スライダー位置までの区間だけ描き、先端にマーカーを置く。
// idx = -1 は全体表示
window.setPathProgress = (idx) => {
  if (!pathObj) return;
  if (idx < 0 || idx >= pathSegCount - 1) {
    pathObj.geometry.setDrawRange(0, Infinity);
    if (headMarker) headMarker.visible = false;
    return;
  }
  pathObj.geometry.setDrawRange(0, (idx + 1) * 2);
  if (headMarker && pathPos) {
    const v = (idx * 2 + 1) * 3;
    headMarker.position.set(pathPos[v], pathPos[v + 1], pathPos[v + 2]);
    headMarker.visible = true;
  }
};

function initGL() {
  const el = document.getElementById("glView");
  renderer = new THREE.WebGLRenderer({ antialias: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.setClearColor(0x101116, 1);
  el.appendChild(renderer.domElement);
  scene = new THREE.Scene();
  camera = new THREE.PerspectiveCamera(45, 1, 0.1, 5000);
  camera.position.set(120, 110, 120);
  controls = new OrbitControls(camera, renderer.domElement);
  controls.enableDamping = true;

  const plate = new THREE.Mesh(
    new THREE.PlaneGeometry(180, 180),
    new THREE.MeshBasicMaterial({ color: 0x1a1c22 }));
  plate.rotation.x = -Math.PI / 2;
  plate.position.y = -0.02;
  scene.add(plate);
  const grid = new THREE.GridHelper(180, 18, 0x3a3f47, 0x2a2e35);
  grid.material.transparent = true;
  grid.material.opacity = 0.5;
  scene.add(grid);

  const resize = () => {
    const w = el.clientWidth, h = el.clientHeight;
    if (!w || !h) return;
    renderer.setSize(w, h);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
  };
  new ResizeObserver(resize).observe(el);
  resize();
  renderer.setAnimationLoop(() => {
    controls.update();
    renderer.render(scene, camera);
  });
}

window.showJobPath = async (jobId) => {
  const el = document.getElementById("glView");
  let data;
  try {
    const res = await fetch("/api/jobs/" + jobId + "/path");
    data = await res.json();
    if (!data.ok) throw new Error(data.error || "パスが取得できません");
  } catch (e) {
    if (!renderer) el.innerHTML = '<div class="glerr">3D プレビューの読み込みに失敗しました: ' + e.message + "</div>";
    return;
  }
  try {
    if (!renderer) initGL();
    const a = data.segments, n = a.length / 3;
    const pos = new Float32Array(n * 3);
    const col = new Float32Array(n * 3);
    const [minx, miny, minz, maxx, maxy, maxz] = data.bbox;
    const cLo = new THREE.Color(0x2dd4bf), cHi = new THREE.Color(0xf5a623), c = new THREE.Color();
    const zspan = Math.max(maxz - minz, 0.001);
    for (let i = 0; i < n; i++) {
      const gx = a[i * 3], gy = a[i * 3 + 1], gz = a[i * 3 + 2];
      pos[i * 3] = gx - 90;
      pos[i * 3 + 1] = gz;
      pos[i * 3 + 2] = -(gy - 90);
      c.lerpColors(cLo, cHi, (gz - minz) / zspan);
      col[i * 3] = c.r; col[i * 3 + 1] = c.g; col[i * 3 + 2] = c.b;
    }
    const geo = new THREE.BufferGeometry();
    geo.setAttribute("position", new THREE.BufferAttribute(pos, 3));
    geo.setAttribute("color", new THREE.BufferAttribute(col, 3));
    const lines = new THREE.LineSegments(
      geo, new THREE.LineBasicMaterial({ vertexColors: true }));
    if (pathObj) {
      scene.remove(pathObj);
      pathObj.geometry.dispose();
      pathObj.material.dispose();
    }
    pathObj = lines;
    scene.add(lines);
    pathPos = pos;
    pathSegCount = data.count || (a.length / 6);
    if (headMarker) { scene.remove(headMarker); headMarker = null; }
    const mr = Math.max(0.8, Math.max(maxx - minx, maxy - miny) * 0.015);
    headMarker = new THREE.Mesh(
      new THREE.SphereGeometry(mr, 16, 12),
      new THREE.MeshBasicMaterial({ color: 0xff3860 }));
    headMarker.visible = false;
    scene.add(headMarker);
    if (window.onPathMeta) window.onPathMeta(jobId, data);

    const center = new THREE.Vector3(
      (minx + maxx) / 2 - 90, (minz + maxz) / 2, -((miny + maxy) / 2 - 90));
    const r = Math.max(maxx - minx, maxy - miny, maxz - minz, 10) / 2;
    const dist = r / Math.tan(THREE.MathUtils.degToRad(camera.fov / 2)) * 1.15;
    camera.position.set(center.x + dist * 0.8, center.y + dist * 0.65, center.z + dist * 0.8);
    controls.target.copy(center);
    controls.update();
  } catch (e) {
    if (!renderer) el.innerHTML = '<div class="glerr">WebGL の初期化に失敗しました: ' + e.message + "</div>";
  }
};
</script>
</body>
</html>
"""
