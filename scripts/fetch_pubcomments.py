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
# 必要に応じて URL ごとの期間を強制上書き（YYYY-MM-DD）
MANUAL_PERIODS: dict[str, tuple[str, str]] = {
    "https://www.city.sendai.jp/kukakuseri/aobadoriarikata/kukankoso/chukanan.html": (
        "2026-12-18",
        "2027-01-18",
    ),
}
# 特定の案件だけ概要文を手動で指定したい場合に使用（空のままでOK）
MANUAL_SUMMARIES: dict[str, str] = {}

OUT_PATH = Path("comments.json")
JST = dt.timezone(dt.timedelta(hours=9))
MAX_DETAIL_FETCHES = 120

HEADERS = {
    "User-Agent": "sendai-pubcomment-viewer/1.7 (+https://github.com/tamaboy/sendai-pubcomment-viewer)"
}

DATE_PATTERN = re.compile(
    r"(?:(?:令和|R)\s*\d+\s*年|\d{4}\s*年)\s*\d{1,2}\s*月\s*\d{1,2}\s*日?"
)

# 概要文から除外したいヘッダー・補助機能・定型文
NOISE_KEYWORDS = re.compile(
    r"JavaScript|本文へスキップ|閲覧補助機能|読み上げ|色合い変更|文字の大きさ|サイト内検索|"
    r"ページトップ|お問い合わせ先|Adobe Reader|PDF形式のファイル|外部サイトへリンク|"
    r"著作権|免責事項|プライバシーポリシー|言語|Language"
)

# パブリックコメント一覧から除外したい一般案内ページ
EXCLUDE_TITLE_PATTERN = re.compile(
    r"手続きの概要|メール配信|LINE公式|ページトップ|一覧へ戻る|案内図|お問い合わせ|ご意見・ご提案|その他広聴"
)


def strip_breadcrumb_prefix(text: str) -> str:
    """先頭の「現在位置」「ホーム > ... > ページ名」を除去する。"""
    s = re.sub(r"^現在位置\s*[:：]?\s*", "", text.strip())
    s = re.sub(
        r"^(?:ホーム|トップページ?)\s*(?:[>＞»]\s*[^ >＞»]+){2,}(?:\s+|$)",
        "",
        s,
    )
    while True:
        m = re.match(r"^[^。]{1,80}?\s*[>＞»]\s*", s)
        if not m:
            break
        candidate = s[m.end() :].lstrip()
        if len(candidate) >= 15:
            s = candidate
        else:
            break
    return s.strip()


def parse_jp_date(text: str) -> dt.date | None:
    """令和X年Y月Z日 / R_X.Y.Z / YYYY年M月D日（日省略も許容）を date に変換。"""
    m_reiwa = re.search(r"(?:令和|R)\s*(\d+)\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?", text)
    if m_reiwa:
        year = 2018 + int(m_reiwa.group(1))
        month = int(m_reiwa.group(2))
        day = int(m_reiwa.group(3))
        try:
            return dt.date(year, month, day)
        except ValueError:
            return None

    m_ad = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?", text)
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


def extract_clean_summary(soup: BeautifulSoup, max_len: int = 220) -> str:
    """
    公式ページの本文エリアからヘッダー・補助機能・パンくずリストを除き、
    案件の概要を説明している段落（p）を引用・抜粋する。
    """
    content = soup.find("main") or soup.find("article") or soup.find("div", id="main") or soup
    content = BeautifulSoup(str(content), "html.parser")

    for tag in content.find_all(["header", "nav", "footer", "aside", "script", "style", "noscript"]):
        tag.decompose()

    for tag in content.find_all(
        attrs={"class": re.compile(r"pankuzu|breadcrumb|topicpath|pan|location", re.I)}
    ):
        tag.decompose()
    for tag in content.find_all(
        attrs={"id": re.compile(r"pankuzu|breadcrumb|topicpath|location", re.I)}
    ):
        tag.decompose()

    paragraphs: list[str] = []
    for p in content.find_all("p"):
        raw = " ".join(p.get_text(" ", strip=True).split())
        txt = strip_breadcrumb_prefix(raw)
        if txt.count(">") >= 2 or txt.count("＞") >= 2 or txt.count("»") >= 2:
            continue
        if len(txt) < 25:
            continue
        if NOISE_KEYWORDS.search(txt):
            continue
        if txt not in paragraphs:
            paragraphs.append(txt)
        if sum(len(s) for s in paragraphs) >= max_len:
            break

    if not paragraphs:
        for el in content.find_all(["li", "dd"]):
            raw = " ".join(el.get_text(" ", strip=True).split())
            txt = strip_breadcrumb_prefix(raw)
            if txt.count(">") >= 2 or txt.count("＞") >= 2 or txt.count("»") >= 2:
                continue
            if 30 <= len(txt) <= 220 and not NOISE_KEYWORDS.search(txt):
                paragraphs.append(txt)
                break

    summary = strip_breadcrumb_prefix(" ".join(paragraphs).strip())
    if len(summary) > max_len:
        summary = summary[:max_len].rstrip("、。 ") + "…"
    return summary


def extract_period_from_detail(html: str, today: dt.date) -> tuple[str | None, str | None, bool, str]:
    """
    個別ページから (startDate, endDate, is_closed, summary) を抽出する。
    """
    soup = BeautifulSoup(html, "html.parser")
    main = soup.find("main") or soup

    blocks: list[str] = []
    for el in main.find_all(["tr", "li", "dd", "p"]):
        txt = " ".join(el.get_text(" ", strip=True).split())
        if 4 <= len(txt) <= 300:
            blocks.append(txt)

    full_text = " ".join(main.get_text(" ", strip=True).split())

    focused_chunks: list[str] = []
    for m in re.finditer(
        r"(?:意見募集期間|募集期間|実施期間|提出期限|募集期限|受付期間).{0,140}",
        full_text,
    ):
        focused_chunks.append(m.group(0))

    period_keywords = re.compile(r"募集期間|意見募集期間|提出期限|募集期限|受付期間|まで")
    period_blocks = [b for b in blocks if period_keywords.search(b) and DATE_PATTERN.search(b)]

    range_pattern = re.compile(
        rf"({DATE_PATTERN.pattern})\s*(?:〜|～|\-|－|–|—|から)\s*({DATE_PATTERN.pattern})"
    )

    candidate_pairs: list[tuple[dt.date, dt.date]] = []
    for chunk in focused_chunks + period_blocks:
        for m in range_pattern.finditer(chunk):
            d1 = parse_jp_date(m.group(1))
            d2 = parse_jp_date(m.group(2))
            if d1 and d2:
                start_d, end_d = (d1, d2) if d1 <= d2 else (d2, d1)
                pair = (start_d, end_d)
                if pair not in candidate_pairs:
                    candidate_pairs.append(pair)

    start_dt: dt.date | None = None
    end_dt: dt.date | None = None

    if candidate_pairs:
        active_pairs = [p for p in candidate_pairs if p[1] >= today]
        start_dt, end_dt = active_pairs[0] if active_pairs else candidate_pairs[-1]
    else:
        search_pool = focused_chunks or period_blocks
        dates: list[dt.date] = []
        for chunk in search_pool:
            for raw in DATE_PATTERN.findall(chunk):
                d = parse_jp_date(raw)
                if d and d not in dates:
                    dates.append(d)
        if len(dates) >= 2:
            start_dt, end_dt = dates[0], dates[1]
        elif len(dates) == 1:
            if re.search(r"(?:まで|期限|締切)", " ".join(search_pool)):
                end_dt = dates[0]
            else:
                start_dt = dates[0]

    closed_patterns = [
        r"意見募集は終了",
        r"募集を終了",
        r"受付は終了",
        r"【終了しました】",
        r"パブリックコメントの結果",
        r"意見募集の結果",
        r"意見募集の実施結果",
        r"実施結果について",
    ]
    has_closed_phrase = any(re.search(p, full_text) for p in closed_patterns)

    is_closed = bool(end_dt and end_dt < today)
    if has_closed_phrase and not (end_dt and end_dt >= today):
        is_closed = True

    summary = extract_clean_summary(soup)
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

        if EXCLUDE_TITLE_PATTERN.search(title):
            continue
        if not re.search(r"パブリックコメント|意見募集|案|計画|条例|方針|募集", title):
            continue

        parent = a.find_parent(["li", "tr", "dd", "p"])
        context = " ".join(parent.get_text(" ", strip=True).split()) if parent else title

        seen_urls.add(url)
        candidates.append((title, url, context))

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
        summary = strip_breadcrumb_prefix(context[:180]) if context != title else ""

        if detail_html:
            start_date, end_date, is_closed, detail_summary = extract_period_from_detail(
                detail_html, today
            )
            if url in MANUAL_PERIODS:
                start_date, end_date = MANUAL_PERIODS[url]
                is_closed = dt.date.fromisoformat(end_date) < today

            is_extra = url in extra_url_set
            # 終了判定、または終了日が取得できない案件（EXTRA_URLS除く）は除外
            if (is_closed or end_date is None) and not is_extra:
                print(f"[SKIP closed/no-date] {title} ({start_date} - {end_date}) {url}")
                continue
            if url in MANUAL_SUMMARIES:
                summary = MANUAL_SUMMARIES[url]
            elif detail_summary:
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
