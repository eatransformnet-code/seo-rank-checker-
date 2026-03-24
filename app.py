# ============================================================
#  SEO順位チェッカー (Yahoo! Japan専用・Render対応版)
#  起動: python app.py
# ============================================================
from flask import Flask, request, jsonify, send_file, Response
import requests
from bs4 import BeautifulSoup
import time
import random
import re
import os
from urllib.parse import urlparse, quote_plus
import sqlite3
from datetime import datetime
import csv
import io

app = Flask(__name__)

# Renderではファイルシステムが一時的なのでメモリDBも選択肢だが
# 永続化のため /tmp に保存
# Render(Linux)では /tmp、Windowsローカルではapp.pyと同じフォルダに保存
DB_PATH = os.environ.get(
    "DB_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "rank_history.db")
)

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:124.0) Gecko/20100101 Firefox/124.0",
]

def get_headers():
    return {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "ja-JP,ja;q=0.9,en-US;q=0.8,en;q=0.7",
        "Accept-Encoding": "gzip, deflate, br",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
    }

def normalize_domain(url: str) -> str:
    url = url.strip()
    if not url.startswith("http"):
        url = "https://" + url
    parsed = urlparse(url)
    domain = parsed.netloc.lower()
    domain = re.sub(r"^www\.", "", domain)
    return domain

def domain_match(target: str, href: str) -> bool:
    try:
        link_domain = normalize_domain(href)
        t = target.lower().strip()
        if link_domain == t: return True
        if link_domain.endswith("." + t): return True
        if t.endswith("." + link_domain): return True
        return False
    except Exception:
        return False

# ─── DB ───────────────────────────────────────────────────────────────────
def init_db():
    with sqlite3.connect(DB_PATH) as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                checked_at TEXT, domain TEXT, keyword TEXT,
                engine TEXT, rank INTEGER, total INTEGER
            )
        """)
        con.commit()

def save_result(domain, keyword, engine, rank, total):
    with sqlite3.connect(DB_PATH) as con:
        con.execute(
            "INSERT INTO history (checked_at,domain,keyword,engine,rank,total) VALUES (?,?,?,?,?,?)",
            (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), domain, keyword, engine, rank, total),
        )
        con.commit()

def load_history(domain=None, keyword=None, limit=200):
    with sqlite3.connect(DB_PATH) as con:
        con.row_factory = sqlite3.Row
        query = "SELECT * FROM history"
        params, conditions = [], []
        if domain:
            conditions.append("domain LIKE ?"); params.append(f"%{domain}%")
        if keyword:
            conditions.append("keyword LIKE ?"); params.append(f"%{keyword}%")
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY checked_at DESC LIMIT ?"
        params.append(limit)
        return [dict(r) for r in con.execute(query, params).fetchall()]

def delete_history(ids=None):
    """ids=Noneで全件削除、ids=[1,2,3]で指定行削除"""
    with sqlite3.connect(DB_PATH) as con:
        if ids:
            placeholders = ",".join("?" * len(ids))
            con.execute(f"DELETE FROM history WHERE id IN ({placeholders})", ids)
        else:
            con.execute("DELETE FROM history")
        con.commit()


# ─── Yahoo! Japan ─────────────────────────────────────────────────────────
YAHOO_SKIP = re.compile(
    r"https?://[^/]*("
    r"yahoo\.co\.jp|yahoo\.com|yahoo-net\.jp|"
    r"lycorp\.co\.jp|lycbiz\.com|privacy\.lycorp|btoptout\.yahoo|"
    r"chiebukuro\.yahoo|map\.yahoo|shopping\.yahoo|auctions\.yahoo|"
    r"news\.yahoo|finance\.yahoo|sports\.yahoo|weather\.yahoo|"
    r"login\.yahoo|accounts\.yahoo|youtube\.com/watch"
    r")",
    re.IGNORECASE
)

def scrape_yahoo_urls(soup):
    seen, urls = set(), []
    def add(href):
        if not href or not href.startswith("http") or href in seen: return
        if YAHOO_SKIP.search(href): return
        seen.add(href); urls.append(href)

    for h3 in soup.find_all("h3"):
        a = h3.find("a", href=True) or h3.find_parent("a")
        if a: add(a.get("href", ""))

    for sel in ["div.w h3 a","li.reg h3 a","div[data-ual-itm] h3 a",
                ".algo-sr h3 a",".sw-CardBase h3 a","ol#contents li h3 a","article h3 a"]:
        for a in soup.select(sel): add(a.get("href", ""))

    if not urls:
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if (href.startswith("http") and not YAHOO_SKIP.search(href)
                    and len(href) > 20 and "?" not in href.split("/")[2]):
                add(href)
    return urls

def check_yahoo(keyword, target_domain, max_results=100):
    rank = total = error = None
    all_urls = []
    try:
        session = requests.Session()
        for page_start in range(1, max_results + 1, 10):
            url = f"https://search.yahoo.co.jp/search?p={quote_plus(keyword)}&n=10&b={page_start}"
            resp = session.get(url, headers=get_headers(), timeout=20)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")

            if page_start == 1:
                for sel in ["#resultcount",".SearchResultsCount","p.count",".results__count","#resultCnt"]:
                    el = soup.select_one(sel)
                    if el:
                        nums = re.findall(r"[\d,]+", el.text)
                        if nums:
                            total = int(re.sub(r"\D", "", nums[0]))
                        break

            page_urls = scrape_yahoo_urls(soup)
            if not page_urls: break
            all_urls.extend(page_urls)
            if len(all_urls) >= max_results: break
            time.sleep(random.uniform(1.0, 2.0))

        for i, u in enumerate(all_urls[:max_results], start=1):
            if rank is None and domain_match(target_domain, u):
                rank = i
    except requests.exceptions.Timeout:
        error = "タイムアウト"
    except Exception as e:
        error = str(e)
    return rank, total, error, all_urls

# ─── HTML ─────────────────────────────────────────────────────────────────
HTML = r"""<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="UTF-8"/>
  <meta name="viewport" content="width=device-width,initial-scale=1.0"/>
  <title>SEO順位チェッカー</title>
  <link rel="preconnect" href="https://fonts.googleapis.com"/>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600&family=Noto+Sans+JP:wght@400;500;600&display=swap" rel="stylesheet"/>
  <style>
    *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: 'Noto Sans JP', 'Inter', -apple-system, sans-serif;
      background: #f4f5f7;
      color: #1f2937;
      font-size: 14px;
      line-height: 1.6;
    }
    .header {
      background: #fff;
      border-bottom: 1px solid #e5e7eb;
      padding: 0 32px;
      height: 54px;
      display: flex;
      align-items: center;
      gap: 12px;
    }
    .header-title { font-size: 15px; font-weight: 600; color: #111827; }
    .header-title span { color: #2563eb; }
    .header-badge {
      font-size: 11px; font-weight: 500;
      background: #eff6ff; color: #2563eb;
      padding: 2px 8px; border-radius: 4px;
      border: 1px solid #bfdbfe;
    }
    .container { max-width: 1060px; margin: 0 auto; padding: 24px 20px; }
    .layout {
      display: grid;
      grid-template-columns: 300px 1fr;
      gap: 18px;
      align-items: start;
    }
    @media (max-width: 720px) { .layout { grid-template-columns: 1fr; } }
    .card {
      background: #fff;
      border: 1px solid #e5e7eb;
      border-radius: 8px;
      overflow: hidden;
    }
    .card-head {
      padding: 12px 18px;
      border-bottom: 1px solid #e5e7eb;
      font-size: 11px;
      font-weight: 600;
      color: #6b7280;
      text-transform: uppercase;
      letter-spacing: .06em;
    }
    .card-body { padding: 18px; }
    label { display: block; font-size: 12px; font-weight: 500; color: #374151; margin-bottom: 5px; }
    input[type=text], textarea {
      width: 100%;
      border: 1px solid #d1d5db;
      border-radius: 6px;
      padding: 8px 11px;
      font-family: inherit;
      font-size: 13px;
      color: #111827;
      outline: none;
      transition: border-color .15s, box-shadow .15s;
      background: #fff;
    }
    input[type=text]:focus, textarea:focus {
      border-color: #2563eb;
      box-shadow: 0 0 0 3px rgba(37,99,235,.08);
    }
    textarea { resize: vertical; min-height: 88px; line-height: 1.55; }
    .field { margin-bottom: 14px; }
    #runBtn {
      width: 100%;
      padding: 9px 16px;
      background: #2563eb;
      color: #fff;
      border: none;
      border-radius: 6px;
      font-family: inherit;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 7px;
      transition: background .15s;
      letter-spacing: .01em;
    }
    #runBtn:hover:not(:disabled) { background: #1d4ed8; }
    #runBtn:disabled { opacity: .5; cursor: not-allowed; }
    .spinner {
      width: 13px; height: 13px;
      border: 2px solid rgba(255,255,255,.3);
      border-top-color: #fff;
      border-radius: 50%;
      animation: spin .65s linear infinite;
      display: none;
    }
    @keyframes spin { to { transform: rotate(360deg); } }
    #status { margin-top: 9px; font-size: 12px; color: #6b7280; min-height: 18px; }
    #status.ok  { color: #16a34a; }
    #status.err { color: #dc2626; }
    .tabs {
      display: flex;
      border-bottom: 1px solid #e5e7eb;
      padding: 0 2px;
    }
    .tab-btn {
      padding: 11px 15px;
      font-size: 13px;
      font-weight: 500;
      color: #6b7280;
      cursor: pointer;
      border-bottom: 2px solid transparent;
      margin-bottom: -1px;
      transition: color .15s, border-color .15s;
    }
    .tab-btn.active { color: #2563eb; border-bottom-color: #2563eb; }
    .tab-pane { display: none; padding: 18px; }
    .tab-pane.active { display: block; }
    .result-list { display: flex; flex-direction: column; gap: 8px; }
    .result-row {
      border: 1px solid #e5e7eb;
      border-radius: 6px;
      overflow: hidden;
      animation: fadeUp .2s ease;
    }
    @keyframes fadeUp { from { opacity: 0; transform: translateY(4px); } }
    .result-row-head {
      padding: 9px 14px;
      background: #f9fafb;
      border-bottom: 1px solid #e5e7eb;
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    .result-kw { font-size: 13px; font-weight: 600; color: #111827; }
    .result-engine {
      font-size: 11px; color: #9ca3af;
      background: #f3f4f6;
      padding: 1px 7px; border-radius: 3px;
    }
    .result-row-body {
      padding: 12px 14px;
      display: flex;
      align-items: center;
      gap: 16px;
    }
    .rank-num {
      font-size: 34px;
      font-weight: 600;
      line-height: 1;
      font-variant-numeric: tabular-nums;
      min-width: 60px;
    }
    .rank-num.top  { color: #16a34a; }
    .rank-num.mid  { color: #d97706; }
    .rank-num.low  { color: #dc2626; }
    .rank-num.none { color: #9ca3af; font-size: 16px; font-weight: 500; }
    .rank-detail { flex: 1; }
    .rank-label { font-size: 12px; color: #6b7280; margin-bottom: 2px; }
    .rank-sub   { font-size: 11px; color: #9ca3af; }
    .rank-bar-wrap { height: 3px; background: #e5e7eb; border-radius: 2px; margin-top: 7px; }
    .rank-bar { height: 100%; border-radius: 2px; transition: width .5s ease; }
    .bar-top { background: #16a34a; }
    .bar-mid { background: #d97706; }
    .bar-low { background: #dc2626; }
    .result-time { font-size: 11px; color: #9ca3af; margin-top: 4px; }
    .result-err  { font-size: 12px; color: #dc2626; }
    .debug-block { margin-bottom: 18px; }
    .debug-kw { font-size: 12px; font-weight: 600; color: #374151; margin-bottom: 4px; }
    .debug-meta { font-size: 11px; color: #9ca3af; margin-bottom: 6px; }
    .url-list { list-style: none; }
    .url-list li {
      display: flex; gap: 8px; padding: 2px 4px;
      border-radius: 3px; font-size: 11px;
      font-family: 'Inter', ui-monospace, monospace;
    }
    .url-list li:hover { background: #f9fafb; }
    .url-list li.hit { background: #f0fdf4; }
    .url-list li.hit .u { color: #16a34a; font-weight: 600; }
    .url-list .n { color: #9ca3af; width: 22px; text-align: right; flex-shrink: 0; }
    .url-list .u { color: #374151; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .hist-bar { display: flex; gap: 8px; margin-bottom: 12px; }
    .hist-bar input { flex: 1; }
    .btn-line {
      padding: 7px 12px;
      background: #fff;
      border: 1px solid #d1d5db;
      border-radius: 6px;
      font-family: inherit;
      font-size: 12px;
      font-weight: 500;
      color: #374151;
      cursor: pointer;
      white-space: nowrap;
      transition: border-color .15s, color .15s;
    }
    .btn-line:hover { border-color: #2563eb; color: #2563eb; }
    table { width: 100%; border-collapse: collapse; font-size: 12px; }
    th {
      text-align: left; padding: 7px 10px;
      font-size: 11px; font-weight: 600;
      color: #6b7280; letter-spacing: .04em;
      border-bottom: 1px solid #e5e7eb;
    }
    td { padding: 8px 10px; border-bottom: 1px solid #f3f4f6; color: #374151; }
    tr:last-child td { border-bottom: none; }
    tr:hover td { background: #fafafa; }
    .td-rank { font-weight: 600; color: #16a34a; }
    .td-rank.mid  { color: #d97706; }
    .td-rank.low  { color: #dc2626; }
    .td-rank.none { color: #9ca3af; font-weight: 400; }
    .empty { text-align: center; padding: 36px 16px; color: #9ca3af; font-size: 13px; }
    .empty-icon { font-size: 26px; margin-bottom: 8px; }
    .btn-danger { color: #dc2626 !important; border-color: #fca5a5 !important; }
    .btn-danger:hover { border-color: #dc2626 !important; background: #fef2f2 !important; }

    .hist-check { width: 14px; height: 14px; cursor: pointer; }
  </style>
</head>
<body>

<div class="header">
  <div class="header-title">SEO<span>順位チェッカー</span></div>
  <span class="header-badge">Yahoo! Japan</span>
  <span class="header-badge" style="background:#fef2f2;color:#9ca3af;border-color:#e5e7eb;">Google</span>
  <span class="header-badge" style="background:#fef2f2;color:#9ca3af;border-color:#e5e7eb;">Bing</span>
  <a href="https://eatransform.net/" target="_blank" style="margin-left:auto;font-size:12px;color:#6b7280;text-decoration:none;display:flex;align-items:center;gap:4px;">
    eatransform.net ↗
  </a>
</div>

<div class="container">
  <div class="layout">

    <div class="card">
      <div class="card-head">検索設定</div>
      <div class="card-body">
        <div class="field">
          <label>対象ドメイン</label>
          <input type="text" id="domain" placeholder="example.com" autocomplete="off"/>
        </div>
        <div class="field">
          <label style="display:flex;justify-content:space-between;align-items:center;">
            キーワード（1行1件・最大10件）
            <span id="kwCount" style="font-size:11px;color:#9ca3af;font-weight:400;">0 / 10</span>
          </label>
          <textarea id="keywords" placeholder="SEO対策" oninput="updateKwCount()"></textarea>
        </div>
        <div class="field">
          <label>検索エンジン</label>
          <div style="display:flex;flex-direction:column;gap:8px;margin-top:4px;">
            <label style="display:flex;align-items:center;gap:10px;cursor:pointer;font-weight:400;color:#111827;">
              <input type="radio" name="engine" value="yahoo" checked style="accent-color:#2563eb;width:15px;height:15px;"/>
              <span>Yahoo! Japan</span>
            </label>
            <label style="display:flex;align-items:center;gap:10px;cursor:pointer;font-weight:400;color:#9ca3af;">
              <input type="radio" name="engine" value="google" style="accent-color:#2563eb;width:15px;height:15px;"/>
              <span>Google <span style="font-size:11px;background:#f3f4f6;padding:1px 6px;border-radius:3px;margin-left:4px;">現在停止中</span></span>
            </label>
            <label style="display:flex;align-items:center;gap:10px;cursor:pointer;font-weight:400;color:#9ca3af;">
              <input type="radio" name="engine" value="bing" style="accent-color:#2563eb;width:15px;height:15px;"/>
              <span>Bing <span style="font-size:11px;background:#f3f4f6;padding:1px 6px;border-radius:3px;margin-left:4px;">現在停止中</span></span>
            </label>
          </div>
        </div>
        <button id="runBtn" onclick="runCheck()">
          <div class="spinner" id="spinner"></div>
          <span id="btnText">チェック開始</span>
        </button>
        <div id="status"></div>
      </div>
    </div>

    <div class="card">
      <div class="tabs">
        <div class="tab-btn active" onclick="switchTab('results',this)">結果</div>
        <div class="tab-btn" onclick="switchTab('debug',this)">取得URL</div>
        <div class="tab-btn" onclick="switchTab('history',this)">履歴</div>
      </div>

      <div class="tab-pane active" id="tab-results">
        <div class="result-list" id="resultList">
          <div class="empty"><div class="empty-icon">🔍</div>ドメインとキーワードを入力してチェックを開始してください</div>
        </div>
      </div>

      <div class="tab-pane" id="tab-debug">
        <div id="debugContent">
          <div class="empty"><div class="empty-icon">📋</div>チェック後に取得URLが表示されます</div>
        </div>
      </div>

      <div class="tab-pane" id="tab-history">
        <div class="hist-bar">
          <input type="text" id="histDomain" placeholder="ドメインで絞り込み" onkeyup="loadHistory()"/>
          <input type="text" id="histKeyword" placeholder="キーワードで絞り込み" onkeyup="loadHistory()"/>
          <button class="btn-line" onclick="exportCsv()">CSV出力</button>
          <button class="btn-line btn-danger" onclick="deleteSelected()">選択削除</button>
          <button class="btn-line btn-danger" onclick="deleteAll()">全削除</button>
        </div>
        <div id="histTable"><div class="empty"><div class="empty-icon">📋</div>履歴はまだありません</div></div>
      </div>
    </div>

  </div>
</div>

<script>
  let debugData = [];

  function switchTab(name, btn) {
    document.querySelectorAll('.tab-pane').forEach(p => p.classList.remove('active'));
    document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
    document.getElementById('tab-' + name).classList.add('active');
    btn.classList.add('active');
    if (name === 'history') loadHistory();
    if (name === 'debug') renderDebug();
  }

  function updateKwCount() {
    const lines = document.getElementById('keywords').value
      .split(String.fromCharCode(10)).map(l => l.trim()).filter(l => l.length > 0);
    const el = document.getElementById('kwCount');
    if (el) {
      el.textContent = lines.length + ' / 10';
      el.style.color = lines.length > 10 ? '#dc2626' : '#9ca3af';
    }
  }

  async function runCheck() {
    const domain = document.getElementById('domain').value.trim();
    const rawKw = document.getElementById('keywords').value.trim();
    if (!domain || !rawKw) {
      setStatus('ドメインとキーワードを入力してください', 'err');
      return;
    }
    const sep = String.fromCharCode(10); const lines = rawKw.split(sep).map(l => l.trim()).filter(l => l);
    if (lines.length > 10) {
      setStatus('キーワードは最大10件までです', 'err');
      return;
    }

    const engine = document.querySelector('input[name="engine"]:checked').value;
    if (engine === 'google' || engine === 'bing') {
      setStatus('Google・Bingは現在使用停止中です。Yahoo! Japanをお使いください。', 'err');
      return;
    }

    // すぐにローディング表示
    setLoading(true);
    setStatus(lines.length + ' 件チェック中…（' + lines.length * 10 + '〜' + lines.length * 20 + '秒ほどかかります）', '');
    document.getElementById('resultList').innerHTML =
      '<div class="empty"><div class="empty-icon" style="animation:spin .8s linear infinite;display:inline-block">⏳</div><br>Yahoo! Japanを検索中です。しばらくお待ちください。</div>';
    debugData = [];

    try {
      const res = await fetch('/check', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ domain, keywords: rawKw })
      });
      if (!res.ok) { setStatus('エラー: ' + res.status, 'err'); return; }
      const data = await res.json();
      if (data.error) { setStatus(data.error, 'err'); return; }

      document.getElementById('resultList').innerHTML = '';
      data.results.forEach(r => {
        renderResult(r);
        debugData.push({ keyword: r.keyword, domain: data.domain, urls: r.urls || [], rank: r.rank });
      });
      setStatus('完了 — ' + data.results.length + ' 件チェックしました', 'ok');
    } catch(e) {
      setStatus('通信エラー: ' + e.message, 'err');
    } finally {
      setLoading(false);
    }
  }

  function renderResult(r) {
    const list = document.getElementById('resultList');
    const cls = r.rank === null ? 'none' : r.rank <= 10 ? 'top' : r.rank <= 30 ? 'mid' : 'low';
    const barCls = cls === 'top' ? 'bar-top' : cls === 'mid' ? 'bar-mid' : cls === 'low' ? 'bar-low' : '';
    const barW = r.rank === null ? 0 : Math.max(4, 100 - (r.rank - 1) * 1.5);
    const cnt = r.urls ? r.urls.length : 0;
    const el = document.createElement('div');
    el.className = 'result-row';
    el.innerHTML = `
      <div class="result-row-head">
        <span class="result-kw">${esc(r.keyword)}</span>
        <span class="result-engine">Yahoo! Japan</span>
      </div>
      <div class="result-row-body">
        <div class="rank-num ${cls}">${r.rank !== null ? r.rank + '位' : '圏外'}</div>
        <div class="rank-detail">
          ${r.error
            ? `<div class="result-err">${esc(r.error)}</div>`
            : `<div class="rank-label">${r.rank !== null ? `上位${cnt}件中 ${r.rank}位` : `トップ${cnt}件に未掲載`}</div>
               ${r.total ? `<div class="rank-sub">インデックス数: ${r.total.toLocaleString()}件</div>` : ''}
               ${r.rank !== null ? `<div class="rank-bar-wrap"><div class="rank-bar ${barCls}" style="width:${barW}%"></div></div>` : ''}`}
          <div class="result-time">${r.checked_at}</div>
        </div>
      </div>`;
    list.appendChild(el);
  }

  function renderDebug() {
    const c = document.getElementById('debugContent');
    if (!debugData.length) { c.innerHTML = '<div class="empty"><div class="empty-icon">📋</div>チェック後に表示されます</div>'; return; }
    c.innerHTML = debugData.map(d => `
      <div class="debug-block">
        <div class="debug-kw">${esc(d.keyword)}</div>
        <div class="debug-meta">取得数: ${d.urls.length}件　${d.rank !== null ? `マッチ: ${d.rank}位` : 'マッチなし'}</div>
        <ul class="url-list">${d.urls.map((u, i) => `
          <li class="${d.rank !== null && i+1 === d.rank ? 'hit' : ''}">
            <span class="n">${i+1}</span>
            <span class="u" title="${esc(u)}">${esc(u)}</span>
          </li>`).join('')}
        </ul>
      </div>`).join('');
  }

  async function loadHistory() {
    const d = document.getElementById('histDomain').value.trim();
    const k = document.getElementById('histKeyword').value.trim();
    const res = await fetch(`/history?domain=${encodeURIComponent(d)}&keyword=${encodeURIComponent(k)}`);
    const rows = await res.json();
    const c = document.getElementById('histTable');
    if (!rows.length) { c.innerHTML = '<div class="empty"><div class="empty-icon">📋</div>履歴はまだありません</div>'; return; }
    c.innerHTML = `<table><thead><tr>
      <th><input type="checkbox" onchange="document.querySelectorAll('.hist-check').forEach(c=>c.checked=this.checked)"/></th>
      <th>日時</th><th>ドメイン</th><th>キーワード</th><th>順位</th><th>インデックス数</th>
    </tr></thead><tbody>${rows.map(r => {
      const rc = r.rank===null?'none':r.rank<=10?'':r.rank<=30?'mid':'low';
      return `<tr>
        <td><input type="checkbox" class="hist-check" data-id="${r.id}"/></td>
        <td>${r.checked_at}</td><td>${esc(r.domain)}</td><td>${esc(r.keyword)}</td>
        <td class="td-rank ${rc}">${r.rank!==null?r.rank+'位':'圏外'}</td>
        <td>${r.total?r.total.toLocaleString():'—'}</td></tr>`;
    }).join('')}</tbody></table>`;
  }

  function exportCsv() {
    const d = document.getElementById('histDomain').value.trim();
    const k = document.getElementById('histKeyword').value.trim();
    window.location.href = `/export?domain=${encodeURIComponent(d)}&keyword=${encodeURIComponent(k)}`;
  }

  function setLoading(f) {
    document.getElementById('runBtn').disabled = f;
    document.getElementById('spinner').style.display = f ? 'block' : 'none';
    document.getElementById('btnText').textContent = f ? 'チェック中…' : 'チェック開始';
  }

  function setStatus(msg, cls) {
    const el = document.getElementById('status');
    el.textContent = msg; el.className = cls;
  }

  function esc(s) {
    return String(s).replace(/[&<>"']/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  }

  // ── 履歴削除 ──────────────────────────────────────────────
  async function deleteSelected() {
    const checks = [...document.querySelectorAll('.hist-check:checked')];
    if (!checks.length) { alert('削除する行をチェックしてください'); return; }
    if (!confirm(`${checks.length}件を削除しますか？`)) return;
    const ids = checks.map(c => parseInt(c.dataset.id));
    await fetch('/history/delete', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({ ids }) });
    loadHistory();
  }

  async function deleteAll() {
    if (!confirm('全件削除しますか？この操作は元に戻せません。')) return;
    await fetch('/history/delete', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({}) });
    loadHistory();
  }


</script>
</body>
</html>"""


# ─── Flask ルート ──────────────────────────────────────────────────────────
@app.route("/")
def index():
    return Response(HTML, mimetype="text/html")

MAX_KEYWORDS = 10

@app.route("/check", methods=["POST"])
def check():
    data = request.json
    domain_input = data.get("domain", "").strip()
    keywords = [k.strip() for k in data.get("keywords", "").splitlines() if k.strip()]
    keywords = keywords[:MAX_KEYWORDS]
    if not domain_input or not keywords:
        return jsonify({"error": "ドメインとキーワードを入力してください"}), 400

    target_domain = normalize_domain(domain_input)
    results = []
    for i, keyword in enumerate(keywords):
        if i > 0:
            time.sleep(random.uniform(1.5, 2.5))
        rank, total, err, urls = check_yahoo(keyword, target_domain)
        result = {
            "keyword": keyword,
            "engine": "yahoo",
            "rank": rank,
            "total": total,
            "error": err,
            "urls": urls,
            "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        results.append(result)
        if not err:
            save_result(target_domain, keyword, "yahoo", rank, total)

    return jsonify({"domain": target_domain, "results": results})

@app.route("/history")
def history():
    domain = request.args.get("domain", "")
    keyword = request.args.get("keyword", "")
    return jsonify(load_history(domain or None, keyword or None))

@app.route("/history/delete", methods=["POST"])
def history_delete():
    data = request.json or {}
    ids = data.get("ids")  # None=全件、[1,2,3]=指定行
    delete_history(ids)
    return jsonify({"ok": True})


@app.route("/export")
def export():
    domain = request.args.get("domain", "")
    keyword = request.args.get("keyword", "")
    rows = load_history(domain or None, keyword or None, limit=10000)
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=["checked_at","domain","keyword","engine","rank","total"])
    writer.writeheader()
    writer.writerows(rows)
    output.seek(0)
    return send_file(
        io.BytesIO(output.read().encode("utf-8-sig")),
        mimetype="text/csv", as_attachment=True,
        download_name=f"rank_history_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv",
    )

# gunicornでもローカル起動でも必ずDB初期化
init_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print(f"起動中 → http://localhost:{port}")
    app.run(host="0.0.0.0", port=port, debug=False)