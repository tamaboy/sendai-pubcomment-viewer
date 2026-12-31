DATE_PATTERN = re.compile(
    r"(?:(?:令和|R)\s*\d+\s*年|\d{4}\s*年)\s*\d{1,2}\s*月\s*\d{1,2}\s*日?"
)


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
