"""Collect Eastmoney closing lists for the static dashboard."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen


CHINA = timezone(timedelta(hours=8))
SOURCE = "东方财富"
HOSTS = ("push2.eastmoney.com", "82.push2.eastmoney.com", "17.push2.eastmoney.com")
STOCKS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23"
BOARDS = {
    "etf-sector-update-time": ("m:90+t:2+f:!50", "f12", "f3,f8,f12,f14,f62,f104,f105,f128,f136", None),
    "etf-stock-flow-update-time": (STOCKS, "f62", "f2,f3,f6,f8,f12,f14,f62,f66,f72,f184", 90),
    "etf-stock-change-status": (STOCKS, "f3", "f2,f3,f6,f12,f14", 90),
}


def read_json(url):
    request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    with urlopen(request, timeout=5) as response:
        return json.load(response)


def valid_row(row, field):
    try:
        return bool(row.get("f12") and row.get("f14")) and abs(float(row.get(field))) < float("inf")
    except (TypeError, ValueError, AttributeError):
        return False


def read_page(params, position):
    query = urlencode({**params, "pn": position})
    for host in HOSTS:
        try:
            payload = read_json(f"https://{host}/api/qt/clist/get?{query}")
            if payload.get("rc") != 0:
                continue
            data = payload["data"]
            diff = data["diff"]
            total = int(data["total"])
            rows = list(diff.values()) if isinstance(diff, dict) else diff
            if rows and isinstance(rows, list) and total > 0 and any(isinstance(row, dict) and row.get("f12") for row in rows):
                return total, rows
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
    raise ValueError(f"东方财富未返回第 {position} 页")


def collect_list(config, order):
    market, sort, fields, limit = config
    field = "f62" if sort == "f62" else "f3"
    params = {
        "pz": 30, "fltt": 2, "po": order, "np": 1, "invt": 2, "fid": sort,
        "fs": market, "fields": fields + ",f124", "ut": "bd1d9ddb04089700cf9c27f6f7426281",
    }
    total, first = read_page(params, 1)
    expected = min(total, limit) if limit else total
    page_size = min(30, len(first))
    page_count = (expected + page_size - 1) // page_size
    if page_count > 100:
        raise ValueError("上游分页总数异常")
    result = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        pages = pool.map(lambda n: read_page(params, n)[1], range(2, page_count + 1))
        for page in [first, *pages]:
            for row in page:
                if isinstance(row, dict) and row.get("f12"):
                    result[row["f12"]] = row
    rows = list(result.values())[:expected]
    if len(rows) < expected or not any(valid_row(row, field) for row in rows):
        raise ValueError("榜单分批响应不完整")
    return {"expected": expected, "rows": rows}


def last_market_time(lists):
    times = []
    for group in lists.values():
        for row in group["rows"]:
            try:
                value = int(row.get("f124", 0))
            except (TypeError, ValueError):
                continue
            if value > 0:
                times.append(value if value >= 10**12 else value * 1000)
    return max(times, default=0)


def collect_board(key, config, now, previous):
    if key == "etf-sector-update-time":
        lists = {"sectors": collect_list(config, 1)}
    else:
        lists = {"up": collect_list(config, 1), "down": collect_list(config, 0)}
    source_at = last_market_time(lists)
    captured_at = int(now.timestamp() * 1000)
    if source_at > captured_at + 300000:
        raise ValueError("上游行情时间晚于采集时间")
    if previous and last_market_time(previous["lists"]) > source_at:
        raise ValueError("上游行情早于已发布快照")
    if source_at:
        source = datetime.fromtimestamp(source_at / 1000, CHINA)
        if source.date() == now.date() and source.time() < time(15, 0):
            raise ValueError("仍在等待当日收盘数据")
        if previous and last_market_time(previous["lists"]) == source_at:
            return previous
    return {"capturedAt": captured_at, "lists": lists}


def previous_boards(url):
    if url:
        try:
            payload = read_json(url.rstrip("/") + "/market-boards.json")
            if payload.get("version") == 1 and payload.get("source") == SOURCE:
                return {key: board for key, board in payload["boards"].items()
                        if key in BOARDS and isinstance(board.get("lists"), dict) and board.get("capturedAt")}
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass
    return {}


def main():
    now = datetime.now(CHINA)
    boards = previous_boards(os.environ.get("PAGES_URL"))
    if now.weekday() < 5 and now.time() >= time(15, 5):
        with ThreadPoolExecutor(max_workers=3) as pool:
            work = {key: pool.submit(collect_board, key, config, now, boards.get(key)) for key, config in BOARDS.items()}
            for key, task in work.items():
                try:
                    boards[key] = task.result()
                    print(f"已读取 {key}")
                except (ValueError, KeyError, TypeError) as exc:
                    print(f"::warning::{key} {exc}，保留已发布快照（如有）")
    else:
        print("北京时间工作日 15:05 后采集盘后快照")
    path = Path("_site/market-boards.json")
    path.write_text(json.dumps({"version": 1, "source": SOURCE, "boards": boards},
                               ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


if __name__ == "__main__":
    main()
