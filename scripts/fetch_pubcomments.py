from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

TARGET_URL = (
    "https://www.city.sendai.jp/kochotoke-kocho/shise/koho/kocho/sonota/comment/index.html"
)
EXTRA_URLS = [
    (
        "青葉通エリア空間構想（中間案）",
        "https://www.city.sendai.jp/kukakuseri/aobadoriarikata/kukankoso/chukanan.html",
    ),
]
OUT_PATH = Path("comments.json")
JST = dt.timezone(dt.timedelta(hours=9))
MAX_DETAIL_FETCHES = 120

HEADERS = {
    "User-Agent": "sendai-pubcomment-viewer/1.1 (+https://github.com/tamaboy/sendai-pubcomment-viewer)"
}

DATE_PATTERN = re.compile(
    r"(?:(?:令和|R)\s*\d+\s*年|\d{4}\s*年)\s*\d{1,2}\s*月\s*\d{1,2}\s*日"
)


def parse_jp_date(text: str) -> dt.date | None:
    """令和X年Y月Z日 / R_X.Y.Z / YYYY年M月D日 を date に変換。"""
    m_reiwa = re.search(r"(?:令和|R)\s*(\d+)\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", text)
    if m_reiwa:
        year = 2018 + int(m_reiwa.group(1))
        month = int(m_reiwa.group(2))
        day = int(m_reiwa.group(3))
        try:
            return dt.date(year, month, day)
        except ValueError:
            return None

    m_ad = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", text)
    if m_ad:
        year = int(m_ad.group(1))
        month = int(m_ad.group(2))
        day = int(m_ad.group(3))
        try:
            return dt.date(year, month, day)
        except ValueError:
            return None

    return None


def guess_category(title: str, context: str) -> str:
    combined = f"{title} {context}"
    rules = [
        ("まちづくり・道路", r"道路|都市計画|交通|公園|景観|まちづくり|定禅寺|青葉通|区画整理"),
        ("都市基盤・施設", r"施設|建築|上下水道|下水道|港湾|市場|庁舎|再編"),
        ("環境・生活", r"環境|ごみ|廃棄物|脱炭素|省エネ|防災|消防|保健|福祉|医療|介護"),
        ("文化・教育", r"教育|学校|文化|芸術|図書館|生涯学習|子ども|子育て"),
        ("産業・観光", r"産業|観光|中小企業|雇用|農業|水産|商店街"),
    ]
    for label, pattern in rules:
        if re.search(pattern, combined):
            return label
    return "その他"


def is_html_sendai_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    if not parsed.netloc.endswith("city.sendai.jp"):
        return False
    if parsed.path.lower().endswith((".pdf", ".xlsx", ".xls", ".doc", ".docx", ".zip")):
        return False
    return True


def extract_period_from_detail(html: str, today: dt.date) -> tuple[str | None, str | None, bool, str]:
    """
    個別ページから (startDate, endDate, is_closed, summary) を抽出する。
    """
    soup = BeautifulSoup(html, "html.parser")
    main = soup.find("main") or soup

    # 表やリストの行単位でテキスト化（セル間の結合抜けを防ぐ）
    blocks: list[str] = []
    for el in main.find_all(["tr", "li", "dd", "p", "div"]):
        txt = " ".join(el.get_text(" ", strip=True).split())
        if 4 <= len(txt) <= 400:
            blocks.append(txt)

    full_text = " ".join(main.get_text(" ", strip=True).split())

    closed_patterns = [
        r"意見募集は終了",
        r"募集を終了",
        r"受付は終了",
        r"パブリックコメントの結果",
        r"意見募集の結果",
    ]
    has_closed_phrase = any(re.search(p, full_text) for p in closed_patterns)

    # 期間・期限・締切を含むブロックを優先
    period_keywords = re.compile(r"期間|期限|締切|募集|受付|意見|提出|まで")
    period_blocks = [b for b in blocks if period_keywords.search(b) and DATE_PATTERN.search(b)]

    # 1. 「開始日 〜 終了日」のペアを優先探索
    range_pattern = re.compile(
        rf"({DATE_PATTERN.pattern})\s*(?:〜|～|\-|－|–|—|から)\s*({DATE_PATTERN.pattern})"
    )

    start_dt: dt.date | None = None
    end_dt: dt.date | None = None

    search_pool = period_blocks if period_blocks else [full_text]
    for chunk in search_pool:
        m = range_pattern.search(chunk)
        if m:
            d1 = parse_jp_date(m.group(1))
            d2 = parse_jp_date(m.group(2))
            if d1 and d2:
                start_dt, end_dt = (d1, d2) if d1 <= d2 else (d2, d1)
                break

    # 2. ペアが見つからなければ、期間ブロック内の日付を列挙
    if not start_dt and not end_dt:
        dates: list[dt.date] = []
        for chunk in search_pool:
            for raw in DATE_PATTERN.findall(chunk):
                d = parse_jp_date(raw)
                if d and d not in dates:
                    dates.append(d)
            if dates:
                break

        if len(dates) >= 2:
            start_dt, end_dt = dates[0], dates[1]
        elif len(dates) == 1:
            target_for_check = " ".join(period_blocks[:3]) if period_blocks else full_text[:1000]
            if re.search(r"(?:まで|期限|締切)", target_for_check):
                end_dt = dates[0]
            else:
                start_dt = dates[0]

    is_closed = bool(end_dt and end_dt < today)
    if has_closed_phrase and not re.search(r"これから実施|募集予定", full_text):
        if not (end_dt and end_dt >= today):
            is_closed = True

    summary = full_text[:180]
    return (
        start_dt.isoformat() if start_dt else None,
        end_dt.isoformat() if end_dt else None,
        is_closed,
        summary,
    )


def fetch_html(url: str) -> str | None:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=25)
        resp.raise_for_status()
        resp.encoding = resp.apparent_encoding or "utf-8"
        return resp.text
    except Exception as exc:
        print(f"[WARN] Failed to fetch {url}: {exc}", file=sys.stderr)
        return None


def extract_items(index_html: str) -> list[dict]:
    soup = BeautifulSoup(index_html, "html.parser")
    main = soup.find("main") or soup
    today = dt.datetime.now(JST).date()

    candidates: list[tuple[str, str, str]] = []
    seen_urls: set[str] = set()
    extra_url_set = {extra_url for _, extra_url in EXTRA_URLS}

    for a in main.find_all("a", href=True):
        title = " ".join(a.get_text(" ", strip=True).split())
        href = a["href"].strip()
        if not title or len(title) < 6:
            continue
        if href.startswith("#") or href.startswith("mailto:") or href.startswith("tel:"):
            continue

        url = urljoin(TARGET_URL, href)
        if url == TARGET_URL or url in seen_urls or not is_html_sendai_url(url):
            continue

        if any(k in title for k in ("手続きの概要", "メール配信", "LINE公式", "ページトップ", "一覧へ戻る")):
            continue
        if not re.search(r"パブリックコメント|意見募集|案|計画|条例|方針|募集", title):
            continue

        parent = a.find_parent(["li", "tr", "dd", "p"])
        context = " ".join(parent.get_text(" ", strip=True).split()) if parent else title

        seen_urls.add(url)
        candidates.append((title, url, context))

    # 一覧ページで拾えなかった固定URLを候補に追加
    for extra_title, extra_url in EXTRA_URLS:
        if extra_url not in seen_urls:
            seen_urls.add(extra_url)
            candidates.append((extra_title, extra_url, extra_title))

    items: list[dict] = []
    fetched = 0

    for title, url, context in candidates:
        if fetched >= MAX_DETAIL_FETCHES:
            break

        detail_html = fetch_html(url)
        fetched += 1
        time.sleep(0.25)

        start_date: str | None = None
        end_date: str | None = None
        summary = context[:180] if context != title else ""

        if detail_html:
            start_date, end_date, is_closed, detail_summary = extract_period_from_detail(
                detail_html, today
            )
            is_extra = url in extra_url_set
            if is_closed and not is_extra:
                print(f"[SKIP closed] {title} ({start_date} - {end_date}) {url}")
                continue
            if is_closed and is_extra:
                print(f"[KEEP extra despite closed flag] {title} ({start_date} - {end_date}) {url}")
            if detail_summary:
                summary = detail_summary

        item_id = hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]
        items.append(
            {
                "id": f"sendai-{item_id}",
                "title": title,
                "department": "仙台市",
                "category": guess_category(title, f"{context} {summary}"),
                "startDate": start_date,
                "endDate": end_date,
                "url": url,
                "summary": summary,
            }
        )

    return items


def main() -> int:
    index_html = fetch_html(TARGET_URL)
    if not index_html:
        print("[WARN] Failed to fetch index page; keeping existing comments.json", file=sys.stderr)
        return 0

    items = extract_items(index_html)
    if not items:
        print("[WARN] No items extracted; keeping existing comments.json", file=sys.stderr)
        return 0

    payload = {
        "updated_at": dt.datetime.now(JST).isoformat(timespec="seconds"),
        "source_url": TARGET_URL,
        "items": items,
    }
    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[OK] Wrote {len(items)} items to {OUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
