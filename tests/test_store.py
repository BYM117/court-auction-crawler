import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from court_auction_crawler.common import index_problems
from court_auction_crawler.models import AuctionItem
from datetime import datetime, timedelta, timezone

from court_auction_crawler.store import (
    SCHEMA_VERSION,
    AuctionStore,
    build_item_key,
    detail_retry_at,
    infer_court_from_case,
    extract_common_fields,
    is_valid_auction_item,
    merge_detail_json,
    representative_case_no,
    strip_address_label,
)


class CourtInferenceTests(unittest.TestCase):
    """사이트가 법원명을 사건번호에 붙여서 주는 경우가 있다. 이걸 놓치면 item_key가
    'auction:-:...'가 되고, 상세 크롤러가 법원을 못 골라 그 물건은 상세 수집 대상에서
    통째로 빠진다."""

    def test_court_glued_to_case_number_is_recovered(self):
        self.assertEqual(infer_court_from_case("안양지원2025타경101127"), "안양지원")
        self.assertEqual(infer_court_from_case("수원지방법원2024타경8712"), "수원지방법원")

    def test_space_separated_form_still_works(self):
        self.assertEqual(infer_court_from_case("서울중앙지방법원 2025타경100"), "서울중앙지방법원")

    def test_merged_case_uses_the_leading_court(self):
        self.assertEqual(
            infer_court_from_case("안양지원2025타경101127(중복)2025타경2"), "안양지원"
        )

    def test_case_number_without_court_yields_nothing(self):
        self.assertEqual(infer_court_from_case("2025타경1234"), "")
        self.assertEqual(infer_court_from_case(""), "")

    def test_prefix_that_is_not_a_court_is_rejected(self):
        self.assertEqual(infer_court_from_case("경매물건2025타경1234"), "")

    def test_glued_court_produces_a_key_that_includes_the_court(self):
        # 법원이 키에 들어가야 다른 법원의 같은 사건번호와 섞이지 않는다.
        key = build_item_key({"사건번호": "안양지원2025타경101127", "물건번호": "1"})

        self.assertEqual(key, "auction:안양지원:2025타경101127:1")


class ItemKeyTests(unittest.TestCase):
    def test_build_item_key_uses_court_case_and_item_number(self):
        key = build_item_key({"사건번호": "서울중앙지방법원 2025타경1234", "물건번호": "1"})

        self.assertEqual(key, "auction:서울중앙지방법원:2025타경1234:1")

    def test_build_item_key_without_court_uses_placeholder(self):
        key = build_item_key({"사건번호": "2025타경1234", "물건번호": "1"})

        self.assertEqual(key, "auction:-:2025타경1234:1")

    def test_scheduled_and_current_share_the_same_key(self):
        current = build_item_key({"사건번호": "서울중앙지방법원 2024타경22026", "물건번호": "1", "수집구분": "진행"})
        scheduled = build_item_key({"사건번호": "서울중앙지방법원 2024타경22026", "물건번호": "1", "수집구분": "예정"})

        self.assertEqual(current, scheduled)

    def test_merged_case_uses_leading_case_number(self):
        self.assertEqual(
            representative_case_no("서울중앙지방법원 2020타경107804 2022타경106133 2024타경4880"),
            "2020타경107804",
        )
        key = build_item_key(
            {"사건번호": "서울중앙지방법원 2020타경107804 2022타경106133", "물건번호": "1"}
        )
        self.assertEqual(key, "auction:서울중앙지방법원:2020타경107804:1")

    def test_merged_case_without_space_does_not_swallow_next_year(self):
        """사이트가 중복사건을 공백 없이 붙여 줄 때 뒤 사건의 연도를 먹으면 안 된다.

        '2026타경100160' + '2026타경100346' 이 붙어 오는데 숫자를 끝까지 먹으면
        '2026타경1001602026' 이 되고, 이 번호로는 법원에서 사건을 못 찾아 상세
        수집이 영구 실패한다(실측 59건, 그 중 35건이 사진 0장으로 웹에 노출됐다)."""
        self.assertEqual(
            representative_case_no("서울중앙지방법원2026타경1001602026타경100346(중복)"),
            "2026타경100160",
        )
        # 짧은 번호도 경계를 지킨다.
        self.assertEqual(
            representative_case_no("강릉지원2026타경122026타경50309(중복)"),
            "2026타경12",
        )
        # 공백이 있는 기존 형태는 그대로 동작한다.
        self.assertEqual(
            representative_case_no("평택지원 2026타경50300 2026타경51416"),
            "2026타경50300",
        )
        self.assertEqual(
            build_item_key({"사건번호": "평택지원2026타경503002026타경51416(중복)", "물건번호": "1"}),
            "auction:평택지원:2026타경50300:1",
        )

    def test_extract_common_fields_infers_court_from_case_number(self):
        fields = extract_common_fields({"사건번호": "서울중앙지방법원 2023타경114490", "물건번호": "2"})

        self.assertEqual(fields["court"], "서울중앙지방법원")

    def test_is_valid_auction_item_requires_case_and_item_number(self):
        self.assertFalse(is_valid_auction_item({"소재지": "서울"}))
        self.assertTrue(is_valid_auction_item({"사건번호": "서울중앙지방법원 2023타경114490", "물건번호": "2"}))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "auction.sqlite3"
        self.store = AuctionStore(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def _item(self, *, status="유찰 1회", sale_date="2026.09.23"):
        return AuctionItem({
            "사건번호": "서울중앙지방법원 2025타경1234",
            "물건번호": "1",
            "매각기일": sale_date,
            "물건상태": status,
            "소재지": "서울특별시 중구 청계천로 334",
        })

    def _vanish(self, key, *, seen: str, collected: str | None):
        """목록에서 사라진 상태를 만든다. 상세는 사라지기 전에 받아 둔 것으로 둔다."""
        with self.store.connect() as conn:
            conn.execute(
                "UPDATE auction_items SET is_active=0, last_seen_at=?, detail_collected_at=?,"
                " detail_checked_at=?, detail_status='collected' WHERE item_key=?",
                (seen, collected, collected, key),
            )

    def test_Jev_대기는_예전에_받은_적이_있어도_다시_뽑힌다(self):
        key = "auction:서울중앙지방법원:2025타경1234:1"
        self.store.upsert_items([self._item()])
        self.store.update_rights(key, {"v": 99, "jev": {"names": {"fp": "옛것"}}, "jev_pending": True})
        keys = [r["item_key"] for r in self.store.list_rights_targets(version=99, jev_missing=True)]
        self.assertIn(key, keys)
        self.store.update_rights(key, {"v": 99, "jev": {"names": {"fp": "옛것"}}, "jev_pending": False})
        keys = [r["item_key"] for r in self.store.list_rights_targets(version=99, jev_missing=True)]
        self.assertNotIn(key, keys)

    def test_판정이_같으면_버전만_올라도_다시_올리지_않는다(self):
        key = "auction:서울중앙지방법원:2025타경1234:1"
        self.store.upsert_items([self._item()])
        self.store.update_rights(key, {"v": 7, "lien": None})
        with self.store.connect() as conn:
            conn.execute("UPDATE auction_items SET rights_at = '2026-10-01T00:00:00+00:00',"
                         " updated_at = '2026-09-30T00:00:00+00:00', detail_collected_at = NULL WHERE item_key = ?", (key,))
        self.store.update_rights(key, {"v": 8, "lien": None})
        def at():
            with self.store.connect() as conn:
                return conn.execute("SELECT rights_at, updated_at FROM auction_items WHERE item_key = ?", (key,)).fetchone()
        self.assertEqual(at()[0], "2026-10-01T00:00:00+00:00")   # 판정이 같으면 그대로
        self.assertNotIn(key, [r["item_key"] for r in self.store.list_rights_targets(version=8)])
        self.store.update_rights(key, {"v": 9, "lien": None, "spec_flags": []})   # 빈 새 칸도 같은 판정
        self.assertEqual(at()[0], "2026-10-01T00:00:00+00:00")
        self.store.update_rights(key, {"v": 8, "lien": "남음"})
        self.assertGreater(at()[0], "2026-10-01T00:00:00+00:00")  # 바뀌면 지금 시각

    @staticmethod
    def _ago(days: float) -> str:
        from datetime import datetime, timedelta, timezone
        return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")

    def _gone_before_sale(self, *, days_ago: float, checked_days_after: float | None = -20):
        """기일 열흘 전에 사라진 물건(취하 후보). 상세는 사라지기 전(checked_days_after<0)에 받아 둔 것으로 둔다."""
        from datetime import datetime, timedelta, timezone
        seen = datetime.now(timezone.utc) - timedelta(days=days_ago)
        sale = (seen + timedelta(days=10)).strftime("%Y.%m.%d")
        key = "auction:서울중앙지방법원:2025타경1234:1"
        self.store.upsert_items([self._item(sale_date=sale)])
        checked = None if checked_days_after is None else (seen + timedelta(days=checked_days_after)).isoformat(timespec="seconds")
        self._vanish(key, seen=seen.isoformat(timespec="seconds"), collected=checked)
        return key

    def _queued(self, **kw):
        return [row["item_key"] for row in self.store.list_detail_targets(limit=50, **kw)]

    def test_vanished_item_is_looked_at_once_more(self):
        """취하된 물건은 상태 변화 없이 그냥 사라진다. 왜 사라졌는지는 사건 화면의
        종국결과만 안다(G03). 사라지고 3일 뒤 한 번 본다."""
        self.assertIn(self._gone_before_sale(days_ago=5), self._queued())

    def test_not_before_three_days(self):
        self.assertNotIn(self._gone_before_sale(days_ago=1), self._queued())

    def test_it_is_not_looked_at_again_in_the_same_stage(self):
        """한 번 보고 나면 그 단계는 끝이다. 안 그러면 같은 사건을 되풀이한다(9월 하루 151번)."""
        key = self._gone_before_sale(days_ago=5)
        self.store.save_item_detail(key, {"case": {}})
        self.assertNotIn(key, self._queued())

    def test_it_comes_back_at_thirty_and_ninety_days(self):
        self.assertIn(self._gone_before_sale(days_ago=31, checked_days_after=4), self._queued())
        self.assertIn(self._gone_before_sale(days_ago=95, checked_days_after=31), self._queued())
        self.assertNotIn(self._gone_before_sale(days_ago=95, checked_days_after=91), self._queued())

    def test_unavailable_item_also_leaves_the_queue(self):
        """상세조회가 막힌 물건(종결·취하)은 collected_at이 안 올라간다. checked_at 으로 걸어야 큐에서 빠진다."""
        key = self._gone_before_sale(days_ago=5)
        self.store.mark_detail_unavailable(key, "상세조회 버튼 없음")
        self.assertNotIn(key, self._queued())

    def test_long_gone_items_are_left_alone(self):
        self.assertNotIn(self._gone_before_sale(days_ago=130), self._queued())

    def test_closed_case_is_not_looked_at_again(self):
        key = self._gone_before_sale(days_ago=31, checked_days_after=4)
        with self.store.connect() as conn:
            conn.execute("UPDATE auction_items SET closing_result='취하' WHERE item_key=?", (key,))
        self.assertNotIn(key, self._queued())

    def _gone_on_sale_day(self):
        from datetime import datetime, timedelta, timezone
        seen = (datetime.now(timezone.utc) - timedelta(days=5)).replace(hour=17, minute=30)  # KST 다음날 02:30
        sale = (seen + timedelta(hours=9)).strftime("%Y.%m.%d")
        key = "auction:서울중앙지방법원:2025타경1234:1"
        self.store.upsert_items([self._item(sale_date=sale)])
        self._vanish(key, seen=seen.isoformat(timespec="seconds"), collected=self._ago(30))
        return key, sale

    def test_item_gone_on_sale_day_with_a_result_is_not_swept(self):
        """기일 날 사라졌고 매각결과 화면이 결과를 줬으면 볼 게 없다. 02:30(KST) 회차는 UTC 로 전날이라 +9시간으로 댄다."""
        key, sale = self._gone_on_sale_day()
        with self.store.connect() as conn:
            conn.execute("INSERT INTO auction_sale_results (court, case_no, item_no, sale_date, result, item_key, collected_at)"
                         " VALUES ('서울중앙지방법원', '2025타경1234', '1', ?, '유찰', ?, ?)", (sale, key, self._ago(4)))
        self.assertNotIn(key, self._queued())

    def test_item_gone_on_sale_day_without_a_result_is_swept(self):
        """결과가 없으면 그날 안 열린 것(당일 변경·취하)이거나 수집기가 멈춰 놓친 것 — 종국결과로 가린다(10-14)."""
        key, _ = self._gone_on_sale_day()
        self.assertIn(key, self._queued())

    def test_closing_check_reads_only_the_closing_and_ends_the_stage(self):
        """훑기는 사건 첫 화면만 본다. 상세 상태는 그대로, 종국결과와 본 시각만 — 그 단계는 끝나야 한다."""
        key = self._gone_before_sale(days_ago=5)
        before = self.store.get_item(key)["detail_status"]
        case = {"case_tables": [{"caption": "사건기본내역", "rows": [["종국결과", "기각", "종국일자", "2026.10.01"]]}]}
        self.store.mark_closing_checked(key, case)
        item = self.store.get_item(key)
        self.assertEqual((item["closing_result"], item["closing_date"], item["detail_status"]), ("기각", "2026.10.01", before))
        self.assertNotIn(key, self._queued())

    def test_unknown_closing_word_is_not_taken(self):
        """화면이 깨지면 값 칸이 비고 옆 버튼 글자가 읽힌다 — '송달료조회' 6건이 종국으로 닫혔다(10-12~14)."""
        from court_auction_crawler.enrichment import parse_case_closing

        broken = {"caption": "사건기본내역", "rows": [["종국결과", "송달료조회", "종국일자"]]}
        self.assertEqual(parse_case_closing({"case": {"case_tables": [broken]}})["result"], "")

    def test_sweep_off_and_daily_cap(self):
        key = self._gone_before_sale(days_ago=5)
        self.assertNotIn(key, self._queued(closing_sweep_per_day=0))
        self.assertIn(key, self._queued(closing_sweep_per_day=5))
        with self.store.connect() as conn:  # 오늘 이미 다른 사라진 물건 5건을 봤다
            for i in range(5):
                conn.execute("INSERT INTO auction_items (item_key, source, case_no, item_no, court, address, category, raw_json,"
                             " content_hash, first_seen_at, last_seen_at, updated_at, is_active, detail_checked_at)"
                             " VALUES (?, '진행', '2025타경9', '1', '법원', '', '', '{}', 'h', ?, ?, ?, 0, ?)",
                             (f"봄{i}", self._ago(40), self._ago(40), self._ago(40), self._ago(0)))
        self.assertNotIn(key, self._queued(closing_sweep_per_day=5))

    def test_closing_result_is_read_from_the_case_screen(self):
        from court_auction_crawler.enrichment import parse_case_closing

        table = {"caption": "사건 기본 내역 검색결과",
                 "rows": [["종국결과", "취하", "종국일자", "2026.09.09"]]}
        self.assertEqual(
            parse_case_closing({"case": {"case_tables": [table]}}),
            {"result": "취하", "date": "2026.09.09"},
        )

    def test_withdrawn_case_closing_is_saved_when_item_button_is_disabled(self):
        """취하된 사건은 물건 버튼이 비활성이라 상세 대신 unavailable 로 끝난다. 그 길에서
        종국결과를 버려 2만 번 훑기에 종국 0건이었다(평택 2024타경1116 — 법원 '취하', 우리 '미종국')."""
        key = "auction:서울중앙지방법원:2025타경1234:1"
        self.store.upsert_items([self._item()])
        self.store.save_item_detail(key, {"case": {"case_tables": [
            {"caption": "사건기본내역", "rows": [["종국결과", "미종국", "종국일자", ""]]}]}})
        withdrawn = {"case_tables": [{"caption": "사건 기본 내역 검색결과",
                                      "rows": [["종국결과", "취하", "종국일자", "2026.09.09"]]}]}
        self.store.mark_detail_unavailable(key, "물건상세조회 버튼 비활성", withdrawn)
        item = self.store.get_item(key)
        self.assertEqual((item["closing_result"], item["closing_date"]), ("취하", "2026.09.09"))
        # 사건 표를 못 읽었으면 받아 둔 값을 지키고 빈칸으로 덮지 않는다.
        self.store.mark_detail_unavailable(key, "물건상세조회 버튼 비활성", {"case_tables": []})
        self.assertEqual(self.store.get_item(key)["closing_result"], "취하")

    def test_case_item_fields_reach_the_list_payload(self):
        """재매각·보증금은 목록에서 보여야 한다(G04). 목록 조회는 detail_json을 읽지
        않으므로(763MB) 상세를 저장할 때 컬럼으로 뽑아 둔다. 그 길이 실제로 이어지는지
        끝에서 끝까지 확인한다."""
        from court_auction_crawler.enrichment import public_auction_summary

        key = "auction:서울중앙지방법원:2025타경1234:1"
        self.store.upsert_items([self._item()])
        table = {
            "caption": "물건내역",
            "rows": [
                ["물건번호", "1", "물건용도", "상가",
                 "감정평가액 (최저매각가격) (매수신청보증금)",
                 "304,000,000원 (8,557,000원) (1,711,400원)"],
                ["물건상태", "매각준비 -> 매각공고 -> 매각 -> 매각허가결정 -> 대금미납"],
                ["물건비고", "특별매각조건: 매수신청보증금 최저매각가격의 20%"],
            ],
        }
        self.store.save_item_detail(key, {"case": {"case_tables": [table]}})
        self.store.update_coordinates(key, lat=37.0, lng=127.0)

        rows = list(self.store.iter_public_rows(active=True))
        self.assertEqual(len(rows), 1)
        auction = public_auction_summary(rows[0])["auction"]
        self.assertTrue(auction["resale"]["is_resale"])
        self.assertEqual(auction["resale"]["reason"], "대금미납")
        self.assertEqual(auction["deposit"], {"amount": 1711400, "rate": 0.2})
        self.assertIn("재매각", auction["special_rights"])

    def test_revived_item_moves_its_sale_into_history(self):
        """낙찰됐다 되돌아온 물건에 옛 낙찰가가 남아 '지금 입찰 가능한데 낙찰 ○○원'이
        화면에 떴다(G05). 지우되 **이력으로 옮기고** 지운다 — 실측 18건 중 6건은
        이력 쪽에 금액이 없어 그냥 비우면 낙찰가를 영영 잃는다."""
        key = "auction:서울중앙지방법원:2025타경1234:1"
        self.store.upsert_items([self._item(sale_date="2026.08.19")])
        with self.store.connect() as conn:
            conn.execute(
                "UPDATE auction_items SET sold_amount=12507000, sold_date='2026.08.19' WHERE item_key=?",
                (key,),
            )

        # 새 기일을 달고 목록에 다시 나타났다
        self.store.upsert_items([self._item(sale_date="2026.09.23")])

        item = self.store.get_item(key)
        self.assertIsNone(item["sold_amount"])
        self.assertEqual(item["sold_date"], "")
        self.assertTrue(item["is_active"])
        history = item["sale_results"]
        self.assertEqual([(r["sale_date"], r["result"], r["sale_amount"]) for r in history],
                         [("2026.08.19", "매각", 12507000)])

    def test_sale_history_keeps_the_amount_it_already_had(self):
        """이력에 이미 금액이 있으면 덮어쓰지 않는다. 결과 화면에서 받아둔 값이 더 정확하다."""
        key = "auction:서울중앙지방법원:2025타경1234:1"
        self.store.upsert_items([self._item(sale_date="2026.08.19")])
        with self.store.connect() as conn:
            conn.execute(
                "UPDATE auction_items SET sold_amount=999 WHERE item_key=?", (key,))
            conn.execute(
                "UPDATE auction_items SET sold_date='2026.08.19' WHERE item_key=?", (key,))
            conn.execute(
                """INSERT INTO auction_sale_results(court, case_no, item_no, sale_date,
                       result, sale_amount, item_key, collected_at)
                   VALUES('서울중앙지방법원','2025타경1234','1','2026.08.19','매각',12507000,?,'now')""",
                (key,),
            )

        self.store.upsert_items([self._item(sale_date="2026.09.23")])

        history = self.store.get_item(key)["sale_results"]
        self.assertEqual([r["sale_amount"] for r in history], [12507000])

    def test_sale_is_kept_while_the_item_is_still_being_processed(self):
        """새 기일이 낙찰일보다 앞이면 되살아난 게 아니다. 건드리지 않는다."""
        key = "auction:서울중앙지방법원:2025타경1234:1"
        self.store.upsert_items([self._item(sale_date="2026.08.19")])
        with self.store.connect() as conn:
            conn.execute(
                "UPDATE auction_items SET sold_amount=12507000, sold_date='2026.09.30' WHERE item_key=?",
                (key,),
            )
        self.store.upsert_items([self._item(sale_date="2026.08.19", status="신건")])
        self.assertEqual(self.store.get_item(key)["sold_amount"], 12507000)

    def test_mark_coordinate_missing_can_clear_a_wrong_point(self):
        """틀린 것으로 밝혀진 좌표는 점까지 지워야 한다.

        quality만 바꾸면 지도에는 틀린 핀이 그대로 남는다. G12에서 실제로 9건이
        '핀 없음'으로 기록됐는데 가짜 좌표를 달고 있었다."""
        key = "auction:서울중앙지방법원:2025타경1234:1"
        self.store.upsert_items([AuctionItem({"사건번호": "서울중앙지방법원 2025타경1234", "물건번호": "1"})])
        self.store.update_coordinates(key, lat=37.0, lng=127.0, pnu="1" * 19, coordinate_source="building")

        # 기본값은 점을 건드리지 않는다 — 원래 호출자에는 지울 점이 없다
        self.store.mark_coordinate_missing(key, quality="missing")
        item = self.store.get_item(key)
        self.assertEqual(item["lat"], 37.0)

        self.store.mark_coordinate_missing(key, quality="approximate", clear_point=True)
        item = self.store.get_item(key)
        self.assertIsNone(item["lat"])
        self.assertIsNone(item["lng"])
        self.assertEqual(item["pnu"], "")

    def test_upsert_tracks_insert_update_and_unchanged(self):
        first = [AuctionItem({"사건번호": "서울중앙지방법원 2025타경1234", "물건번호": "1", "최저매각가격": "100원"})]
        second = [AuctionItem({"사건번호": "서울중앙지방법원 2025타경1234", "물건번호": "1", "최저매각가격": "90원"})]

        inserted = self.store.upsert_items(first)
        unchanged = self.store.upsert_items(first)
        updated = self.store.upsert_items(second)
        item = self.store.get_item("auction:서울중앙지방법원:2025타경1234:1")

        self.assertEqual(inserted.inserted, 1)
        self.assertEqual(unchanged.unchanged, 1)
        self.assertEqual(updated.updated, 1)
        self.assertEqual(item["minimum_bid"], "90원")
        self.assertEqual(len(item["events"]), 2)

    def test_scheduled_sighting_renews_sale_date_in_same_row(self):
        current = AuctionItem(
            {
                "수집구분": "진행",
                "사건번호": "홍성지원 2024타경22026",
                "물건번호": "1",
                "매각기일": "2026.06.23",
                "진행상태": "유찰 2회",
                "최저매각가격": "49,000,000",
            }
        )
        renewed = AuctionItem(
            {
                "수집구분": "예정",
                "사건번호": "홍성지원 2024타경22026",
                "물건번호": "1",
                "매각기일": "2026.07.28",
                "진행상태": "유찰 3회",
                "최저매각가격": "34,300,000",
            }
        )

        self.store.upsert_items([current])
        result = self.store.upsert_items([renewed])
        items = self.store.list_items()["items"]

        self.assertEqual(result.updated, 1)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["sale_date"], "2026.07.28")
        self.assertEqual(items[0]["status"], "유찰 3회")

    def test_older_sighting_does_not_regress_sale_date(self):
        renewed = AuctionItem(
            {
                "수집구분": "진행",
                "사건번호": "홍성지원 2024타경22026",
                "물건번호": "1",
                "매각기일": "2026.07.28",
                "진행상태": "유찰 3회",
            }
        )
        stale = AuctionItem(
            {
                "수집구분": "진행",
                "사건번호": "홍성지원 2024타경22026",
                "물건번호": "1",
                "매각기일": "2026.06.23",
                "진행상태": "유찰 2회",
            }
        )

        self.store.upsert_items([renewed])
        result = self.store.upsert_items([stale])
        item = self.store.get_item("auction:홍성지원:2024타경22026:1")

        self.assertEqual(result.unchanged, 1)
        self.assertEqual(result.updated, 0)
        self.assertEqual(item["sale_date"], "2026.07.28")
        self.assertEqual(item["status"], "유찰 3회")

    def test_bulk_sale_parcels_merge_deterministically(self):
        def parcel(address):
            return AuctionItem(
                {
                    "수집구분": "진행",
                    "사건번호": "서울중앙지방법원 2020타경107804 2022타경106133",
                    "물건번호": "1",
                    "소재지": address,
                    "매각기일": "2026.08.10",
                    "진행상태": "유찰 5회",
                }
            )

        parcels = [
            parcel("서울특별시 종로구 평창동 425-23 [토지 임야 35㎡]"),
            parcel("서울특별시 종로구 평창동 425-2 [토지 임야 2193㎡]"),
            parcel("서울특별시 종로구 평창동 425-8 [토지 임야 568㎡]"),
        ]

        first = self.store.upsert_items(parcels)
        second = self.store.upsert_items(list(reversed(parcels)))
        item = self.store.get_item("auction:서울중앙지방법원:2020타경107804:1")

        self.assertEqual(first.inserted, 1)
        self.assertEqual(second.unchanged, 1)
        self.assertEqual(second.updated, 0)
        self.assertEqual(item["address"], "서울특별시 종로구 평창동 425-2 [토지 임야 2193㎡]")
        self.assertIn("425-23", item["detail"]["소재지목록"])
        self.assertIn("425-8", item["detail"]["소재지목록"])

    def test_source_flip_alone_does_not_create_update_event(self):
        base = {
            "사건번호": "부산지방법원 2025타경777",
            "물건번호": "1",
            "매각기일": "2026.08.01",
            "진행상태": "신건",
            "최저매각가격": "50,000,000",
        }

        self.store.upsert_items([AuctionItem({**base, "수집구분": "진행"})])
        result = self.store.upsert_items([AuctionItem({**base, "수집구분": "예정"})])

        self.assertEqual(result.unchanged, 1)
        self.assertEqual(result.updated, 0)

    def test_building_update_by_pnu_uses_an_index(self):
        # 색인이 없으면 저장마다 표 전체를 훑으며 쓰기 잠금을 쥔다(운영 DB 62초, 2026-09-30).
        with self.store.connect() as conn:
            plan = " ".join(str(row[3]) for row in conn.execute(
                "EXPLAIN QUERY PLAN UPDATE auction_items SET building_status = 'ok' "
                "WHERE pnu = ? AND building_status != 'ok'", ("1111010100100010000",)))
        self.assertIn("idx_auction_items_pnu", plan)
        self.assertNotIn("SCAN auction_items", plan)

    def test_item_events_lookup_uses_an_index(self):
        # get_item 이 이력을 item_key 로 읽는다 — 색인이 없으면 R2 푸시가 물건마다 표 전체를 훑는다(2026-10-02).
        with self.store.connect() as conn:
            plan = " ".join(str(row[3]) for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM auction_events WHERE item_key = ? ORDER BY created_at",
                ("auction:x:1:1",)))
        self.assertIn("idx_auction_events_item", plan)

    def test_notice_gap_lookup_uses_an_index(self):
        # 공고마다 물건을 case_no 로 찾는다 — 색인이 없으면 공고 수집 마무리가 1시간 넘게 걸린다(2026-10-26).
        with self.store.connect() as conn:
            plan = " ".join(str(row[3]) for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT n.case_no FROM auction_notices AS n WHERE NOT EXISTS ("
                "SELECT 1 FROM auction_items AS i WHERE i.case_no = n.case_no)"))
        self.assertIn("idx_auction_items_case_no", plan)
        self.assertNotIn("SCAN i", plan)

    def test_detail_targets_complete_and_retry_on_due_document(self):
        item = AuctionItem(
            {
                "사건번호": "서울중앙지방법원 2026타경333",
                "물건번호": "1",
                "매각기일": "2026.08.01",
            }
        )
        self.store.upsert_items([item])
        item_key = "auction:서울중앙지방법원:2026타경333:1"

        self.assertEqual([row["item_key"] for row in self.store.list_detail_targets()], [item_key])

        self.store.save_item_detail(item_key, {"tables": [{"caption": "물건 기본정보"}]})
        self.assertEqual(self.store.list_detail_targets(), [])

        # 감정평가서는 본문을 못 받는 문서라 밀려 있어도 다시 가지 않는다(2026-09-30).
        self.store.save_document_status(
            item_key, "감정평가서", status="metadata_only", next_retry_at="2000-01-01T00:00:00+00:00"
        )
        self.assertEqual(self.store.list_detail_targets(), [])

        self.store.save_document_status(
            item_key,
            "현황조사서",
            status="pending",
            next_retry_at="2000-01-01T00:00:00+00:00",
        )
        self.assertEqual([row["item_key"] for row in self.store.list_detail_targets()], [item_key])

    def test_detail_targets_revisit_items_detailed_before_appraisal_summary_once(self):
        from datetime import date as _date

        far = (_date.today() + timedelta(days=10)).strftime("%Y.%m.%d")
        near = (_date.today() + timedelta(days=1)).strftime("%Y.%m.%d")
        self.store.upsert_items([
            AuctionItem({"사건번호": "대구지방법원 2026타경777", "물건번호": "1", "매각기일": far}),
            AuctionItem({"사건번호": "대구지방법원 2026타경778", "물건번호": "1", "매각기일": near}),
        ])
        old, soon = "auction:대구지방법원:2026타경777:1", "auction:대구지방법원:2026타경778:1"
        for key in (old, soon):
            self.store.save_item_detail(key, {"tables": [{"caption": "물건 기본정보"}]})
        self.assertEqual(self.store.list_detail_targets(), [])

        # 요항표를 담기 전에 받은 상세 — 활성이면 기일과 상관없이 한 번 더 본다(10-03 사용자 결정: 권리분석에 필요).
        # 급한 것(기일 사흘 안)이 앞줄이다.
        with self.store.connect() as conn:
            conn.execute(
                "UPDATE auction_items SET detail_collected_at = '2026-09-10T00:00:00+00:00', "
                "last_changed_at = '2026-09-09T00:00:00+00:00'"
            )
        self.assertEqual([row["item_key"] for row in self.store.list_detail_targets()], [soon, old])

        # 다시 받으면 스스로 빠진다
        for key in (old, soon):
            self.store.save_item_detail(key, {"tables": [{"caption": "물건 기본정보"}], "appraisal_summary": "1) 위치"})
        self.assertEqual(self.store.list_detail_targets(), [])

    def test_detail_unavailable_stops_retry_until_item_changes(self):
        self.store.upsert_items(
            [
                AuctionItem(
                    {
                        "사건번호": "수원지방법원 2026타경666",
                        "물건번호": "1",
                        "매각기일": "2026.08.01",
                        "진행상태": "유찰 1회",
                    }
                )
            ]
        )
        item_key = "auction:수원지방법원:2026타경666:1"

        self.store.mark_detail_unavailable(item_key, "물건상세조회 버튼 비활성")

        # 재시도 큐에서 빠진다 (문서 due가 있어도 unavailable이면 제외)
        self.store.save_document_status(
            item_key, "현황조사서", status="pending", next_retry_at="2000-01-01T00:00:00+00:00"
        )
        self.assertEqual(self.store.list_detail_targets(), [])
        item = self.store.get_item(item_key)
        self.assertEqual(item["detail_status"], "unavailable")

        # 타임스탬프가 초 단위라 테스트에서는 시간 경과를 시뮬레이션한다
        with self.store.connect() as conn:
            conn.execute(
                "UPDATE auction_items SET detail_checked_at = '2026-01-01T00:00:00+00:00', "
                "last_changed_at = '2026-01-01T00:00:00+00:00' WHERE item_key = ?",
                (item_key,),
            )
        self.assertEqual(self.store.list_detail_targets(), [])

        # 확인 이후 목록에서 변경이 잡히면(재공고) 다시 대상이 된다
        renewed = AuctionItem(
            {
                "사건번호": "수원지방법원 2026타경666",
                "물건번호": "1",
                "매각기일": "2026.09.15",
                "진행상태": "유찰 2회",
            }
        )
        self.store.upsert_items([renewed])
        self.assertEqual([row["item_key"] for row in self.store.list_detail_targets()], [item_key])

    def test_detail_failure_obeys_retry_time(self):
        self.store.upsert_items(
            [AuctionItem({"사건번호": "부산지방법원 2026타경444", "물건번호": "2"})]
        )
        item_key = "auction:부산지방법원:2026타경444:2"

        self.store.mark_detail_failure(item_key, "법원 응답 지연")

        self.assertEqual(self.store.list_detail_targets(), [])
        self.assertEqual(len(self.store.list_detail_targets(force=True)), 1)
        item = self.store.get_item(item_key)
        self.assertEqual(item["detail_status"], "failed")
        self.assertEqual(item["detail_fail_count"], 1)
        self.assertIn("법원 응답 지연", item["detail_error"])

    def test_no_item_list_failure_waits_at_least_12_hours_even_near_sale(self):
        from datetime import date as _date

        tomorrow = (_date.today() + timedelta(days=1)).strftime("%Y.%m.%d")
        self.store.upsert_items([
            AuctionItem({"사건번호": "대전지방법원 2026타경901", "물건번호": "1", "매각기일": tomorrow}),
            AuctionItem({"사건번호": "대전지방법원 2026타경902", "물건번호": "1", "매각기일": tomorrow}),
        ])
        gone, slow = "auction:대전지방법원:2026타경901:1", "auction:대전지방법원:2026타경902:1"
        self.store.mark_detail_failure(gone, "물건 목록 없음(사건 화면은 정상): 대전지방법원 2026타경901")
        self.store.mark_detail_failure(slow, "법원 응답 지연")
        now = datetime.now(timezone.utc)
        wait = lambda key: datetime.fromisoformat(self.store.get_item(key)["detail_next_retry_at"]) - now  # noqa: E731
        self.assertGreaterEqual(wait(gone), timedelta(hours=11, minutes=59))
        self.assertLess(wait(slow), timedelta(hours=2))   # 다른 실패는 기일 전 당김 그대로

        # 미뤄 둔 물건은 명세서가 밀려 있어도(pending, 재시도 시각 없음) 그 전엔 다시 부르지 않는다
        self.store.save_document_status(gone, "매각물건명세서", status="pending", next_retry_at="")
        self.assertNotIn(gone, [row["item_key"] for row in self.store.list_detail_targets()])

    def test_detail_queue_puts_urgent_first(self):
        # 10-03 '급한 것 먼저': 기일 7일 안 → 새 물건 → 진짜 바뀐 물건 → 나머지(요항표 보충)
        from datetime import date as _date
        d = lambda n: (_date.today() + timedelta(days=n)).strftime("%Y.%m.%d")  # noqa: E731
        rows = {"week": d(5), "new": d(30), "changed": d(40), "backfill": d(20)}
        self.store.upsert_items([AuctionItem({"사건번호": f"부산지방법원 2026타경{i}", "물건번호": "1", "매각기일": v})
                                 for i, v in enumerate(rows.values(), 1)])
        keys = {name: f"auction:부산지방법원:2026타경{i}:1" for i, name in enumerate(rows, 1)}
        for name in ("week", "changed", "backfill"):
            self.store.save_item_detail(keys[name], {"tables": []})
        with self.store.connect() as conn:
            conn.execute("UPDATE auction_items SET detail_collected_at = '2026-09-10T00:00:00+00:00', "
                         "last_changed_at = '2026-09-09T00:00:00+00:00' WHERE item_key IN (?, ?)", (keys["week"], keys["backfill"]))
            conn.execute("UPDATE auction_items SET detail_collected_at = '2026-09-20T00:00:00+00:00', "
                         "last_changed_at = '2026-09-21T00:00:00+00:00' WHERE item_key = ?", (keys["changed"],))
        order = [row["item_key"] for row in self.store.list_detail_targets()]
        # 10-07: 기일이 1주 밖인 '바뀜'(대개 유찰)은 새 기일 1주 창에 들어와서 연다 — 지금은 줄에 없다
        self.assertEqual(order, [keys["week"], keys["new"], keys["backfill"]])

    def test_near_stats_cache_roundtrip(self):
        table = {"caption": "인근매각통계", "rows": [["기간"], ["3개월"]]}
        self.assertIsNone(self.store.near_stats_for("경기도 시흥시 배곧동|근린상가", "2026-10-03"))
        self.store.save_near_stats("경기도 시흥시 배곧동|근린상가", "2026-10-03", table)
        self.assertEqual(self.store.near_stats_for("경기도 시흥시 배곧동|근린상가", "2026-10-03"), table)
        self.assertIsNone(self.store.near_stats_for("경기도 시흥시 배곧동|근린상가", "2026-10-04"))

    def test_recollection_without_case_tabs_keeps_old_schedule_tables(self):
        # 사건 화면 탭을 안 누르면(10-06) 기일내역 표가 빈 채로 온다 — 받아 둔 것을 덮지 않는다(웹 '기일내역 원문').
        self.store.upsert_items([AuctionItem({"사건번호": "청주지방법원 2026타경1", "물건번호": "1"})])
        key = "auction:청주지방법원:2026타경1:1"
        old_schedule = [{"caption": "기일내역", "rows": [["기일"], ["2026.09.15 유찰"]]}]
        self.store.save_item_detail(key, {"case": {"case_tables": [{"caption": "a"}], "schedule_tables": old_schedule,
                                                   "filing_and_service_tables": []}})
        self.store.save_item_detail(key, {"case": {"case_tables": [{"caption": "b"}], "schedule_tables": [],
                                                   "filing_and_service_tables": []}})
        with self.store.connect() as conn:
            row = conn.execute("SELECT detail_json FROM auction_item_details WHERE item_key = ?", (key,)).fetchone()
        case = json.loads(row[0])["case"]
        self.assertEqual(case["schedule_tables"], old_schedule)
        self.assertEqual(case["case_tables"], [{"caption": "b"}])

    def test_spec_from_previous_round_is_refetched_in_new_sale_window(self):
        # 유찰로 새 기일이 잡히면 법원은 명세서를 새로 낸다 — 지난 기일 때 받은 것은 'stale' 로 다시 받는다(10-06).
        from datetime import date as _date
        sale = (_date.today() + timedelta(days=5)).strftime("%Y.%m.%d")
        self.store.upsert_items([AuctionItem({"사건번호": "천안지원 2024타경1780", "물건번호": "1", "매각기일": sale})])
        key = "auction:천안지원:2024타경1780:1"
        self.store.save_item_detail(key, {"tables": []})
        self.store.save_document_status(key, "매각물건명세서", status="collected", metadata={"text": "x" * 50})
        self.assertEqual(self.store.document_statuses(key, sale_date=sale)["매각물건명세서"], "collected")  # 이번 창에서 받음
        with self.store.connect() as conn:
            conn.execute("UPDATE auction_documents SET collected_at = '2026-09-08T00:00:00+00:00' WHERE item_key = ?", (key,))
            conn.execute("UPDATE auction_items SET detail_collected_at = ?, last_changed_at = '2026-09-01T00:00:00+00:00' "
                         "WHERE item_key = ?", (datetime.now(timezone.utc).isoformat(timespec="seconds"), key))
        self.assertEqual(self.store.document_statuses(key, sale_date=sale)["매각물건명세서"], "stale")
        self.assertIn(key, [t["item_key"] for t in self.store.list_detail_targets()])
        # 다시 받다 실패해도 '받음' 은 지키고(웹에서 옛 명세서가 안 사라짐), 다음 시도 시각을 적어 패스마다 부르지 않는다
        later = (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat(timespec="seconds")
        self.store.save_document_status(key, "매각물건명세서", status="pending", next_retry_at=later)
        with self.store.connect() as conn:
            status = conn.execute("SELECT status FROM auction_documents WHERE item_key = ?", (key,)).fetchone()[0]
        self.assertEqual(status, "collected")
        self.assertNotIn(key, [t["item_key"] for t in self.store.list_detail_targets()])

    def test_pending_documents_wait_for_their_window(self):
        # 유찰로 기일이 밀리면 옛 기일 기준 재시도 시각이 지나 있다 — 새 기일 공개 창(2주) 밖이면 서류 받으러 가지 않는다(10-07).
        from datetime import date as _date
        far = (_date.today() + timedelta(days=25)).strftime("%Y.%m.%d")
        self.store.upsert_items([AuctionItem({"사건번호": "수원지방법원 2026타경9", "물건번호": "1", "매각기일": far})])
        key = "auction:수원지방법원:2026타경9:1"
        self.store.save_item_detail(key, {"tables": [], "appraisal_summary": "1)"})
        self.store.save_document_status(key, "매각물건명세서", status="pending", next_retry_at="2026-09-01T00:00:00+00:00")
        self.assertNotIn(key, [t["item_key"] for t in self.store.list_detail_targets()])
        near = (_date.today() + timedelta(days=5)).strftime("%Y.%m.%d")
        with self.store.connect() as conn:
            conn.execute("UPDATE auction_items SET sale_date = ? WHERE item_key = ?", (near, key))
        self.assertIn(key, [t["item_key"] for t in self.store.list_detail_targets()])

    def test_unavailable_item_is_not_requeued_for_stale_spec(self):
        # 10-08: 조회불가 물건이 '옛 명세서 다시 받기' 에 걸려 목록마다 되풀이 열렸다.
        from datetime import date as _date
        sale = (_date.today() + timedelta(days=1)).strftime("%Y.%m.%d")
        self.store.upsert_items([AuctionItem({"사건번호": "울산지방법원 2025타경12413", "물건번호": "1", "매각기일": sale})])
        key = "auction:울산지방법원:2025타경12413:1"
        self.store.save_item_detail(key, {"tables": [], "appraisal_summary": "1)"})
        self.store.save_document_status(key, "매각물건명세서", status="collected", metadata={"text": "x" * 50})
        with self.store.connect() as conn:
            conn.execute("UPDATE auction_documents SET collected_at = '2026-08-26T00:00:00+00:00' WHERE item_key = ?", (key,))
            conn.execute("UPDATE auction_items SET last_changed_at = '2026-08-01T00:00:00+00:00' WHERE item_key = ?", (key,))
        self.assertIn(key, [t["item_key"] for t in self.store.list_detail_targets()])
        self.store.mark_detail_unavailable(key, "상세 버튼 비활성")
        self.assertNotIn(key, [t["item_key"] for t in self.store.list_detail_targets()])

    def test_vehicle_auctions_are_not_queued_for_documents(self):
        # 10-12: 자동차·중기는 명세서·현황조사서를 찾지 않는다(현황조사서 575·명세서 208 헛걸음).
        from datetime import date as _date
        sale = (_date.today() + timedelta(days=5)).strftime("%Y.%m.%d")
        self.store.upsert_items([AuctionItem({"사건번호": "창원지방법원 2025타경888", "물건번호": "1", "매각기일": sale, "용도": "자동차"})])
        key = "auction:창원지방법원:2025타경888:1"
        self.store.save_item_detail(key, {"tables": [], "appraisal_summary": "1)"})
        self.store.save_document_status(key, "현황조사서", status="pending", next_retry_at="2026-09-01T00:00:00+00:00")
        self.assertNotIn(key, [t["item_key"] for t in self.store.list_detail_targets()])
        from court_auction_crawler.store import is_vehicle_auction
        self.assertTrue(is_vehicle_auction("자동차,중기", ""))
        self.assertTrue(is_vehicle_auction("기타", "건설기계임의경매"))
        self.assertFalse(is_vehicle_auction("기타", "소형선박임의경매"))   # 선박은 현황조사서가 있다

    def test_upcoming_notices_exclude_listed_cases_and_names(self):
        self.store.upsert_items([AuctionItem({"사건번호": "서울중앙지방법원 2026타경1", "물건번호": "1"})])
        self.store.upsert_notices([
            {"court": "서울중앙지방법원", "case_no": "서울중앙지방법원 2026타경1", "address": "a", "owner": "김철수", "debtor": "이영희", "notice_date": "2026.09.01"},
            {"court": "서울중앙지방법원", "case_no": "서울중앙지방법원 2026타경2", "address": "b", "owner": "박민수", "debtor": "최지우", "notice_date": "2026.09.02"},
        ])
        rows = self.store.list_upcoming_notices()
        self.assertEqual([r["case_no"] for r in rows], ["서울중앙지방법원 2026타경2"])
        self.assertNotIn("owner", rows[0])
        self.assertNotIn("debtor", rows[0])

    def test_summary_backfill_is_capped_per_day(self):
        from datetime import date as _date
        far = (_date.today() + timedelta(days=20)).strftime("%Y.%m.%d")
        self.store.upsert_items([AuctionItem({"사건번호": f"광주지방법원 2026타경{i}", "물건번호": "1", "매각기일": far}) for i in range(1, 4)])
        keys = [f"auction:광주지방법원:2026타경{i}:1" for i in range(1, 4)]
        for key in keys:
            self.store.save_item_detail(key, {"tables": []})
        with self.store.connect() as conn:
            conn.execute("UPDATE auction_items SET detail_collected_at = '2026-09-10T00:00:00+00:00', last_changed_at = '2026-09-09T00:00:00+00:00'")
        self.assertEqual(len(self.store.list_detail_targets(summary_backfill_per_day=2)), 2)
        self.store.spend_summary_backfill(_date.today().isoformat())
        rows = self.store.list_detail_targets(summary_backfill_per_day=2)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["summary_backfill"])
        self.assertEqual(len(self.store.list_detail_targets()), 3)   # 상한을 안 주면 그대로
        # 유찰로 바뀐(1주 밖) 요항표 미보유 물건도 보충으로 세어 상한에 든다(10-07)
        with self.store.connect() as conn:
            conn.execute("UPDATE auction_items SET last_changed_at = '2026-09-11T00:00:00+00:00'")
        self.assertEqual(len(self.store.list_detail_targets(summary_backfill_per_day=2)), 1)

    def test_only_meaningful_list_changes_queue_detail_again(self):
        # 소재지목록·상세URL·수집구분은 읽은 화면에 따라 흔들린다 — 그것만 바뀌면 상세를 다시 열지 않는다.
        from datetime import date as _date
        near = (_date.today() + timedelta(days=5)).strftime("%Y.%m.%d")
        row = {"사건번호": "인천지방법원 2025타경510258", "물건번호": "1", "매각기일": near,
               "최저매각가격": "14,823,000 (8%)", "진행상태": "유찰 7회", "수집구분": "예정", "소재지목록": "a"}
        key = "auction:인천지방법원:2025타경510258:1"
        self.store.upsert_items([AuctionItem(row)])
        self.store.save_item_detail(key, {"tables": []})
        with self.store.connect() as conn:  # 같은 초 안에 돌아 '바뀜 > 상세 받은 때' 가 안 서지 않게
            conn.execute("UPDATE auction_items SET detail_collected_at = '2026-09-20T00:00:00+00:00' WHERE item_key = ?", (key,))
            conn.execute("UPDATE auction_items SET last_changed_at = '2026-09-19T00:00:00+00:00' WHERE item_key = ?", (key,))
        queued = lambda: key in [t["item_key"] for t in self.store.list_detail_targets()]  # noqa: E731
        self.store.upsert_items([AuctionItem({**row, "수집구분": "진행", "소재지목록": "b", "상세URL": "x"})])
        self.assertFalse(queued())
        self.store.upsert_items([AuctionItem({**row, "최저매각가격": "11,858,000 (6%)", "진행상태": "유찰 8회"})])
        self.assertTrue(queued())
        # 유찰로 새 기일이 1주 밖이면 그 창에 들어올 때까지 미룬다(10-07)
        far = (_date.today() + timedelta(days=30)).strftime("%Y.%m.%d")
        self.store.upsert_items([AuctionItem({**row, "매각기일": far, "최저매각가격": "9,486,000 (5%)", "진행상태": "유찰 9회"})])
        self.assertFalse(queued())

    def test_recollection_without_near_sales_search_keeps_old_stats(self):
        # 인근매각 검색을 안 누르면 머리글만 온다 — 받아 둔 통계를 덮으면 웹 탭이 빈다.
        self.store.upsert_items([AuctionItem({"사건번호": "안산지원 2024타경2497", "물건번호": "1"})])
        key = "auction:안산지원:2024타경2497:1"
        head = ["기간", "매각건수", "매각가율"]
        filled = {"caption": "인근매각통계", "rows": [head, ["3개월", "19건", "31%"]]}
        self.store.save_item_detail(key, {"tables": [{"caption": "물건기본정보", "rows": [["a"]]}, filled]})
        self.store.save_item_detail(key, {"tables": [{"caption": "물건기본정보", "rows": [["b"]]},
                                                     {"caption": "인근매각통계", "rows": [head]}]})
        tables = self.store.get_item(key)["detail"]["tables"]
        self.assertIn(filled, tables)
        self.assertEqual(tables[0]["rows"], [["b"]])   # 다른 표는 새것으로

    def test_detail_json_lives_in_its_own_table_and_legacy_rows_still_read(self):
        # 상세 원문은 auction_item_details 에 둔다(2026-10-04) — auction_items 12번 칸에 두면 그 뒤 칸을 읽을
        # 때마다 원문을 지나가 큐 조회가 34초였다. 옮기기 전 옛 칸에 있는 것도 같은 값으로 읽혀야 한다.
        from court_auction_crawler.enrichment import public_auction_detail
        from court_auction_crawler.store import move_detail_json

        self.store.upsert_items([AuctionItem({"사건번호": "춘천지방법원 2026타경31", "물건번호": "1", "담당계": "경매1계"}),
                                 AuctionItem({"사건번호": "춘천지방법원 2026타경32", "물건번호": "1"})])
        new, old = "auction:춘천지방법원:2026타경31:1", "auction:춘천지방법원:2026타경32:1"
        self.store.save_item_detail(new, {"tables": [{"caption": "물건기본정보", "rows": [["a"]]}]})
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT detail_json FROM auction_items WHERE item_key = ?", (new,)).fetchone()[0], "{}")
            # 옛 DB 를 흉내 낸다: 원문이 옛 칸에만 있다
            conn.execute("DELETE FROM auction_item_details WHERE item_key = ?", (old,))
            conn.execute("UPDATE auction_items SET detail_json = ? WHERE item_key = ?",
                         (json.dumps({"tables": [{"caption": "옛표", "rows": [["x"]]}]}, ensure_ascii=False), old))
        self.assertEqual(self.store.get_item(new)["detail"]["담당계"], "경매1계")   # 목록 칸 병합도 표에 남는다
        before = public_auction_detail(self.store.get_item(old))
        self.assertEqual(before["detail"]["tables"][0]["caption"], "옛표")

        with self.store.connect() as conn:
            self.assertEqual(move_detail_json(conn, 0, 10**9), 1)
            self.assertEqual(move_detail_json(conn, 0, 10**9), 0)   # 다시 돌려도 같다
            self.assertEqual(conn.execute("SELECT detail_json FROM auction_items WHERE item_key = ?", (old,)).fetchone()[0], "{}")
        self.assertEqual(public_auction_detail(self.store.get_item(old)), before)   # 웹에 올라가는 내용이 글자까지 같다

        # 옛 칸 원문 위에 새 상세를 저장하면 합쳐진다(옮기기 전에 새 코드가 먼저 돌아도 안 잃는다)
        with self.store.connect() as conn:
            conn.execute("DELETE FROM auction_item_details WHERE item_key = ?", (old,))
            conn.execute("UPDATE auction_items SET detail_json = '{\"옛칸\": 1}' WHERE item_key = ?", (old,))
        self.store.save_item_detail(old, {"새칸": 2})
        self.assertEqual({k: v for k, v in self.store.get_item(old)["detail"].items() if k in ("옛칸", "새칸")}, {"옛칸": 1, "새칸": 2})

    def test_session_rejection_is_not_counted_against_the_item(self):
        # 세션 거절은 접속 탓이다 — 물건 실패 횟수를 안 올리고 1시간 뒤 다시 본다(기일 임박 물건이 밀리지 않게).
        self.store.upsert_items([AuctionItem({"사건번호": "김천지원 2025타경11146", "물건번호": "1", "매각기일": "2099.01.01"})])
        key = "auction:김천지원:2025타경11146:1"
        self.store.mark_detail_failure(key, "법원 응답 지연")
        self.store.mark_detail_failure(key, "사건검색 거절: 김천지원 2025타경11146 받아둔 적 있는 사건을 '없다'고 함(세션 거절)")
        item = self.store.get_item(key)
        self.assertEqual(item["detail_fail_count"], 1)
        wait = datetime.fromisoformat(item["detail_next_retry_at"]) - datetime.now(timezone.utc)
        self.assertLess(wait, timedelta(hours=1, minutes=1))

    def test_repeated_detail_failure_does_not_touch_updated_at(self):
        # 실패마다 updated_at 을 올리면 내용이 그대로인 물건이 R2 재업로드 후보가 된다(2026-10-01).
        self.store.upsert_items([AuctionItem({"사건번호": "울산지방법원 2026타경77", "물건번호": "1"})])
        key = "auction:울산지방법원:2026타경77:1"
        self.store.mark_detail_failure(key, "법원 응답 지연")          # pending → failed: 상태가 바뀌었다
        with self.store.connect() as conn:
            conn.execute("UPDATE auction_items SET updated_at = '2026-01-01T00:00:00+00:00' WHERE item_key = ?", (key,))
        self.store.mark_detail_failure(key, "법원 응답 지연")          # failed → failed: 그대로
        item = self.store.get_item(key)
        self.assertEqual(item["updated_at"], "2026-01-01T00:00:00+00:00")
        self.assertEqual(item["detail_fail_count"], 2)

    def test_detail_failure_keeps_collected_when_data_already_exists(self):
        self.store.upsert_items(
            [AuctionItem({"사건번호": "서울중앙지방법원 2026타경700", "물건번호": "1", "매각기일": "2026.08.01"})]
        )
        item_key = "auction:서울중앙지방법원:2026타경700:1"
        self.store.save_item_detail(item_key, {"sections": [{"title": "감정평가"}]})

        # 목록 갱신으로 재수집 대상이 됐다가 재수집이 실패한 상황
        self.store.mark_detail_failure(item_key, "재수집 중 타임아웃")

        item = self.store.get_item(item_key)
        # 상세 데이터가 이미 있으므로 collected 유지 (failed로 덮지 않음)
        self.assertEqual(item["detail_status"], "collected")
        self.assertEqual(item["detail_fail_count"], 1)
        # 백오프가 걸려 즉시 재수집 대상이 되지 않는다
        self.assertEqual(self.store.list_detail_targets(), [])

    def test_detail_documents_and_assets_are_returned(self):
        self.store.upsert_items(
            [AuctionItem({"사건번호": "대전지방법원 2026타경555", "물건번호": "1"})]
        )
        item_key = "auction:대전지방법원:2026타경555:1"
        self.store.save_item_detail(item_key, {"sections": [{"title": "감정평가요항표"}]})
        self.store.save_document_status(
            item_key,
            "감정평가서",
            status="collected",
            title="감정평가서",
            file_path="/tmp/report.pdf",
            content_type="application/pdf",
            file_size=120,
            sha256="doc-hash",
            metadata={"text": "감정평가서 본문"},
        )
        asset_id = self.store.save_asset(
            item_key,
            kind="photo",
            label="전경도_1",
            file_path="/tmp/photo.jpg",
            content_type="image/jpeg",
            file_size=80,
            sha256="image-hash",
        )

        item = self.store.get_item(item_key)

        self.assertEqual(item["detail"]["sections"][0]["title"], "감정평가요항표")
        self.assertEqual(item["documents"][0]["status"], "collected")
        self.assertEqual(item["documents"][0]["metadata"]["text"], "감정평가서 본문")
        self.assertEqual(item["assets"][0]["id"], asset_id)

    def test_lifecycle_deactivates_expired_and_upsert_revives(self):
        item = AuctionItem(
            {
                "수집구분": "진행",
                "사건번호": "부산지방법원 2025타경888",
                "물건번호": "1",
                "매각기일": "2026.06.01",
                "진행상태": "유찰 1회",
            }
        )
        self.store.upsert_items([item])

        result = self.store.apply_lifecycle(now="2026-07-06T00:00:00+00:00")
        stale = self.store.get_item("auction:부산지방법원:2025타경888:1")

        self.assertEqual(result["deactivated"], 1)
        self.assertFalse(stale["is_active"])
        self.assertIn("deactivated", [event["event_type"] for event in stale["events"]])

        renewed = AuctionItem(
            {
                "수집구분": "예정",
                "사건번호": "부산지방법원 2025타경888",
                "물건번호": "1",
                "매각기일": "2026.08.20",
                "진행상태": "유찰 2회",
            }
        )
        self.store.upsert_items([renewed])
        revived = self.store.get_item("auction:부산지방법원:2025타경888:1")

        self.assertTrue(revived["is_active"])
        self.assertEqual(revived["sale_date"], "2026.08.20")

    def test_active_flip_makes_item_a_push_candidate(self):
        # 종결해도 updated_at 이 그대로라 R2 에 'is_active: true' 로 남았고, 웹이 실명을 안 가렸다
        # (2026-11-25 실측 9,400건). 되살아날 때도 같은 길이다.
        item = AuctionItem({"사건번호": "부산지방법원 2025타경889", "물건번호": "1",
                            "매각기일": "2026.06.01", "진행상태": "유찰 1회"})
        key = "auction:부산지방법원:2025타경889:1"
        self.store.upsert_items([item])

        def pushed_long_ago():
            with self.store.connect() as conn:
                conn.execute("UPDATE auction_items SET updated_at = '2000-01-01T00:00:00+00:00'")
                conn.execute("INSERT OR REPLACE INTO web_sync(kind, ref, hash, pushed_at) "
                             "VALUES('item', ?, 'h', '2001-01-01T00:00:00+00:00')", (key,))
            self.assertEqual(self.store.pending_item_pushes(limit=0), [])

        pushed_long_ago()
        self.store.apply_lifecycle(now="2026-07-06T00:00:00+00:00")
        self.assertEqual([r["item_key"] for r in self.store.pending_item_pushes(limit=0)], [key])

        pushed_long_ago()
        self.store.upsert_items([item])  # 내용 그대로, 활성만 0→1
        self.assertTrue(self.store.get_item(key)["is_active"])
        self.assertEqual([r["item_key"] for r in self.store.pending_item_pushes(limit=0)], [key])

        pushed_long_ago()
        self.store.upsert_items([item])  # 활성 그대로면 후보로 만들지 않는다
        self.assertEqual(self.store.pending_item_pushes(limit=0), [])

    def test_list_missing_coordinates_respects_retry_policy(self):
        self.store.upsert_items(
            [
                AuctionItem({"사건번호": "부산지방법원 2025타경901", "물건번호": "1", "소재지": "부산 A", "매각기일": "2026.08.01"}),
                AuctionItem({"사건번호": "부산지방법원 2025타경902", "물건번호": "1", "소재지": "부산 B", "매각기일": "2026.08.01"}),
                AuctionItem({"사건번호": "부산지방법원 2025타경903", "물건번호": "1", "소재지": "사용본거지 : 서울", "매각기일": "2026.08.01"}),
            ]
        )
        self.store.mark_coordinate_missing("auction:부산지방법원:2025타경901:1")
        self.store.mark_coordinate_missing("auction:부산지방법원:2025타경903:1", quality="not_applicable")

        targets = {row["item_key"] for row in self.store.list_missing_coordinates()}
        self.assertEqual(targets, {"auction:부산지방법원:2025타경902:1"})

        with self.store.connect() as conn:
            conn.execute(
                "UPDATE auction_items SET geocoded_at = '2026-06-01T00:00:00+00:00' WHERE item_key = ?",
                ("auction:부산지방법원:2025타경901:1",),
            )
        targets = {row["item_key"] for row in self.store.list_missing_coordinates()}
        self.assertEqual(
            targets,
            {"auction:부산지방법원:2025타경901:1", "auction:부산지방법원:2025타경902:1"},
        )

    def test_lifecycle_skips_when_the_cycle_could_not_read_the_list(self):
        # 사이트 점검 중엔 목록이 0건이다. 그때 '기일+3일' 로 종결하면 새 기일을 못 받아 온
        # 유찰 물건이 사이트에서 사라진다(2026-09-24 추석 점검).
        self.store.upsert_items([AuctionItem({
            "수집구분": "진행", "사건번호": "부산지방법원 2025타경889", "물건번호": "1",
            "매각기일": "2026.06.01", "진행상태": "유찰 1회"})])
        now = "2026-07-06T00:00:00+00:00"

        skipped = self.store.apply_lifecycle(now=now, seen=0)
        self.assertTrue(skipped.get("skipped"))
        self.assertEqual(skipped["deactivated"], 0)
        self.assertTrue(self.store.get_item("auction:부산지방법원:2025타경889:1")["is_active"])

        # 목록을 제대로 읽은 사이클이면 예전처럼 종결한다.
        done = self.store.apply_lifecycle(now=now, seen=skipped["checked"])
        self.assertEqual(done["deactivated"], 1)

    def test_lifecycle_keeps_upcoming_and_grace_period_items(self):
        upcoming = AuctionItem(
            {
                "사건번호": "부산지방법원 2025타경889",
                "물건번호": "1",
                "매각기일": "2026.07.20",
                "진행상태": "신건",
            }
        )
        just_passed = AuctionItem(
            {
                "사건번호": "부산지방법원 2025타경890",
                "물건번호": "1",
                "매각기일": "2026.07.04",
                "진행상태": "유찰 1회",
            }
        )
        self.store.upsert_items([upcoming, just_passed])

        result = self.store.apply_lifecycle(now="2026-07-06T00:00:00+00:00")

        self.assertEqual(result["deactivated"], 0)


class CoverageStatsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AuctionStore(Path(self.tmp.name) / "auction.sqlite3")

    def tearDown(self):
        self.tmp.cleanup()

    def test_record_court_stats_warns_on_drop_and_missing(self):
        first = self.store.record_court_stats(
            {
                ("current", "서울중앙지방법원"): 120,
                ("current", "부산지방법원"): 80,
                ("current", "제주지방법원"): 5,
            }
        )
        self.assertEqual(first, [])

        second = self.store.record_court_stats(
            {
                ("current", "서울중앙지방법원"): 10,  # 급감
                ("current", "제주지방법원"): 0,  # 기준 미달이라 무시
            }
        )

        self.assertEqual(len(second), 2)
        self.assertTrue(any("서울중앙지방법원" in w and "급감" in w for w in second))
        self.assertTrue(any("부산지방법원" in w and "누락" in w for w in second))
        self.assertFalse(any("제주지방법원" in w for w in second))


class MigrationTests(unittest.TestCase):
    def _insert_legacy_row(self, conn, item_key, values, *, last_seen, lat=None, lng=None):
        raw = json.dumps(values, ensure_ascii=False, sort_keys=True)
        conn.execute(
            """
            INSERT INTO auction_items(
                item_key, source, case_no, item_no, court, address, category,
                appraisal, minimum_bid, sale_date, status, detail_url,
                lat, lng, raw_json, detail_json, content_hash, list_hash,
                first_seen_at, last_seen_at, is_active, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', ?, ?, ?, ?, 1, ?)
            """,
            (
                item_key,
                values.get("수집구분", "진행"),
                values.get("사건번호", ""),
                values.get("물건번호", ""),
                "",
                values.get("소재지", ""),
                "",
                "",
                values.get("최저매각가격", ""),
                values.get("매각기일", ""),
                values.get("진행상태", ""),
                "",
                lat,
                lng,
                raw,
                f"legacy-{item_key}",
                f"legacy-{item_key}",
                last_seen,
                last_seen,
                last_seen,
            ),
        )
        conn.execute(
            "INSERT INTO auction_events(item_key, event_type, new_json, created_at) VALUES(?, 'created', ?, ?)",
            (item_key, raw, last_seen),
        )

    def test_v2_migration_merges_scheduled_twin_and_rekeys_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "auction.sqlite3"
            AuctionStore(db_path)  # 새 스키마 생성

            conn = sqlite3.connect(db_path)
            current_values = {
                "수집구분": "진행",
                "사건번호": "홍성지원 2024타경22026",
                "물건번호": "1",
                "소재지": "충청남도 홍성군 홍성읍",
                "매각기일": "2026.06.23",
                "진행상태": "유찰 2회",
            }
            scheduled_values = {
                "수집구분": "예정",
                "사건번호": "홍성지원 2024타경22026",
                "물건번호": "1",
                "소재지": "충청남도 홍성군 홍성읍",
                "매각기일": "2026.07.28",
                "진행상태": "유찰 3회",
            }
            self._insert_legacy_row(
                conn,
                "auction:홍성지원 2024타경22026:1",
                current_values,
                last_seen="2026-06-20T00:00:00+00:00",
                lat=36.6,
                lng=126.66,
            )
            self._insert_legacy_row(
                conn,
                "auction:scheduled:홍성지원 2024타경22026:1",
                scheduled_values,
                last_seen="2026-07-01T00:00:00+00:00",
            )
            conn.execute("PRAGMA user_version = 0")
            conn.commit()
            conn.close()

            store = AuctionStore(db_path)  # 마이그레이션 트리거
            item = store.get_item("auction:홍성지원:2024타경22026:1")
            payload = store.list_items()

            self.assertEqual(payload["total"], 1)
            self.assertIsNotNone(item)
            self.assertEqual(item["sale_date"], "2026.07.28")
            self.assertEqual(item["status"], "유찰 3회")
            self.assertEqual(item["source"], "진행")
            self.assertEqual(item["lat"], 36.6)
            self.assertEqual(item["first_seen_at"], "2026-06-20T00:00:00+00:00")
            self.assertEqual(item["last_seen_at"], "2026-07-01T00:00:00+00:00")
            self.assertEqual(len(item["events"]), 2)

            conn = sqlite3.connect(db_path)
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            conn.close()
            self.assertEqual(version, SCHEMA_VERSION)


class AddressLabelTests(unittest.TestCase):
    """부동산이 아닌 물건은 목록 표 구조가 달라 주소 앞에 항목 라벨이 붙어 들어온다."""

    def test_leading_labels_are_stripped(self):
        self.assertEqual(strip_address_label("사용본거지 : 부산광역시 사하구"), "부산광역시 사하구")
        self.assertEqual(strip_address_label("선적항 : 동해면 검포항"), "동해면 검포항")
        self.assertEqual(strip_address_label("소재지 : 경상북도 경산시"), "경상북도 경산시")
        self.assertEqual(strip_address_label("어장의위치 : 완도군"), "완도군")

    def test_colon_inside_a_real_address_is_kept(self):
        # 통째로 자르면 멀쩡한 주소가 잘린다.
        kept = "제주특별자치도 제주시 애월읍 곽지리 378-10 (현장표시 : 곽지리 산1)"
        self.assertEqual(strip_address_label(kept), kept)

        kept2 = "충청북도 충주시 호암토성2로 1 [집합건물 건물의번호 : 제101동]"
        self.assertEqual(strip_address_label(kept2), kept2)

    def test_normal_address_is_untouched(self):
        self.assertEqual(
            strip_address_label("서울특별시 중구 세종대로 110"), "서울특별시 중구 세종대로 110"
        )

    def test_extracted_field_uses_the_stripped_form(self):
        fields = extract_common_fields(
            {"사건번호": "부산지방법원 2025타경1", "물건번호": "1", "소재지": "사용본거지 : 부산광역시 사하구"}
        )

        self.assertEqual(fields["address"], "부산광역시 사하구")


class DetailPreservationTests(unittest.TestCase):
    """목록 갱신이 상세 크롤링 결과를 덮으면, 물건이 바뀔 때마다 상세가 껍데기로
    되돌아가고 그 상태가 API와 웹으로 그대로 나간다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AuctionStore(Path(self.tmp.name) / "auction.sqlite3")
        self.item_key = "auction:서울중앙지방법원:2026타경100:1"

    def tearDown(self):
        self.tmp.cleanup()

    def _sighting(self, minimum_bid: str) -> AuctionItem:
        return AuctionItem(
            {
                "사건번호": "서울중앙지방법원 2026타경100",
                "물건번호": "1",
                "소재지": "서울특별시 중구 세종대로 110",
                "최저매각가격": minimum_bid,
                "담당계": "경매1계",
            }
        )

    def test_list_update_keeps_crawled_detail(self):
        self.store.upsert_items([self._sighting("100,000,000원")])
        self.store.save_item_detail(
            self.item_key, {"sections": [{"title": "물건 상세"}], "tables": [{"caption": "기일내역"}]}
        )

        self.store.upsert_items([self._sighting("90,000,000원")])
        item = self.store.get_item(self.item_key)

        self.assertIn("sections", item["detail"])
        self.assertIn("tables", item["detail"])
        self.assertEqual(item["minimum_bid"], "90,000,000원")

    def test_list_fields_still_refresh_on_update(self):
        self.store.upsert_items([self._sighting("100,000,000원")])
        self.store.save_item_detail(self.item_key, {"sections": [{"title": "물건 상세"}]})

        changed = AuctionItem(
            {
                "사건번호": "서울중앙지방법원 2026타경100",
                "물건번호": "1",
                "소재지": "서울특별시 중구 세종대로 110",
                "최저매각가격": "80,000,000원",
                "담당계": "경매9계",
            }
        )
        self.store.upsert_items([changed])
        item = self.store.get_item(self.item_key)

        self.assertEqual(item["detail"]["담당계"], "경매9계")
        self.assertIn("sections", item["detail"])

    def test_merge_survives_broken_existing_json(self):
        self.assertEqual(json.loads(merge_detail_json("{깨진", {"담당계": "경매1계"})), {"담당계": "경매1계"})
        self.assertEqual(json.loads(merge_detail_json(None, {"담당계": "경매1계"})), {"담당계": "경매1계"})
        self.assertEqual(json.loads(merge_detail_json("[1,2]", {"담당계": "경매1계"})), {"담당계": "경매1계"})


class IntegrityCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AuctionStore(Path(self.tmp.name) / "auction.sqlite3")
        self.store.upsert_items(
            [
                AuctionItem(
                    {
                        "수집구분": "진행",
                        "사건번호": "서울중앙지방법원 2026타경100",
                        "물건번호": "1",
                        "소재지": "서울특별시 중구",
                        "최저매각가격": "100,000,000원",
                    }
                )
            ]
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_healthy_db_reports_no_problems(self):
        self.assertEqual(self.store.integrity_check(), [])

    def test_repair_indexes_rebuilds_without_losing_rows(self):
        self.store.repair_indexes()

        self.assertEqual(self.store.integrity_check(), [])
        self.assertIsNotNone(self.store.get_item("auction:서울중앙지방법원:2026타경100:1"))

    def test_repair_indexes_targets_named_index_and_skips_unknown(self):
        # integrity_check 출력에서 온 이름이라 실재하지 않을 수 있다. 조용히 건너뛴다.
        self.store.repair_indexes(["idx_auction_items_detail_due", "존재하지_않는_인덱스"])

        self.assertEqual(self.store.integrity_check(), [])


class IndexProblemClassificationTests(unittest.TestCase):
    def test_index_only_problems_yield_index_names(self):
        problems = [
            "row 27839 missing from index idx_auction_items_detail_due",
            "row 43363 missing from index idx_auction_items_detail_due",
            "wrong # of entries in index idx_auction_items_source",
        ]

        self.assertEqual(
            index_problems(problems),
            ["idx_auction_items_detail_due", "idx_auction_items_source"],
        )

    def test_table_level_damage_is_never_auto_repairable(self):
        # 페이지·테이블 손상이 한 줄이라도 섞이면 REINDEX로 고칠 수 없다.
        problems = [
            "row 27839 missing from index idx_auction_items_detail_due",
            "Page 4213 is never used",
        ]

        self.assertIsNone(index_problems(problems))

    def test_empty_problem_list_is_index_only_with_nothing_to_do(self):
        self.assertEqual(index_problems([]), [])


if __name__ == "__main__":
    unittest.main()


class DetailRetryScheduleTests(unittest.TestCase):
    """백오프가 기일을 넘겨 잡히면 그 물건은 팔릴 때까지 다시 안 가본다."""

    NOW = datetime(2026, 9, 10, 3, 0, tzinfo=timezone.utc)

    def at(self, hours, sale_date):
        return datetime.fromisoformat(detail_retry_at(self.NOW, hours, sale_date))

    def test_backoff_is_pulled_in_before_the_sale_date(self):
        # 기일이 5일 뒤인데 백오프는 7일 -> 기일 전에 봐야 한다.
        self.assertLess(self.at(24 * 7, "2026.09.15"), self.NOW + timedelta(days=5))

    def test_short_backoff_is_left_alone(self):
        # 기일이 멀면 백오프 그대로. 괜히 앞당겨 사이트를 더 두드릴 이유가 없다.
        self.assertEqual(self.at(4, "2026.10.30"), self.NOW + timedelta(hours=4))

    def test_never_schedules_in_the_past(self):
        # 기일이 내일이어도 과거로 잡으면 무한 재시도가 된다.
        self.assertGreater(self.at(24 * 7, "2026.09.11"), self.NOW)

    def test_past_or_unreadable_sale_date_keeps_the_backoff(self):
        for sale_date in ("2026.09.01", "", "미정"):
            with self.subTest(sale_date=sale_date):
                self.assertEqual(self.at(48, sale_date), self.NOW + timedelta(hours=48))


class UnavailableRetryLoopTests(unittest.TestCase):
    """조회 불가 물건이 영원히 재시도 대상으로 돌아오면 안 된다.

    실측: unavailable + 목록갱신일 > 상세수집일 + next_retry NULL 조합이
    '목록 갱신' 조건에 걸려 시도->조회불가->NULL->즉시 대상으로 41회를 돌았다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AuctionStore(Path(self.tmp.name) / "auction.sqlite3")
        self.store.upsert_items([
            AuctionItem({
                "사건번호": "울산지방법원 2025타경1041",
                "물건번호": "1",
                "소재지": "울산광역시 남구 중앙로 1",
                "용도": "아파트",
                "매각기일": "2026.12.01",
            })
        ])
        self.key = self.store.list_detail_targets()[0]["item_key"]

    def tearDown(self):
        self.tmp.cleanup()

    def _make_stale_then_unavailable(self):
        """상세를 받아둔 뒤 목록이 갱신됐고, 지금은 조회 불가인 상태를 만든다."""
        self.store.save_item_detail(self.key, {"item_no": "1"})
        with self.store.connect() as conn:
            conn.execute(
                "UPDATE auction_items SET detail_collected_at = '2026-08-29T00:00:00+00:00',"
                " last_changed_at = '2026-09-02T00:00:00+00:00' WHERE item_key = ?",
                (self.key,),
            )
        self.store.mark_detail_unavailable(self.key, "물건상세조회 버튼 비활성")

    def test_unavailable_item_is_not_due_again(self):
        self._make_stale_then_unavailable()
        keys = [row["item_key"] for row in self.store.list_detail_targets()]
        self.assertNotIn(self.key, keys)

    def test_relisted_unavailable_item_comes_back(self):
        # 재공고 등으로 확인 이후에 목록이 바뀌면 다시 봐야 한다.
        self._make_stale_then_unavailable()
        with self.store.connect() as conn:
            conn.execute(
                "UPDATE auction_items SET last_changed_at = '2099-01-01T00:00:00+00:00'"
                " WHERE item_key = ?",
                (self.key,),
            )
        keys = [row["item_key"] for row in self.store.list_detail_targets()]
        self.assertIn(self.key, keys)


class 커버리지경고Test(unittest.TestCase):
    """경고가 54번 울렸는데 대부분 오탐이라 아무도 안 보던 자리 (G17).

    진행 화면은 '오늘~13일' 창이라 그 창에 기일이 없으면 **0건이 정답**이다.
    직전 값과 대면 정상적인 기일 소진이 전부 경고가 된다. 같은 날 다른 사이클과 대야
    '창이 망가진 것'만 걸린다.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AuctionStore(Path(self.tmp.name) / "t.sqlite3")

    def tearDown(self):
        self.tmp.cleanup()

    def test_기일_소진은_한_번만_울리고_그친다(self):
        # 246건 보이다가 기일을 소진해 계속 0 — 매 사이클 짖으면 안 된다
        self.store.record_court_stats({("current", "통영지원"): 246})
        첫번째 = self.store.record_court_stats({("current", "통영지원"): 0})
        self.assertTrue(첫번째, "비0 -> 0 전환은 알려야 한다")
        for _ in range(3):
            또 = self.store.record_court_stats({("current", "통영지원"): 0})
            self.assertEqual(또, [], "이미 낮은 상태가 이어지는 것은 새 소식이 아니다")

    def test_같은_날_되살아나는_흔들림은_매번_잡는다(self):
        """창이 망가진 진짜 신호. 실측 58일에서 12.1%."""
        self.store.record_court_stats({("current", "광주지방법원"): 478})
        self.assertTrue(self.store.record_court_stats({("current", "광주지방법원"): 0}))
        self.store.record_court_stats({("current", "광주지방법원"): 478})
        self.assertTrue(self.store.record_court_stats({("current", "광주지방법원"): 0}))

    def test_작은_법원은_기준에_못_미쳐_안_운다(self):
        self.store.record_court_stats({("current", "작은지원"): 5})
        self.assertEqual(self.store.record_court_stats({("current", "작은지원"): 0}), [])

    def test_통째로_사라지면_누락으로_잡는다(self):
        self.store.record_court_stats({("current", "부천지원"): 130})
        경고 = self.store.record_court_stats({("current", "다른법원"): 100})
        self.assertTrue(any("부천지원" in w and "누락" in w for w in 경고))


class 훑기우선순위Test(unittest.TestCase):
    """시한이 있는 것이 먼저다 (G03).

    사라진 물건은 종국 후 30일이 지나면 법원이 기일정보를 안 준다(함정 ⑥).
    그때 놓치면 취하·기각을 영영 모른다. 산 물건은 내일도 거기 있다.

    2026-09-18 실측: 감정평가서 상태 교정으로 활성 32,875건이 큐에 들어오자
    훑기 4,194건이 통째로 뒤로 밀려 종국 확인이 0건이었다.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = AuctionStore(Path(self.tmp.name) / "t.sqlite3")

    def tearDown(self):
        self.tmp.cleanup()

    def _넣기(self, key, *, active, 며칠전, 확인함=False):
        from datetime import datetime, timedelta, timezone
        본때 = (datetime.now(timezone.utc) - timedelta(days=며칠전)).isoformat()
        with self.store.connect() as conn:
            conn.execute(
                "INSERT INTO auction_items (item_key, source, case_no, item_no, court,"
                " address, category, raw_json, content_hash, first_seen_at, last_seen_at,"
                " updated_at, is_active, detail_status, detail_checked_at, sale_date)"
                " VALUES (?,'진행','2025타경1','1','법원','주소','아파트','{}','h',?,?,?,?,?,?,'2099.01.01')",
                (key, 본때, 본때, 본때, 1 if active else 0, "pending",
                 본때 if 확인함 else None))

    def test_훑기는_산_물건_뒤다(self):
        """종국결과는 30일 뒤에도 기본사항에 남아(10-12) 서두를 시한이 없다. 산 물건을 굶기지 않는다."""
        for i in range(30):
            self._넣기(f"산것{i}", active=True, 며칠전=0)
        self._넣기("훑기", active=False, 며칠전=27)
        큐 = [r["item_key"] for r in self.store.list_detail_targets(limit=40)]
        self.assertEqual(큐[-1], "훑기")
