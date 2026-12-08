#!/usr/bin/env python3
"""Local SQLite-backed lottery calculator and daily result synchronizer."""

from __future__ import annotations

import json
import hashlib
import hmac
import ipaddress
import mimetypes
import os
import re
import secrets
import sqlite3
import ssl
import sys
import threading
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator
from urllib.error import URLError
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("LOTTERY_DATA_DIR", str(ROOT / "data")))
DATABASE = DATA_DIR / "lottery.sqlite3"
SOURCE_URL = "https://xskt.com.vn/"
SOURCE_NAME = "XSKT.com.vn (nguồn tổng hợp độc lập, không phải cơ quan xổ số)"
STATE_VERSION = 7
RATE_TYPES = ("2", "bao2", "3", "xiu3", "4", "head", "tail", "headtail", "da", "straight", "xien3", "xien4")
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
        "rates": {rate_type: {"co": "1", "win": "1"} for rate_type in RATE_TYPES},
        "message": "",
        "bets": [{"type": "bao2", "board": "all", "number": "", "stake": ""}],
    }],
    "rateProfiles": {},
    "onlySpecial": False,
    "dark": False,
}
SYNC_LOCK = threading.Lock()
AUTH_LOCK = threading.Lock()
AUTH_LOGIN_ATTEMPTS: dict[str, list[float]] = {}
AUTH_SESSION_COOKIE_MAX_AGE = 400 * 24 * 60 * 60
AUTH_ITERATIONS = 600_000


def local_today() -> str:
    return datetime.now().astimezone().date().isoformat()


def sanitize_rate(value: object) -> str:
    rate = str(value).strip().replace(",", ".")
    if not re.fullmatch(r"\d{1,12}(?:\.\d{1,4})?", rate):
        return ""
    whole, separator, fraction = rate.partition(".")
    fraction = fraction.rstrip("0")
    return f"{whole}.{fraction}" if separator and fraction else whole


def customer_rate_profile_key(name: str) -> str:
    return " ".join(name.strip().casefold().split())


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
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('admin', 'staff')),
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS auth_sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at REAL
            );
            """
        )
        session_columns = connection.execute("PRAGMA table_info(auth_sessions)").fetchall()
        if any(row["name"] == "expires_at" and row["notnull"] for row in session_columns):
            connection.execute("ALTER TABLE auth_sessions RENAME TO auth_sessions_legacy")
            connection.execute(
                """CREATE TABLE auth_sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    expires_at REAL
                )"""
            )
            connection.execute(
                """INSERT INTO auth_sessions (token_hash, user_id, expires_at)
                   SELECT token_hash, user_id, NULL FROM auth_sessions_legacy
                   WHERE expires_at > ?""",
                (time.time(),),
            )
            connection.execute("DROP TABLE auth_sessions_legacy")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_auth_sessions_expiry ON auth_sessions (expires_at)"
        )
        legacy_hash = read_metadata(connection, "password_hash")
        user_count = connection.execute("SELECT COUNT(*) AS count FROM users").fetchone()["count"]
        if legacy_hash and not user_count:
            connection.execute(
                "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
                ("admin", legacy_hash, "admin", datetime.now().astimezone().isoformat(timespec="seconds")),
            )
            connection.execute("DELETE FROM app_metadata WHERE key = 'password_hash'")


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


def get_user_by_username(username: str) -> dict[str, object] | None:
    with connect_db() as connection:
        row = connection.execute(
            "SELECT id, username, password_hash, role, is_active FROM users WHERE username = ?",
            (username,),
        ).fetchone()
        return dict(row) if row else None


def get_user_count() -> int:
    with connect_db() as connection:
        return int(connection.execute("SELECT COUNT(*) FROM users").fetchone()[0])


def initialize_admin_from_environment() -> None:
    password = os.environ.get("LOTTERY_INITIAL_ADMIN_PASSWORD")
    if password is None:
        return
    with connect_db() as connection:
        if connection.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
            return
        if not 11 <= len(password) <= 256:
            raise RuntimeError("LOTTERY_INITIAL_ADMIN_PASSWORD phải dài từ 11 đến 256 ký tự.")
        connection.execute(
            "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
            ("admin", hash_password(password), "admin", datetime.now().astimezone().isoformat(timespec="seconds")),
        )


def public_user(user: dict[str, object]) -> dict[str, object]:
    return {
        "id": user["id"],
        "username": user["username"],
        "role": user["role"],
        "isActive": bool(user["is_active"]),
    }


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, AUTH_ITERATIONS)
    return f"pbkdf2_sha256${AUTH_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded_hash: str) -> bool:
    try:
        algorithm, iterations, salt_hex, digest_hex = encoded_hash.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
        return hmac.compare_digest(actual.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def request_is_loopback(handler: BaseHTTPRequestHandler) -> bool:
    try:
        return ipaddress.ip_address(handler.client_address[0]).is_loopback
    except ValueError:
        return False


def request_session(handler: BaseHTTPRequestHandler) -> str | None:
    cookie_header = handler.headers.get("Cookie", "")
    for cookie in cookie_header.split(";"):
        name, separator, value = cookie.strip().partition("=")
        if separator and name == "lottery_session":
            return value
    return None


def request_is_secure(handler: BaseHTTPRequestHandler) -> bool:
    if isinstance(handler.connection, ssl.SSLSocket):
        return True
    forwarded_protocol = handler.headers.get("X-Forwarded-Proto", "").split(",")[-1].strip()
    return forwarded_protocol.casefold() == "https"


def request_user(handler: BaseHTTPRequestHandler) -> dict[str, object] | None:
    session = request_session(handler)
    if not session:
        return None
    now = time.time()
    session_hash = hashlib.sha256(session.encode("utf-8")).hexdigest()
    with connect_db() as connection:
        row = connection.execute(
            """SELECT u.id, u.username, u.role, u.is_active, s.expires_at
               FROM auth_sessions s JOIN users u ON u.id = s.user_id
               WHERE s.token_hash = ?""",
            (session_hash,),
        ).fetchone()
        if row is None:
            return None
        if (row["expires_at"] is not None and row["expires_at"] <= now) or not row["is_active"]:
            connection.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (session_hash,))
            return None
        handler.session_token_to_refresh = session
        return dict(row)


def session_cookie(handler: BaseHTTPRequestHandler, token: str) -> str:
    cookie = (
        f"lottery_session={token}; HttpOnly; SameSite=Strict; Path=/; "
        f"Max-Age={AUTH_SESSION_COOKIE_MAX_AGE}"
    )
    if request_is_secure(handler):
        cookie += "; Secure"
    return cookie


def issue_session(handler: BaseHTTPRequestHandler, user_id: int) -> None:
    token = secrets.token_urlsafe(32)
    session_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with connect_db() as connection:
        connection.execute(
            "DELETE FROM auth_sessions WHERE expires_at IS NOT NULL AND expires_at <= ?",
            (time.time(),),
        )
        connection.execute(
            "INSERT INTO auth_sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
            (session_hash, user_id, None),
        )
    handler.send_header("Set-Cookie", session_cookie(handler, token))


def revoke_user_sessions(connection: sqlite3.Connection, user_id: int) -> None:
    connection.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user_id,))


def clear_session(handler: BaseHTTPRequestHandler) -> None:
    token = request_session(handler)
    if token:
        session_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with connect_db() as connection:
            connection.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (session_hash,))
    secure = request_is_secure(handler)
    cookie = "lottery_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
    if secure:
        cookie += "; Secure"
    handler.send_header("Set-Cookie", cookie)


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
                    "win": legacy_rate if rate_type == legacy_rate_type and legacy_rate else "1",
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
                rate_type: {"co": "1", "win": legacy_rate or "1"}
                for rate_type in RATE_TYPES
            }
        elif any(isinstance(value, dict) for value in raw_customer_rates.values()):
            rates = {}
            for rate_type in RATE_TYPES:
                pair = raw_customer_rates.get(rate_type, {})
                pair = pair if isinstance(pair, dict) else {}
                rates[rate_type] = {
                    "co": sanitize_rate(pair.get("co", "")) or "1",
                    "win": sanitize_rate(pair.get("win", "")) or "1",
                }
        else:
            rates = {
                rate_type: {
                    "co": "1",
                    "win": convert_legacy_payout(raw_customer_rates.get(rate_type, "")) or "1",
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
            elif bet_type == "da":
                parts = raw_number.split(".")
                if not 2 <= len(parts) <= 5 or any(not re.fullmatch(r"\d{2}", part) for part in parts):
                    raise ValueError("Cược đá cần từ 2 đến 5 số có hai chữ số, ngăn cách bằng dấu chấm.")
                if len(set(parts)) != len(parts):
                    raise ValueError("Các số trong tổ hợp đá không được lặp.")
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

    raw_rate_profiles = payload.get("rateProfiles", {})
    if not isinstance(raw_rate_profiles, dict):
        raise ValueError("Danh sách hệ số đã lưu không hợp lệ.")
    rate_profiles: dict[str, dict[str, dict[str, str]]] = {}
    for profile_name, raw_profile in raw_rate_profiles.items():
        profile_key = customer_rate_profile_key(str(profile_name)[:100])
        if not profile_key:
            continue
        if not isinstance(raw_profile, dict):
            raise ValueError("Hệ số đã lưu cho khách hàng không hợp lệ.")
        rate_profiles[profile_key] = {}
        for rate_type in RATE_TYPES:
            pair = raw_profile.get(rate_type, {})
            pair = pair if isinstance(pair, dict) else {}
            rate_profiles[profile_key][rate_type] = {
                "co": sanitize_rate(pair.get("co", "")) or "1",
                "win": sanitize_rate(pair.get("win", "")) or "1",
            }
    for customer in customers:
        profile_key = customer_rate_profile_key(customer["name"])
        if profile_key:
            rate_profiles.setdefault(profile_key, customer["rates"])

    return {
        "version": STATE_VERSION,
        "customers": customers,
        "rateProfiles": rate_profiles,
        "onlySpecial": bool(payload.get("onlySpecial", False)),
        "dark": bool(payload.get("dark", False)),
    }


def normalize_board_alias(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value).casefold().replace("đ", "d")
    return "".join(
        character for character in decomposed
        if not unicodedata.combining(character) and character.isalnum()
    )


def board_abbreviation(province: str) -> str:
    decomposed = unicodedata.normalize("NFKD", province).casefold().replace("đ", "d")
    words = re.findall(
        r"[a-z0-9]+",
        "".join(character for character in decomposed if not unicodedata.combining(character)),
    )
    return "".join(word[0] for word in words)


def resolve_board_prefix(prefix: str, available_boards: list[dict[str, str]]) -> str | None:
    value = prefix.strip(" \t\r\n,;|+:-")
    normalized = normalize_board_alias(value)
    exact_matches = []
    for board in available_boards:
        province = board["id"].split("|", 1)[-1]
        if normalized in {
            normalize_board_alias(board["label"]),
            normalize_board_alias(province),
        }:
            exact_matches.append(board["id"])
    if len(exact_matches) == 1:
        return exact_matches[0]
    if exact_matches:
        return None

    abbreviation_matches = [
        board["id"]
        for board in available_boards
        if normalized == board_abbreviation(board["id"].split("|", 1)[-1])
    ]
    return abbreviation_matches[0] if len(abbreviation_matches) == 1 else None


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
        (?:
            (?P<bao>(?P<bao_number>\d{2,3})\s*(?P<bao_kind>b|xc)\s*(?P<bao_amount>\d+)n)
            |(?P<headtail>(?P<headtail_number>\d{2})\s*
                (?P<headtail_kind>dd|đầu\s*đuôi|dau\s*duoi)\s*
                (?P<headtail_amount>\d+)n)
            |(?P<edge>(?P<edge_kind>đầu|dau|head|đuôi|duoi|tail|d|t)\s*
                (?P<edge_number>\d)\s*b?\s*(?P<edge_amount>\d+)n)
            |(?P<combo>(?P<combo_numbers>\d{2}(?:\.\d{2}){1,4})\s*
                (?P<combo_kind>dt|đá\s*thẳng|da\s*thang|đá|da|dx)\s*
                (?P<combo_amount>\d+)n)
        )
        \s*(?P<stake_multiplier>[234][dđ])?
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
                raise ValueError(
                    f"Không nhận diện được tên/viết tắt đài “{separator.strip()}”. "
                    "Hãy ghi đầy đủ tên đài nếu viết tắt bị trùng."
                )
            current_board = resolved_board
            bet_board = resolved_board

        if match.group("bao"):
            number = match.group("bao_number")
            bet_type = "bao2" if len(number) == 2 else "3"
            amount_text = match.group("bao_amount")
            if match.group("bao_kind").lower() == "xc":
                if len(number) != 3:
                    raise ValueError("Cú pháp xc dùng cho Xỉu chủ 3 số.")
                bet_type = "xiu3"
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
            if combo_kind in {"đá", "da"}:
                if not 2 <= len(numbers) <= 5:
                    raise ValueError("Cược đá cần chọn từ hai đến năm số.")
                bet_type = "da"
            elif combo_kind in {"dt", "đáthẳng", "dathang"}:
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
        multiplier = int(match.group("stake_multiplier")[0]) if match.group("stake_multiplier") else 1
        stake = amount * multiplier * 1000
        if stake > 999_999_999_999_999:
            raise ValueError("Tiền cược sau khi nhân vượt quá giới hạn.")
        bets.append({
            "type": bet_type,
            "board": bet_board,
            "number": number,
            "stake": str(stake),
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

    def refresh_session_cookie(self) -> None:
        token = getattr(self, "session_token_to_refresh", None)
        if token:
            self.send_header("Set-Cookie", session_cookie(self, token))

    def send_json(self, status: int, data: dict[str, object]) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.refresh_session_cookie()
        self.end_headers()
        self.wfile.write(body)

    def send_json_with_session(
        self,
        status: int,
        data: dict[str, object],
        user_id: int | None = None,
        clear: bool = False,
    ) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if clear:
            clear_session(self)
        else:
            if user_id is None:
                raise ValueError("Thiếu tài khoản cho phiên đăng nhập.")
            issue_session(self, user_id)
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> object:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 1_000_000:
            raise ValueError("Kích thước dữ liệu yêu cầu không hợp lệ.")
        return json.loads(self.rfile.read(length))

    def do_GET(self) -> None:
        path, _, query = self.path.partition("?")
        if path == "/api/auth/status":
            configured = get_user_count() > 0
            loopback = request_is_loopback(self)
            user = request_user(self)
            self.send_json(200, {
                "configured": configured,
                "setupRequired": not configured,
                "requiresLogin": configured and user is None,
                "remote": not loopback,
                "user": public_user(user) if user else None,
            })
            return
        user = request_user(self)
        if path.startswith("/api/") and path != "/api/health" and user is None:
            self.send_json(401, {"error": "Phiên đăng nhập hết hạn hoặc chưa đăng nhập."})
            return
        if path == "/api/users":
            if not user or user["role"] != "admin":
                self.send_json(403, {"error": "Chỉ Admin mới được quản lý tài khoản."})
                return
            with connect_db() as connection:
                users = connection.execute(
                    "SELECT id, username, role, is_active, created_at FROM users ORDER BY id"
                ).fetchall()
            self.send_json(200, {"users": [
                {
                    "id": row["id"],
                    "username": row["username"],
                    "role": row["role"],
                    "isActive": bool(row["is_active"]),
                    "createdAt": row["created_at"],
                }
                for row in users
            ]})
            return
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
        content_type = (
            "application/manifest+json"
            if target.suffix == ".webmanifest"
            else mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        )
        self.send_response(200)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_POST(self) -> None:
        if self.path == "/api/auth/setup":
            if not request_is_loopback(self):
                self.send_json(403, {"error": "Hãy tạo mật khẩu lần đầu trên máy tính đang chạy ứng dụng."})
                return
            try:
                payload = self.read_json()
                if not isinstance(payload, dict):
                    raise ValueError("Dữ liệu thiết lập không hợp lệ.")
                password = payload.get("password")
                if not isinstance(password, str) or not 11 <= len(password) <= 256:
                    raise ValueError("Mật khẩu cần dài từ 11 đến 256 ký tự.")
                with connect_db() as connection:
                    if connection.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
                        self.send_json(409, {"error": "Tài khoản Admin đã được thiết lập."})
                        return
                    cursor = connection.execute(
                        "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
                        ("admin", hash_password(password), "admin", datetime.now().astimezone().isoformat(timespec="seconds")),
                    )
                    admin_id = int(cursor.lastrowid)
                self.send_json_with_session(
                    200,
                    {"ok": True, "user": {"id": admin_id, "username": "admin", "role": "admin", "isActive": True}},
                    user_id=admin_id,
                )
            except (ValueError, json.JSONDecodeError) as error:
                self.send_json(400, {"error": str(error)})
            return

        if self.path == "/api/auth/login":
            try:
                payload = self.read_json()
                if (
                    not isinstance(payload, dict)
                    or not isinstance(payload.get("username"), str)
                    or not re.fullmatch(r"[A-Za-z0-9._-]{3,32}", payload["username"])
                    or not isinstance(payload.get("password"), str)
                    or len(payload["password"]) > 256
                ):
                    raise ValueError("Hãy nhập tên đăng nhập và mật khẩu hợp lệ.")
                address = self.client_address[0]
                now = time.time()
                with AUTH_LOCK:
                    attempts = [stamp for stamp in AUTH_LOGIN_ATTEMPTS.get(address, []) if now - stamp < 900]
                    AUTH_LOGIN_ATTEMPTS[address] = attempts
                    if len(attempts) >= 5:
                        self.send_json(429, {"error": "Quá nhiều lần thử. Hãy đợi 15 phút rồi thử lại."})
                        return
                    AUTH_LOGIN_ATTEMPTS[address].append(now)
                account = get_user_by_username(payload["username"])
                if (
                    account is None
                    or not account["is_active"]
                    or not verify_password(payload["password"], str(account["password_hash"]))
                ):
                    self.send_json(401, {"error": "Tên đăng nhập hoặc mật khẩu không đúng."})
                    return
                with AUTH_LOCK:
                    AUTH_LOGIN_ATTEMPTS.pop(address, None)
                self.send_json_with_session(
                    200,
                    {"ok": True, "user": public_user(account)},
                    user_id=int(account["id"]),
                )
            except (ValueError, json.JSONDecodeError) as error:
                self.send_json(400, {"error": str(error)})
            return

        if self.path == "/api/auth/logout":
            if request_user(self) is None:
                self.send_json(401, {"error": "Bạn chưa đăng nhập."})
                return
            self.send_json_with_session(200, {"ok": True}, clear=True)
            return

        user = request_user(self)
        if self.path.startswith("/api/") and user is None:
            self.send_json(401, {"error": "Phiên đăng nhập hết hạn hoặc chưa đăng nhập."})
            return

        if self.path == "/api/users":
            if not user or user["role"] != "admin":
                self.send_json(403, {"error": "Chỉ Admin mới được quản lý tài khoản."})
                return
            try:
                payload = self.read_json()
                if not isinstance(payload, dict):
                    raise ValueError("Dữ liệu tài khoản không hợp lệ.")
                username = str(payload.get("username", "")).strip()
                password = payload.get("password")
                if not re.fullmatch(r"[A-Za-z0-9._-]{3,32}", username):
                    raise ValueError("Tên đăng nhập cần dài 3–32 ký tự, chỉ gồm chữ, số, dấu chấm, gạch dưới hoặc gạch ngang.")
                if not isinstance(password, str) or not 11 <= len(password) <= 256:
                    raise ValueError("Mật khẩu cần dài từ 11 đến 256 ký tự.")
                with connect_db() as connection:
                    cursor = connection.execute(
                        "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, 'staff', ?)",
                        (username, hash_password(password), datetime.now().astimezone().isoformat(timespec="seconds")),
                    )
                self.send_json(201, {
                    "ok": True,
                    "user": {"id": cursor.lastrowid, "username": username, "role": "staff", "isActive": True},
                })
            except sqlite3.IntegrityError:
                self.send_json(409, {"error": "Tên đăng nhập đã tồn tại."})
            except (ValueError, json.JSONDecodeError) as error:
                self.send_json(400, {"error": str(error)})
            return

        if self.path.startswith("/api/users/"):
            if not user or user["role"] != "admin":
                self.send_json(403, {"error": "Chỉ Admin mới được quản lý tài khoản."})
                return
            try:
                user_id = int(self.path.removeprefix("/api/users/"))
                payload = self.read_json()
                if not isinstance(payload, dict):
                    raise ValueError("Dữ liệu cập nhật tài khoản không hợp lệ.")
                action = payload.get("action")
                with connect_db() as connection:
                    target = connection.execute(
                        "SELECT id, role FROM users WHERE id = ?", (user_id,)
                    ).fetchone()
                    if target is None:
                        self.send_json(404, {"error": "Không tìm thấy tài khoản."})
                        return
                    if target["role"] == "admin":
                        raise ValueError("Không thể sửa hoặc khóa tài khoản Admin.")
                    if action == "set-active" and isinstance(payload.get("active"), bool):
                        connection.execute(
                            "UPDATE users SET is_active = ? WHERE id = ?",
                            (int(payload["active"]), user_id),
                        )
                        if not payload["active"]:
                            revoke_user_sessions(connection, user_id)
                    elif action == "reset-password":
                        password = payload.get("password")
                        if not isinstance(password, str) or not 11 <= len(password) <= 256:
                            raise ValueError("Mật khẩu cần dài từ 11 đến 256 ký tự.")
                        connection.execute(
                            "UPDATE users SET password_hash = ? WHERE id = ?",
                            (hash_password(password), user_id),
                        )
                        revoke_user_sessions(connection, user_id)
                    else:
                        raise ValueError("Yêu cầu quản lý tài khoản không hợp lệ.")
                self.send_json(200, {"ok": True})
            except ValueError as error:
                self.send_json(400, {"error": str(error)})
            return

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
    initialize_admin_from_environment()
    threading.Thread(target=background_sync, daemon=True, name="result-sync-startup").start()
    threading.Thread(target=scheduled_sync, daemon=True, name="result-sync-scheduler").start()
    host = os.environ.get("LOTTERY_HOST")
    if not host:
        host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
    port = int(os.environ.get("PORT", os.environ.get("LOTTERY_PORT", "4173")))
    server = ThreadingHTTPServer((host, port), RequestHandler)
    print(f"Sổ tính xổ số chạy tại http://{host}:{port}", flush=True)
    print(f"Database SQLite: {DATABASE}", flush=True)
    certificate = os.environ.get("LOTTERY_TLS_CERT")
    private_key = os.environ.get("LOTTERY_TLS_KEY")
    if bool(certificate) != bool(private_key):
        raise RuntimeError("Cần cấu hình đồng thời LOTTERY_TLS_CERT và LOTTERY_TLS_KEY.")
    if certificate and private_key:
        if get_user_count() == 0:
            raise RuntimeError("Hãy tạo tài khoản Admin trên máy tính trước khi bật truy cập qua HTTPS LAN.")
        lan_port = int(os.environ.get("LOTTERY_LAN_PORT", "4174"))
        lan_server = ThreadingHTTPServer(("0.0.0.0", lan_port), RequestHandler)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(certificate, private_key)
        lan_server.socket = tls.wrap_socket(lan_server.socket, server_side=True)
        threading.Thread(
            target=lan_server.serve_forever,
            daemon=True,
            name="lan-https-server",
        ).start()
        print(f"Truy cập LAN qua HTTPS tại cổng {lan_port} (dùng chứng chỉ tin cậy trên điện thoại).", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
