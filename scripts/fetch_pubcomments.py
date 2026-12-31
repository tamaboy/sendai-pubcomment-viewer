from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sys
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

TARGET_URL = (
    "https://www.city.sendai.jp/kochotoke-kocho/shise/koho/kocho/sonota/comment/index.html"
)
OUT_PATH = Path("comments.json")
JST = dt.timezone(dt.timedelta(hours=9))

HEADERS = {
    "User-Agent": "sendai-pubcomment-viewer/1.0 (+https://github.com/tamaboy/sendai-pubcomment-viewer)"
}


def parse_reiwa_date(text: str) -> str | None:
    """令和X年Y月Z日 / R_X.Y.Z などを YYYY-MM-DD に変換（取れなければ None）。"""
    m = re.search(r"(?:令和|R)\s*(\d+)\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", text)
    if not m:
        return None
    year = 2018 + int(m.group(1))
    month = int(m.group(2))
    day = int(m.group(3))
    try:
        return dt.date(year, month, day).isoformat()
    except ValueError:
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


def extract_items(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    main = soup.find("main") or soup
    today = dt.datetime.now(JST).date()

    items: list[dict] = []
    seen_urls: set[str] = set()

    for a in main.find_all("a", href=True):
        title = " ".join(a.get_text(" ", strip=True).split())
        href = a["href"].strip()
        if not title or len(title) < 6:
            continue
        if href.startswith("#") or href.startswith("mailto:") or href.startswith("tel:"):
            continue

        url = urljoin(TARGET_URL, href)
        if url == TARGET_URL or url in seen_urls:
            continue

        # 他の案件の日付まで拾わないよう、最小単位の親要素（li / tr / dd / p）だけに絞る
        parent = a.find_parent(["li", "tr", "dd", "p"])
        context = " ".join(parent.get_text(" ", strip=True).split()) if parent else title

        # 案内・ナビリンクの除外
        if any(k in title for k in ("手続きの概要", "メール配信", "LINE公式", "ページトップ", "一覧へ戻る")):
            continue
        if not (
            re.search(r"パブリックコメント|意見募集|案|計画|条例|方針", title)
            or re.search(r"令和\s*\d+\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日", context)
        ):
            continue

        dates = re.findall(
            r"(?:令和|R)\s*\d+\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日", context
        )
        start_date = parse_reiwa_date(dates[0]) if len(dates) >= 1 else None
        end_date = parse_reiwa_date(dates[1]) if len(dates) >= 2 else (
            parse_reiwa_date(dates[0]) if len(dates) == 1 else None
        )

        # 終了日が過去（今日より前）の案件は除外する
        if end_date:
            try:
                if dt.date.fromisoformat(end_date) < today:
                    continue
            except ValueError:
                pass

        item_id = hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]
        items.append(
            {
                "id": f"sendai-{item_id}",
                "title": title,
                "department": "仙台市",
                "category": guess_category(title, context),
                "startDate": start_date,
                "endDate": end_date,
                "url": url,
                "summary": context[:180] if context != title else "",
            }
        )
        seen_urls.add(url)

    return items


def main() -> int:
    try:
        resp = requests.get(TARGET_URL, headers=HEADERS, timeout=30)
        resp.raise_for_status()
        resp.encoding = resp.apparent_encoding or "utf-8"
    except Exception as exc:
        print(f"[WARN] Failed to fetch target page: {exc}", file=sys.stderr)
        return 0  # 既存 comments.json を維持

    items = extract_items(resp.text)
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
