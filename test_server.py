import http.cookiejar
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener
from unittest.mock import patch

import server


def results_table(table_id, province, date, rows):
    if table_id == "MB0":
        head = (
            '<tr><th>Giải</th><th>Kết quả</th></tr>'
            f'<tr><th colspan="2"><i data-url="ha-noi/{date}"></i></th></tr>'
        )
        body = "".join(f"<tr><td>{prize}</td><td>{value}</td></tr>" for prize, value in rows)
    else:
        head = (
            f'<tr><th>Ngày</th><th>{province}'
            f'<i data-url="sample/{date}"></i></th></tr>'
        )
        body = "".join(f"<tr><td>{prize}</td><td>{value}</td></tr>" for prize, value in rows)
    return f'<table id="{table_id}">{head}{body}</table>'


class ResultParsingTests(unittest.TestCase):
    def test_parse_result_page_preserves_zeroes_and_all_regions(self):
        north = [("ĐB", "01234")] + [(f"G{i}", f"0000{i}") for i in range(1, 8)]
        provincial = [
            ("G.8", "01"),
            ("G.7", "002"),
            ("G.6", "0003"),
            ("G.5", "0004"),
            ("G.4", "00005"),
            ("G.3", "00006"),
            ("G.2", "00007"),
            ("G.1", "00008"),
            ("ĐB", "000009"),
        ]
        date = "07-12-2026"
        html = "".join(
            [
                results_table("MB0", "Hà Nội", date, north),
                results_table("MN0", "Hồ Chí Minh", date, provincial),
                results_table("MT0", "Phú Yên", date, provincial),
            ]
        )

        parsed = server.parse_result_page(html, "2026-12-08T10:00:00+07:00")

        self.assertEqual(len(parsed), 3)
        self.assertEqual(parsed[0]["date"], "2026-12-07")
        self.assertEqual(parsed[0]["numbers"][0], {"prize": "DB", "number": "01234"})
        self.assertEqual(parsed[1]["numbers"][-1], {"prize": "DB", "number": "000009"})
        self.assertEqual({draw["region"] for draw in parsed}, {"north", "central", "south"})

    def test_reject_incomplete_result_before_persisting(self):
        incomplete = results_table("MB0", "Hà Nội", "07-12-2026", [("ĐB", "01234")])

        with self.assertRaisesRegex(ValueError, "thiếu giải"):
            server.parse_result_page(incomplete, "2026-12-08T10:00:00+07:00")

    def test_parse_customer_message_into_bao_and_xien_bets(self):
        bets = server.parse_bet_message(
            "23b10n, 245b10n, 254b10n, 254xc10n, 10.01.11dx3n, 10.01.11.12dx4n"
        )

        self.assertEqual(
            bets,
            [
                {"type": "bao2", "board": "all", "number": "23", "stake": "10000"},
                {"type": "3", "board": "all", "number": "245", "stake": "10000"},
                {"type": "3", "board": "all", "number": "254", "stake": "10000"},
                {"type": "xiu3", "board": "all", "number": "254", "stake": "10000"},
                {"type": "xien3", "board": "all", "number": "10.01.11", "stake": "3000"},
                {"type": "xien4", "board": "all", "number": "10.01.11.12", "stake": "4000"},
            ],
        )

    def test_parse_two_to_five_number_da_bets_and_stakes(self):
        bets = server.parse_bet_message(
            "00.01da1n, 02.03.04 đá 1n, 11.22.33.44da1n2d, 11.22.33.44.55da1n"
        )

        self.assertEqual(
            [(bet["type"], bet["number"], bet["stake"]) for bet in bets],
            [
                ("da", "00.01", "1000"),
                ("da", "02.03.04", "1000"),
                ("da", "11.22.33.44", "2000"),
                ("da", "11.22.33.44.55", "1000"),
            ],
        )

    def test_xiu_chu_message_tracks_each_named_station(self):
        boards = [
            {"id": "south|Hồ Chí Minh", "label": "Miền Nam · Hồ Chí Minh"},
            {"id": "south|Cần Thơ", "label": "Miền Nam · Cần Thơ"},
        ]
        bets = server.parse_bet_message(
            "Hồ Chí Minh:245xc10n, Cần Thơ:245xc10n",
            boards,
        )

        self.assertEqual(
            [(bet["type"], bet["board"], bet["stake"]) for bet in bets],
            [
                ("xiu3", "south|Hồ Chí Minh", "10000"),
                ("xiu3", "south|Cần Thơ", "10000"),
            ],
        )

    def test_station_initials_resolve_abbreviations_for_any_region(self):
        boards = [
            {"id": "south|Vũng Tàu", "label": "Miền Nam · Vũng Tàu"},
            {"id": "south|Hồ Chí Minh", "label": "Miền Nam · Hồ Chí Minh"},
            {"id": "central|Thừa Thiên Huế", "label": "Miền Trung · Thừa Thiên Huế"},
            {"id": "south|Bến Tre", "label": "Miền Nam · Bến Tre"},
        ]

        bets = server.parse_bet_message(
            "vt:23b10n, hcm:245b10n, tth:256b10n, bt 61b30n",
            boards,
        )

        self.assertEqual(
            [bet["board"] for bet in bets],
            [
                "south|Vũng Tàu",
                "south|Hồ Chí Minh",
                "central|Thừa Thiên Huế",
                "south|Bến Tre",
            ],
        )

    def test_ambiguous_station_abbreviation_requires_full_name(self):
        boards = [
            {"id": "central|Bình Định", "label": "Miền Trung · Bình Định"},
            {"id": "south|Bình Dương", "label": "Miền Nam · Bình Dương"},
        ]

        with self.assertRaisesRegex(ValueError, "viết tắt đài"):
            server.parse_bet_message("bd:23b10n", boards)

    def test_parse_double_triple_and_quadruple_stake_suffixes(self):
        bets = server.parse_bet_message("23b10n2đ, 245b10n 3d, 254xc10n4d, 256b10n4đ")

        self.assertEqual(
            [bet["stake"] for bet in bets],
            ["20000", "30000", "40000", "40000"],
        )

    def test_parse_head_tail_and_named_board_straight_bets(self):
        boards = [{"id": "north|Hà Nội", "label": "Miền Bắc · Hà Nội"}]

        bets = server.parse_bet_message(
            "dau3b10n, duoi7b5n, 30dd10n, Hà Nội:10.11dt3n",
            boards,
        )

        self.assertEqual(
            bets,
            [
                {"type": "head", "board": "all", "number": "3", "stake": "10000"},
                {"type": "tail", "board": "all", "number": "7", "stake": "5000"},
                {"type": "headtail", "board": "all", "number": "30", "stake": "10000"},
                {"type": "straight", "board": "north|Hà Nội", "number": "10.11", "stake": "3000"},
            ],
        )

    def test_straight_bet_requires_named_board(self):
        with self.assertRaisesRegex(ValueError, "cần ghi tên đài"):
            server.parse_bet_message("10.11dt10n")

    def test_xc_alias_requires_three_digit_xiu_chu(self):
        with self.assertRaisesRegex(ValueError, "xc dùng cho Xỉu chủ 3 số"):
            server.parse_bet_message("23xc10n")

    def test_reject_unrecognized_message_text(self):
        with self.assertRaisesRegex(ValueError, "Không nhận diện"):
            server.parse_bet_message("tin nhắn không theo cú pháp")


class AuthenticationTests(unittest.TestCase):
    def test_password_hash_verifies_without_storing_plaintext(self):
        password = "correct horse battery staple"
        encoded = server.hash_password(password)

        self.assertNotIn(password, encoded)
        self.assertTrue(server.verify_password(password, encoded))
        self.assertFalse(server.verify_password("incorrect password", encoded))

    def test_https_forwarded_by_render_is_detected_as_secure(self):
        handler = SimpleNamespace(
            connection=object(),
            headers={"X-Forwarded-Proto": "https"},
        )

        self.assertTrue(server.request_is_secure(handler))

    def test_admin_can_create_staff_but_staff_cannot_manage_users(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            data_dir = Path(temp_dir)
            with patch.object(server, "DATA_DIR", data_dir), patch.object(
                server, "DATABASE", data_dir / "auth.sqlite3"
            ):
                server.initialize_db()
                http_server = server.ThreadingHTTPServer(("127.0.0.1", 0), server.RequestHandler)
                thread = threading.Thread(target=http_server.serve_forever)
                thread.start()
                base_url = f"http://127.0.0.1:{http_server.server_port}"
                admin = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
                staff = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))

                def post(opener, path, payload):
                    request = Request(
                        f"{base_url}{path}",
                        data=json.dumps(payload).encode(),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    return json.loads(opener.open(request, timeout=5).read())

                try:
                    post(admin, "/api/auth/setup", {"password": "admin-password-123"})
                    created = post(admin, "/api/users", {
                        "username": "staff01",
                        "password": "staff-password-123",
                    })
                    staff_id = created["user"]["id"]
                    login = post(staff, "/api/auth/login", {
                        "username": "staff01",
                        "password": "staff-password-123",
                    })
                    self.assertEqual(login["user"]["role"], "staff")
                    with self.assertRaises(HTTPError) as response:
                        staff.open(f"{base_url}/api/users", timeout=5)
                    self.assertEqual(response.exception.code, 403)
                    state_response = staff.open(f"{base_url}/api/state", timeout=5)
                    self.assertEqual(state_response.status, 200)
                    self.assertIn(
                        f"Max-Age={server.AUTH_SESSION_COOKIE_MAX_AGE}",
                        state_response.headers.get("Set-Cookie", ""),
                    )
                    state_response.read()
                    with server.connect_db() as connection:
                        session = connection.execute(
                            "SELECT expires_at FROM auth_sessions WHERE user_id = ?",
                            (staff_id,),
                        ).fetchone()
                    self.assertIsNone(session["expires_at"])

                    http_server.shutdown()
                    http_server.server_close()
                    thread.join(timeout=5)
                    http_server = server.ThreadingHTTPServer(
                        ("127.0.0.1", 0), server.RequestHandler
                    )
                    thread = threading.Thread(target=http_server.serve_forever)
                    thread.start()
                    base_url = f"http://127.0.0.1:{http_server.server_port}"
                    state_response = staff.open(f"{base_url}/api/state", timeout=5)
                    self.assertEqual(state_response.status, 200)
                    state_response.read()

                    post(admin, f"/api/users/{staff_id}", {
                        "action": "set-active",
                        "active": False,
                    })
                    with self.assertRaises(HTTPError) as response:
                        staff.open(f"{base_url}/api/state", timeout=5)
                    self.assertEqual(response.exception.code, 401)
                    post(admin, f"/api/users/{staff_id}", {
                        "action": "set-active",
                        "active": True,
                    })
                    with self.assertRaises(HTTPError) as response:
                        staff.open(f"{base_url}/api/state", timeout=5)
                    self.assertEqual(response.exception.code, 401)
                finally:
                    http_server.shutdown()
                    http_server.server_close()
                    thread.join(timeout=5)

    def test_initial_admin_bootstrap_is_one_time(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            data_dir = Path(temp_dir)
            with patch.object(server, "DATA_DIR", data_dir), patch.object(
                server, "DATABASE", data_dir / "auth.sqlite3"
            ):
                server.initialize_db()
                with patch.dict("os.environ", {
                    "LOTTERY_INITIAL_ADMIN_PASSWORD": "initial-admin-password"
                }):
                    server.initialize_admin_from_environment()
                with patch.dict("os.environ", {
                    "LOTTERY_INITIAL_ADMIN_PASSWORD": "replacement-admin-password"
                }):
                    server.initialize_admin_from_environment()

                admin = server.get_user_by_username("admin")
                self.assertIsNotNone(admin)
                self.assertEqual(admin["role"], "admin")
                self.assertTrue(server.verify_password(
                    "initial-admin-password", str(admin["password_hash"])
                ))
                self.assertFalse(server.verify_password(
                    "replacement-admin-password", str(admin["password_hash"])
                ))

    def test_initial_admin_bootstrap_accepts_eleven_character_password(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            data_dir = Path(temp_dir)
            with patch.object(server, "DATA_DIR", data_dir), patch.object(
                server, "DATABASE", data_dir / "auth.sqlite3"
            ):
                server.initialize_db()
                with patch.dict("os.environ", {
                    "LOTTERY_INITIAL_ADMIN_PASSWORD": "Abcdef123!@"
                }):
                    server.initialize_admin_from_environment()

                admin = server.get_user_by_username("admin")
                self.assertIsNotNone(admin)
                self.assertTrue(server.verify_password(
                    "Abcdef123!@", str(admin["password_hash"])
                ))

    def test_existing_expiring_sessions_migrate_to_indefinite(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            data_dir = Path(temp_dir)
            with patch.object(server, "DATA_DIR", data_dir), patch.object(
                server, "DATABASE", data_dir / "auth.sqlite3"
            ):
                with server.connect_db() as connection:
                    connection.executescript(
                        """
                        CREATE TABLE users (
                            id INTEGER PRIMARY KEY,
                            username TEXT NOT NULL UNIQUE,
                            password_hash TEXT NOT NULL,
                            role TEXT NOT NULL CHECK (role IN ('admin', 'staff')),
                            is_active INTEGER NOT NULL DEFAULT 1,
                            created_at TEXT NOT NULL
                        );
                        CREATE TABLE auth_sessions (
                            token_hash TEXT PRIMARY KEY,
                            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                            expires_at REAL NOT NULL
                        );
                        CREATE INDEX idx_auth_sessions_expiry ON auth_sessions (expires_at);
                        INSERT INTO users (id, username, password_hash, role, created_at)
                            VALUES (1, 'admin', 'placeholder', 'admin', '2026-01-01');
                        """
                    )
                    connection.executemany(
                        "INSERT INTO auth_sessions (token_hash, user_id, expires_at) VALUES (?, 1, ?)",
                        [
                            ("valid-session", time.time() + 3600),
                            ("expired-session", time.time() - 1),
                        ],
                    )

                server.initialize_db()

                with server.connect_db() as connection:
                    migrated = connection.execute(
                        "SELECT token_hash, expires_at FROM auth_sessions"
                    ).fetchall()
                    expires_column = next(
                        row for row in connection.execute("PRAGMA table_info(auth_sessions)")
                        if row["name"] == "expires_at"
                    )
                self.assertEqual(len(migrated), 1)
                self.assertEqual(migrated[0]["token_hash"], "valid-session")
                self.assertIsNone(migrated[0]["expires_at"])
                self.assertEqual(expires_column["notnull"], 0)


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.previous_database = server.DATABASE
        self.previous_data_dir = server.DATA_DIR
        server.DATA_DIR = Path(self.temp_dir.name)
        server.DATABASE = server.DATA_DIR / "test.sqlite3"
        server.initialize_db()

    def tearDown(self):
        server.DATABASE = self.previous_database
        server.DATA_DIR = self.previous_data_dir
        self.temp_dir.cleanup()

    def test_results_persist_and_replace_without_duplicates(self):
        draw = {
            "date": "2026-12-07",
            "region": "north",
            "regionLabel": "Miền Bắc",
            "province": "Hà Nội",
            "sourceUrl": server.SOURCE_URL,
            "fetchedAt": "2026-12-08T10:00:00+07:00",
            "numbers": [{"prize": "DB", "number": "12345"}],
        }
        server.persist_results([draw])
        draw["numbers"] = [{"prize": "DB", "number": "54321"}]
        server.persist_results([draw])

        response = server.get_results(None)

        self.assertEqual(response["availableDates"], ["2026-12-07"])
        self.assertEqual(len(response["draws"]), 1)
        self.assertEqual(response["draws"][0]["numbers"], [{"prize": "DB", "number": "54321"}])

    def test_validate_state_preserves_da_combinations(self):
        state = server.validate_state({
            "customers": [{
                "name": "Khách A",
                "bets": [{
                    "type": "da",
                    "number": "11.22.33.44.55",
                    "stake": "1000",
                }],
            }],
        })

        self.assertEqual(state["customers"][0]["bets"][0]["type"], "da")
        self.assertEqual(state["customers"][0]["bets"][0]["number"], "11.22.33.44.55")

    def test_customer_rate_profiles_survive_removing_the_customer_card(self):
        migrated = server.validate_state({
            "customers": [{
                "name": "Khách A",
                "rates": {"bao2": {"co": "1", "win": "70"}},
                "bets": [],
            }],
        })
        self.assertEqual(
            migrated["rateProfiles"]["khách a"]["bao2"],
            {"co": "1", "win": "70"},
        )

        state = server.validate_state({
            "rateProfiles": {
                "  KHÁCH   A ": {
                    "bao2": {"co": "0.5", "win": "75"},
                },
            },
            "customers": [],
        })

        self.assertEqual(
            state["rateProfiles"]["khách a"]["bao2"],
            {"co": "0.5", "win": "75"},
        )
        reloaded = server.validate_state({
            "rateProfiles": state["rateProfiles"],
            "customers": [],
        })
        self.assertEqual(reloaded["rateProfiles"], state["rateProfiles"])

    def test_new_customer_rates_default_to_one(self):
        state = server.validate_state({
            "customers": [{"name": "Khách mới", "bets": []}],
        })

        self.assertEqual(
            state["customers"][0]["rates"]["bao2"],
            {"co": "1", "win": "1"},
        )
        self.assertEqual(
            state["rateProfiles"]["khách mới"]["headtail"],
            {"co": "1", "win": "1"},
        )

    def test_validate_state_migrates_existing_single_customer_data(self):
        state = server.validate_state({
            "bets": [{"type": "2", "number": "23", "stake": "10.000"}],
            "rates": {"2": 70, "3": 400, "4": 800},
            "onlySpecial": True,
            "dark": False,
        })

        self.assertEqual(len(state["customers"]), 1)
        self.assertEqual(state["customers"][0]["rates"]["2"], {"co": "1", "win": "70"})
        self.assertEqual(state["customers"][0]["rates"]["3"], {"co": "1", "win": "1"})
        self.assertNotIn("multiplier", state["customers"][0]["bets"][0])
        self.assertTrue(state["onlySpecial"])

    def test_validate_state_migrates_customer_specific_multiplier(self):
        state = server.validate_state({
            "customers": [{
                "name": "Khách A",
                "bets": [{
                    "type": "2",
                    "board": "north|Hà Nội",
                    "number": "23",
                    "stake": "10.000",
                    "multiplier": "70",
                }],
            }],
            "onlySpecial": True,
        })

        customer = state["customers"][0]
        self.assertEqual(customer["name"], "Khách A")
        self.assertEqual(customer["rates"]["2"], {"co": "1", "win": "70"})
        self.assertNotIn("multiplier", customer["bets"][0])
        self.assertEqual(customer["bets"][0]["type"], "2")
        self.assertEqual(customer["bets"][0]["board"], "north|Hà Nội")
        self.assertEqual(customer["bets"][0]["stake"], "10000")

    def test_validate_state_preserves_entry_date_and_migrates_legacy_bets_to_today(self):
        state = server.validate_state({
            "customers": [{
                "name": "Khách A",
                "multiplier": "70",
                "bets": [
                    {"type": "bao2", "number": "23", "stake": "10000", "enteredDate": "2026-12-07"},
                    {"type": "bao2", "number": "45", "stake": "5000"},
                ],
            }],
        })

        self.assertEqual(state["customers"][0]["bets"][0]["enteredDate"], "2026-12-07")
        self.assertEqual(state["customers"][0]["bets"][1]["enteredDate"], server.local_today())

    def test_validate_state_keeps_per_type_customer_payout_rates_and_combinations(self):
        state = server.validate_state({
            "customers": [{
                "name": "Khách A",
                "rates": {"bao2": "70000", "xien3": "150000"},
                "bets": [{
                    "type": "xien3",
                    "board": "all",
                    "number": "10.01.11",
                    "stake": "3000",
                    "enteredDate": "2026-12-08",
                }],
            }],
        })

        customer = state["customers"][0]
        self.assertEqual(customer["rates"]["bao2"], {"co": "1", "win": "70"})
        self.assertEqual(customer["rates"]["xien3"], {"co": "1", "win": "150"})
        self.assertEqual(customer["bets"][0]["number"], "10.01.11")

    def test_validate_state_preserves_xiu_chu_rates_and_bets(self):
        state = server.validate_state({
            "customers": [{
                "name": "Khách A",
                "rates": {"xiu3": {"co": "0.5", "win": "75"}},
                "bets": [{
                    "type": "xiu3",
                    "board": "south|Hồ Chí Minh",
                    "number": "245",
                    "stake": "10000",
                    "enteredDate": "2026-12-08",
                }],
            }],
        })

        customer = state["customers"][0]
        self.assertEqual(customer["rates"]["xiu3"], {"co": "0.5", "win": "75"})
        self.assertEqual(customer["bets"][0]["type"], "xiu3")
        self.assertEqual(customer["bets"][0]["board"], "south|Hồ Chí Minh")

    def test_validate_state_migrates_v4_payout_amounts_to_multiplier_rates(self):
        state = server.validate_state({
            "version": 4,
            "customers": [{
                "name": "Khách A",
                "rates": {"bao2": "75000", "xien3": "125500"},
                "bets": [],
            }],
        })

        rates = state["customers"][0]["rates"]
        self.assertEqual(rates["bao2"], {"co": "1", "win": "75"})
        self.assertEqual(rates["xien3"], {"co": "1", "win": "125.5"})
        self.assertEqual(rates["2"], {"co": "1", "win": "1"})

    def test_validate_state_preserves_and_sanitizes_split_customer_rates(self):
        state = server.validate_state({
            "version": 5,
            "customers": [{
                "name": "Khách A",
                "rates": {
                    "bao2": {"co": "0.5", "win": "75.00"},
                    "xien3": {"co": "1,25", "win": "200"},
                },
                "bets": [],
            }],
        })

        rates = state["customers"][0]["rates"]
        self.assertEqual(rates["bao2"], {"co": "0.5", "win": "75"})
        self.assertEqual(rates["xien3"], {"co": "1.25", "win": "200"})

    def test_validate_state_accepts_headtail_and_preserves_legacy_de2_bets(self):
        state = server.validate_state({
            "version": 5,
            "customers": [{
                "name": "Khách A",
                "rates": {
                    "2": {"co": "1", "win": "80"},
                    "headtail": {"co": "0.5", "win": "75"},
                },
                "bets": [
                    {"type": "2", "number": "23", "stake": "10000"},
                    {"type": "headtail", "number": "130", "stake": "5000"},
                ],
            }],
        })

        customer = state["customers"][0]
        self.assertEqual([bet["type"] for bet in customer["bets"]], ["2", "headtail"])
        self.assertEqual(customer["bets"][1]["number"], "30")
        self.assertEqual(customer["rates"]["headtail"], {"co": "0.5", "win": "75"})


if __name__ == "__main__":
    unittest.main()
