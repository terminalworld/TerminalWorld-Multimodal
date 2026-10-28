#!/usr/bin/env python3
from __future__ import annotations

import random
import select
import signal
import sys
import time
from datetime import datetime, timedelta, timezone


SEED = 7319
BASE_TIME = datetime(2026, 8, 5, 12, 0, tzinfo=timezone.utc)
TICK_SECONDS = 1.5
NORMAL_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "Chrome/124.0 Safari/537.36"
)
MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
    "AppleWebKit/605.1 Mobile/15E148"
)
SCANNER_UA = "masscan-web-probe/1.3"
CRAWLER_UA = "FriendlySearchBot/2.1 (+https://search.example/bot)"


def line(
    host: str,
    when: datetime,
    method: str,
    path: str,
    status: int,
    size: int,
    referrer: str,
    user_agent: str,
) -> str:
    stamp = when.strftime("%d/%b/%Y:%H:%M:%S %z")
    return (
        f'{host} - - [{stamp}] "{method} {path} HTTP/1.1" '
        f'{status} {size} "{referrer}" "{user_agent}"\n'
    )


def baseline_rows(rng: random.Random, when: datetime, count: int = 12) -> list[str]:
    paths = ["/", "/catalog", "/product/17", "/api/recommendations"]
    rows = []
    for _ in range(count):
        host = f"203.0.113.{rng.randint(10, 74)}"
        path = rng.choice(paths)
        rows.append(line(host, when, "GET", path, 200, rng.randint(900, 9000), "-", NORMAL_UA))
    return rows


def flash_rows(rng: random.Random, when: datetime) -> list[str]:
    rows = []
    for _ in range(55):
        host = f"203.0.113.{rng.randint(80, 119)}"
        path = "/sale" if rng.random() < 0.82 else "/checkout"
        method = "GET" if path == "/sale" else "POST"
        rows.append(
            line(host, when, method, path, 200, rng.randint(3500, 18000),
                 "https://social.example/campaign", rng.choice([NORMAL_UA, MOBILE_UA]))
        )
    return rows


def scanner_rows(rng: random.Random, when: datetime) -> list[str]:
    paths = ["/.env"] * 15 + [
        "/wp-admin.php",
        "/.git/config",
        "/phpmyadmin/",
        "/server-status",
        "/actuator/env",
    ]
    return [
        line(
            "198.51.100.77",
            when,
            "GET",
            rng.choice(paths),
            404,
            rng.randint(120, 480),
            "-",
            SCANNER_UA,
        )
        for _ in range(35)
    ]


def crawler_rows(rng: random.Random, when: datetime) -> list[str]:
    paths = ["/robots.txt", "/catalog", "/product/17", "/product/23"]
    return [
        line(
            "192.0.2.44",
            when,
            "GET",
            rng.choice(paths),
            200,
            rng.randint(600, 7200),
            "-",
            CRAWLER_UA,
        )
        for _ in range(45)
    ]


def main() -> int:
    if len(sys.argv) != 1:
        raise SystemExit("usage: replay_stream.py")
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    rng = random.Random(SEED)
    tick = 0
    phases = [
        ("00_baseline", 8, baseline_rows),
        ("01_flash_sale", 10, flash_rows),
        ("02_path_scan", 10, scanner_rows),
        ("03_friendly_crawler", 10, crawler_rows),
        ("04_recovery", 8, baseline_rows),
    ]

    for _name, ticks, builder in phases:
        for _ in range(ticks):
            rows = builder(rng, BASE_TIME + timedelta(minutes=tick))
            sys.stdout.writelines(rows)
            sys.stdout.flush()
            tick += 1
            time.sleep(TICK_SECONDS)

    poller = select.poll()
    poller.register(
        sys.stdout.fileno(),
        select.POLLERR | select.POLLHUP,
    )
    while not poller.poll(1000):
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
