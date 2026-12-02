"""股票代码的简称与带交易所代码（兼容网页自选和只读数据入口）。"""
import re


def normalize_code(code: str) -> tuple[str, str]:
    raw = code.strip().upper()
    if re.fullmatch(r"(SH|SZ|BJ)\d{6}", raw):
        raw = raw[2:] + "." + raw[:2]
    if re.fullmatch(r"\d{6}", raw):
        market = "SH" if raw.startswith(("5", "6")) else "BJ" if raw.startswith(("4", "8", "92")) else "SZ"
        raw += "." + market
    if not re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", raw):
        raise ValueError("股票代码须为六位数字、sh600519 或 600519.SH 等格式")
    return raw[:6], raw


def watchlist_symbols(codes):
    symbols = {}
    for code in codes:
        try:
            number, canonical = normalize_code(code)
        except ValueError:
            continue
        symbols[code] = canonical[-2:].lower() + number
    return symbols


def sina_batch(symbols):
    # 此 Tushare 接口只返回六位 code：沪深同号不能按行序猜；歧义项、北交所回退本地。
    unique = set(symbols.values())
    ambiguous = {s[2:] for s in unique if "sh" + s[2:] in unique and "sz" + s[2:] in unique}
    return list(dict.fromkeys(s for s in symbols.values() if s[:2] in ("sh", "sz") and s[2:] not in ambiguous))


def to_ts_code(code: str) -> str:
    """将各种格式的股票代码规范化为 Tushare Pro ts_code 格式。"""
    raw = code.strip().lower()
    if "." in raw:
        return raw.upper()
    elif raw.startswith(("sh", "sz")) and len(raw) >= 8:
        num = raw[-6:]
        market = "SH" if raw.startswith("sh") else "SZ"
        return f"{num}.{market}"
    elif len(raw) == 6 and raw.isdigit():
        if raw.startswith(("600", "601", "603", "605", "688", "689")):
            return f"{raw}.SH"
        else:
            return f"{raw}.SZ"
    return ""


def ledger_code(code: str) -> str:
    """使用成交写入端相同的代码口径；不能仅截前六位而混入同号的另一交易所。"""
    return to_ts_code(code) or code
