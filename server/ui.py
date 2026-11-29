#!/usr/bin/env python3
"""ブラウザ UI (単一 HTML)。app.py がこの文字列をそのまま配信する。

フォームの意味論は Muse スペース版「G-codeモデリングツール」に合わせた:
タイプ別フォーム (固定パラメータは数値入力、式はテキストエリア)、
フォーム編集 → JSON 自動同期、JSON 直編集も可 (上級者向け)。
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
  #printerPill { font-size:12px; color:var(--mut); }
  main { display:grid; grid-template-columns: 380px 1fr; gap:0; flex:1 1 auto; min-height:0; }
  #left { padding:14px 16px; border-right:1px solid var(--bd); overflow-y:auto; }
  #right { padding:14px 16px; min-width:0; overflow-y:auto; }
  @media (max-width: 899px) {
    main { display:block; overflow-y:auto; }
    #left { border-right:none; border-bottom:1px solid var(--bd); overflow:visible; }
    #right { overflow:visible; }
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
  #glView { width:100%; height:420px; border:1px solid var(--bd); border-radius:6px; background:var(--pre); display:none; overflow:hidden; }
  #glView canvas { display:block; }
  #glView .glerr { padding:12px; font-size:12.5px; color:var(--mut); }
  fieldset { border:1px solid var(--bd); border-radius:6px; margin:12px 0; }
  legend { font-size:12px; color:var(--mut); padding:0 6px; }
  .chk { display:flex; gap:6px; align-items:center; font-size:13px; color:#e6e8ea; margin:6px 0; }
  .chk input { width:auto; }
</style>
</head>
<body>
<header>
  <h1>G-codeモデリング &amp; プリンタ送信</h1>
  <button id="genBtn" type="button" class="primary">生成する</button>
  <span id="printerPill">プリンタ: 確認中…</span>
  <button id="statusBtn" type="button">状態を更新</button>
</header>
<main>
  <section id="left">
    <label>ジョブ名 (ファイル名になります)</label>
    <input type="text" id="jobName" value="model1">

    <label>サンプル</label>
    <select id="sampleSel"><option value="">(選ぶとフォームに入ります)</option></select>

    <label>タイプ</label>
    <select id="typeSel">
      <option value="revolve">回転体 (revolve)</option>
      <option value="curve">curve (層レベルの閉曲線)</option>
      <option value="strand">strand (1本の上昇曲線)</option>
      <option value="points">points (3D点列)</option>
      <option value="layers">layers (層ごとの輪郭)</option>
    </select>

    <div id="formArea"></div>

    <fieldset>
      <legend>生成オプション</legend>
      <label>テンプレート (サーバーの templates/ フォルダ内)</label>
      <select id="optTemplate"></select>
      <div class="hint">Studio でスライスした .gcode.3mf を templates/ フォルダに入れると、ここで選べるようになります。</div>
      <label>方式</label>
      <select id="optMode">
        <option value="">自動 (タイプの自然な方式)</option>
        <option value="spiral">スパイラル一筆書き</option>
        <option value="layered">積層型</option>
      </select>
      <label>ピッチ mm (空欄=層高 0.2)</label>
      <input type="number" id="optPitch" step="0.05" min="0.05" placeholder="0.2">
      <label>速度倍率</label>
      <input type="number" id="optSpeed" step="0.1" min="0.1" value="1">
      <label>斜面適応減速 (最小倍率, 空欄=なし)</label>
      <input type="number" id="optSlope" step="0.1" min="0.1" placeholder="">
      <label>流量倍率</label>
      <input type="number" id="optFlow" step="0.05" min="0.5" value="1">
      <label>終端フェード mm</label>
      <input type="number" id="optFade" step="1" min="0" value="10">
      <label class="chk"><input type="checkbox" id="optNoBase"> 土台リングを付けない</label>
      <label>壁の周数 (積層型)</label>
      <input type="number" id="optWalls" step="1" min="1" value="1">
      <label>インフィル (積層型)</label>
      <select id="optInfill"><option value="none">なし</option><option value="solid">solid (全層)</option><option value="disk">円盤層だけ (底用)</option></select>
      <label>ブリム幅 mm (積層型・初層のみ)</label>
      <input type="number" id="optBrim" step="0.5" min="0" value="0">
      <label>土台格子間隔 mm (0でなし・初めの2層)</label>
      <input type="number" id="optGrid" step="0.5" min="0" value="0">
      <label>シーム位置 (積層型)</label>
      <select id="optSeam"><option value="back">背面 (-Y方向)</option><option value="corner">左下の角</option></select>
    </fieldset>

    <details style="margin-top:12px">
      <summary class="hint">上級者向け: JSON を直接編集</summary>
      <textarea id="jsonArea" rows="10" spellcheck="false"></textarea>
      <div class="hint">フォームを編集すると JSON は自動同期します。JSON を書き換えた場合はそちらが優先されます。</div>
    </details>

    <div class="row" style="margin-top:10px">
      <button id="saveJsonBtn" type="button">モデルJSONを保存</button>
      <button id="loadJsonBtn" type="button">モデルJSONを読み込む</button>
      <input type="file" id="loadJsonFile" accept=".json,application/json" style="display:none">
    </div>
  </section>

  <section id="right">
    <h2 style="font-size:15px;margin-top:0">生成ログ</h2>
    <pre id="genLogPre" style="max-height:180px"></pre>
    <h2 style="font-size:15px">結果</h2>
    <div id="glView"></div>
    <div class="hint" id="glHint" style="display:none;margin:4px 0 8px">ドラッグ: 回転 / ホイール・ピンチ: 拡縮 / 右ドラッグ: パン</div>
    <pre id="statPre">まだ生成していません。</pre>
    <div class="row">
      <button id="dlBtn" type="button" disabled>.gcode.3mf をダウンロード</button>
    </div>

    <fieldset>
      <legend>プリンタへ送る (LAN / Developer Mode)</legend>
      <label class="chk"><input type="checkbox" id="dryRun" checked> ドライラン (実際には送らない・内容確認のみ)</label>
      <label class="chk"><input type="checkbox" id="calBed" checked> ベッドレベリング</label>
      <label class="chk"><input type="checkbox" id="calFlow" checked> ダイナミックフローキャリブレーション</label>
      <label class="chk"><input type="checkbox" id="calVib"> 振動補償キャリブレーション (Studio の送信時は常にオフ)</label>
      <label class="chk"><input type="checkbox" id="calTimelapse"> タイムラプス</label>
      <label class="chk"><input type="checkbox" id="confirmPlate"> プレートが空で、フィラメントとプレート種別が合っていることを確認しました</label>
      <div class="row">
        <button id="uploadBtn" type="button" disabled>アップロードのみ</button>
        <button id="printBtn" type="button" class="danger" disabled>印刷開始</button>
      </div>
      <div class="hint">アップロード先はプリンタの microSD の /cache/ です。印刷開始は、プリンタが待機中のときだけ実行されます。</div>
      <div class="row" style="margin-top:8px">
        <button id="stopBtn" type="button" class="danger">印刷を中止</button>
      </div>
      <div class="hint">実行中の印刷を止めます (生成ジョブを選んでいなくても使えます)。</div>
    </fieldset>

    <fieldset>
      <legend>カメラ</legend>
      <div class="row">
        <button id="camBtn" type="button">カメラを表示</button>
        <span id="camState" class="hint"></span>
      </div>
      <img id="camImg" alt="プリンタのカメラ映像" style="width:100%; display:none; border-radius:6px; margin-top:8px">
      <div class="hint">A1 mini のカメラは 0.5〜1 fps 程度の静止画ストリームです。表示中はサーバーがプリンタのカメラに接続し続けます。</div>
      <div class="row" style="margin-top:8px">
        <label style="display:flex; align-items:center; gap:6px; margin:0">
          <input type="checkbox" id="lightChk" style="width:auto"> チャンバーライト
        </label>
        <span id="lightState" class="hint"></span>
      </div>
    </fieldset>

    <h3 style="font-size:13px">印刷ログ</h3>
    <pre id="logPre"></pre>
  </section>
</main>

<script>
"use strict";
const $ = id => document.getElementById(id);
let currentJob = null;
let jsonDirty = false;

const FIELDS = {
  revolve: {
    nums: [["z_max", "高さ z_max (mm)", 30],
           ["seg", "円周分割数 seg", 128]],
    texts: [["r", "r 式 (必須)", "12 + 3*sin(t*pi)"],
            ["exp", "exp 式 (2=円, 大きいほど角ばる)", "2"],
            ["r_in", "r_in 式 (内側の半径, 空欄=穴なし・積層型のみ)", ""],
            ["exp_in", "exp_in 式 (内側, 空欄=exp と同じ)", ""],
            ["rot", "rot 式 (回転, 度)", "0"],
            ["cx", "cx 式", "0"], ["cy", "cy 式", "0"]],
    hint: "式の変数: z = 高さ(mm), t = z/z_max (0..1)。sin/cos/pi 等の math 関数が使えます。r_in を入れると穴つき断面になります (積層型のみ。r_in<=0 の層は穴なし、r_in が r 以上になる層は外壁と内壁の合流として扱います)。"
  },
  strand: {
    nums: [["z_max", "高さ z_max (mm)", 15]],
    texts: [["x", "x 式", "13*cos(2*pi*z/3)"], ["y", "y 式", "13*sin(2*pi*z/3)"]],
    hint: "式の変数: z = 高さ(mm), t = z/z_max。z とともに進む1本の曲線がパスになります。"
  },
  curve: {
    nums: [["turns", "周回数 turns (1周=1層レベル)", 150]],
    texts: [["x", "x 式", "(11 + 1.9*sin(2*pi*h/12))*cos(theta)"],
            ["y", "y 式", "(11 + 1.9*sin(2*pi*h/12))*sin(theta)"]],
    hint: "式の変数: z = 層レベル, theta = 周方向の角度, h = 高さ(mm), t = 進行度。層レベル z の閉曲線が1周分になります。"
  },
  points: { area: ["points", "点列 (1行に1点: x, y, z)", ""], hint: "3D点列そのものが一筆書きパスになります。" },
  layers: { area: ["layers", "輪郭 (1行に1層: x,y x,y x,y ...)", ""], hint: "層ごとの閉輪郭です。穴は layers の JSON 直編集でのみ指定できます。" }
};

// フォームが管理しないキー (seg_len など) は、読み込んだ JSON から
// 引き継いで生成時に落とさないようにする
const MANAGED_KEYS = new Set(["type", "points", "layers"]);
Object.values(FIELDS).forEach(d => {
  (d.nums || []).forEach(([k]) => MANAGED_KEYS.add(k));
  (d.texts || []).forEach(([k]) => MANAGED_KEYS.add(k));
  if (d.area) MANAGED_KEYS.add(d.area[0]);
});
let extraKeys = {};

function buildForm(type) {
  const def = FIELDS[type];
  const area = $("formArea");
  area.innerHTML = "";
  (def.nums || []).forEach(([key, label, val]) => {
    const l = document.createElement("label"); l.textContent = label; area.appendChild(l);
    const i = document.createElement("input"); i.type = "number"; i.step = "any";
    i.id = "f_" + key; i.value = val; area.appendChild(i);
  });
  (def.texts || []).forEach(([key, label, val]) => {
    const l = document.createElement("label"); l.textContent = label; area.appendChild(l);
    const t = document.createElement("textarea"); t.rows = 2; t.id = "f_" + key;
    t.value = val; t.spellcheck = false; area.appendChild(t);
  });
  if (def.area) {
    const [key, label, val] = def.area;
    const l = document.createElement("label"); l.textContent = label; area.appendChild(l);
    const t = document.createElement("textarea"); t.rows = 10; t.id = "f_" + key;
    t.value = val; t.spellcheck = false; area.appendChild(t);
  }
  const h = document.createElement("div"); h.className = "hint"; h.textContent = def.hint; area.appendChild(h);
  area.querySelectorAll("input,textarea").forEach(el => el.addEventListener("input", syncJsonFromForm));
}

function formToModel() {
  const type = $("typeSel").value;
  const def = FIELDS[type];
  const obj = { ...extraKeys, type };
  (def.nums || []).forEach(([key]) => { obj[key] = parseFloat($("f_" + key).value); });
  (def.texts || []).forEach(([key]) => {
    const v = $("f_" + key).value.trim();
    if (v) obj[key] = v;
  });
  if (type === "points") {
    obj.points = $("f_points").value.trim().split("\n").filter(s => s.trim())
      .map(s => s.split(",").map(Number));
  }
  if (type === "layers") {
    obj.layers = $("f_layers").value.trim().split("\n").filter(s => s.trim())
      .map(line => ({ points: line.trim().split(/\s+/).map(p => p.split(",").map(Number)) }));
  }
  return obj;
}

function fillForm(model) {
  extraKeys = {};
  Object.entries(model).forEach(([k, v]) => {
    if (!MANAGED_KEYS.has(k)) extraKeys[k] = v;
  });
  const type = model.type || (model.r !== undefined ? "revolve"
    : model.turns !== undefined ? "curve"
    : model.points ? "points" : model.layers ? "layers" : "strand");
  $("typeSel").value = type;
  buildForm(type);
  const def = FIELDS[type];
  (def.nums || []).forEach(([key]) => { if (model[key] !== undefined) $("f_" + key).value = model[key]; });
  (def.texts || []).forEach(([key]) => { if (model[key] !== undefined) $("f_" + key).value = model[key]; });
  if (type === "points" && model.points)
    $("f_points").value = model.points.map(p => p.join(", ")).join("\n");
  if (type === "layers" && model.layers)
    $("f_layers").value = model.layers.map(l => l.points.map(p => p.join(",")).join(" ")).join("\n");
  syncJsonFromForm();
}

function syncJsonFromForm() {
  jsonDirty = false;
  try { $("jsonArea").value = JSON.stringify(formToModel(), null, 2); } catch (e) {}
}

function helixPoints() {
  const pts = [];
  for (let i = 0; i <= 220; i++) {
    const u = i / 220, a = 2 * Math.PI * 5 * u;
    pts.push([13 * Math.cos(a), 13 * Math.sin(a), 15 * u]);
  }
  return { type: "points", points: pts };
}
function twistLayers() {
  const layers = [];
  for (let i = 0; i < 25; i++) {
    const rot = (90 * i / 24) * Math.PI / 180, pts = [];
    for (let k = 0; k < 4; k++) {
      const a = rot + k * Math.PI / 2 + Math.PI / 4;
      pts.push([11 * Math.SQRT2 * Math.cos(a), 11 * Math.SQRT2 * Math.sin(a)]);
    }
    layers.push({ points: pts });
  }
  return { type: "layers", layers };
}
const SAMPLES = {
  "竹 (curve)": { type: "curve", turns: 150,
    x: "(11 + 1.9*sin(2*pi*h/12))*cos(theta)", y: "(11 + 1.9*sin(2*pi*h/12))*sin(theta)" },
  "コップ (revolve)": { type: "revolve", z_max: 30, r: "12 + 3*sin(t*pi)", exp: "2", rot: "0", cx: "0", cy: "0" },
  "パイプ (revolve・穴つき)": { type: "revolve", z_max: 20, r: "12", exp: "2", r_in: "8", rot: "0", cx: "0", cy: "0" },
  "コップ (revolve・合流底)": { type: "revolve", z_max: 20, r: "12", exp: "2", r_in: "max(8, 12 - z)", rot: "0", cx: "0", cy: "0" },
  "コップ (revolve・円盤底)": { type: "revolve", z_max: 20, r: "12", exp: "2", r_in: "8*min(1, max(0, (z - 1)/0.2))", rot: "0", cx: "0", cy: "0" },
  "ねじれ柱 (revolve)": { type: "revolve", z_max: 25, r: "13", exp: "4", rot: "90*t", cx: "0", cy: "0" },
  "らせん (strand)": { type: "strand", z_max: 15, x: "13*cos(2*pi*z/3)", y: "13*sin(2*pi*z/3)" },
  "らせん点列 (points)": helixPoints(),
  "ツイストタワー (layers)": twistLayers()
};
Object.keys(SAMPLES).forEach(name => {
  const o = document.createElement("option"); o.value = name; o.textContent = name;
  $("sampleSel").appendChild(o);
});
$("sampleSel").addEventListener("change", () => {
  const s = SAMPLES[$("sampleSel").value];
  if (s) fillForm(JSON.parse(JSON.stringify(s)));
});
$("typeSel").addEventListener("change", () => {
  extraKeys = {};
  buildForm($("typeSel").value);
  syncJsonFromForm();
});
$("jsonArea").addEventListener("input", () => { jsonDirty = true; });

function logTo(id, msg) {
  const el = $(id);
  el.textContent += (el.textContent ? "\n" : "") + msg;
  el.scrollTop = el.scrollHeight;
}
// 生成まわり (生成・JSON の読み書き) は右ペイン最上部の生成ログへ、
// 印刷まわり (送信・中止・カメラ) は下部の印刷ログへ分ける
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

function fillTemplates(cfg) {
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
  if (cfg.templates.includes(cur)) sel.value = cur;
  else if (cfg.template) sel.value = cfg.template;
  sel.dataset.key = key;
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

// 残り時間の粗い予想。第一候補はプリンタの開始時刻
// (gcode_start_time) からの経過と層の進み具合の比例配分。
// A1 系は開始時刻を報告しないので、通常はサーバーが記録した
// 「ジョブを最初に見た時刻と層」からの見積もりに落ちる。
// それも無い場合はこの画面で観測した層の進みから見積もる
let etaTrack = { key: null, t0: 0, layer0: 0 };
function updateEtaTrack(st) {
  const key = (st.subtask_name || "") + "|" + (st.total_layer_num || "");
  if (etaTrack.key !== key) {
    etaTrack = { key, t0: Date.now(), layer0: Number(st.layer_num) || 0 };
  }
}
function etaText(st) {
  if (!["RUNNING", "PAUSE", "PREPARE"].includes(st.gcode_state || "")) return "";
  const total = Number(st.total_layer_num), cur = Number(st.layer_num);
  if (!total || !cur || cur >= total) return "";
  const now = Date.now();
  let remain = null;
  const start = Number(st.gcode_start_time);
  if (start) {
    const elapsed = now / 1000 - start;
    // 開始が過去72時間以内でないと時計ずれとして信用しない
    if (elapsed > 0 && elapsed < 72 * 3600) {
      remain = elapsed * (total - cur) / cur;
    }
  }
  if (remain == null) {
    // サーバーが記録した「このジョブを最初に見た時刻と層」から
    const t0 = Number(st.job_start_server), l0 = Number(st.job_start_layer) || 0;
    if (t0 && cur > l0) {
      remain = (now / 1000 - t0) / (cur - l0) * (total - cur);
    }
  }
  if (remain == null && etaTrack.t0 && cur > etaTrack.layer0) {
    const perLayer = (now - etaTrack.t0) / 1000 / (cur - etaTrack.layer0);
    remain = perLayer * (total - cur);
  }
  if (remain == null || remain <= 0) return "";
  const m = Math.max(1, Math.round(remain / 60));
  const txt = m < 60 ? (m + "分")
    : (Math.floor(m / 60) + "時間" + (m % 60 ? (m % 60) + "分" : ""));
  return " 残り約" + txt;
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
    if (!cfg.configured) {
      $("printerPill").textContent = "プリンタ: 未設定 (config.json を編集してください)";
      schedulePoll(null);
      return;
    }
    const s = await api("/api/printer/status");
    const st = s.status;
    updateEtaTrack(st);
    // 進捗はレイヤー数ベースのみ (プリンタ側の進捗%はファイル内の
    // 時間見積もり基準で実態と合わないので出さない)。残り時間は
    // 開始時刻と層の進み具合からの粗い予想を添える
    let prog = "";
    if (st.layer_num != null && st.total_layer_num) {
      const pct = Math.round(100 * st.layer_num / st.total_layer_num);
      prog = " 層=" + st.layer_num + "/" + st.total_layer_num +
             " (" + pct + "%)" + etaText(st);
    }
    // 温度は小数点以下を四捨五入して整数で表示する
    const fmtTemp = v => (v == null || isNaN(Number(v))) ? "?" : String(Math.round(Number(v)));
    $("printerPill").textContent =
      "プリンタ: " + cfg.host + " 状態=" + stateLabel(st) +
      prog +
      " ノズル=" + fmtTemp(st.nozzle_temper) + "℃ ベッド=" + fmtTemp(st.bed_temper) + "℃";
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

$("genBtn").addEventListener("click", async () => {
  let model;
  try {
    model = jsonDirty ? JSON.parse($("jsonArea").value) : formToModel();
  } catch (e) { logGen("JSON の解析に失敗: " + e.message); return; }
  const num = id => { const v = $(id).value; return v === "" ? null : parseFloat(v); };
  const options = {
    mode: $("optMode").value || null,
    pitch: num("optPitch"), speed_factor: num("optSpeed"), speed_slope: num("optSlope"),
    flow_factor: num("optFlow"), fade_mm: num("optFade"),
    no_base: $("optNoBase").checked, walls: parseInt($("optWalls").value || "1", 10),
    infill: $("optInfill").value, seam: $("optSeam").value || "back",
    brim: num("optBrim"), base_grid: num("optGrid")
  };
  $("genBtn").disabled = true;
  logGen("生成中…");
  try {
    const data = await api("/api/generate", { model, options, name: $("jobName").value || "model",
                                              template: $("optTemplate").value || null });
    currentJob = data.job;
    (currentJob.warnings || []).forEach(w => logGen("警告: " + w));
    const bb = currentJob.bbox;
    const bbTxt = bb ? "バウンディングボックス: X " + (bb[3] - bb[0]).toFixed(1) +
      " × Y " + (bb[4] - bb[1]).toFixed(1) + " × Z " + (bb[5] - bb[2]).toFixed(1) + " mm\n" : "";
    const zc = currentJob.z_check;
    const zcTxt = !zc ? "" : zc.ok
      ? "終了Zチェック: OK (本体最高 Z " + zc.body_max_z + " mm、終了コードで Z が戻る箇所なし)\n"
      : "終了Zチェック: 警告! 終了コードで Z が戻る箇所が " + zc.hazards.length +
        " 件あります (行 " + zc.hazards.map(h => h.line).join(", ") + ")\n";
    if (zc && !zc.ok) logGen("警告: 終了Zチェックで危険な箇所が見つかりました: " + JSON.stringify(zc.hazards));
    $("statPre").textContent =
      "ファイル: " + currentJob.file + "\nテンプレート: " + (currentJob.template ?? "-") +
      "\nサイズ: " + currentJob.size + " bytes\n" + bbTxt + zcTxt +
      (currentJob.warnings.length ? "警告:\n" + currentJob.warnings.join("\n") + "\n" : "") +
      "\n--- エンジン出力 ---\n" + currentJob.log;
    $("glView").style.display = "block";
    $("glHint").style.display = "block";
    if (window.showJobPath) {
      window.showJobPath(currentJob.id);
    } else {
      $("glView").innerHTML = '<div class="glerr">3D プレビューを読み込めませんでした (three.js の CDN に接続できていません)。</div>';
    }
    $("dlBtn").disabled = false;
    $("uploadBtn").disabled = false;
    $("printBtn").disabled = false;
    logGen("生成完了: " + currentJob.file);
  } catch (e) { logGen("生成エラー: " + e.message); }
  $("genBtn").disabled = false;
});

$("dlBtn").addEventListener("click", () => {
  if (currentJob) location.href = "/api/jobs/" + currentJob.id + "/file";
});

async function send(kind) {
  if (!currentJob) return;
  const dry = $("dryRun").checked;
  if (kind === "print" && !dry && !$("confirmPlate").checked) {
    log("印刷開始にはプレート確認のチェックが必要です。");
    return;
  }
  if (kind === "print" && !dry && !confirm("本当に印刷を開始しますか?")) return;
  log((kind === "print" ? "印刷開始" : "アップロード") + (dry ? " (ドライラン)" : "") + " …");
  try {
    const data = await api("/api/jobs/" + currentJob.id + "/" + kind,
      { dry_run: dry, confirm: true,
        options: { bed_levelling: $("calBed").checked, flow_cali: $("calFlow").checked,
                   vibration_cali: $("calVib").checked, timelapse: $("calTimelapse").checked } });
    log(JSON.stringify(data.result, null, 2));
    if (kind === "print" && !dry) setTimeout(refreshStatus, 3000);
  } catch (e) { log("送信エラー: " + e.message); }
}
$("uploadBtn").addEventListener("click", () => send("upload"));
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

$("saveJsonBtn").addEventListener("click", () => {
  let model;
  try {
    model = jsonDirty ? JSON.parse($("jsonArea").value) : formToModel();
  } catch (e) { logGen("JSON の解析に失敗: " + e.message); return; }
  const blob = new Blob([JSON.stringify(model, null, 2)], { type: "application/json" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = ($("jobName").value || "model") + ".json";
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 5000);
  logGen("モデルJSONを保存しました: " + a.download);
});
$("loadJsonBtn").addEventListener("click", () => $("loadJsonFile").click());
$("loadJsonFile").addEventListener("change", async () => {
  const f = $("loadJsonFile").files[0];
  if (!f) return;
  try {
    const model = JSON.parse(await f.text());
    fillForm(model);
    const base = f.name.replace(/\.json$/i, "");
    if (base) $("jobName").value = base;
    logGen("モデルJSONを読み込みました: " + f.name);
  } catch (e) { logGen("JSON の読み込みに失敗: " + e.message); }
  $("loadJsonFile").value = "";
});

buildForm("revolve");
fillForm(SAMPLES["竹 (curve)"]);
refreshStatus();
</script>

<script type="module">
// 3D プレビュー (three.js / CDN)。G-code 座標 (X, Y, Z上) を
// three.js 座標 (X, Z上, -Y) に変換し、ベッド中心 (90, 90) を原点にする。
import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";

let renderer = null, scene = null, camera = null, controls = null, pathObj = null;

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
