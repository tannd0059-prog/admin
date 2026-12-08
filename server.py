#!/usr/bin/env python3
"""Local SQLite-backed lottery calculator and daily result synchronizer."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator
from urllib.error import URLError
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DATABASE = DATA_DIR / "lottery.sqlite3"
SOURCE_URL = "https://xskt.com.vn/"
SOURCE_NAME = "XSKT.com.vn (nguồn tổng hợp độc lập, không phải cơ quan xổ số)"
STATE_VERSION = 6
RATE_TYPES = ("2", "bao2", "3", "4", "head", "tail", "headtail", "straight", "xien3", "xien4")
REGIONS = {
    "MB0": ("north", "Miền Bắc"),
    "MN0": ("south", "Miền Nam"),
    "MT0": ("central", "Miền Trung"),
}
REGION_LABELS = {"north": "Miền Bắc", "central": "Miền Trung", "south": "Miền Nam"}
PRIZE_LABELS = {
    "ĐB": "DB",
    "DB": "DB",
    "G1": "G1",
    "G2": "G2",
    "G3": "G3",
    "G4": "G4",
    "G5": "G5",
    "G6": "G6",
    "G7": "G7",
    "G8": "G8",
}
DEFAULT_STATE = {
    "version": STATE_VERSION,
    "customers": [{
        "name": "",
        "rates": {rate_type: {"co": "", "win": ""} for rate_type in RATE_TYPES},
        "message": "",
        "bets": [{"type": "bao2", "board": "all", "number": "", "stake": ""}],
    }],
    "onlySpecial": False,
    "dark": False,
}
SYNC_LOCK = threading.Lock()


def local_today() -> str:
    return datetime.now().astimezone().date().isoformat()


def sanitize_rate(value: object) -> str:
    rate = str(value).strip().replace(",", ".")
    if not re.fullmatch(r"\d{1,12}(?:\.\d{1,4})?", rate):
        return ""
    whole, separator, fraction = rate.partition(".")
    fraction = fraction.rstrip("0")
    return f"{whole}.{fraction}" if separator and fraction else whole


def convert_legacy_payout(value: object) -> str:
    digits = re.sub(r"\D", "", str(value))
    if not digits:
        return ""
    whole, remainder = divmod(int(digits), 1000)
    if not remainder:
        return str(whole)
    return f"{whole}.{remainder:03d}".rstrip("0")


@contextmanager
def connect_db() -> Iterator[sqlite3.Connection]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DATABASE, timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize_db() -> None:
    with connect_db() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS lottery_draws (
                draw_date TEXT NOT NULL,
                region TEXT NOT NULL,
                province TEXT NOT NULL,
                source_url TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                PRIMARY KEY (draw_date, region, province)
            );
            CREATE TABLE IF NOT EXISTS lottery_numbers (
                draw_date TEXT NOT NULL,
                region TEXT NOT NULL,
                province TEXT NOT NULL,
                prize TEXT NOT NULL,
                number TEXT NOT NULL,
                position INTEGER NOT NULL,
                PRIMARY KEY (draw_date, region, province, prize, position),
                FOREIGN KEY (draw_date, region, province)
                    REFERENCES lottery_draws (draw_date, region, province)
                    ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS app_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS app_metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )


class ResultPageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: dict[str, dict[str, object]] = {}
        self.table_id: str | None = None
        self.rows: list[list[str]] = []
        self.row: list[str] | None = None
        self.cell: list[str] | None = None
        self.dates: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "table" and attributes.get("id") in REGIONS:
            self.table_id = str(attributes["id"])
            self.rows = []
            self.dates = []
        elif self.table_id:
            if tag == "tr":
                self.row = []
            elif tag in {"td", "th"} and self.row is not None:
                self.cell = []
            elif tag == "br" and self.cell is not None:
                self.cell.append(" ")
            value = attributes.get("data-url", "")
            date_match = re.search(r"(\d{2}-\d{2}-\d{4})", value or "")
            if date_match:
                self.dates.append(date_match.group(1))

    def handle_endtag(self, tag: str) -> None:
        if not self.table_id:
            return
        if tag in {"td", "th"} and self.row is not None and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None
        elif tag == "table":
            self.tables[self.table_id] = {"rows": self.rows, "dates": self.dates}
            self.table_id = None
            self.rows = []
            self.dates = []
            self.row = None
            self.cell = None

    def handle_data(self, data: str) -> None:
        if self.cell is not None:
            self.cell.append(data)


def extract_numbers(value: str) -> list[str]:
    return re.findall(r"(?<!\d)\d{2,6}(?!\d)", value)


def normalize_prize(value: str) -> str | None:
    key = re.sub(r"[\s.]", "", value).upper()
    return PRIZE_LABELS.get(key)


def parse_result_page(html: str, fetched_at: str) -> list[dict[str, object]]:
    parser = ResultPageParser()
    parser.feed(html)
    results: list[dict[str, object]] = []

    for table_id, (region, region_label) in REGIONS.items():
        table = parser.tables.get(table_id)
        if not table:
            raise ValueError(f"Nguồn không có bảng kết quả {region_label}.")

        rows = table["rows"]
        dates = table["dates"]
        if not rows or not dates:
            raise ValueError(f"Bảng {region_label} thiếu ngày mở thưởng hoặc dữ liệu.")

        date_match = re.fullmatch(r"(\d{2})-(\d{2})-(\d{4})", dates[0])
        if not date_match:
            raise ValueError(f"Ngày mở thưởng {region_label} không hợp lệ.")
        draw_date = f"{date_match.group(3)}-{date_match.group(2)}-{date_match.group(1)}"

        if table_id == "MB0":
            boards = [("Hà Nội", rows, 1)]
        else:
            headers = rows[0]
            provinces = headers[1:]
            if not provinces or any(not province for province in provinces):
                raise ValueError(f"Không đọc được tên đài tại {region_label}.")
            boards = [(province, rows[1:], index + 1) for index, province in enumerate(provinces)]

        for province, result_rows, column in boards:
            numbers: list[dict[str, str]] = []
            for row in result_rows:
                if not row:
                    continue
                prize = normalize_prize(row[0])
                if prize is None or column >= len(row):
                    continue
                numbers.extend(
                    {"prize": prize, "number": number}
                    for number in extract_numbers(row[column])
                )

            required_prizes = {"DB", "G1", "G2", "G3", "G4", "G5", "G6", "G7"}
            if region != "north":
                required_prizes.add("G8")
            present_prizes = {item["prize"] for item in numbers}
            missing = required_prizes - present_prizes
            if missing:
                raise ValueError(
                    f"Kết quả {province} thiếu giải: {', '.join(sorted(missing))}."
                )

            results.append(
                {
                    "date": draw_date,
                    "region": region,
                    "regionLabel": region_label,
                    "province": province,
                    "sourceUrl": SOURCE_URL,
                    "fetchedAt": fetched_at,
                    "numbers": numbers,
                }
            )

    if not results:
        raise ValueError("Nguồn không trả về kết quả xổ số.")
    return results


def fetch_results() -> list[dict[str, object]]:
    request = Request(
        SOURCE_URL,
        headers={
            "User-Agent": "LotteryCalculator/1.0 (local result sync)",
            "Accept": "text/html",
            "Accept-Language": "vi,en;q=0.8",
        },
    )
    try:
        with urlopen(request, timeout=20) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            html = response.read(4_000_000).decode(charset, errors="replace")
    except (URLError, TimeoutError, OSError) as error:
        raise RuntimeError(f"Không truy cập được nguồn {SOURCE_URL}: {error}") from error

    fetched_at = datetime.now().astimezone().isoformat(timespec="seconds")
    return parse_result_page(html, fetched_at)


def persist_results(results: list[dict[str, object]]) -> None:
    with connect_db() as connection:
        for draw in results:
            connection.execute(
                """
                INSERT OR REPLACE INTO lottery_draws
                    (draw_date, region, province, source_url, fetched_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (draw["date"], draw["region"], draw["province"], draw["sourceUrl"], draw["fetchedAt"]),
            )
            connection.execute(
                "DELETE FROM lottery_numbers WHERE draw_date = ? AND region = ? AND province = ?",
                (draw["date"], draw["region"], draw["province"]),
            )
            connection.executemany(
                """
                INSERT INTO lottery_numbers
                    (draw_date, region, province, prize, number, position)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        draw["date"],
                        draw["region"],
                        draw["province"],
                        item["prize"],
                        item["number"],
                        position,
                    )
                    for position, item in enumerate(draw["numbers"])
                ],
            )
        set_metadata(connection, "last_sync_at", results[0]["fetchedAt"])
        set_metadata(connection, "last_sync_error", "")


def set_metadata(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute(
        "INSERT INTO app_metadata (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def sync_once() -> list[dict[str, object]]:
    with SYNC_LOCK:
        try:
            results = fetch_results()
            persist_results(results)
            return results
        except Exception as error:
            with connect_db() as connection:
                set_metadata(connection, "last_sync_error", str(error))
            raise


def background_sync() -> None:
    try:
        sync_once()
    except Exception as error:
        print(f"[sync] {error}", flush=True)


def scheduled_sync() -> None:
    while True:
        time.sleep(30 * 60)
        if 7 <= datetime.now().hour <= 22:
            background_sync()


def read_metadata(connection: sqlite3.Connection, key: str) -> str | None:
    row = connection.execute(
        "SELECT value FROM app_metadata WHERE key = ?", (key,)
    ).fetchone()
    return row["value"] if row else None


def get_results(requested_date: str | None) -> dict[str, object]:
    with connect_db() as connection:
        date_rows = connection.execute(
            "SELECT DISTINCT draw_date FROM lottery_draws ORDER BY draw_date DESC"
        ).fetchall()
        available_dates = [row["draw_date"] for row in date_rows]
        selected_date = requested_date if requested_date in available_dates else (
            available_dates[0] if available_dates else None
        )
        draws: list[dict[str, object]] = []
        if selected_date:
            rows = connection.execute(
                """
                SELECT d.draw_date, d.region, d.province, d.source_url, d.fetched_at,
                       n.prize, n.number, n.position
                FROM lottery_draws d
                JOIN lottery_numbers n USING (draw_date, region, province)
                WHERE d.draw_date = ?
                ORDER BY CASE d.region
                    WHEN 'north' THEN 0 WHEN 'central' THEN 1 ELSE 2 END,
                    d.province, n.position
                """,
                (selected_date,),
            ).fetchall()
            draw_map: dict[tuple[str, str], dict[str, object]] = {}
            for row in rows:
                key = (row["region"], row["province"])
                if key not in draw_map:
                    board_id = f"{row['region']}|{row['province']}"
                    draw_map[key] = {
                        "date": row["draw_date"],
                        "region": row["region"],
                        "regionLabel": REGION_LABELS[row["region"]],
                        "province": row["province"],
                        "boardId": board_id,
                        "sourceUrl": row["source_url"],
                        "fetchedAt": row["fetched_at"],
                        "numbers": [],
                    }
                    draws.append(draw_map[key])
                draw_map[key]["numbers"].append(
                    {"prize": row["prize"], "number": row["number"]}
                )

        board_rows = connection.execute(
            """
            SELECT DISTINCT region, province FROM lottery_draws
            ORDER BY CASE region WHEN 'north' THEN 0 WHEN 'central' THEN 1 ELSE 2 END,
                     province
            """
        ).fetchall()
        boards = [
            {
                "id": f"{row['region']}|{row['province']}",
                "label": f"{REGION_LABELS[row['region']]} · {row['province']}",
            }
            for row in board_rows
        ]
        return {
            "date": selected_date,
            "availableDates": available_dates,
            "draws": draws,
            "boards": boards,
            "lastSyncAt": read_metadata(connection, "last_sync_at"),
            "lastSyncError": read_metadata(connection, "last_sync_error"),
            "source": SOURCE_NAME,
            "sourceUrl": SOURCE_URL,
        }


def validate_state(payload: object) -> dict[str, object]:
    if not isinstance(payload, dict):
        raise ValueError("Dữ liệu lưu không hợp lệ.")

    raw_customers = payload.get("customers")
    if raw_customers is None:
        legacy_bets = payload.get("bets", [])
        if not isinstance(legacy_bets, list):
            raise ValueError("Danh sách vé không hợp lệ.")
        raw_rates = payload.get("rates", {"2": 70, "3": 400, "4": 800})
        first_bet = next((bet for bet in legacy_bets if isinstance(bet, dict)), {})
        rate_type = str(first_bet.get("type", "2"))
        customer_multiplier = first_bet.get("multiplier", raw_rates.get(rate_type, ""))
        legacy_rate = sanitize_rate(customer_multiplier)
        raw_customers = [{
            "name": "",
            "rates": {
                legacy_rate_type: {
                    "co": "1",
                    "win": legacy_rate if rate_type == legacy_rate_type else "",
                }
                for legacy_rate_type in RATE_TYPES
            },
            "message": "",
            "bets": [
                {key: value for key, value in bet.items() if key != "multiplier"}
                for bet in legacy_bets
                if isinstance(bet, dict)
            ],
        }]

    if not isinstance(raw_customers, list) or len(raw_customers) > 200:
        raise ValueError("Danh sách khách hàng không hợp lệ (tối đa 200 khách).")

    customers = []
    total_bets = 0
    for customer in raw_customers:
        if not isinstance(customer, dict):
            raise ValueError("Thông tin khách hàng không hợp lệ.")
        name = str(customer.get("name", "")).strip()[:100]
        raw_bets = customer.get("bets", [])
        if not isinstance(raw_bets, list):
            raise ValueError(f"Danh sách cược của {name or 'khách hàng'} không hợp lệ.")
        raw_customer_rates = customer.get("rates")
        if not isinstance(raw_customer_rates, dict) or not raw_customer_rates:
            customer_multiplier = customer.get("multiplier")
            if customer_multiplier is None:
                customer_multiplier = next(
                    (bet.get("multiplier") for bet in raw_bets if isinstance(bet, dict) and bet.get("multiplier")),
                    "",
                )
            legacy_rate = sanitize_rate(customer_multiplier)
            rates = {
                rate_type: {"co": "1", "win": legacy_rate}
                for rate_type in RATE_TYPES
            }
        elif any(isinstance(value, dict) for value in raw_customer_rates.values()):
            rates = {}
            for rate_type in RATE_TYPES:
                pair = raw_customer_rates.get(rate_type, {})
                pair = pair if isinstance(pair, dict) else {}
                rates[rate_type] = {
                    "co": sanitize_rate(pair.get("co", "")),
                    "win": sanitize_rate(pair.get("win", "")),
                }
        else:
            rates = {
                rate_type: {
                    "co": "1",
                    "win": convert_legacy_payout(raw_customer_rates.get(rate_type, "")),
                }
                for rate_type in RATE_TYPES
            }
        message = str(customer.get("message", ""))[:20_000]
        total_bets += len(raw_bets)
        if total_bets > 500:
            raise ValueError("Tối đa 500 dòng cược cho tất cả khách hàng.")

        bets = []
        for bet in raw_bets:
            if not isinstance(bet, dict) or str(bet.get("type")) not in RATE_TYPES:
                raise ValueError("Một dòng vé có loại cược không hợp lệ.")
            bet_type = str(bet["type"])
            raw_number = str(bet.get("number", "")).strip()
            if bet_type in {"straight", "xien3", "xien4"}:
                count = {"straight": 2, "xien3": 3, "xien4": 4}[bet_type]
                parts = raw_number.split(".")
                if len(parts) != count or any(not re.fullmatch(r"\d{2}", part) for part in parts):
                    raise ValueError("Tổ hợp đá/xiên phải gồm đủ số có hai chữ số, ngăn cách bằng dấu chấm.")
                if len(set(parts)) != len(parts):
                    raise ValueError("Các số trong tổ hợp đá/xiên không được lặp.")
                number = ".".join(parts)
            else:
                number = re.sub(r"\D", "", raw_number)[:6]
                if bet_type in {"head", "tail"} and len(number) > 1:
                    number = number[-1]
                elif bet_type == "headtail":
                    number = number[-2:]
            stake = re.sub(r"\D", "", str(bet.get("stake", "")))[:15]
            board = str(bet.get("board", "all"))[:256]
            entered_date = str(bet.get("enteredDate", ""))
            try:
                entered_date = datetime.strptime(entered_date, "%Y-%m-%d").date().isoformat()
            except ValueError:
                entered_date = local_today()
            bets.append({
                "type": bet_type,
                "board": board,
                "number": number,
                "stake": stake,
                "enteredDate": entered_date,
            })
        customers.append({
            "name": name,
            "rates": rates,
            "message": message,
            "bets": bets,
        })

    return {
        "version": STATE_VERSION,
        "customers": customers,
        "onlySpecial": bool(payload.get("onlySpecial", False)),
        "dark": bool(payload.get("dark", False)),
    }


def resolve_board_prefix(prefix: str, available_boards: list[dict[str, str]]) -> str | None:
    value = prefix.strip(" \t\r\n,;|+:-")
    folded = value.casefold()
    for board in sorted(available_boards, key=lambda item: len(item["label"]), reverse=True):
        board_id = board["id"]
        province = board_id.split("|", 1)[-1]
        aliases = (board["label"], province)
        if any(folded == alias.casefold() for alias in aliases):
            return board_id
    return None


def parse_bet_message(
    message: object,
    available_boards: list[dict[str, str]] | None = None,
) -> list[dict[str, str]]:
    if not isinstance(message, str) or not message.strip():
        raise ValueError("Hãy nhập tin nhắn cược trước.")
    if len(message) > 20_000:
        raise ValueError("Tin nhắn quá dài.")

    pattern = re.compile(
        r"""
        (?P<bao>(?P<bao_number>\d{2,3})\s*(?P<bao_kind>b|xc)\s*(?P<bao_amount>\d+)n)
        |(?P<headtail>(?P<headtail_number>\d{2})\s*
            (?P<headtail_kind>dd|đầu\s*đuôi|dau\s*duoi)\s*
            (?P<headtail_amount>\d+)n)
        |(?P<edge>(?P<edge_kind>đầu|dau|head|đuôi|duoi|tail|d|t)\s*
            (?P<edge_number>\d)\s*b?\s*(?P<edge_amount>\d+)n)
        |(?P<combo>(?P<combo_numbers>\d{2}(?:\.\d{2}){1,3})\s*
            (?P<combo_kind>dt|đá\s*thẳng|da\s*thang|dx)\s*
            (?P<combo_amount>\d+)n)
        """,
        re.IGNORECASE | re.VERBOSE,
    )
    bets = []
    cursor = 0
    current_board = "all"
    for match in pattern.finditer(message):
        separator = message[cursor:match.start()]
        if re.fullmatch(r"[\s,;|+]*", separator):
            bet_board = current_board
        else:
            resolved_board = resolve_board_prefix(separator, available_boards or [])
            if not resolved_board:
                raise ValueError(f"Chưa hiểu nội dung gần “{separator.strip()}”. Hãy kiểm tra tên đài hoặc cú pháp cược.")
            current_board = resolved_board
            bet_board = resolved_board

        if match.group("bao"):
            number = match.group("bao_number")
            bet_type = "bao2" if len(number) == 2 else "3"
            amount_text = match.group("bao_amount")
            if match.group("bao_kind").lower() == "xc":
                if len(number) != 3:
                    raise ValueError("Cú pháp xc dùng cho bao 3 số.")
                bet_type = "3"
        elif match.group("headtail"):
            bet_type = "headtail"
            number = match.group("headtail_number")
            amount_text = match.group("headtail_amount")
        elif match.group("edge"):
            edge_kind = match.group("edge_kind").casefold()
            bet_type = "head" if edge_kind in {"đầu", "dau", "head", "d"} else "tail"
            number = match.group("edge_number")
            amount_text = match.group("edge_amount")
        else:
            numbers = match.group("combo_numbers").split(".")
            combo_kind = match.group("combo_kind").casefold().replace(" ", "")
            if combo_kind in {"dt", "đáthẳng", "dathang"}:
                if len(numbers) != 2:
                    raise ValueError("Đá thẳng cần đúng hai số có hai chữ số.")
                bet_type = "straight"
                if bet_board == "all":
                    raise ValueError("Đá thẳng cần ghi tên đài, ví dụ: Hà Nội:10.11dt10n.")
            else:
                if len(numbers) not in {3, 4}:
                    raise ValueError("Đá xiên cần chọn đủ ba hoặc bốn số.")
                bet_type = f"xien{len(numbers)}"
            if len(set(numbers)) != len(numbers):
                raise ValueError("Các số trong tổ hợp đá/xiên không được lặp.")
            number = ".".join(numbers)
            amount_text = match.group("combo_amount")

        amount = int(amount_text)
        if amount > 999_999_999_999:
            raise ValueError("Tiền cược vượt quá giới hạn.")
        bets.append({
            "type": bet_type,
            "board": bet_board,
            "number": number,
            "stake": str(amount * 1000),
        })
        cursor = match.end()
        if len(bets) > 500:
            raise ValueError("Một tin nhắn không được quá 500 dòng cược.")

    if not bets:
        raise ValueError("Không nhận diện được cược. Hãy kiểm tra hướng dẫn cú pháp trên ứng dụng.")
    if not re.fullmatch(r"[\s,;|+]*", message[cursor:]):
        raise ValueError(f"Chưa hiểu nội dung gần “{message[cursor:].strip()}”. Hãy kiểm tra hướng dẫn cú pháp trên ứng dụng.")
    return bets


class RequestHandler(BaseHTTPRequestHandler):
    server_version = "LotteryCalculator/1.0"

    def send_json(self, status: int, data: dict[str, object]) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> object:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 1_000_000:
            raise ValueError("Kích thước dữ liệu yêu cầu không hợp lệ.")
        return json.loads(self.rfile.read(length))

    def do_GET(self) -> None:
        path, _, query = self.path.partition("?")
        if path == "/api/results":
            requested_date = None
            for part in query.split("&"):
                key, separator, value = part.partition("=")
                if key == "date" and separator:
                    requested_date = value
            self.send_json(200, get_results(requested_date))
            return
        if path == "/api/state":
            with connect_db() as connection:
                row = connection.execute(
                    "SELECT value FROM app_state WHERE key = 'user_state'"
                ).fetchone()
                state = json.loads(row["value"]) if row else DEFAULT_STATE
                if row and state.get("version") != STATE_VERSION:
                    state = validate_state(state)
                    connection.execute(
                        "UPDATE app_state SET value = ? WHERE key = 'user_state'",
                        (json.dumps(state, ensure_ascii=False),),
                    )
            self.send_json(200, {"state": state, "saved": row is not None})
            return
        if path == "/api/health":
            self.send_json(200, {"ok": True, "database": "SQLite", "source": SOURCE_NAME})
            return
        if path.startswith("/api/"):
            self.send_json(404, {"error": "Không tìm thấy API."})
            return

        relative = "index.html" if path == "/" else path.lstrip("/")
        target = (ROOT / relative).resolve()
        if not target.is_relative_to(ROOT) or not target.is_file():
            self.send_error(404)
            return
        content = target.read_bytes()
        content_type = "text/html" if target.suffix == ".html" else (
            "text/css" if target.suffix == ".css" else "application/javascript"
        )
        self.send_response(200)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_POST(self) -> None:
        if self.path == "/api/parse-message":
            try:
                payload = self.read_json()
                if not isinstance(payload, dict):
                    raise ValueError("Dữ liệu tin nhắn không hợp lệ.")
                bets = parse_bet_message(payload.get("message"), get_results(None)["boards"])
                self.send_json(200, {"ok": True, "bets": bets})
            except (ValueError, json.JSONDecodeError) as error:
                self.send_json(400, {"error": str(error)})
            return

        if self.path == "/api/state":
            try:
                state = validate_state(self.read_json())
                with connect_db() as connection:
                    connection.execute(
                        "INSERT INTO app_state (key, value) VALUES ('user_state', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (json.dumps(state, ensure_ascii=False),),
                    )
                self.send_json(200, {"ok": True})
            except (ValueError, json.JSONDecodeError) as error:
                self.send_json(400, {"error": str(error)})
            return

        if self.path == "/api/sync":
            try:
                results = sync_once()
                self.send_json(200, {"ok": True, "drawCount": len(results)})
            except Exception as error:
                print(f"[sync] {error}", flush=True)
                self.send_json(502, {"error": str(error)})
            return

        self.send_json(404, {"error": "Không tìm thấy API."})

    def log_message(self, format_string: str, *args: object) -> None:
        print(f"[http] {self.address_string()} - {format_string % args}", flush=True)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(errors="backslashreplace")
    initialize_db()
    threading.Thread(target=background_sync, daemon=True, name="result-sync-startup").start()
    threading.Thread(target=scheduled_sync, daemon=True, name="result-sync-scheduler").start()
    host = os.environ.get("LOTTERY_HOST", "127.0.0.1")
    port = int(os.environ.get("LOTTERY_PORT", "4173"))
    server = ThreadingHTTPServer((host, port), RequestHandler)
    print(f"Sổ tính xổ số chạy tại http://{host}:{port}", flush=True)
    print(f"Database SQLite: {DATABASE}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
