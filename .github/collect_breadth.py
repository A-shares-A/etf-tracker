"""Record Eastmoney SH/SZ breadth on an independent public data branch."""

import base64
import json
import os
import time as clock
from datetime import datetime, time, timedelta, timezone
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from collect_market_boards import HOSTS, read_json

CHINA = timezone(timedelta(hours=8))
BRANCH = "market-breadth-data"
PATH = "breadth-history.json"
INDEXES = ("1.000002", "0.399107")
PARAMS = urlencode({
    "secids": ",".join(INDEXES), "fields": "f12,f13,f104,f105,f106,f124",
    "fltt": 2, "invt": 2, "np": 1, "ut": "fa5fd1943c7b386f172d6893dbbd1d0c",
})


def minute(at):
    ts = datetime.fromtimestamp(at / 1000, CHINA)
    value = ts.hour * 60 + ts.minute
    return 900 if 900 < value <= 930 else value


def parse_sample(payload, now):
    if payload.get("rc") != 0:
        raise ValueError("行情源未返回有效报价")
    diff = payload["data"]["diff"]
    rows = diff.values() if isinstance(diff, dict) else diff
    indexed = {f'{row["f13"]}.{row["f12"]}': row for row in rows}
    delayed = str(payload.get("dlmkts") or "").replace(";", ",").replace("|", ",").split(",")
    if {"0", "1"}.intersection(value.strip() for value in delayed):
        raise ValueError("沪深延时行情")
    samples = []
    for index in INDEXES:
        row = indexed[index]
        at = int(row["f124"])
        if at < 10**12:
            at *= 1000
        date = datetime.fromtimestamp(at / 1000, CHINA)
        if date.date() != now.date() or date > now + timedelta(minutes=1) or date < now - timedelta(minutes=2):
            raise ValueError("报价不是当前采样窗口的有效报价")
        values = [int(row[key]) for key in ("f104", "f105", "f106")]
        if min(values) < 0 or sum(values) <= 0:
            raise ValueError("无有效家数")
        samples.append((at, *values))
    sh, sz = samples
    stamp = min(sh[0], sz[0])
    slot = minute(stamp)
    if abs(sh[0] - sz[0]) > 120000 or not (570 <= slot <= 690 or 780 <= slot <= 900):
        raise ValueError("沪深报价未同步或不在交易时段")
    return {"at": stamp, "up": sh[1] + sz[1], "down": sh[2] + sz[2], "flat": sh[3] + sz[3]}


def read_sample(now):
    for host in HOSTS:
        try:
            return parse_sample(read_json(f"https://{host}/api/qt/ulist.np/get?{PARAMS}"), now)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
    return None


def github(path, method="GET", body=None):
    endpoint = f'https://api.github.com/repos/{os.environ["GITHUB_REPOSITORY"]}/{path}'
    request = Request(endpoint, method=method, data=json.dumps(body).encode() if body is not None else None, headers={
        "Authorization": "Bearer " + os.environ["GH_TOKEN"],
        "Accept": "application/vnd.github+json", "Content-Type": "application/json",
    })
    with urlopen(request, timeout=15) as response:
        return json.load(response)


def read_history():
    try:
        github(f"git/ref/heads/{BRANCH}")
    except HTTPError as error:
        if error.code != 404:
            raise
        github("git/refs", "POST", {"ref": "refs/heads/" + BRANCH, "sha": os.environ["GITHUB_SHA"]})
    try:
        entry = github(f"contents/{PATH}?ref={BRANCH}")
    except HTTPError as error:
        if error.code == 404:
            return None, {}
        raise
    history = json.loads(base64.b64decode(entry["content"]))
    if history["version"] != 1:
        raise ValueError("采样文件版本不受支持")
    return entry["sha"], history["days"]


def retain_sample(days, date, point):
    key = minute(point["at"])
    points = {minute(row["at"]): row for row in days.get(date, [])}
    previous = points.get(key)
    if previous and (previous["at"] > point["at"] or previous == point):
        return None
    points[key] = point
    updated = {**days, date: [points[slot] for slot in sorted(points)]}
    return {day: updated[day] for day in sorted(updated)[-10:]}


def write_history(sha, days):
    document = json.dumps({"version": 1, "source": "东方财富", "days": days}, ensure_ascii=False, separators=(",", ":"))
    body = {"message": "Update public market breadth", "branch": BRANCH,
            "content": base64.b64encode(document.encode()).decode()}
    if sha:
        body["sha"] = sha
    return github(f"contents/{PATH}", "PUT", body)["content"]["sha"]


def session(now, chosen):
    if now.weekday() >= 5:
        return None
    morning = chosen == "am" or (chosen == "auto" and now.time() < time(11, 32))
    bounds = (time(9, 30), time(11, 32)) if morning else (time(13), time(15, 3))
    start, end = (datetime.combine(now.date(), value, CHINA) for value in bounds)
    return (start, end) if start - timedelta(minutes=25) <= now < end else None


def main():
    schedule = session(datetime.now(CHINA), os.environ.get("BREADTH_WINDOW", "auto"))
    if schedule is None:
        print("当前不在沪深采集窗口")
        return
    start, end = schedule
    clock.sleep(max(0, (start - datetime.now(CHINA)).total_seconds()))
    history = None
    saved = 0
    while (now := datetime.now(CHINA)) < end:
        point = read_sample(now)
        if point:
            try:
                if history is None:
                    history = read_history()
                sha, days = history
                updated = retain_sample(days, now.date().isoformat(), point)
                if updated is not None:
                    history = write_history(sha, updated), updated
                    saved += 1
            except (OSError, ValueError, KeyError) as error:
                print(f"采样发布失败，将在下个分钟重试：{error}", flush=True)
                history = None
        left = max(0, (end - datetime.now(CHINA)).total_seconds())
        clock.sleep(min(left, (2 - clock.time()) % 60))
    print(f"本场已发布 {saved} 个采样", flush=True)
    if not saved:
        print("::warning::本场尚未采到有效行情，请检查东方财富连接和 Actions 权限")


if __name__ == "__main__":
    main()
