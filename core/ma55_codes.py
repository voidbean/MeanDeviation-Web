"""Unambiguous Eastmoney security IDs for the watchlist (not the research chart)."""
import re


def monitor_code(value):
    text = str(value).strip().upper()
    match = re.fullmatch(r"(?:(SH|SZ|BJ)([0-9]{6})|([0-9]{6})(?:\.(SH|SZ|BJ))?)", text)
    if match:
        prefix, prefixed, plain, suffix = match.groups()
        number, given = prefixed or plain, prefix or suffix
        if number.startswith(("6", "51", "52", "56", "58")):
            exchange = "SH"
        elif number.startswith(("00", "30", "15")):
            exchange = "SZ"
        elif number.startswith(("4", "8", "92")):
            exchange = "BJ"
        else:
            exchange = None
        if exchange and (not given or given == exchange):
            return f"{number}.{exchange}"
    raise ValueError("55线监控仅支持A股个股和沪深场内ETF，请核对证券代码与交易所")
