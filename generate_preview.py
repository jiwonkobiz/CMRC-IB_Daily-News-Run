#!/usr/bin/env python3
"""CMRC Daily Snapshot — Gemini 병행 평가용 프로토타입 생성기.

GitHub Actions 안에서 돌며 docs/preview-gemini.html 만 만든다.
현행 index.html(승인 카드 방식)은 건드리지 않는다. 품질 비교 후 전환 판단용.

- 시장 데이터: data/latest.json (종가) + data/store.json (1D/1W/1M 히스토리.
  latest는 최근 10행뿐이라 1M은 store 적립분으로 계산한다).
  단 KOSPI/KOSDAQ는 표(1D/1W/1M)와 1년 차트가 같은 KRX(pykrx) 1년
  시계열(+store·latest 병합, 겹치면 latest>store>KRX)을 쓴다
- 경제지표: Trading Economics 캘린더 (현행 스냅샷과 같은 5개 지표)
- 레이아웃: 현행 index.html과 동일 구성 (2열, 차트 내장, 전일비/1D/1W/1M)
- 헤드라인: 연합인포맥스 RSS + 더벨 공개 목록 페이지(가능할 때) + 금융 RSS 폴백
- 큐레이션: Gemini Flash 무료 티어 (secret GEMINI_API_KEY). 모델은
  GEMINI_MODEL 환경변수로 바꿀 수 있고 기본값 gemini-3.8-flash.
- Gemini에게는 기사 "번호"만 고르게 한다. 제목·링크는 원본에서 가져오므로
  링크 환각이 구조적으로 불가능하다.
- 신선도 게이트: latest.json 기준일(또는 직전 행)에 대기(pending)·실패 칸이
  있으면 옛 종가가 새 날짜로 나가는 것을 막기 위해 프리뷰를 덮어쓰지 않고
  중단한다(2026-12-23/24 아시아 지수 사고). 휴장 이월(carried)은 정상
  게시값이라 로그에만 남긴다.
- 중복 제거: 이전 두 보고서일(docs/<date>.html·index.html·기존 프리뷰)에
  실린 제목/URL은 헤드라인 단계에서 빼고, 선별 단계에서도 다시 거른다
  (2026-12-28 Real Asset 반복 사고).

표준 라이브러리 + pykrx(KRX 지수 히스토리, 없으면 store 폴백).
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
# (출처, URL, 최대 건수) — 앞쪽일수록 우선순위 높음 (캡 적용 시 먼저 유지)
FEEDS = [
    ("연합인포맥스", "https://news.einfomax.co.kr/rss/allArticle.xml", 40),
    ("한국경제 증권", "https://www.hankyung.com/feed/finance", 20),
    ("매일경제 증권", "https://www.mk.co.kr/rss/50200011/", 20),
    ("파이낸셜뉴스 증권",
     "https://www.fnnews.com/rss/r20/fn_realnews_stock.xml", 20),
    ("아시아경제 증권", "https://www.asiae.co.kr/rss/stock.htm", 20),
    ("연합뉴스 경제", "https://www.yna.co.kr/rss/economy.xml", 20),
    ("매일경제 경제", "https://www.mk.co.kr/rss/30100041/", 20),
    ("한국경제 경제", "https://www.hankyung.com/feed/economy", 20),
    ("파이낸셜뉴스 경제",
     "https://www.fnnews.com/rss/r20/fn_realnews_economy.xml", 20),
    ("머니투데이", "https://rss.mt.co.kr/mt_news.xml", 20),
]

# 딜 카테고리가 비지 않도록 Google 뉴스 키워드 RSS로 표적 수집.
# when:2d 로 최근 기사만. 카테고리당 2개 쿼리, 각 12건.
DEAL_QUERIES = [
    ("ECM", "유상증자 when:2d"), ("ECM", "전환사채 발행 when:2d"),
    ("DCM", "회사채 발행 when:2d"), ("DCM", "채권 수요예측 when:2d"),
    ("IPO", "IPO 공모 when:2d"), ("IPO", "상장예비심사 when:2d"),
    ("M&A", "인수합병 when:2d"), ("M&A", "지분 매각 when:2d"),
    ("Real Asset", "프로젝트파이낸싱 when:2d"),
    ("Real Asset", "부동산 PF when:2d"),
    ("Real Asset", "인프라펀드 투자 when:2d"),
    ("Real Asset", "리츠 매입 when:2d"),
]
HEADLINE_CAP = 300
THEBELL_LIST = "https://www.thebell.co.kr/front/NewsListShort.asp"

DEAL_CATEGORIES = ["ECM", "DCM", "IPO", "M&A", "Real Asset"]
TABLE_ORDER = [
    # (area, latest.json 표 키 목록, 제목, 단위) — 현행 스냅샷과 동일 구성
    ("us", ["미국증시"], "US Stock Market", "%"),
    ("kr", ["국내증시"], "국내 증시 추이", "%"),
    ("global", ["해외주요국증시"], "Global Stock Market", "%"),
    ("fi", ["국내채권", "미국채"], "Fixed Income", "bp"),
    ("currency", ["환율"], "Currency", "%"),
    ("commodity", ["원자재"], "Commodity", "%"),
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
        pub = (it.findtext("pubDate") or "").strip()
        published = ""
        if pub:
            try:
                from email.utils import parsedate_to_datetime
                published = parsedate_to_datetime(pub).astimezone(KST).strftime("%Y-%m-%d %H:%M")
            except Exception:
                published = ""
        if title and link.startswith("http"):
            items.append({"title": html.unescape(title), "url": link,
                          "desc": desc, "source": source, "published": published})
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


def _google_news_url(query):
    return ("https://news.google.com/rss/search?q="
            + urllib.parse.quote(query) + "&hl=ko&gl=KR&ceid=KR:ko")


def collect_headlines():
    # 우선순위: 더벨 > 딜 키워드 표적 수집 > 일반 금융 RSS
    items = fetch_thebell()
    for cat, query in DEAL_QUERIES:
        try:
            got = parse_rss(fetch(_google_news_url(query)),
                            f"Google뉴스/{cat}", limit=12)
            # Google 제목의 " - 언론사" 접미사 제거
            for it in got:
                it["title"] = re.sub(r"\s+-\s+[^-]+$", "", it["title"])
            items += got
        except Exception as e:  # noqa: BLE001
            print(f"[warn] Google뉴스 {query} 실패: {e}", file=sys.stderr)
        time.sleep(0.5)  # Google 429 방지
    for source, url, limit in FEEDS:
        try:
            items += parse_rss(fetch(url), source, limit=limit)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] {source} RSS 실패: {e}", file=sys.stderr)
    # URL + 정규화 제목 기준 중복 제거 (앞쪽 우선순위 유지)
    seen_url, seen_title, out = set(), set(), []
    for it in items:
        norm = re.sub(r"[^0-9a-z가-힣]", "", it["title"].lower())[:60]
        if it["url"] in seen_url or (norm and norm in seen_title):
            continue
        seen_url.add(it["url"])
        seen_title.add(norm)
        out.append(it)
    from collections import Counter
    print("헤드라인 수집:", dict(Counter(i["source"] for i in out)),
          f"총 {len(out)}건", file=sys.stderr)
    return out[:HEADLINE_CAP]


# ── 이전 두 보고서일 중복 제거 ────────────────────────────────────
# Actions checkout에는 docs/ 전체가 들어 있다. 라이브 dated 페이지
# (docs/<date>.html, index.html)는 var DATA = {...} JSON을, 기존 프리뷰
# (docs/preview-gemini.html)는 서버 렌더된 item-title 앵커를 담고 있어
# 둘 다 런타임에 파싱할 수 있다. 보고서일 단위로 합집합을 만들고 최근
# 두 보고서일만 기준으로 삼는다. 오늘 날짜 프리뷰(같은 날 재실행)는
# 자기 자신과 중복 판정하지 않도록 제외한다.
def _norm_title(title):
    return re.sub(r"[^0-9a-z가-힣]", "", html.unescape(str(title or "")).lower())


def _norm_url(url):
    u = html.unescape(str(url or "")).strip()
    try:
        p = urllib.parse.urlsplit(u)
    except ValueError:
        return u.lower()
    # Google 뉴스 RSS 링크는 같은 기사라도 수집마다 달라질 수 있어
    # 제목 정규화가 1차 기준이고, URL은 추적 파라미터만 걷어낸 보조 기준이다.
    query = [(k, v) for k, v in urllib.parse.parse_qsl(p.query)
             if not k.lower().startswith("utm_")]
    return urllib.parse.urlunsplit(
        (p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"),
         urllib.parse.urlencode(query), ""))


def _item_keys(title, url):
    keys = set()
    t = _norm_title(title)
    if t:
        keys.add(("title", t))
    u = _norm_url(url)
    if u:
        keys.add(("url", u))
    return keys


def _items_from_data_html(text):
    """라이브 페이지 var DATA = {...} -> (reportDate, [(title, url)]) 또는 None."""
    m = re.search(r"var DATA\s*=\s*", text)
    if not m:
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(text[m.end():])
    except (json.JSONDecodeError, ValueError):
        return None
    items = []
    for n in data.get("news") or []:
        if isinstance(n, dict):
            items.append((n.get("title", ""), n.get("url", "")))
    for g in data.get("deals") or []:
        for n in (g.get("items") or []) if isinstance(g, dict) else []:
            if isinstance(n, dict):
                items.append((n.get("title", ""), n.get("url", "")))
    return data.get("reportDate", ""), items


def _items_from_preview_html(text):
    """프리뷰 페이지(서버 렌더) -> (reportDate, [(title, url)]). item-title만."""
    m = re.search(r"(\d{4})년 (\d{1,2})월 (\d{1,2})일", text)
    date = (f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
            if m else "")
    items = []
    for href, title in re.findall(
            r'<a class="item-title" href="([^"]+)"[^>]*>(.*?)</a>', text, re.S):
        t = re.sub(r"\s+", " ",
                   html.unescape(re.sub(r"<[^>]+>", " ", title))).strip()
        items.append((t, html.unescape(href)))
    return date, items


def load_previous_item_keys(docs_dir, report_date, preview_path=""):
    """이전 두 보고서일에 실린 기사 제목/URL 키 집합. 실패해도 죽지 않는다
    (기준을 못 읽으면 경고 로그를 남기고 중복 제거 없이 진행)."""
    docs = Path(docs_dir)
    editions = {}  # date -> {"sources": [...], "keys": set, "count": int}

    def add(date, items, source):
        if not date or date >= report_date or not items:
            return
        e = editions.setdefault(date, {"sources": [], "keys": set(), "count": 0})
        e["sources"].append(source)
        e["count"] += len(items)
        for title, url in items:
            e["keys"] |= _item_keys(title, url)

    def read(path):
        try:
            return path.read_text(encoding="utf-8", errors="ignore")
        except OSError as e:
            print(f"[warn] 이전 보고서 읽기 실패 ({path}): {e}", file=sys.stderr)
            return ""

    if docs.is_dir():
        for p in sorted(docs.glob("????-??-??.html")):
            parsed = _items_from_data_html(read(p))
            if parsed:
                add(parsed[0] or p.stem, parsed[1], p.name)
            else:
                print(f"[warn] 이전 보고서 파싱 실패: {p}", file=sys.stderr)
        index = docs / "index.html"
        if index.is_file():
            parsed = _items_from_data_html(read(index))
            if parsed:
                add(parsed[0], parsed[1], "index.html")
    previews = []
    for cand in (Path(preview_path) if preview_path else None,
                 docs / "preview-gemini.html"):
        if cand is not None and cand not in previews:
            previews.append(cand)
    for preview in previews:
        if preview.is_file():
            date, items = _items_from_preview_html(read(preview))
            add(date, items, preview.name)
            break  # 기존 프리뷰는 한 파일만 기준
    chosen = sorted(editions, reverse=True)[:2]
    keys = set()
    for d in chosen:
        keys |= editions[d]["keys"]
    print("중복 제거 기준 이전 보고서: " + (
        ", ".join(f"{d}({'+'.join(editions[d]['sources'])}, "
                  f"{editions[d]['count']}건)" for d in chosen) or "없음"),
        file=sys.stderr)
    return keys


def filter_previous_headlines(headlines, previous_keys):
    """이전 두 보고서일 반복 기사를 Gemini 후보에서 아예 뺀다.
    선별 후 제거하면 카테고리가 비지만, 후보에서 빼면 Gemini가
    다음 후보를 고를 수 있다."""
    if not previous_keys:
        return headlines
    kept, removed = [], []
    for h in headlines:
        target = (removed if _item_keys(h.get("title", ""), h.get("url", ""))
                  & previous_keys else kept)
        target.append(h)
    for h in removed:
        print(f"[dedup] 이전 보고서 반복 제외: {h['title']}", file=sys.stderr)
    if removed:
        print(f"[dedup] 헤드라인 {len(removed)}건 제외 (이전 두 보고서일 반복)",
              file=sys.stderr)
    return kept


def _decimals(name, unit):
    if unit == "bp":
        return 3
    if name in ("엔/원", "유로/달러"):
        return 4
    if name in ("천연가스", "구리"):
        return 3
    return 2


def load_store_points(store_path):
    """data/store.json -> points[표][컬럼][날짜]=값. 실패 시 {} (latest만으로 진행)."""
    try:
        store = json.loads(Path(store_path).read_text(encoding="utf-8"))
        return store.get("points", {}) or {}
    except Exception as e:  # noqa: BLE001 - store는 보완 소스
        print(f"[warn] store.json 읽기 실패 ({store_path}): {e}", file=sys.stderr)
        return {}


def market_tables(latest, store_points=None, target_date=""):
    """latest.json + store.json -> {area: 표시용 표} (종가, 전일비, 1D, 1W, 1M).

    latest는 최근 10행뿐이라 1M(21영업일 전)은 store 적립 히스토리로 계산한다.
    겹치는 날짜는 latest 우선. 기준일(target_date) 이후 값(장중 적립분)은
    종가 기준을 지키기 위해 버린다. 변동 오프셋은 현행 스냅샷과 같은
    1/5/21 영업일.

    """
    store_points = store_points or {}
    tables = {}
    src = latest.get("tables", {})
    cap = target_date or max(
        (r["date"] for t in src.values() for r in t.get("rows", [])), default="")
    for area, keys, title, unit in TABLE_ORDER:
        out_rows, as_of = [], ""
        for key in keys:
            t = src.get(key) or {}
            rows = t.get("rows") or []  # 최신순
            store_cols = store_points.get(key) or {}
            cols = t.get("columns") or list(store_cols)
            if not cols and rows:
                cols = list(rows[0].get("values", {}))
            for col in cols:
                by_date = {}
                for day, val in (store_cols.get(col) or {}).items():
                    if val is not None:
                        by_date[day] = val
                for r in rows:  # 겹치는 날짜는 latest(최신 수집) 우선
                    v = r.get("values", {}).get(col)
                    if v is not None:
                        by_date[r["date"]] = v
                vals = sorted(((d, v) for d, v in by_date.items()
                               if not cap or d <= cap), reverse=True)
                if not vals:
                    continue
                close_date, close = vals[0]
                as_of = max(as_of, close_date)
                if cap and close_date < cap:
                    print(f"[warn] {key} {col} 종가가 기준일보다 오래됨 "
                          f"({close_date} < {cap})", file=sys.stderr)
                def at(i):
                    return vals[i][1] if len(vals) > i else None
                def chg(base):
                    if base is None or close is None:
                        return None
                    if unit == "bp":
                        return (close - base) * 100
                    return (close / base - 1) * 100 if base else None
                prev = at(1)
                change = None
                if prev is not None and close is not None:
                    change = (close - prev) * 100 if unit == "bp" else close - prev
                out_rows.append({"name": col, "close": close, "change": change,
                                 "d1": chg(prev), "w1": chg(at(5)), "m1": chg(at(21)),
                                 "decimals": _decimals(col, unit)})
        if out_rows:
            tables[area] = {"title": title, "unit": unit, "asOf": as_of, "rows": out_rows}
    return tables


# ── 기준일 신선도 게이트 ──────────────────────────────────────────
# 대기(pending) 칸은 latest.json에서 null인데 market_tables가 store의
# 옛 값을 끌어와 새 보고서 날짜 아래 옛 종가·전일비를 조용히 찍었다
# (2026-12-23 아시아 5개, 2026-12-24 Nikkei 225 — 12/21 값이 12/22·12/23
# 종가로 게시되고 다른 아시아 1D%도 12/21 기준으로 벌어졌다).
# 직접 재수집으로 패치하지 않는다: Yahoo는 Actions 데이터센터 IP에서
# 막혀 있고(국내 지수 주석 참조), 아시아 지수·환율 교차환율에 대해 이
# 생성기가 검증한 대체 소스가 없어 틀린 숫자를 새로 만들 위험이 크다.
# 대신 발행을 멈춘다. 워크플로의 commit 단계는 생성 실패 시 돌지
# 않으므로 기존 프리뷰가 그대로 남고, ::error:: 로그가 결함을 드러낸다.
# carried_columns(휴장 이월)는 수집기가 캘린더/소스 통과로 판정한 정상
# 게시값이라 막지 않고 로그에만 남긴다.
def check_market_freshness(latest, target_date):
    """(defects, carried) — 표시되는 모든 표·컬럼을 기준일 기준으로 검사."""
    defects, carried = [], []
    tables = latest.get("tables") or {}
    failed = latest.get("failed_columns") or {}
    if not target_date:
        return ["latest.json에 target_date가 없음"], carried
    for _area, keys, _title, _unit in TABLE_ORDER:
        for key in keys:
            t = tables.get(key) or {}
            rows = sorted(t.get("rows") or [],
                          key=lambda r: r.get("date", ""), reverse=True)
            cols = t.get("columns") or (
                list(rows[0].get("values", {})) if rows else [])
            if not rows or not cols:
                defects.append(f"{key}: 표/행 없음 (수집 미완료)")
                continue
            target_row = next(
                (r for r in rows if r.get("date") == target_date), None)
            if target_row is None:
                defects.append(
                    f"{key}: 기준일 {target_date} 행 없음 "
                    f"(최신 행 {rows[0].get('date')}) — 앵커 미수신으로 "
                    "행이 보류된 상태라 옛 종가가 나갈 수 있어 중단")
                continue
            prev_row = next(
                (r for r in rows if r.get("date", "") < target_date), None)
            for col in cols:
                if col in (failed.get(key) or {}):
                    defects.append(
                        f"{key}/{col}: 수집 실패 컬럼(failed_columns) — "
                        "옛 store 값으로 메워 게시하지 않음")
                elif (col in (target_row.get("pending_columns") or [])
                        or (target_row.get("values") or {}).get(col) is None):
                    defects.append(
                        f"{key}/{col}: 기준일 {target_date} 대기(pending) 칸 "
                        "— 옛 종가가 새 날짜로 나갈 수 있어 중단")
                elif (prev_row is not None
                        and col in (prev_row.get("pending_columns") or [])):
                    defects.append(
                        f"{key}/{col}: 직전 행 {prev_row.get('date')} "
                        "대기(pending) 칸 — 1D 변동 기준이 이틀치로 "
                        "벌어져 중단")
                elif col in (target_row.get("carried_columns") or []):
                    carried.append(f"{key}/{col}")
    return defects, carried


def enforce_market_freshness(latest, target_date, report_date,
                             allow_pending=False):
    defects, carried = check_market_freshness(latest, target_date)
    if carried:
        print(f"[carried] 휴장 이월 게시값 {len(carried)}칸: "
              f"{', '.join(carried)}", file=sys.stderr)
    # 기준일 자체가 오래된 경우(수집 미실행)는 공휴일과 기계적으로
    # 구분할 수 없어 중단하지 않고 경고만 남긴다(검수 단계 판단).
    try:
        start = datetime.strptime(target_date, "%Y-%m-%d").date()
        end = datetime.strptime(report_date, "%Y-%m-%d").date()
        gap = sum(1 for i in range(1, (end - start).days)
                  if (start + timedelta(days=i)).weekday() < 5)
        if gap:
            print(f"::warning::시장 데이터 기준일 {target_date}와 보고서일 "
                  f"{report_date} 사이에 평일 {gap}일이 비어 있음 — "
                  "수집 지연인지 공휴일인지 확인 필요", file=sys.stderr)
    except ValueError:
        pass
    if not defects:
        print(f"신선도 게이트 통과: 기준일 {target_date} 전 표시 칸 확정",
              file=sys.stderr)
        return
    for d in defects:
        print(f"::error::신선도 게이트: {d}", file=sys.stderr)
    msg = (f"신선도 게이트 실패 {len(defects)}건 — 프리뷰를 덮어쓰지 않고 "
           "중단한다. 수집(daily.yml) 재실행 후 프리뷰를 다시 돌릴 것. "
           "결함: " + "; ".join(defects))
    if allow_pending:
        print(f"::warning::--allow-pending 지정으로 게이트 무시: {msg}",
              file=sys.stderr)
        return
    raise SystemExit(msg)


def build_prompt(headlines, tables, report_date, target_date):
    lines = [f"[{i}] ({h['source']}" + (f", {h['published']}" if h.get("published") else "") + f") {h['title']}" + (f" — {h['desc']}" if h["desc"] else "")
             for i, h in enumerate(headlines)]
    market = []
    for t in tables.values():
        for r in t["rows"]:
            d1 = f"{r['d1']:+.2f}{t['unit']}" if r["d1"] is not None else "-"
            market.append(f"{r['name']} {r['close']} ({d1})")
    return f"""너는 한국 IB팀의 아침 뉴스런 큐레이터다. 보고서 날짜 {report_date}, 시장 데이터 기준일 {target_date} 종가.

시장 지표: {'; '.join(market)}

아래 헤드라인 목록에서 골라 JSON만 출력하라. 설명·마크다운 금지.
규칙:
- summary: 시황 요약 3줄. 국내 증시 / 뉴욕·글로벌 / 금리·환율 순. 위 시장 지표 숫자를 정확히 인용하고, 없는 숫자는 만들지 마라.
- news: 주요 뉴스 5건. 시장·거시·자본시장 관련만. 중복 주제는 하나만. 같은 중요도면 발행 시각이 가장 최근인 기사를 우선하라.
- deals: ECM, DCM, IPO, M&A, Real Asset 각 1~2건. 각 카테고리 안에서 발행 시각이 가장 최근인 거래부터 우선하라. 전일 종가 기준일 이후~보고서 아침 사이 나온 기사를 먼저 고르고, 오래된 기사는 최근 후보가 없을 때만 써라. 해당 카테고리 기사가 목록에 없으면 빈 배열. 억지로 채우지 마라. 아래 정의에 엄격히 맞는 기사만 넣어라. 애매하면 넣지 마라.
  ECM=주식 자본시장 거래만: 유상증자, CB/BW/EB 발행, 블록딜, 자사주 매입·소각 등 지분 관련 자금조달. 단순 주가 움직임·실적 뉴스는 제외.
  DCM=채권 자본시장 거래만: 회사채·금융채·ABS 발행, 채권 수요예측·금리 결정 등 부채 자금조달. 금리·채권시장 시황 일반 뉴스는 제외.
  IPO=기업공개만: 공모주 청약·수요예측, 상장 심사·예비심사, 상장일·공모가 확정. 이미 상장된 기업의 일반 뉴스는 제외.
  M&A=지분 거래만: 인수합병, 지분 매각·인수, PE/VC 투자·회수(엑시트), 경영권 거래. 단순 제휴·MOU·사업 협력은 제외.
  Real Asset=실물자산 투자·금융 거래만: 인프라 PF, 부동산 PF, 실물자산 투자·금융, 데이터센터/물류센터/발전소(신재생 포함) 투자·개발금융, 리츠 자산 매입·매각, 인프라펀드 거래.
  Real Asset 제외: 건설사 수주·계약 체결(해외 플랜트·인프라 수주 포함), 건설·부동산 기업의 일반 실적/분양/사업 뉴스, 단순 개발 계획 발표. 자금조달·투자 거래가 핵심이 아니면 Real Asset이 아니다.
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
            with urllib.request.urlopen(req, timeout=180) as r:
                data = json.loads(r.read())
            return data["candidates"][0]["content"]["parts"][0]["text"]
        except (urllib.error.HTTPError, TimeoutError, urllib.error.URLError) as e:
            code = getattr(e, 'code', None)
            if code not in (None, 429, 500, 502, 503) or attempt == 4:
                raise
            time.sleep(10 * (attempt + 1))


# Real Asset 가드: 프롬프트로 정의를 조여도 Gemini가 건설사 수주 뉴스를
# 반복해서 넣었다(2026-12-14). 프롬프트에만 맡기지 않고 검증 단계에서
# 원본 제목·설명 기준으로 결정적으로 거른다. Gemini 요약은 근거로 쓰지
# 않는다(모델이 PF라고 써넣을 수 있으므로).
REAL_ASSET_EXCLUDE = ("수주", "도급계약", "공사계약", "시공계약", "건설계약",
                      "분양", "착공", "준공", "입찰", "낙찰")
# 수주성 기사라도 이 신호가 있으면 PF/자금조달 거래가 핵심일 수 있어 살린다.
REAL_ASSET_STRONG = ("pf", "프로젝트파이낸싱", "프로젝트 파이낸싱", "자금조달",
                     "개발금융", "리파이낸싱", "투자금융")
# Real Asset으로 인정하려면 최소 하나의 투자·금융 신호가 있어야 한다.
REAL_ASSET_SIGNAL = REAL_ASSET_STRONG + (
    "실물자산", "인프라펀드", "부동산펀드", "리츠", "펀드", "매입", "매각",
    "인수", "편입", "투자", "대출", "지분", "자산운용", "금융")


def _is_real_asset(headline):
    text = (headline.get("title", "") + " " + headline.get("desc", "")).lower()
    if not any(k in text for k in REAL_ASSET_SIGNAL):
        return False
    if any(k in text for k in REAL_ASSET_EXCLUDE) and \
            not any(k in text for k in REAL_ASSET_STRONG):
        return False
    return True


def validate_curation(raw_text, headlines, previous_keys=None):
    """Gemini JSON 검증. 범위 밖 idx·형식 오류는 버리고, 빈 카테고리는 빈 채로 둔다.

    previous_keys(이전 두 보고서일 제목/URL)는 헤드라인 필터를 통과했더라도
    여기서 다시 거른다. used는 뉴스·딜 전체에서 공유해 같은 기사가
    두 섹션에 겹쳐 실리지 않게 한다."""
    previous_keys = previous_keys or set()
    text = raw_text.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    data = json.loads(text)
    used = set()
    def pick(items, limit, category=""):
        out = []
        for it in items or []:
            idx = it.get("idx") if isinstance(it, dict) else None
            if not isinstance(idx, int) or not (0 <= idx < len(headlines)) or idx in used:
                continue
            h = headlines[idx]
            if _item_keys(h["title"], h["url"]) & previous_keys:
                print(f"[dedup] 선별 단계 반복 제외: {h['title']}",
                      file=sys.stderr)
                continue
            if category == "Real Asset" and not _is_real_asset(h):
                print(f"[warn] Real Asset 가드 제외: {h['title']}",
                      file=sys.stderr)
                continue
            used.add(idx)
            out.append({"title": h["title"], "url": h["url"],
                        "published": h.get("published", ""),
                        "summary": str(it.get("summary", "")).strip()})
            if len(out) >= limit:
                break
        out.sort(key=lambda x: x.get("published", ""), reverse=True)
        return out
    summary = [str(s).strip() for s in data.get("summary", []) if str(s).strip()][:3]
    news = pick(data.get("news"), 5)  # 뉴스가 먼저 골라야 딜과 겹칠 때 뉴스가 산다
    deals = [{"category": c, "items": pick((data.get("deals") or {}).get(c), 2, c)}
             for c in DEAL_CATEGORIES]
    return {"summary": summary, "news": news, "deals": deals}


# ── 차트 (최근 1년) ──────────────────────────────────────────────
# 국내 지수(KOSPI/KOSDAQ)는 KRX(pykrx)가 원본이다. Yahoo로 긁으면 안 된다
# (Actions 데이터센터 IP 차단도 있고, 국내 지수는 KRX가 맞는 소스다).
# KRX 1년 시계열에 store 적립분을 병합하고, US 10Y는 store 적립분을 쓴다.
# 그래도 1년치에 못 미치면 Stooq CSV로 과거 구간을 보완한다(store 우선).
# 전부 실패하면 차트만 빼고 나머지는 그대로 발행한다(경고 로그).
# KOSPI/KOSDAQ 시계열은 표의 1D/1W/1M 계산과도 공유한다(unified_kr_series).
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
    points = load_store_points(store_path)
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


KRX_INDEX_CODES = {"KOSPI": "1001", "KOSDAQ": "2001"}


def fetch_krx_series(target_date=""):
    """KRX(pykrx) 지수 1년 종가. KRX_ID/KRX_PW 환경변수로 로그인(pykrx 자동).
    pykrx 미설치·로그인 실패 시 {} (store 폴백)."""
    # pykrx는 import 시점에 KRX 로그인을 시도하다 JSONDecodeError 등으로
    # 죽을 수 있다(ImportError가 아님). 어떤 실패든 store 폴백으로 넘겨
    # 발행 자체는 계속되게 한다.
    try:
        from pykrx import stock
    except Exception as e:  # noqa: BLE001
        print(f"[warn] pykrx import/로그인 실패 ({type(e).__name__}: {e})"
              " — KRX 차트 생략, store 사용", file=sys.stderr)
        return {}
    try:
        end = target_date or datetime.now().strftime("%Y-%m-%d")
        start = (datetime.strptime(end, "%Y-%m-%d")
                 - timedelta(days=370)).strftime("%Y%m%d")
        out = {}
        for name, code in KRX_INDEX_CODES.items():
            try:
                df = stock.get_index_ohlcv(start, end.replace("-", ""), code)
                pairs = [(idx.strftime("%Y-%m-%d"), row["종가"])
                         for idx, row in df.iterrows()]
                series = _clean_series(pairs, target_date)
                if len(series) >= CHART_MIN_POINTS:
                    out[name] = series
                else:
                    print(f"[warn] KRX {name} 데이터 부족 ({len(series)}건)",
                          file=sys.stderr)
            except Exception as e:  # noqa: BLE001
                print(f"[warn] KRX {name} 수집 실패: {e}", file=sys.stderr)
        return out
    except Exception as e:  # noqa: BLE001
        print(f"[warn] KRX 수집 실패 ({type(e).__name__}: {e})"
              " — store 사용", file=sys.stderr)
        return {}


def unified_kr_series(target_date="", store_points=None, latest=None):
    """KOSPI/KOSDAQ 단일 기준 시계열: KRX 1년 + store + latest 병합.

    표(종가·전일비·1D/1W/1M)와 차트가 이 시계열 하나를 공유하므로
    두 곳의 종가·기준일이 어긋날 수 없다. 겹치는 날짜는
    latest(최신 수집) > store(자체 적립) > KRX 순으로 우선한다.
    기준일(target_date) 이후 값은 _clean_series가 잘라낸다.
    store만으로 이미 1년치가 쌓였으면 KRX 호출을 생략한다.
    """
    store_points = store_points or {}
    kr_table = store_points.get("국내증시") or {}
    out = {name: _clean_series((kr_table.get(name) or {}).items(), target_date)
           for name in KRX_INDEX_CODES}
    if any(len(out[n]) < CHART_FULL_POINTS for n in KRX_INDEX_CODES):
        for name, series in fetch_krx_series(target_date).items():
            out[name] = _clean_series(series + out[name], target_date)
    rows = ((latest or {}).get("tables", {}).get("국내증시") or {}).get("rows") or []
    for name in KRX_INDEX_CODES:
        extra = [(r["date"], r["values"][name]) for r in rows
                 if r.get("values", {}).get(name) is not None]
        if extra:
            out[name] = _clean_series(out[name] + extra, target_date)
    return out


def inject_kr_series(store_points, kr_series):
    """통합 KR 시계열을 store_points 사본의 국내증시에 덮어쓴다(표 계산용)."""
    points = {t: dict(cols) for t, cols in (store_points or {}).items()}
    kr = dict(points.get("국내증시") or {})
    for name, series in kr_series.items():
        if series:
            kr[name] = dict(series)
    points["국내증시"] = kr
    return points


def fetch_charts(target_date="", store_path="data/store.json", kr_series=None):
    """차트 시계열. KOSPI/KOSDAQ는 표와 같은 통합 KR 시계열을 그대로 쓰고,
    US10Y는 store(+부족하면 Stooq)."""
    charts = load_store_series(store_path, target_date)
    if kr_series is not None:
        for name in KRX_INDEX_CODES:
            charts[name] = list(kr_series.get(name) or [])
    elif any(len(charts[n]) < CHART_FULL_POINTS for n in KRX_INDEX_CODES):
        for name, series in fetch_krx_series(target_date).items():
            charts[name] = _clean_series(series + charts[name], target_date)
    for name, (_t, _c, symbol) in CHART_STORE_KEYS.items():
        if kr_series is not None and name in KRX_INDEX_CODES:
            # 표와 같은 통합 시계열을 그대로 쓴다. Stooq로 차트만 보완하면
            # 표·차트 기준이 다시 갈라지므로 KR 지수는 보완하지 않는다.
            if len(charts[name]) < CHART_MIN_POINTS:
                print(f"[warn] {name} 차트 데이터 부족 ({len(charts[name])}건) — 생략",
                      file=sys.stderr)
                charts[name] = []
            continue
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




def _padded_range(series):
    vals = [v for _, v in series]
    lo, hi = min(vals), max(vals)
    pad = (hi - lo) * 0.06 or abs(hi) * 0.01 or 1.0
    return lo - pad, hi + pad


def _month_ticks(dates, max_ticks=7):
    """월 시작 지점 틱, 최대 max_ticks개로 솎아낸다 (현행 차트와 동일)."""
    seen, out = set(), []
    for i, d in enumerate(dates):
        key = d[:7]
        if key not in seen:
            seen.add(key)
            out.append(i)
    while len(out) > max_ticks:
        out = out[::2]
    return out


def _line_chart_svg(series, height, left_w, right_w, left_color, right_color,
                    left_fmt, right_fmt, aria, area=False):
    """현행 스냅샷 lineChart와 동일한 SVG. series: [{name,color,points,axis,width}]."""
    W, H, mL, mR, mT, mB = 560, height, left_w, right_w, 6, 20
    iw, ih = W - mL - mR, H - mT - mB
    dates = [d for d, _ in series[0]["points"]]
    n = len(dates)
    domains = {}
    for axis in ("left", "right"):
        vals = [v for sr in series if sr.get("axis", "left") == axis
                for _, v in sr["points"]]
        if vals:
            domains[axis] = _padded_range([(None, v) for v in vals])

    def x(i):
        return mL + (iw / 2 if n <= 1 else iw * i / (n - 1))

    def y(axis, v):
        lo, hi = domains[axis]
        return mT + ih * (1 - (v - lo) / (hi - lo))

    svg = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{esc(aria)}">']
    if area:
        pts = series[0]["points"]
        path = "".join(("M" if i == 0 else "L") + f"{x(i):.1f},{y('left', v):.1f}"
                       for i, (_, v) in enumerate(pts))
        path += f"L{x(n - 1):.1f},{mT + ih}L{x(0):.1f},{mT + ih}Z"
        svg.append(f'<path d="{path}" fill="#e1ebf9" fill-opacity="0.75" stroke="none"/>')
    lo, hi = domains["left"]
    for i in range(5):
        v = lo + (hi - lo) * i / 4
        yy = y("left", v)
        svg.append(f'<line x1="{mL}" x2="{W - mR}" y1="{yy:.1f}" y2="{yy:.1f}" stroke="#e3eaf4"/>'
                   f'<text x="{mL - 5}" y="{yy:.1f}" dy="3.5" text-anchor="end" '
                   f'font-size="11" fill="{left_color}">{esc(left_fmt(v))}</text>')
    if "right" in domains:
        lo, hi = domains["right"]
        for i in range(5):
            v = lo + (hi - lo) * i / 4
            svg.append(f'<text x="{W - mR + 5}" y="{y("right", v):.1f}" dy="3.5" '
                       f'font-size="11" fill="{right_color}">{esc(right_fmt(v))}</text>')
    svg.append(f'<line x1="{mL}" x2="{W - mR}" y1="{mT + ih}" y2="{mT + ih}" stroke="#d9e2ef"/>')
    for i in _month_ticks(dates):
        d = dates[i]
        svg.append(f'<text x="{x(i):.1f}" y="{H - 5}" text-anchor="middle" '
                   f'font-size="11" fill="#5d6f88">{d[2:4]}.{d[5:7]}</text>')
    for sr in series:
        axis = sr.get("axis", "left")
        path = "".join(("M" if i == 0 else "L") + f"{x(i):.1f},{y(axis, v):.1f}"
                       for i, (_, v) in enumerate(sr["points"]))
        svg.append(f'<path d="{path}" fill="none" stroke="{sr["color"]}" '
                   f'stroke-width="{sr.get("width", 1.9)}" stroke-linejoin="round" '
                   f'stroke-linecap="round"/>')
        last = sr["points"][-1][1]
        svg.append(f'<circle cx="{x(n - 1):.1f}" cy="{y(axis, last):.1f}" r="3" '
                   f'fill="{sr["color"]}" stroke="#fff" stroke-width="1.2"/>')
    svg.append(f'<line class="hover-line" x1="0" x2="0" y1="{mT}" y2="{mT + ih}" '
               f'stroke="#b08a3c" stroke-width="1" opacity="0"/></svg>')
    hover = {"dates": dates, "W": W, "mL": mL, "iw": iw,
             "series": [{"name": sr["name"], "color": sr["color"],
                         "points": [[d, v] for d, v in sr["points"]]}
                        for sr in series]}
    return "".join(svg), hover


def _span_label(series):
    """실제 데이터 구간 라벨. store 적립이 짧으면 '최근 1년'이라고 속이지 않는다."""
    if len(series) < 2:
        return "최근 추이"
    days = (datetime.strptime(series[-1][0], "%Y-%m-%d")
            - datetime.strptime(series[0][0], "%Y-%m-%d")).days
    if days >= 330:
        return "최근 1년"
    return f"최근 {max(1, round(days / 30))}개월"


def kr_chart_block(charts):
    """국내 증시 추이 섹션 상단 차트 (범례·캡션 포함). 데이터 없으면 ('', None)."""
    kospi = charts.get("KOSPI") or []
    kosdaq = charts.get("KOSDAQ") or []
    # 두 시리즈의 날짜가 어긋나면 x축·호버 인덱스가 밀리므로 공통 날짜만 쓴다
    common = {d for d, _ in kospi} & {d for d, _ in kosdaq}
    kospi = [(d, v) for d, v in kospi if d in common]
    kosdaq = [(d, v) for d, v in kosdaq if d in common]
    if len(kospi) < CHART_MIN_POINTS or len(kosdaq) < CHART_MIN_POINTS:
        return "", None
    series = [
        {"name": "KOSPI", "points": kospi, "color": "#0f3687", "axis": "left", "width": 1.9},
        {"name": "KOSDAQ", "points": kosdaq, "color": "#5b8cc9", "axis": "right", "width": 1.7},
    ]
    span = _span_label(kospi)
    svg, hover = _line_chart_svg(
        series, height=228, left_w=50, right_w=42,
        left_color="#0f3687", right_color="#5b8cc9",
        left_fmt=lambda v: f"{round(v):,}", right_fmt=lambda v: f"{round(v):,}",
        aria=f"{span} KOSPI·KOSDAQ 추이 ({kospi[0][0]}부터 {kospi[-1][0]}까지)")
    hover.update({"decimals": 2, "unit": ""})
    cap = f'<span>{span} · {kospi[0][0]} ~ {kospi[-1][0]}</span>'
    for sr in series:
        pts = sr["points"]
        if pts and pts[0][1]:
            r = (pts[-1][1] - pts[0][1]) / pts[0][1] * 100
            cap += f'<span class="{move_class(r)}">{sr["name"]} {fmt_signed(r, 1, "%")}</span>'
    legend = "".join(f'<span><i style="background:{sr["color"]}"></i>{sr["name"]}</span>'
                     for sr in series)
    block = (f'<figure id="fig-kr"><div class="legend">{legend}</div>'
             f'<div class="chart">{svg}</div><div class="tip"></div>'
             f'<figcaption>{cap}</figcaption></figure>')
    return block, hover


def fi_chart_block(charts):
    """Fixed Income 섹션 상단 US 10Y 차트. 데이터 없으면 ('', None)."""
    pts = charts.get("US10Y") or []
    if len(pts) < CHART_MIN_POINTS:
        return "", None
    series = [{"name": "US 10Y", "points": pts, "color": "#b08a3c", "axis": "left"}]
    span = _span_label(pts)
    svg, hover = _line_chart_svg(
        series, height=168, left_w=44, right_w=8,
        left_color="#5d6f88", right_color="#5d6f88",
        left_fmt=lambda v: f"{v:.1f}%", right_fmt=lambda v: f"{v:.1f}%",
        aria=f"{span} US 10Y 금리 추이 ({pts[0][0]}부터 {pts[-1][0]}까지)", area=True)
    hover.update({"decimals": 3, "unit": "%"})
    last, first = pts[-1][1], pts[0][1]
    diff_bp = (last - first) * 100
    vs = "1년 전 대비" if span == "최근 1년" else "기간초 대비"
    cap = (f'<span>US 10Y {span} · {pts[0][0]} ~ {pts[-1][0]}</span>'
           f'<span>현재 {last:.3f}%</span>'
           f'<span class="{move_class(diff_bp)}">{vs} {fmt_signed(diff_bp, 0, "bp")}</span>')
    block = (f'<figure id="fig-fi"><div class="chart">{svg}</div>'
             f'<div class="tip"></div><figcaption>{cap}</figcaption></figure>')
    return block, hover



def fake_charts(target_date=""):
    """드라이런용 합성 1년 시계열 (네트워크 없이 차트 렌더 검증).
    기준일이 있으면 그 날짜에 끝나는 시계열을 만든다(표와 같은 앵커)."""
    base = (datetime.strptime(target_date, "%Y-%m-%d").date()
            if target_date else datetime.now(KST).date())
    def series(start, drift, amp, phase):
        return [((base - timedelta(days=364 - i)).isoformat(),
                 start + drift * i + amp * math.sin(i / 17 + phase))
                for i in range(365) if (base - timedelta(days=364 - i)).weekday() < 5]
    return {"KOSPI": series(2600, 1.8, 90, 0),
            "KOSDAQ": series(720, 0.15, 35, 2),
            "US10Y": series(4.2, 0.0015, 0.25, 4)}


def fake_kr_series(latest, target_date, store_points=None):
    """드라이런용 통합 KR 시계열: 합성 1년치를 latest 종가에 맞춰 스케일링해
    표와 차트가 같은 시계열·같은 종가를 쓰는지 검증할 수 있게 한다."""
    charts = fake_charts(target_date)
    rows = ((latest or {}).get("tables", {}).get("국내증시") or {}).get("rows") or []
    out = {}
    for name in KRX_INDEX_CODES:
        series = charts[name]
        close = next((r["values"][name] for r in rows
                      if r.get("values", {}).get(name) is not None), None)
        if close and series and series[-1][1]:
            k = close / series[-1][1]
            series = [(d, v * k) for d, v in series]
        # 실제 경로와 같은 병합 우선순위: 합성(KRX 역할) < store < latest
        stored = ((store_points or {}).get("국내증시") or {}).get(name) or {}
        series = _clean_series(series + list(stored.items()), target_date)
        extra = [(r["date"], r["values"][name]) for r in rows
                 if r.get("values", {}).get(name) is not None]
        out[name] = _clean_series(series + extra, target_date)
    return out



CSS = """
  /* Bright finance tone following the Excel Overview cover: white sheet,
     navy #0F3687, light-blue section bars #E1EBF9, brass accents.
     The cover is a printed form, so it stays light in both system modes. */
  :root{
    color-scheme: light;
    --bg:#edf1f7; --surface:#ffffff; --surface-alt:#f4f7fc;
    --text:#16263e; --dim:#5d6f88; --border:#d9e2ef;
    --navy:#0f3687; --sky:#e1ebf9; --brass:#b08a3c;
    --up:#c62f3b; --down:#2456c8; --kosdaq:#5b8cc9;
    --radius:10px;
    font-family:"Pretendard Variable",Pretendard,-apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo","Malgun Gothic",system-ui,sans-serif;
  }
  *{box-sizing:border-box}
  html{-webkit-text-size-adjust:100%}
  body{margin:0;background:var(--bg);color:var(--text);
    padding-bottom:max(env(safe-area-inset-bottom,0px),var(--bottom-padding,0px));}
  a{color:inherit;text-decoration:none}
  a:hover{text-decoration:underline;text-underline-offset:3px}
  a:focus-visible{outline:2px solid var(--navy);outline-offset:2px;border-radius:2px}
  .tnum{font-variant-numeric:tabular-nums}
  .up{color:var(--up)} .down{color:var(--down)} .flat{color:var(--dim)}

  main{max-width:1180px;margin:0 auto;padding:14px 12px 28px}
  @media(min-width:640px){main{padding:20px 16px 36px}}

  .sheet{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);
    box-shadow:0 1px 3px rgba(15,54,135,.07);padding:16px 16px 20px}
  @media(min-width:640px){.sheet{padding:20px 24px 26px}}

  .cover-top{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:4px 16px}
  .cover-team{font-size:15px;font-weight:600;color:var(--navy);letter-spacing:-.01em}
  .cover-date{font-size:14px;font-weight:500}
  .cover-band{margin-top:8px;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:4px 16px;
    background:var(--sky);border-bottom:3px solid var(--brass);padding:10px 12px}
  .cover-run{font-size:16px;font-weight:800;letter-spacing:-.02em;color:var(--navy)}
  .cover-snapshot{text-align:right}
  .cover-snapshot .big{font-size:21px;font-weight:800;letter-spacing:-.02em;color:var(--navy);line-height:1.15}
  .cover-snapshot .basis{font-size:12px;color:var(--dim);margin-top:1px}

  /* Two independent columns on desktop so a tall section (news, charts)
     never leaves a blank gap under its shorter neighbour; the columns are
     balanced by height. On phone the column wrappers dissolve and sections
     stack in reading order. */
  .cover-grid{display:flex;flex-direction:column;gap:20px;margin-top:20px}
  .col{display:contents}
  .a-summary{order:1}.a-news{order:2}.a-econ{order:3}.a-kr{order:4}
  .a-us{order:5}.a-global{order:6}.a-fi{order:7}.a-currency{order:8}
  .a-commodity{order:9}
  .a-deals{margin-top:20px}
  @media(min-width:1024px){
    .cover-grid{display:grid;grid-template-columns:1fr 1fr;gap:0 32px;align-items:start}
    .col{display:flex;flex-direction:column;gap:20px;min-width:0}
    /* Column assignment above is the desktop order; the .a-* order values
       only sequence the single-column phone stack. */
    .cover-grid section{order:0}
  }
  section{min-width:0}
  .sec-bar{display:flex;align-items:baseline;justify-content:space-between;gap:8px;
    background:var(--sky);border-top:1px solid var(--navy);border-bottom:1px solid var(--navy);
    padding:6px 10px}
  .sec-bar h2{margin:0;font-size:15px;font-weight:700;letter-spacing:-.01em;color:var(--navy)}
  .sec-bar .right{flex-shrink:0;font-size:12px;color:var(--dim)}
  .sec-body{padding:10px 4px 0}

  .summary-list{list-style:none;margin:0;padding:0;display:grid;gap:8px}
  .summary-list li{display:flex;gap:8px;font-size:15px;line-height:1.65;word-break:keep-all}
  .summary-list .dot{flex-shrink:0;width:6px;height:6px;border-radius:50%;background:var(--brass);margin-top:9px}

  .news-list{list-style:none;margin:0;padding:0}
  .news-list li{padding:8px 0;border-bottom:1px solid var(--border)}
  .news-list li:first-child{padding-top:0}
  .news-list li:last-child{border-bottom:0;padding-bottom:0}
  .item-title{font-size:15px;font-weight:600;line-height:1.45;word-break:keep-all;display:inline-block;padding:2px 0}
  .item-summary{margin:2px 0 0;font-size:14px;line-height:1.6;color:var(--dim);word-break:keep-all}

  table{width:100%;border-collapse:collapse;font-size:13px;font-variant-numeric:tabular-nums}
  th{font-size:12px;font-weight:600;color:var(--dim);text-align:right;
    padding:4px 8px 4px 0;border-bottom:1px solid rgba(93,111,136,.5);white-space:nowrap}
  th:first-child{text-align:left}
  th:last-child,td:last-child{padding-right:0}
  td{padding:6px 8px 6px 0;border-bottom:1px solid rgba(217,226,239,.7);text-align:right;white-space:nowrap}
  td:first-child{text-align:left;font-weight:500;white-space:normal;word-break:keep-all}
  tr:last-child td{border-bottom:0}
  td.close{font-weight:700}
  .col-change{display:none}
  @media(min-width:640px){.col-change{display:table-cell}}
  td a{display:inline-block;padding:3px 0}
  @media(max-width:560px){
    table{font-size:12px}
    th,td{padding-right:5px}
    .cover-team{font-size:14px}
    .cover-run{font-size:15px}
    .cover-snapshot .big{font-size:18px}
    .sec-bar .right{font-size:11px}
  }

  figure{margin:0;position:relative}
  .chart{width:100%}
  .chart svg{display:block;width:100%;height:auto}
  figcaption{margin-top:4px;display:flex;flex-wrap:wrap;gap:4px 12px;font-size:12px;color:var(--dim)}
  .legend{display:flex;gap:14px;justify-content:flex-end;font-size:12px;margin-bottom:2px}
  .legend span{display:inline-flex;align-items:center;gap:5px}
  .legend i{display:inline-block;width:16px;height:2px;border-radius:1px}
  .tip{position:absolute;pointer-events:none;background:#fff;border:1px solid var(--border);
    border-radius:8px;box-shadow:0 4px 14px rgba(15,54,135,.14);padding:6px 10px;font-size:12px;
    line-height:1.55;opacity:0;transition:opacity .12s;z-index:2;white-space:nowrap}
  .tip b{display:block}
  .tip .tnum{font-weight:700}

  .deal-group{display:flex;gap:12px;padding:10px 0;border-bottom:1px solid var(--border)}
  .deal-group:first-child{padding-top:0}
  .deal-group:last-child{border-bottom:0;padding-bottom:0}
  .deal-cat{flex-shrink:0;width:86px;border-right:1px solid var(--border);padding-right:12px;
    text-align:center;font-size:14px;font-weight:800;color:var(--navy);padding-top:2px}
  @media(max-width:480px){.deal-cat{width:64px;padding-right:8px;font-size:13px}}
  .deal-items{list-style:none;margin:0;padding:0;display:grid;gap:10px;min-width:0;flex:1}
  .deal-empty{margin:0;font-size:14px;color:var(--dim)}

  .sheet-foot{margin-top:22px;padding-top:12px;border-top:1px solid var(--border);
    display:flex;flex-wrap:wrap;justify-content:space-between;gap:4px 16px;
    font-size:12px;color:var(--dim)}
  @media print{
    body{background:#fff} main{padding:0;max-width:none}
    .sheet{border:0;box-shadow:none;border-radius:0}
  }
.preview-tag{display:inline-block;background:var(--brass);color:#fff;font-size:11px;font-weight:700;
border-radius:4px;padding:2px 7px;vertical-align:2px;margin-left:8px;letter-spacing:0}
"""



def esc(s):
    return html.escape(str(s if s is not None else ""), quote=True)


def move_class(v):
    # 표시 자릿수(소수 2자리)에서 0.00으로 반올림되는 값은 보합으로 취급
    # (▼0.00% 같은 표시 방지)
    return "flat" if v is None or abs(v) < 0.005 else ("up" if v > 0 else "down")


def fmt_move(v, unit):
    if v is None:
        return "-"
    if abs(v) < 0.005:
        return f"0.00{unit}"
    arrow = "▲" if v > 0 else "▼"
    return f"{arrow}{abs(v):.2f}{unit}"


def fmt_signed(v, decimals, unit):
    return f"{'+' if v >= 0 else ''}{v:.{decimals}f}{unit}"


def section_html(area, title, right, body):
    right_html = f'<span class="right">{esc(right)}</span>' if right else ""
    return (f'<section class="a-{area}"><div class="sec-bar"><h2>▪ {esc(title)}</h2>'
            f'{right_html}</div><div class="sec-body">{body}</div></section>')


def market_table_html(t):
    rows = []
    for r in t["rows"]:
        change = "-" if r["change"] is None else fmt_signed(r["change"], 2, "")
        rows.append(
            f'<tr><td>{esc(r["name"])}</td>'
            f'<td class="close">{r["close"]:,.{r["decimals"]}f}</td>'
            f'<td class="col-change {move_class(r["change"])}">{change}</td>'
            f'<td class="{move_class(r["d1"])}">{fmt_move(r["d1"], t["unit"])}</td>'
            f'<td class="{move_class(r["w1"])}">{fmt_move(r["w1"], t["unit"])}</td>'
            f'<td class="{move_class(r["m1"])}">{fmt_move(r["m1"], t["unit"])}</td></tr>')
    return ('<table><thead><tr><th>지수</th><th>종가</th>'
            '<th class="col-change">전일비</th><th>1D</th><th>1W</th><th>1M</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table>')


def econ_table_html(rows):
    if not rows:
        return '<p class="deal-empty">경제지표 데이터가 없습니다.</p>'
    body = []
    for r in rows:
        label = (f'<a href="{esc(r["url"])}" target="_blank" rel="noreferrer">{esc(r["label"])}</a>'
                 if r.get("url") else esc(r["label"]))
        body.append(
            f'<tr><td style="color:var(--dim);white-space:normal;word-break:keep-all">{esc(r["upcoming"])}</td>'
            f'<td style="text-align:left">{label}</td>'
            f'<td>{esc(r["actual"])}</td><td>{esc(r["forecast"])}</td>'
            f'<td>{esc(r["previous"])}</td></tr>')
    return ('<table><thead><tr><th style="text-align:left">Upcoming</th>'
            '<th style="text-align:left">지표</th><th>실제</th><th>예측</th><th>이전</th>'
            f'</tr></thead><tbody>{"".join(body)}</tbody></table>')


def item_list_html(items):
    return "".join(
        f'<li><a class="item-title" href="{esc(n["url"])}" target="_blank" rel="noreferrer">'
        f'{esc(n["title"])}</a>'
        + (f'<p class="item-summary">{esc(n["summary"])}</p>' if n.get("summary") else "")
        + "</li>" for n in items)


HOVER_JS = """
function fmtNum(v, decimals){
  return v.toLocaleString("en-US",{minimumFractionDigits:decimals,maximumFractionDigits:decimals});
}
function attachHover(figId, chart){
  var fig = document.getElementById(figId);
  if (!fig || !chart) return;
  var svg = fig.querySelector("svg"), tip = fig.querySelector(".tip"),
      line = fig.querySelector(".hover-line");
  function x(i){ var n = chart.dates.length;
    return chart.mL + (n <= 1 ? chart.iw / 2 : chart.iw * i / (n - 1)); }
  function show(clientX){
    var rect = svg.getBoundingClientRect();
    var vx = (clientX - rect.left) / rect.width * chart.W;
    var n = chart.dates.length, best = 0, bestDist = Infinity;
    for (var i = 0; i < n; i++){
      var dist = Math.abs(x(i) - vx);
      if (dist < bestDist){ bestDist = dist; best = i; }
    }
    line.setAttribute("x1", x(best)); line.setAttribute("x2", x(best));
    line.setAttribute("opacity", "0.7");
    var html = "<b>" + chart.dates[best] + "</b>";
    chart.series.forEach(function(s){
      var pt = s.points[best];
      if (pt) html += '<span style="color:' + s.color + '">' + s.name +
        ' <span class="tnum">' + fmtNum(pt[1], chart.decimals) + chart.unit + "</span></span><br>";
    });
    tip.innerHTML = html; tip.style.opacity = "1";
    var px = x(best) / chart.W * rect.width;
    var flip = px > rect.width * 0.62;
    tip.style.left = flip ? "" : (px + 10) + "px";
    tip.style.right = flip ? (rect.width - px + 10) + "px" : "";
    tip.style.top = "8px";
  }
  function hide(){ tip.style.opacity = "0"; line.setAttribute("opacity", "0"); }
  svg.addEventListener("pointermove", function(e){ show(e.clientX); });
  svg.addEventListener("pointerdown", function(e){ show(e.clientX); });
  svg.addEventListener("pointerleave", hide);
}
attachHover("fig-kr", CHART_DATA.kr);
attachHover("fig-fi", CHART_DATA.fi);
"""


def render(report_date, target_date, curation, tables, charts=None, econ=None):
    charts = charts or {}
    econ = econ or []
    weekday = "월화수목금토일"[datetime.strptime(report_date, "%Y-%m-%d").weekday()]
    y, m, d = report_date.split("-")
    date_ko = f"{y}년 {int(m)}월 {int(d)}일 ({weekday})"

    summary_lines = [x for x in curation["summary"] if x.strip()]
    summary = ('<ul class="summary-list">' + "".join(
        f'<li><span class="dot"></span><span>{esc(x)}</span></li>'
        for x in summary_lines) + "</ul>") if summary_lines else \
        '<p class="deal-empty">시황 요약이 없습니다.</p>'
    news = ('<ul class="news-list">' + item_list_html(curation["news"]) + "</ul>") \
        if curation["news"] else '<p class="deal-empty">선별된 뉴스가 없습니다.</p>'

    def basis(t):
        return f'{t["asOf"]} 종가 · 변동 {t["unit"]}'

    kr_block, kr_hover = kr_chart_block(charts)
    fi_block, fi_hover = fi_chart_block(charts)

    def table_section(area, chart_block=""):
        t = tables.get(area)
        if not t:
            # 섹션이 통째로 사라지면 구성이 무너지므로 빈 상태로라도 유지
            meta = next((x for x in TABLE_ORDER if x[0] == area), None)
            if not meta:
                return ""
            return section_html(area, meta[2], "",
                                chart_block or
                                '<p class="deal-empty">시장 데이터가 없습니다.</p>')
        body = chart_block
        if chart_block:
            body += f'<div style="margin-top:12px">{market_table_html(t)}</div>'
        else:
            body = market_table_html(t)
        return section_html(area, t["title"], basis(t), body)

    deals = []
    for g in curation["deals"]:
        items = ('<ul class="deal-items">' + item_list_html(g["items"]) + "</ul>") \
            if g["items"] else '<p class="deal-empty">오늘 선별된 딜 뉴스가 없습니다.</p>'
        deals.append(f'<div class="deal-group"><div class="deal-cat">{esc(g["category"])}</div>{items}</div>')

    chart_data = json.dumps({"kr": kr_hover, "fi": fi_hover},
                            ensure_ascii=False).replace("</", "<\\/")
    hover_js = HOVER_JS if (kr_hover or fi_hover) else ""
    script = (f"<script>\n\"use strict\";\nvar CHART_DATA = {chart_data};\n"
              f"{hover_js}</script>") if hover_js else ""

    return f"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
<meta name="color-scheme" content="light" />
<link rel="icon" href="data:," />
<title>CMRC IB Daily News Run — Gemini Preview</title>
<meta name="description" content="CMRC Investment Banking Team Daily Snapshot — 시황 Summary, 주요 News, 시장 지표와 IB Deal Update" />
<link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/variable/pretendardvariable-dynamic-subset.min.css" />
<style>{CSS}</style>
</head>
<body>
<main>
  <div class="sheet">
    <div class="cover-top"><div class="cover-team">CMRC Investment Banking TeamㅣDaily Snapshot</div>
    <div class="cover-date">{date_ko}</div></div>
    <div class="cover-band"><div class="cover-run">IB Daily News Run<span class="preview-tag">GEMINI PREVIEW</span></div>
    <div class="cover-snapshot"><div class="big">Daily Snapshot</div>
    <div class="basis">{esc(target_date)} 종가 기준</div></div></div>
    <div class="cover-grid">
      <div class="col">
        {section_html("summary", "시황 Summary", f"{target_date} 마감", summary)}
        {section_html("econ", "미국 주요 경제지표", "실제 · 예측 · 이전", econ_table_html(econ))}
        {table_section("kr", kr_block)}
        {table_section("currency")}
        {table_section("global")}
      </div>
      <div class="col">
        {section_html("news", "주요 News", "", news)}
        {table_section("fi", fi_block)}
        {table_section("us")}
        {table_section("commodity")}
      </div>
    </div>
    {section_html("deals", "IB Deal Update", "ECM · DCM · IPO · M&A · Real Asset", "".join(deals))}
    <div class="sheet-foot"><span>CMRC Investment Banking Team</span>
    <span>{date_ko} · {esc(target_date)} 종가 기준</span></div>
  </div>
</main>
{script}
</body>
</html>
"""



# ── 미국 주요 경제지표 (Trading Economics 캘린더) ─────────────────
# 현행 스냅샷과 같은 5개 지표. 각 지표 페이지의 calendar-table에서
# 최근 발표(실제·예측=컨센서스·이전)와 다음 발표일을 읽는다.
# 수집 실패 시 값은 '-'로 두고 발행은 계속한다(숫자를 지어내지 않는다).
ECON_INDICATORS = [
    ("소비자물가지수(CPI, YoY)", "inflation-cpi"),
    ("생산자물가지수(PPI, MoM)", "producer-price-inflation-mom"),
    ("개인소비지출(PCE, YoY)", "pce-price-index-annual-change"),
    ("ISM 제조업 PMI", "business-confidence"),
    ("비농업고용지수(NFP)", "non-farm-payrolls"),
]


def _parse_econ_page(raw):
    """지표 페이지 -> (최근 발표 행, 다음 발표일) 또는 None.

    행: [날짜, 시각, 지표명, 기준월, 실제, 이전, 컨센서스, TEForecast]
    """
    i = raw.find('id="calendar-table"')
    if i < 0:
        return None
    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", raw[i:i + 30000], re.S):
        cells = [re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", c))).strip()
                 for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(cells) >= 8 and re.match(r"\d{4}-\d{2}-\d{2}$", cells[0]):
            rows.append(cells)
    released = [r for r in rows if r[4]]
    if not released:
        return None
    latest = released[-1]
    previous = latest[5]
    if not previous and len(released) > 1:
        previous = released[-2][4]  # 이전 칸이 비면 직전 발표 실제값
    upcoming = next((r[0] for r in rows if not r[4] and r[0] > latest[0]), "")
    return latest, previous, upcoming


def fetch_econ():
    out = []
    for label, slug in ECON_INDICATORS:
        url = f"https://tradingeconomics.com/united-states/{slug}"
        row = {"label": label, "url": url, "actual": "-", "forecast": "-",
               "previous": "-", "upcoming": ""}
        try:
            parsed = _parse_econ_page(fetch(url, timeout=25).decode("utf-8", "ignore"))
        except Exception as e:  # noqa: BLE001 - 지표 하나 실패로 발행을 막지 않는다
            print(f"[warn] 경제지표 {label} 수집 실패: {e}", file=sys.stderr)
            parsed = None
        if parsed:
            latest, previous, upcoming = parsed
            def md(date):
                _, mm, dd = date.split("-")
                return f"{int(mm)}/{int(dd)}"
            row.update({
                "actual": latest[4] or "-",
                "forecast": latest[6] or "-",
                "previous": previous or "-",
                "upcoming": f"{md(latest[0])} 발표" + (f" · 다음 {md(upcoming)}" if upcoming else ""),
            })
        out.append(row)
    return out


FAKE_ECON = [
    {"label": label, "url": f"https://tradingeconomics.com/united-states/{slug}",
     "actual": "3.7%", "forecast": "3.7%", "previous": "3.7%",
     "upcoming": "12/10 발표 · 다음 1/13"}
    for label, slug in ECON_INDICATORS
]


def fake_store_points(latest, target_date):
    """드라이런용 합성 히스토리: store가 없을 때 1M 계산 경로까지 검증한다."""
    end = datetime.strptime(target_date or datetime.now(KST).strftime("%Y-%m-%d"),
                            "%Y-%m-%d").date()
    days = []
    d = end
    while len(days) < 30:
        if d.weekday() < 5:
            days.append(d.isoformat())
        d -= timedelta(days=1)
    points = {}
    for key, t in (latest.get("tables") or {}).items():
        rows = t.get("rows") or []
        if not rows:
            continue
        points[key] = {}
        for col in t.get("columns") or list(rows[0].get("values", {})):
            close = rows[0].get("values", {}).get(col)
            if close is None:
                continue
            points[key][col] = {day: close * (1 - 0.001 * i)
                                for i, day in enumerate(days)}
    return points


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
    ap.add_argument("--docs-dir", default="docs",
                    help="이전 보고서(dedup 기준) 디렉터리")
    ap.add_argument("--allow-pending", action="store_true",
                    help="신선도 게이트 실패에도 발행 (로컬 디버깅용, "
                         "워크플로에서는 쓰지 않음)")
    args = ap.parse_args()

    latest = json.loads(Path(args.latest).read_text(encoding="utf-8"))
    target_date = latest.get("target_date") or ""
    report_date = datetime.now(KST).strftime("%Y-%m-%d")
    # 게이트를 네트워크·Gemini 호출보다 먼저 돌린다: 결함이면 프리뷰를
    # 건드리지 않고 즉시 실패해 기존 파일이 그대로 남는다.
    enforce_market_freshness(latest, target_date, report_date,
                             allow_pending=args.allow_pending)
    previous_keys = load_previous_item_keys(args.docs_dir, report_date,
                                            args.out)
    store_points = load_store_points(args.store)
    if args.fake and not store_points:
        store_points = fake_store_points(latest, target_date)
    # KOSPI/KOSDAQ: 표와 차트가 같은 KRX 1년 통합 시계열을 쓴다
    kr_series = (fake_kr_series(latest, target_date, store_points) if args.fake
                 else unified_kr_series(target_date, store_points, latest))
    print("KR 통합 시계열: " + ", ".join(
        f"{k} {len(v)}건" + (f" (~{v[-1][0]})" if v else "")
        for k, v in kr_series.items()))
    tables = market_tables(latest, inject_kr_series(store_points, kr_series),
                           target_date)
    missing = [f"{t['title']}:{r['name']}" for t in tables.values()
               for r in t["rows"] if r["m1"] is None]
    if missing:
        print(f"[warn] 1M 계산 불가 (히스토리 부족): {', '.join(missing)}",
              file=sys.stderr)

    if args.fake:
        headlines, raw = FAKE_HEADLINES, FAKE_GEMINI
        charts = fake_charts(target_date)
        charts.update({k: list(v) for k, v in kr_series.items()})
        econ = FAKE_ECON
    else:
        headlines = collect_headlines()
        print(f"헤드라인 {len(headlines)}건 수집")
        headlines = filter_previous_headlines(headlines, previous_keys)
        if not headlines:
            raise SystemExit("헤드라인 수집 0건 — 소스 도달 불가, 발행 중단")
        raw = call_gemini(build_prompt(headlines, tables, report_date, target_date))
        charts = fetch_charts(target_date, args.store, kr_series=kr_series)
        econ = fetch_econ()
        print("경제지표: " + ", ".join(f"{r['label']} {r['actual']}" for r in econ))
        print("차트 데이터: " + ", ".join(f"{k} {len(v)}건" for k, v in charts.items()))

    curation = validate_curation(raw, headlines, previous_keys)
    print(f"선별: 뉴스 {len(curation['news'])}건, "
          + ", ".join(f"{g['category']} {len(g['items'])}" for g in curation["deals"]))
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(report_date, target_date, curation, tables, charts, econ), encoding="utf-8")
    print(f"작성 완료: {out}")


if __name__ == "__main__":
    main()
