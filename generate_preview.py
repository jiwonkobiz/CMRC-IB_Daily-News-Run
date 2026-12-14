#!/usr/bin/env python3
"""CMRC Daily Snapshot — Gemini 병행 평가용 프로토타입 생성기.

GitHub Actions 안에서 돌며 docs/preview-gemini.html 만 만든다.
현행 index.html(승인 카드 방식)은 건드리지 않는다. 품질 비교 후 전환 판단용.

- 시장 데이터: data/latest.json (기존 수집 파이프라인 산출물)
- 헤드라인: 연합인포맥스 RSS + 더벨 공개 목록 페이지(가능할 때) + 금융 RSS 폴백
- 큐레이션: Gemini Flash 무료 티어 (secret GEMINI_API_KEY). 모델은
  GEMINI_MODEL 환경변수로 바꿀 수 있고 기본값 gemini-3.8-flash.
- Gemini에게는 기사 "번호"만 고르게 한다. 제목·링크는 원본에서 가져오므로
  링크 환각이 구조적으로 불가능하다.

표준 라이브러리만 쓴다. 의존성 설치 불필요.
사용법:
  python generate_preview.py                # 실제 실행 (GEMINI_API_KEY 필요)
  python generate_preview.py --fake         # 가짜 헤드라인+가짜 Gemini 응답으로 드라이런
"""
import argparse
import html
import math
import json
import os
import time
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))
UA = {"User-Agent": "Mozilla/5.0 (compatible; CMRC-IB-Daily-News-Run preview)"}
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")

# 공개 RSS. 더벨은 공개 RSS를 찾지 못해 목록 페이지 파싱을 시도하고,
# 실패하면 아래 피드만으로 간다(실패해도 죽지 않는다).
FEEDS = [
    ("연합인포맥스", "https://news.einfomax.co.kr/rss/allArticle.xml"),
    ("연합뉴스 경제", "https://www.yna.co.kr/rss/economy.xml"),
    ("매일경제 증권", "https://www.mk.co.kr/rss/50200011/"),
]
THEBELL_LIST = "https://www.thebell.co.kr/front/NewsListShort.asp"

DEAL_CATEGORIES = ["ECM", "DCM", "IPO", "M&A", "Real Asset"]
TABLE_ORDER = [
    ("미국증시", "US Stock Market", "%"),
    ("국내증시", "국내 증시 추이", "%"),
    ("해외주요국증시", "Global Stock Market", "%"),
    ("국내채권", "Fixed Income (KR)", "bp"),
    ("미국채", "Fixed Income (US)", "bp"),
    ("환율", "Currency", "%"),
    ("원자재", "Commodity", "%"),
]


def fetch(url, timeout=20):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def parse_rss(raw, source, limit=60):
    items = []
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return items
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        desc = re.sub(r"<[^>]+>", " ", it.findtext("description") or "")
        desc = re.sub(r"\s+", " ", html.unescape(desc)).strip()[:300]
        if title and link.startswith("http"):
            items.append({"title": html.unescape(title), "url": link,
                          "desc": desc, "source": source})
        if len(items) >= limit:
            break
    return items


def fetch_thebell(limit=40):
    """더벨 공개 목록에서 헤드라인 링크만 긁는다. 유료 본문은 건드리지 않는다."""
    try:
        raw = fetch(THEBELL_LIST).decode("utf-8", "ignore")
    except Exception as e:  # noqa: BLE001 - 폴백이 본체라 실패는 기록만
        print(f"[warn] 더벨 목록 수집 실패: {e}", file=sys.stderr)
        return []
    items, seen = [], set()
    pat = re.compile(
        r'href="(/front/newsview\.asp\?[^"]+)"[^>]*>(.*?)</a>', re.S | re.I)
    for href, text in pat.findall(raw):
        title = re.sub(r"<[^>]+>", " ", text)
        title = re.sub(r"\s+", " ", html.unescape(title)).strip()
        url = "https://www.thebell.co.kr" + html.unescape(href)
        if len(title) < 8 or url in seen:
            continue
        seen.add(url)
        items.append({"title": title, "url": url, "desc": "", "source": "더벨"})
        if len(items) >= limit:
            break
    return items


def collect_headlines():
    items = fetch_thebell()
    for source, url in FEEDS:
        try:
            items += parse_rss(fetch(url), source)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] {source} RSS 실패: {e}", file=sys.stderr)
    # URL 기준 중복 제거, 더벨 우선(앞에 있음)
    seen, out = set(), []
    for it in items:
        if it["url"] in seen:
            continue
        seen.add(it["url"])
        out.append(it)
    return out[:140]


def market_tables(latest):
    """latest.json tables -> 표시용 행 (종가, 전일대비, 1주대비)."""
    tables = []
    src = latest.get("tables", {})
    for key, title, unit in TABLE_ORDER:
        t = src.get(key)
        if not t or not t.get("rows"):
            continue
        rows = t["rows"]  # 최신순
        cols = t.get("columns") or list(rows[0].get("values", {}))
        out_rows = []
        for col in cols:
            vals = [(r["date"], r["values"].get(col)) for r in rows
                    if r.get("values", {}).get(col) is not None]
            if not vals:
                continue
            close = vals[0][1]
            prev = vals[1][1] if len(vals) > 1 else None
            week = vals[5][1] if len(vals) > 5 else (vals[-1][1] if len(vals) > 1 else None)
            def chg(base):
                if base is None or close is None:
                    return None
                return (close - base) * 100 if unit == "bp" else (close / base - 1) * 100
            out_rows.append({"name": col, "close": close,
                             "d1": chg(prev), "w1": chg(week)})
        if out_rows:
            tables.append({"title": title, "unit": unit,
                           "asOf": rows[0]["date"], "rows": out_rows})
    return tables


def build_prompt(headlines, tables, report_date, target_date):
    lines = [f"[{i}] ({h['source']}) {h['title']}" + (f" — {h['desc']}" if h["desc"] else "")
             for i, h in enumerate(headlines)]
    market = []
    for t in tables:
        for r in t["rows"]:
            d1 = f"{r['d1']:+.2f}{t['unit']}" if r["d1"] is not None else "-"
            market.append(f"{r['name']} {r['close']} ({d1})")
    return f"""너는 한국 IB팀의 아침 뉴스런 큐레이터다. 보고서 날짜 {report_date}, 시장 데이터 기준일 {target_date} 종가.

시장 지표: {'; '.join(market)}

아래 헤드라인 목록에서 골라 JSON만 출력하라. 설명·마크다운 금지.
규칙:
- summary: 시황 요약 3줄. 국내 증시 / 뉴욕·글로벌 / 금리·환율 순. 위 시장 지표 숫자를 정확히 인용하고, 없는 숫자는 만들지 마라.
- news: 주요 뉴스 5건. 시장·거시·자본시장 관련만. 중복 주제는 하나만.
- deals: ECM, DCM, IPO, M&A, Real Asset 각 1~2건. 해당 카테고리 기사가 목록에 없으면 빈 배열. 억지로 채우지 마라.
  ECM=유상증자·CB/BW/EB·블록딜, DCM=회사채·채권 발행, IPO=공모·상장, M&A=인수합병·매각·PE 거래, Real Asset=부동산·인프라·리츠·PF.
- 각 항목은 {{"idx": 목록 번호, "summary": "한 줄 요약"}}. 요약은 제목 반복이 아니라 핵심 수치·의미를 담은 한 문장.
- idx는 반드시 목록에 있는 번호만 써라.

헤드라인:
{chr(10).join(lines)}

출력 형식:
{{"summary":["...","...","..."],"news":[{{"idx":0,"summary":"..."}}],"deals":{{"ECM":[],"DCM":[],"IPO":[],"M&A":[],"Real Asset":[]}}}}"""


def call_gemini(prompt):
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise SystemExit("GEMINI_API_KEY 환경변수가 없습니다 (GitHub Secret 확인).")
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{GEMINI_MODEL}:generateContent")
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2,
                             "responseMimeType": "application/json"},
    }).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "x-goog-api-key": key})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                data = json.loads(r.read())
            return data["candidates"][0]["content"]["parts"][0]["text"]
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503) or attempt == 4:
                raise
            time.sleep(10 * (attempt + 1))


def validate_curation(raw_text, headlines):
    """Gemini JSON 검증. 범위 밖 idx·형식 오류는 버리고, 빈 카테고리는 빈 채로 둔다."""
    text = raw_text.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    data = json.loads(text)
    def pick(items, limit):
        out, used = [], set()
        for it in items or []:
            idx = it.get("idx") if isinstance(it, dict) else None
            if not isinstance(idx, int) or not (0 <= idx < len(headlines)) or idx in used:
                continue
            used.add(idx)
            h = headlines[idx]
            out.append({"title": h["title"], "url": h["url"],
                        "summary": str(it.get("summary", "")).strip()})
            if len(out) >= limit:
                break
        return out
    summary = [str(s).strip() for s in data.get("summary", []) if str(s).strip()][:3]
    deals = [{"category": c, "items": pick((data.get("deals") or {}).get(c), 2)}
             for c in DEAL_CATEGORIES]
    return {"summary": summary, "news": pick(data.get("news"), 5), "deals": deals}


# ── 차트 (최근 1년) ──────────────────────────────────────────────
# Yahoo chart API는 GitHub Actions(데이터센터 IP)에서 차단돼 차트가 비었다.
# 그래서 1차 소스는 레포에 적립된 data/store.json(points[표][컬럼][날짜]=값)이고,
# store가 1년치에 못 미치면 Stooq CSV로 과거 구간을 보완한다(겹치는 날짜는 store 우선).
# 둘 다 실패하면 차트만 빼고 나머지는 그대로 발행한다(경고 로그).
CHART_STORE_KEYS = {  # 차트명 -> (store 표, store 컬럼, Stooq 심볼)
    "KOSPI": ("국내증시", "KOSPI", "^kospi"),
    "KOSDAQ": ("국내증시", "KOSDAQ", "^kosdaq"),
    "US10Y": ("미국채", "US 10Y", "10usy.b"),
}
CHART_MIN_POINTS = 20      # 이보다 적으면 차트 생략
CHART_FULL_POINTS = 200    # 대략 1년 영업일. 미만이면 Stooq 보완 시도


def _clean_series(pairs, target_date=""):
    """[(date, value)] 정렬·중복 제거·기준일 이후 절단·최근 1년만."""
    by_date = {}
    for day, val in pairs:
        try:
            v = float(val)
        except (TypeError, ValueError):
            continue
        if day and (not target_date or day <= target_date):
            by_date[day] = v
    out = sorted(by_date.items())
    if out:
        cutoff = (datetime.strptime(out[-1][0], "%Y-%m-%d")
                  - timedelta(days=365)).strftime("%Y-%m-%d")
        out = [(d, v) for d, v in out if d >= cutoff]
    return out


def load_store_series(store_path, target_date=""):
    """data/store.json -> {'KOSPI': [...], 'KOSDAQ': [...], 'US10Y': [...]}."""
    try:
        store = json.loads(Path(store_path).read_text(encoding="utf-8"))
        points = store.get("points", {})
    except Exception as e:  # noqa: BLE001 - 차트는 부가 요소
        print(f"[warn] store.json 읽기 실패 ({store_path}): {e}", file=sys.stderr)
        return {name: [] for name in CHART_STORE_KEYS}
    out = {}
    for name, (table, col, _sym) in CHART_STORE_KEYS.items():
        series = (points.get(table) or {}).get(col) or {}
        out[name] = _clean_series(series.items(), target_date)
    return out


def fetch_stooq_series(symbol, target_date=""):
    """Stooq 일봉 CSV 종가 [(date, value)]. 실패 시 []."""
    q = urllib.parse.quote(symbol, safe="")
    url = f"https://stooq.com/q/d/l/?s={q}&i=d"
    try:
        raw = fetch(url, timeout=15).decode("utf-8", "ignore")
    except Exception as e:  # noqa: BLE001
        print(f"[warn] Stooq {symbol} 수집 실패: {e}", file=sys.stderr)
        return []
    pairs = []
    for line in raw.splitlines()[1:]:  # Date,Open,High,Low,Close,Volume
        parts = line.split(",")
        if len(parts) >= 5 and parts[0][:4].isdigit():
            pairs.append((parts[0].strip(), parts[4].strip()))
    out = _clean_series(pairs, target_date)
    if len(out) < CHART_MIN_POINTS:
        print(f"[warn] Stooq {symbol} 데이터 부족 ({len(out)}건)", file=sys.stderr)
        return []
    return out


def fetch_charts(target_date="", store_path="data/store.json"):
    """store 우선, 1년치 부족분만 Stooq로 보완. 기준일 이후 포인트는 절단."""
    charts = load_store_series(store_path, target_date)
    for name, (_t, _c, symbol) in CHART_STORE_KEYS.items():
        if len(charts[name]) >= CHART_FULL_POINTS:
            continue
        extra = fetch_stooq_series(symbol, target_date)
        if extra:
            # 과거 구간은 Stooq, 겹치는 날짜는 store(자체 수집) 값 우선
            charts[name] = _clean_series(extra + charts[name], target_date)
        if len(charts[name]) < CHART_MIN_POINTS:
            print(f"[warn] {name} 차트 데이터 부족 ({len(charts[name])}건) — 생략",
                  file=sys.stderr)
            charts[name] = []
    return charts


def _svg_line(series, x0, x1, y0, y1, vmin, vmax):
    """시계열 -> SVG polyline points 문자열. x는 인덱스 기준 균등 배치."""
    n = len(series)
    pts = []
    for i, (_, v) in enumerate(series):
        x = x0 + (x1 - x0) * (i / (n - 1) if n > 1 else 0)
        y = y1 - (y1 - y0) * ((v - vmin) / (vmax - vmin) if vmax > vmin else 0.5)
        pts.append(f"{x:.1f},{y:.1f}")
    return " ".join(pts)


def _padded_range(series):
    vals = [v for _, v in series]
    lo, hi = min(vals), max(vals)
    pad = (hi - lo) * 0.06 or abs(hi) * 0.01 or 1.0
    return lo - pad, hi + pad


def svg_dual_chart(left, right, left_name, right_name):
    """KOSPI(좌축, 네이비)/KOSDAQ(우축, 브라스) 이중축 라인 차트."""
    if len(left) < 20 or len(right) < 20:
        return ""
    W, H, L, R, T, B = 560, 230, 52, 52, 26, 30
    x0, x1, y0, y1 = L, W - R, T, H - B
    lmin, lmax = _padded_range(left)
    rmin, rmax = _padded_range(right)
    grid, labels = [], []
    for i in range(5):
        frac = i / 4
        y = y1 - (y1 - y0) * frac
        grid.append(f'<line x1="{x0}" y1="{y:.1f}" x2="{x1}" y2="{y:.1f}" '
                    f'stroke="#d9e2ef" stroke-width="1"/>')
        labels.append(
            f'<text x="{x0 - 6}" y="{y + 4:.1f}" text-anchor="end" '
            f'font-size="11" fill="#5d6f88">{lmin + (lmax - lmin) * frac:,.0f}</text>'
            f'<text x="{x1 + 6}" y="{y + 4:.1f}" '
            f'font-size="11" fill="#5d6f88">{rmin + (rmax - rmin) * frac:,.0f}</text>')
    mid = left[len(left) // 2][0]
    return (
        f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" '
        f'aria-label="{esc(left_name)} {esc(right_name)} 최근 1년 추이">'
        f'<text x="{x0}" y="14" font-size="12" font-weight="700" fill="#0f3687">'
        f'— {esc(left_name)} {left[-1][1]:,.2f}</text>'
        f'<text x="{x0 + 170}" y="14" font-size="12" font-weight="700" fill="#b08a3c">'
        f'— {esc(right_name)} {right[-1][1]:,.2f}</text>'
        + "".join(grid) + "".join(labels)
        + f'<polyline fill="none" stroke="#b08a3c" stroke-width="1.6" '
          f'points="{_svg_line(right, x0, x1, y0, y1, rmin, rmax)}"/>'
        + f'<polyline fill="none" stroke="#0f3687" stroke-width="1.8" '
          f'points="{_svg_line(left, x0, x1, y0, y1, lmin, lmax)}"/>'
        + f'<text x="{x0}" y="{H - 8}" font-size="11" fill="#5d6f88">{esc(left[0][0])}</text>'
        + f'<text x="{(x0 + x1) / 2:.0f}" y="{H - 8}" text-anchor="middle" '
          f'font-size="11" fill="#5d6f88">{esc(mid)}</text>'
        + f'<text x="{x1}" y="{H - 8}" text-anchor="end" font-size="11" '
          f'fill="#5d6f88">{esc(left[-1][0])}</text></svg>')


def svg_single_chart(series, name, unit="%"):
    """US 10Y 단일 라인 + 옅은 면적 채우기."""
    if len(series) < 20:
        return ""
    W, H, L, R, T, B = 560, 230, 52, 16, 26, 30
    x0, x1, y0, y1 = L, W - R, T, H - B
    vmin, vmax = _padded_range(series)
    pts = _svg_line(series, x0, x1, y0, y1, vmin, vmax)
    grid, labels = [], []
    for i in range(5):
        frac = i / 4
        y = y1 - (y1 - y0) * frac
        grid.append(f'<line x1="{x0}" y1="{y:.1f}" x2="{x1}" y2="{y:.1f}" '
                    f'stroke="#d9e2ef" stroke-width="1"/>')
        labels.append(
            f'<text x="{x0 - 6}" y="{y + 4:.1f}" text-anchor="end" font-size="11" '
            f'fill="#5d6f88">{vmin + (vmax - vmin) * frac:.2f}{unit}</text>')
    mid = series[len(series) // 2][0]
    return (
        f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" '
        f'aria-label="{esc(name)} 최근 1년 추이">'
        f'<text x="{x0}" y="14" font-size="12" font-weight="700" fill="#0f3687">'
        f'— {esc(name)} {series[-1][1]:.3f}{unit}</text>'
        + "".join(grid) + "".join(labels)
        + f'<polygon fill="#e1ebf9" stroke="none" '
          f'points="{x0},{y1} {pts} {x1},{y1}"/>'
        + f'<polyline fill="none" stroke="#0f3687" stroke-width="1.8" points="{pts}"/>'
        + f'<text x="{x0}" y="{H - 8}" font-size="11" fill="#5d6f88">{esc(series[0][0])}</text>'
        + f'<text x="{(x0 + x1) / 2:.0f}" y="{H - 8}" text-anchor="middle" '
          f'font-size="11" fill="#5d6f88">{esc(mid)}</text>'
        + f'<text x="{x1}" y="{H - 8}" text-anchor="end" font-size="11" '
          f'fill="#5d6f88">{esc(series[-1][0])}</text></svg>')


def _span_label(series):
    """실제 데이터 구간 라벨. store 적립이 짧으면 '최근 1년'이라고 속이지 않는다."""
    if len(series) < 2:
        return "최근 추이"
    days = (datetime.strptime(series[-1][0], "%Y-%m-%d")
            - datetime.strptime(series[0][0], "%Y-%m-%d")).days
    if days >= 330:
        return "최근 1년"
    return f"최근 {max(1, round(days / 30))}개월"


def chart_sections(charts):
    """차트 섹션 HTML. 데이터 없으면 해당 섹션 생략."""
    out = []
    dual = svg_dual_chart(charts.get("KOSPI") or [], charts.get("KOSDAQ") or [],
                          "KOSPI", "KOSDAQ")
    if dual:
        out.append(f'<section><div class="sec-bar"><h2>국내 증시 추이 ({_span_label(charts.get("KOSPI") or [])})</h2>'
                   '<span class="right">KOSPI · KOSDAQ</span></div>'
                   f'<div class="sec-body chart-body">{dual}</div></section>')
    single = svg_single_chart(charts.get("US10Y") or [], "US 10Y")
    if single:
        out.append(f'<section><div class="sec-bar"><h2>US 10Y 금리 ({_span_label(charts.get("US10Y") or [])})</h2>'
                   '<span class="right">미 국채 10년</span></div>'
                   f'<div class="sec-body chart-body">{single}</div></section>')
    return "".join(out)


def fake_charts():
    """드라이런용 합성 1년 시계열 (네트워크 없이 차트 렌더 검증)."""
    base = datetime.now(KST).date()
    def series(start, drift, amp, phase):
        return [((base - timedelta(days=364 - i)).isoformat(),
                 start + drift * i + amp * math.sin(i / 17 + phase))
                for i in range(365) if (base - timedelta(days=364 - i)).weekday() < 5]
    return {"KOSPI": series(2600, 1.8, 90, 0),
            "KOSDAQ": series(720, 0.15, 35, 2),
            "US10Y": series(4.2, 0.0015, 0.25, 4)}



CSS = """
:root{color-scheme:light;--bg:#edf1f7;--surface:#fff;--text:#16263e;--dim:#5d6f88;
--border:#d9e2ef;--navy:#0f3687;--sky:#e1ebf9;--brass:#b08a3c;--up:#c62f3b;--down:#2456c8;
font-family:"Pretendard Variable",Pretendard,-apple-system,"Apple SD Gothic Neo","Malgun Gothic",system-ui,sans-serif}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text)}
a{color:inherit;text-decoration:none}a:hover{text-decoration:underline;text-underline-offset:3px}
main{max-width:1180px;margin:0 auto;padding:20px 16px 36px}
.sheet{background:var(--surface);border:1px solid var(--border);border-radius:10px;
box-shadow:0 1px 3px rgba(15,54,135,.07);padding:20px 24px 26px}
.cover-top{display:flex;flex-wrap:wrap;justify-content:space-between;gap:4px 16px;align-items:baseline}
.cover-team{font-size:15px;font-weight:600;color:var(--navy)}.cover-date{font-size:14px;font-weight:500}
.cover-band{margin-top:8px;display:flex;flex-wrap:wrap;justify-content:space-between;gap:4px 16px;
background:var(--sky);border-bottom:3px solid var(--brass);padding:10px 12px;align-items:center}
.cover-run{font-size:16px;font-weight:800;color:var(--navy)}
.cover-snapshot{text-align:right}.cover-snapshot .big{font-size:21px;font-weight:800;color:var(--navy)}
.cover-snapshot .basis{font-size:12px;color:var(--dim)}
.preview-tag{display:inline-block;background:var(--brass);color:#fff;font-size:11px;font-weight:700;
border-radius:4px;padding:2px 7px;vertical-align:2px;margin-left:8px}
.grid{display:grid;grid-template-columns:1fr;gap:20px;margin-top:20px}
@media(min-width:1024px){.grid{grid-template-columns:1fr 1fr;gap:20px 32px}}
section{min-width:0}.sec-bar{display:flex;justify-content:space-between;align-items:baseline;gap:8px;
background:var(--sky);border-top:1px solid var(--navy);border-bottom:1px solid var(--navy);padding:6px 10px}
.sec-bar h2{margin:0;font-size:15px;font-weight:700;color:var(--navy)}
.sec-bar .right{font-size:12px;color:var(--dim)}.sec-body{padding:10px 4px 0}
.summary-list{list-style:none;margin:0;padding:0;display:grid;gap:8px}
.summary-list li{display:flex;gap:8px;font-size:15px;line-height:1.65;word-break:keep-all}
.dot{flex-shrink:0;width:6px;height:6px;border-radius:50%;background:var(--brass);margin-top:9px}
.news-list{list-style:none;margin:0;padding:0}.news-list li{padding:8px 0;border-bottom:1px solid var(--border)}
.news-list li:last-child{border-bottom:0}
.item-title{font-size:15px;font-weight:600;line-height:1.45;word-break:keep-all}
.item-summary{margin:2px 0 0;font-size:14px;line-height:1.6;color:var(--dim);word-break:keep-all}
table{width:100%;border-collapse:collapse;font-size:13px;font-variant-numeric:tabular-nums}
th{font-size:12px;font-weight:600;color:var(--dim);text-align:right;padding:4px 8px 4px 0;
border-bottom:1px solid rgba(93,111,136,.5);white-space:nowrap}th:first-child{text-align:left}
td{padding:6px 8px 6px 0;border-bottom:1px solid rgba(217,226,239,.7);text-align:right;white-space:nowrap}
td:first-child{text-align:left;font-weight:500}tr:last-child td{border-bottom:0}
td.close{font-weight:700}.up{color:var(--up)}.down{color:var(--down)}.flat{color:var(--dim)}
.chart-body svg{display:block;max-width:100%;height:auto}
.deals{margin-top:20px}.deal-group{display:flex;gap:12px;padding:10px 0;border-bottom:1px solid var(--border)}
.deal-group:last-child{border-bottom:0}
.deal-cat{flex-shrink:0;width:86px;border-right:1px solid var(--border);padding-right:12px;
text-align:center;font-size:14px;font-weight:800;color:var(--navy)}
.deal-items{list-style:none;margin:0;padding:0;display:grid;gap:10px;flex:1;min-width:0}
.deal-empty{margin:0;font-size:14px;color:var(--dim)}
.sheet-foot{margin-top:22px;padding-top:12px;border-top:1px solid var(--border);
display:flex;flex-wrap:wrap;justify-content:space-between;gap:4px 16px;font-size:12px;color:var(--dim)}
"""


def esc(s):
    return html.escape(str(s if s is not None else ""), quote=True)


def fmt_change(v, unit):
    if v is None:
        return '<span class="flat">-</span>'
    cls = "up" if v > 0 else "down" if v < 0 else "flat"
    dec = 1 if unit == "bp" else 2
    return f'<span class="{cls}">{v:+.{dec}f}{unit}</span>'


def render(report_date, target_date, curation, tables, charts=None):
    weekday = "월화수목금토일"[datetime.strptime(report_date, "%Y-%m-%d").weekday()]
    y, m, d = report_date.split("-")
    summary = "".join(f'<li><span class="dot"></span><span>{esc(s)}</span></li>'
                      for s in curation["summary"]) or '<li>시황 요약 없음</li>'
    news = "".join(
        f'<li><a class="item-title" href="{esc(n["url"])}" target="_blank" rel="noopener">'
        f'{esc(n["title"])}</a><p class="item-summary">{esc(n["summary"])}</p></li>'
        for n in curation["news"]) or '<li class="deal-empty">선별된 뉴스 없음</li>'
    table_html = []
    for t in tables:
        rows = "".join(
            f'<tr><td>{esc(r["name"])}</td><td class="close">{r["close"]:,.2f}</td>'
            f'<td>{fmt_change(r["d1"], t["unit"])}</td>'
            f'<td>{fmt_change(r["w1"], t["unit"])}</td></tr>' for r in t["rows"])
        table_html.append(
            f'<section><div class="sec-bar"><h2>{esc(t["title"])}</h2>'
            f'<span class="right">{esc(t["asOf"])} 종가</span></div><div class="sec-body">'
            f'<table><thead><tr><th>지표</th><th>종가</th><th>전일</th><th>1주</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div></section>')
    deals = []
    for g in curation["deals"]:
        if g["items"]:
            items = "".join(
                f'<li><a class="item-title" href="{esc(n["url"])}" target="_blank" rel="noopener">'
                f'{esc(n["title"])}</a><p class="item-summary">{esc(n["summary"])}</p></li>'
                for n in g["items"])
            body = f'<ul class="deal-items">{items}</ul>'
        else:
            body = '<p class="deal-empty">해당 기사 없음</p>'
        deals.append(f'<div class="deal-group"><div class="deal-cat">{esc(g["category"])}</div>{body}</div>')
    return f"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<meta name="color-scheme" content="light" /><link rel="icon" href="data:," />
<title>CMRC IB Daily News Run — Gemini Preview</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/variable/pretendardvariable-dynamic-subset.min.css" />
<style>{CSS}</style></head>
<body><main><div class="sheet">
<div class="cover-top"><span class="cover-team">CMRC Investment Banking Team</span>
<span class="cover-date">{y}년 {int(m)}월 {int(d)}일 ({weekday})</span></div>
<div class="cover-band"><span class="cover-run">IB Daily News Run<span class="preview-tag">GEMINI PREVIEW</span></span>
<span class="cover-snapshot"><span class="big">Daily Snapshot</span>
<div class="basis">{esc(target_date)} 종가 기준 · 병행 평가용</div></span></div>
<div class="grid">
<section><div class="sec-bar"><h2>시황 Summary</h2></div>
<div class="sec-body"><ul class="summary-list">{summary}</ul></div></section>
<section><div class="sec-bar"><h2>주요 News</h2></div>
<div class="sec-body"><ul class="news-list">{news}</ul></div></section>
{chart_sections(charts or {})}
{''.join(table_html)}
</div>
<section class="deals"><div class="sec-bar"><h2>IB Deal Update</h2></div>
<div class="sec-body">{''.join(deals)}</div></section>
<div class="sheet-foot"><span>CMRC IB Daily News Run</span>
<span>Gemini 큐레이션 병행 평가본 — 현행 발행본이 아님</span></div>
</div></main></body></html>
"""


FAKE_HEADLINES = [
    {"title": "코스피, 외국인 매도에 하락 마감", "url": "https://example.com/1",
     "desc": "코스피가 하락했다", "source": "더벨"},
    {"title": "A사, 3,000억원 규모 유상증자 결정", "url": "https://example.com/2",
     "desc": "", "source": "더벨"},
    {"title": "B사 회사채 수요예측 흥행", "url": "https://example.com/3",
     "desc": "", "source": "연합인포맥스"},
    {"title": "C사 IPO 공모가 확정", "url": "https://example.com/4",
     "desc": "", "source": "연합인포맥스"},
]
FAKE_GEMINI = json.dumps({
    "summary": ["국내 증시는 외국인 매도 속에 하락 마감했다.",
                "뉴욕증시는 혼조였다.", "금리와 환율은 보합권이었다."],
    "news": [{"idx": 0, "summary": "외국인 순매도에 코스피 하락."},
             {"idx": 999, "summary": "범위 밖 번호는 버려져야 한다."}],
    "deals": {"ECM": [{"idx": 1, "summary": "A사 유상증자 3,000억원."}],
              "DCM": [{"idx": 2, "summary": "B사 회사채 수요예측 흥행."}],
              "IPO": [{"idx": 3, "summary": "C사 공모가 확정."}],
              "M&A": [], "Real Asset": []},
}, ensure_ascii=False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--latest", default="data/latest.json")
    ap.add_argument("--store", default="data/store.json")
    ap.add_argument("--out", default="docs/preview-gemini.html")
    ap.add_argument("--fake", action="store_true",
                    help="가짜 헤드라인+가짜 Gemini 응답으로 드라이런")
    args = ap.parse_args()

    latest = json.loads(Path(args.latest).read_text(encoding="utf-8"))
    target_date = latest.get("target_date") or ""
    report_date = datetime.now(KST).strftime("%Y-%m-%d")
    tables = market_tables(latest)

    if args.fake:
        headlines, raw = FAKE_HEADLINES, FAKE_GEMINI
        charts = fake_charts()
    else:
        headlines = collect_headlines()
        print(f"헤드라인 {len(headlines)}건 수집")
        if not headlines:
            raise SystemExit("헤드라인 수집 0건 — 소스 도달 불가, 발행 중단")
        raw = call_gemini(build_prompt(headlines, tables, report_date, target_date))
        charts = fetch_charts(target_date, args.store)
        print("차트 데이터: " + ", ".join(f"{k} {len(v)}건" for k, v in charts.items()))

    curation = validate_curation(raw, headlines)
    print(f"선별: 뉴스 {len(curation['news'])}건, "
          + ", ".join(f"{g['category']} {len(g['items'])}" for g in curation["deals"]))
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(report_date, target_date, curation, tables, charts), encoding="utf-8")
    print(f"작성 완료: {out}")


if __name__ == "__main__":
    main()
