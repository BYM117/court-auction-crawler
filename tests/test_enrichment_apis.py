import unittest
from urllib.error import HTTPError

from court_auction_crawler import building_registry as bld_mod
from court_auction_crawler.building_registry import (
    _num,
    _pick_recap,
    _pick_title,
    _request_bld,
    pnu_parts,
)
from court_auction_crawler.common import RateLimitError, is_rate_limited
from court_auction_crawler.land_use import pick_primary_zone
from court_auction_crawler.official_price import _parse_unit_from_address, _pick_apart_unit
from court_auction_crawler import transactions as tx_mod
from court_auction_crawler.transactions import (
    _building_name,
    _deal_date,
    _name_matches,
    _recent_months,
    _request_cached,
    _summarize,
    classify_transaction_kind,
)


class BuildingRegistryTests(unittest.TestCase):
    def test_pnu_parts_splits_19_digits(self):
        # 시군구5 / 법정동5 / (산구분1) / 번4 / 지4
        self.assertEqual(
            pnu_parts("2635010800109470000"),
            ("26350", "10800", "0947", "0000"),
        )

    def test_pnu_parts_rejects_bad_input(self):
        self.assertIsNone(pnu_parts(""))
        self.assertIsNone(pnu_parts("123"))
        self.assertIsNone(pnu_parts("263501080010947000X"))

    def test_pick_recap_prefers_row_with_plat_area(self):
        rows = [{"platArea": "0"}, {"platArea": "858.7", "bldNm": "본동"}]
        self.assertEqual(_pick_recap(rows)["bldNm"], "본동")

    def test_pick_title_picks_largest_floor_area_main_building(self):
        rows = [
            {"totArea": "120", "etcPurps": "지하주차장"},
            {"totArea": "5000", "bldNm": "101동"},
            {"totArea": "80", "regstrKindCdNm": "부속"},
        ]
        self.assertEqual(_pick_title(rows)["bldNm"], "101동")

    def test_num_handles_commas_and_junk(self):
        self.assertEqual(_num("21,851.4"), 21851.4)
        self.assertEqual(_num(None), 0.0)
        self.assertEqual(_num("없음"), 0.0)


class SharedHelperTests(unittest.TestCase):
    def test_api_modules_share_one_ssl_context(self):
        """정부 API 모듈이 ssl_context 사본을 다시 만들면 이 테스트가 깨진다.

        전에는 다섯 곳에 복붙돼 있었고 land_use 판본에만 GEOCODER_INSECURE_SSL
        탈출구가 빠져 있었다. 스위치를 켜도 토지이용계획만 조용히 계속 실패한다."""
        from court_auction_crawler import (
            building_registry,
            geocoder,
            land_use,
            official_price,
            transactions,
        )

        # land_use·official_price 는 geocoder.vworld_ned_get 을 거쳐 아예 이름을 안 가진다(2026-09-30).
        for module in (building_registry, land_use, official_price, transactions):
            self.assertIs(getattr(module, "ssl_context", geocoder.ssl_context), geocoder.ssl_context, module.__name__)

    def test_case_no_re_has_one_definition(self):
        """store 와 detail_crawler 가 사건번호 규칙을 각자 갖고 있으면 깨진다.

        따로 두면 한쪽만 고쳐 버그가 반만 낫는다(실제로 그랬다)."""
        from court_auction_crawler import common, detail_crawler, store

        self.assertIs(store.CASE_NO_RE, common.CASE_NO_RE)
        self.assertIs(detail_crawler.CASE_NO_RE, common.CASE_NO_RE)


class RateLimitTests(unittest.TestCase):
    def test_is_rate_limited_detects_known_signatures(self):
        self.assertTrue(is_rate_limited("...LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR..."))
        self.assertTrue(is_rate_limited("<returnReasonCode>22</returnReasonCode>"))
        self.assertTrue(is_rate_limited('{"resultCode":"22"}'))
        self.assertFalse(is_rate_limited("NORMAL SERVICE"))

    def test_request_bld_raises_on_http_429(self):
        # 일일 한도 초과(HTTP 429)를 miss로 삼키지 않고 RateLimitError로 올린다.
        def boom(*a, **k):
            raise HTTPError("u", 429, "Too Many Requests", {}, None)

        original = bld_mod.urlopen
        bld_mod.urlopen = boom
        try:
            with self.assertRaises(RateLimitError):
                _request_bld("key", "getBrTitleInfo", "11680", "10800", "0947", "0000")
        finally:
            bld_mod.urlopen = original

    def test_request_bld_other_http_error_is_error_not_miss(self):
        # 서버 오류를 [] 로 삼키면 '건물 없음(miss)' 으로 저장돼 장애가 0건으로 숨는다.
        def boom(*a, **k):
            raise HTTPError("u", 500, "Server Error", {}, None)

        original = bld_mod.urlopen
        bld_mod.urlopen = boom
        try:
            with self.assertRaises(HTTPError):
                _request_bld("key", "getBrTitleInfo", "11680", "10800", "0947", "0000")
        finally:
            bld_mod.urlopen = original


class _Body:
    def __init__(self, text):
        self.text = text

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.text.encode("utf-8")


class 건축물대장_산번지와_오류Tests(unittest.TestCase):
    def _call(self, body, pnu="4183031021200120000"):
        urls = []

        def fake(request, **kwargs):
            urls.append(request.full_url)
            return _Body(body)

        original_open, original_env = bld_mod.urlopen, bld_mod.env_value
        bld_mod.urlopen = fake
        bld_mod.env_value = lambda name: "key" if name == "PUBLIC_DATA_SERVICE_KEY" else ""
        try:
            return bld_mod.fetch_building_registry(pnu), urls
        finally:
            bld_mod.urlopen, bld_mod.env_value = original_open, original_env

    def test_산번지는_platGbCd_1로_묻는다(self):
        # PNU 11번째 자리 '2' = 산. 안 보내면 같은 번지 일반 필지의 건물이 임야에 붙는다.
        없음 = ('{"response":{"header":{"resultCode":"00","resultMsg":"NORMAL SERVICE"},'
              '"body":{"items":"","totalCount":"0"}}}')
        reg, urls = self._call(없음)
        self.assertIsNone(reg)
        self.assertTrue(urls and all("platGbCd=1" in u for u in urls), urls)
        _, urls = self._call(없음, pnu="4183031021100120000")
        self.assertTrue(urls and all("platGbCd=0" in u for u in urls), urls)

    def test_거절_응답은_없음이_아니라_오류다(self):
        # 키 미등록 등 게이트웨이 거절은 _type=json 이어도 XML 로 온다.
        거절 = ("<OpenAPI_ServiceResponse><cmmMsgHeader><errMsg>SERVICE ERROR</errMsg>"
              "<returnAuthMsg>SERVICE_KEY_IS_NOT_REGISTERED_ERROR</returnAuthMsg>"
              "<returnReasonCode>30</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>")
        with self.assertRaises(ValueError):
            self._call(거절)
        with self.assertRaises(RuntimeError):
            self._call('{"response":{"header":{"resultCode":"10","resultMsg":"잘못된 요청 파라메터"}}}')


class TransactionClassifyTests(unittest.TestCase):
    def test_classify_by_category_and_address(self):
        self.assertEqual(classify_transaction_kind("아파트", ""), "apart")
        self.assertEqual(classify_transaction_kind("", "... 오피스텔 ..."), "officetel")
        self.assertEqual(classify_transaction_kind("다세대주택", ""), "villa")
        self.assertEqual(classify_transaction_kind("대지", "토지 임야"), "land")
        self.assertEqual(classify_transaction_kind("기타", ""), "")

    def test_쉼표_라벨은_오피스텔이라는_뜻이_아니다(self):
        # '상가,오피스텔,근린시설' 은 검색 그룹 라벨이다. 라벨만 보고 오피스텔 API 를 부르면
        # 근린시설·공장에 오피스텔 시세가 붙는다. 주소에 오피스텔이 있을 때만 오피스텔이다.
        라벨 = "상가,오피스텔,근린시설"
        self.assertEqual(
            classify_transaction_kind(라벨, "경기도 화성시 향남읍 상신리 912 1층 101호"), "commercial")
        self.assertEqual(
            classify_transaction_kind(라벨, "서울특별시 강남구 테헤란로 1 (역삼동,역삼오피스텔) 5층 501호"),
            "officetel")
        self.assertEqual(classify_transaction_kind("오피스텔", "서울특별시 강남구 역삼동 1"), "officetel")

    def test_building_name_extracts_complex_from_parentheses(self):
        addr = "서울특별시 관악구 남부순환로234길 57-10 (봉천동,샤롯캐슬) [집합건물 29.28㎡]"
        self.assertEqual(_building_name(addr), "샤롯캐슬")

    def test_building_name_skips_bare_dong(self):
        # 괄호 안이 '봉천동' 하나뿐이면 단지명이 아니므로 비운다.
        self.assertEqual(_building_name("서울 관악구 (봉천동)"), "")

    def test_name_matches_normalizes_and_substring(self):
        row = {"aptNm": "해운대 송정 우림필유"}
        self.assertTrue(_name_matches(row, ("aptNm",), "해운대송정우림필유아파트"))
        self.assertFalse(_name_matches(row, ("aptNm",), "다른단지"))


class 필지매칭Tests(unittest.TestCase):
    """이름이 아니라 필지로 대조한다. 그리고 못 맞추면 **어디까지 좁혔는지** 밝힌다.

    법원이 쓰는 단지명과 국토부가 쓰는 단지명이 다르다 — `가산양우내안애애플` vs
    `가산양우내안에애플`(애/에), `달동엠타운` vs `달동 M타운`. 정규화로는 못 붙는다.
    반면 실거래 응답에는 행마다 `umdNm`·`jibun`이 있고 우리도 지오코딩 때 같은 것을
    받아 뒀다(활성 물건의 97%가 verified 등급으로 보유).
    """

    행 = [
        {"umdNm": "가산동", "jibun": "141-2", "mhouseNm": "가산양우내안에애플",
         "dealAmount": "40,000", "dealYear": "2026", "dealMonth": "7", "dealDay": "1"},
        {"umdNm": "가산동", "jibun": "999-9", "mhouseNm": "다른빌라",
         "dealAmount": "30,000", "dealYear": "2026", "dealMonth": "7", "dealDay": "2"},
        {"umdNm": "독산동", "jibun": "141-2", "mhouseNm": "남의동네같은지번",
         "dealAmount": "20,000", "dealYear": "2026", "dealMonth": "7", "dealDay": "3"},
    ]

    def _collect(self, parcel, building=""):
        rows, level = tx_mod._collect(
            "key", "op", "11545", ["202607"], building, ("mhouseNm",),
            cache={("op", "11545", "202607"): list(self.행)}, parcel=parcel)
        return [r["mhouseNm"] for r in rows], level

    def test_정규화주소에서_동과_지번을_뽑는다(self):
        self.assertEqual(tx_mod.parcel_key("가산동 141-2"), ("가산동", "141-2"))
        self.assertEqual(tx_mod.parcel_key("전라남도 목포시 달동 산 12"), ("달동", "산 12"))
        self.assertIsNone(tx_mod.parcel_key("서울특별시 강남구"))

    def test_같은_지번이라도_동이_다르면_남의_땅이다(self):
        # 한 시군구 안에 같은 지번이 동마다 있다. 지번만 대면 남의 거래를 붙인다.
        이름, 수준 = self._collect(("가산동", "141-2"))
        self.assertEqual(이름, ["가산양우내안에애플"])
        self.assertEqual(수준, "parcel")

    def test_이름이_한_글자_달라도_필지로_잡는다(self):
        이름, 수준 = self._collect(("가산동", "141-2"), building="가산양우내안애애플")
        self.assertEqual(수준, "parcel")
        self.assertEqual(이름, ["가산양우내안에애플"])

    def test_필지를_못_맞추면_이름으로_간다(self):
        이름, 수준 = self._collect(("가산동", "000-0"), building="가산양우내안에애플")
        self.assertEqual(수준, "name")

    def test_둘_다_못_맞추면_적어도_같은_동까지_좁힌다(self):
        """예전에는 여기서 시군구 전체를 '인근(법정동)'이라 부르며 내보냈다."""
        이름, 수준 = self._collect(("가산동", "000-0"))
        self.assertEqual(수준, "dong")
        self.assertNotIn("남의동네같은지번", 이름)

    def test_동조차_모르면_시군구_전체이고_그렇게_말한다(self):
        이름, 수준 = self._collect(None)
        self.assertEqual(수준, "sigungu")
        self.assertEqual(len(이름), 3)

    def test_읍면은_umdNm이_읍면_리로_온다(self):
        # 국토부는 읍·면 지역 법정동을 '양평읍 양근리' 로 준다. '양근리' 만 대면 0건이었다.
        # 리 이름은 면마다 겹치므로(용문면 양근리) 읍·면까지 댄다.
        행 = [
            {"umdNm": "양평읍 양근리", "jibun": "123", "mhouseNm": "그필지",
             "dealAmount": "20,000", "dealYear": "2026", "dealMonth": "7", "dealDay": "1"},
            {"umdNm": "양평읍 양근리", "jibun": "45", "mhouseNm": "같은리",
             "dealAmount": "21,000", "dealYear": "2026", "dealMonth": "7", "dealDay": "2"},
            {"umdNm": "용문면 양근리", "jibun": "123", "mhouseNm": "남의면",
             "dealAmount": "9,000", "dealYear": "2026", "dealMonth": "7", "dealDay": "3"},
        ]
        필지 = tx_mod.parcel_key("경기도 양평군 양평읍 양근리 123")
        self.assertEqual(필지, ("양평읍 양근리", "123"))

        def collect(parcel):
            rows, level = tx_mod._collect(
                "key", "op", "41830", ["202607"], "", ("mhouseNm",),
                cache={("op", "41830", "202607"): list(행)}, parcel=parcel)
            return [r["mhouseNm"] for r in rows], level

        self.assertEqual(collect(필지), (["그필지"], "parcel"))
        self.assertEqual(collect(("양평읍 양근리", "999")), (["그필지", "같은리"], "dong"))
        # 응답이 읍·면 없이 '양근리' 만 줘도 리끼리는 맞춘다.
        self.assertTrue(tx_mod._same_dong("양근리", "양평읍 양근리"))
        self.assertFalse(tx_mod._same_dong("용문면 양근리", "양평읍 양근리"))

    def test_괄호_밖_단지명도_뽑는다(self):
        # 법원 주소의 절반이 지번 형식이라 괄호만 보면 13%밖에 못 뽑았다
        self.assertEqual(
            _building_name("전라북도 군산시 소룡동 1323-13 동아아파트 107동 3층301호"),
            "동아아파트")


class TransactionSummaryTests(unittest.TestCase):
    def test_summarize_computes_stats_and_recent_sorted(self):
        rows = [
            {"aptNm": "가", "excluUseAr": "84.9", "dealAmount": "40,500",
             "floor": "17", "dealYear": "2026", "dealMonth": "6", "dealDay": "22"},
            {"aptNm": "가", "excluUseAr": "59.9", "dealAmount": "28,000",
             "floor": "3", "dealYear": "2026", "dealMonth": "7", "dealDay": "25"},
            {"aptNm": "가", "excluUseAr": "59.9", "dealAmount": "",  # 금액 없는 행은 제외
             "dealYear": "2026", "dealMonth": "5", "dealDay": "1"},
        ]
        summary = _summarize((rows, "parcel"), "sales", max_recent=12)
        self.assertTrue(summary["matched"])
        self.assertEqual(summary["match_level"], "parcel")
        self.assertEqual(summary["count"], 2)
        self.assertEqual(summary["min"], 28000)
        self.assertEqual(summary["max"], 40500)
        self.assertEqual(summary["avg"], 34250)
        # 최근 계약일 먼저
        self.assertEqual(summary["recent"][0]["date"], "2026-07-25")

    def test_summarize_rent_uses_deposit(self):
        rows = [{"deposit": "2,000", "monthlyRent": "50", "dealYear": "2026", "dealMonth": "6", "dealDay": "1"}]
        summary = _summarize((rows, "sigungu"), "rent", max_recent=12)
        self.assertFalse(summary["matched"])
        self.assertEqual(summary["match_level"], "sigungu")
        self.assertEqual(summary["min"], 2000)
        self.assertEqual(summary["recent"][0]["monthly"], 50)

    def test_deal_date_formats_parts(self):
        self.assertEqual(_deal_date({"dealYear": "2026", "dealMonth": "6", "dealDay": "3"}), "2026-06-03")
        self.assertEqual(_deal_date({"dealYear": "2026", "dealMonth": "6"}), "2026-06")
        self.assertEqual(_deal_date({}), "")

    def test_recent_months_wraps_year_boundary(self):
        months = _recent_months(3)
        self.assertEqual(len(months), 3)
        # 모두 YYYYMM 6자리
        self.assertTrue(all(len(m) == 6 and m.isdigit() for m in months))


class TransactionCacheTests(unittest.TestCase):
    def test_request_cached_reuses_same_key(self):
        # 같은 (op, 법정동, 월)은 한 번만 실제 호출하고 이후 캐시를 쓴다.
        calls = []
        original = tx_mod._request_rtms
        tx_mod._request_rtms = lambda key, op, lawd, ymd: calls.append((op, lawd, ymd)) or [{"x": ymd}]
        try:
            cache: dict = {}
            a = _request_cached("k", "OP", "11680", "202607", cache)
            b = _request_cached("k", "OP", "11680", "202607", cache)
            c = _request_cached("k", "OP", "11680", "202606", cache)
        finally:
            tx_mod._request_rtms = original
        self.assertEqual(a, b)              # 동일 결과 재사용
        self.assertEqual(len(calls), 2)     # 202607 한 번 + 202606 한 번
        self.assertEqual(c, [{"x": "202606"}])

    def test_request_cached_without_cache_calls_every_time(self):
        calls = []
        original = tx_mod._request_rtms
        tx_mod._request_rtms = lambda key, op, lawd, ymd: calls.append(1) or []
        try:
            _request_cached("k", "OP", "11680", "202607", None)
            _request_cached("k", "OP", "11680", "202607", None)
        finally:
            tx_mod._request_rtms = original
        self.assertEqual(len(calls), 2)


class LandUseZoneTests(unittest.TestCase):
    """용도지역 대표값 고르기.

    틀려도 에러가 안 난다. 그냥 쓸모없는 값이 화면에 뜬다."""

    def test_specific_zone_wins_over_broad_category(self):
        # '도시지역'은 틀린 말은 아니지만 너무 뭉뚱그려서 아무 정보가 안 된다.
        self.assertEqual(
            pick_primary_zone(["도시지역", "제2종일반주거지역", "지구단위계획구역"]),
            "제2종일반주거지역",
        )

    def test_specific_zone_wins_even_when_listed_last(self):
        # 순서에 기대면 안 된다. 사이트가 순서를 바꿔 줘도 같은 답이 나와야 한다.
        self.assertEqual(
            pick_primary_zone(["도시지역", "지구단위계획구역", "일반상업지역"]),
            "일반상업지역",
        )

    def test_falls_back_to_first_when_nothing_specific(self):
        # 구체적인 게 하나도 없으면 빈칸보다 뭐라도 보여주는 편이 낫다.
        self.assertEqual(pick_primary_zone(["도시지역", "지구단위계획구역"]), "도시지역")

    def test_empty_list_gives_empty_string(self):
        self.assertEqual(pick_primary_zone([]), "")


class OfficialPriceUnitTests(unittest.TestCase):
    """공시가격 붙일 호수 고르기.

    잘못 고르면 옆집 공시가격이 이 집 것으로 조용히 표시된다."""

    ROWS = [
        {"dongNm": "101동", "hoNm": "201호", "pblntfPc": "300000000"},
        {"dongNm": "102동", "hoNm": "201호", "pblntfPc": "500000000"},
    ]

    def test_picks_the_matching_dong(self):
        row = _pick_apart_unit(self.ROWS, "101동", "201호")
        self.assertEqual(row["pblntfPc"], "300000000")

    def test_matches_ignoring_non_digits(self):
        # 사이트는 '제101동'·'101'·'101동'을 섞어 준다. 숫자만 보고 맞춘다.
        row = _pick_apart_unit(self.ROWS, "제101동", "201")
        self.assertEqual(row["pblntfPc"], "300000000")

    def test_refuses_to_guess_when_dong_unknown_and_prices_differ(self):
        # 여기서 아무거나 고르면 옆집 가격이 붙는다. 모르면 비워두는 게 맞다.
        self.assertIsNone(_pick_apart_unit(self.ROWS, "", "201호"))

    def test_accepts_when_dong_unknown_but_prices_agree(self):
        rows = [dict(r, pblntfPc="300000000") for r in self.ROWS]
        row = _pick_apart_unit(rows, "", "201호")
        self.assertEqual(row["pblntfPc"], "300000000")

    def test_no_ho_means_no_match(self):
        self.assertIsNone(_pick_apart_unit(self.ROWS, "101동", ""))

    def test_글자_동은_글자로_가른다(self):
        # 숫자만 대면 '가동'·'나동' 이 둘 다 '' 라 나동 101호에 가동 값이 붙었다.
        rows = [
            {"dongNm": "가동", "hoNm": "101", "pblntfPc": "100000000"},
            {"dongNm": "나동", "hoNm": "101", "pblntfPc": "200000000"},
        ]
        dong, ho = _parse_unit_from_address("서울특별시 강북구 수유동 1-2 한빛빌라 나동 1층101호")
        self.assertEqual(dong, "나")
        self.assertEqual(_pick_apart_unit(rows, dong, ho)["pblntfPc"], "200000000")

    def test_지하_호는_지상_같은_번호와_가른다(self):
        # 숫자만 대면 지하 'B101' 과 지상 '101' 이 같아져 먼저 온 것을 집는다.
        rows = [
            {"dongNm": "", "hoNm": "101", "pblntfPc": "150000000"},
            {"dongNm": "", "hoNm": "B101", "pblntfPc": "60000000"},
        ]
        rows_b_first = list(reversed(rows))
        dong, ho = _parse_unit_from_address("서울특별시 강북구 수유동 1-2 한빛빌라 지하층 비101호")
        self.assertEqual(_pick_apart_unit(rows, dong, ho)["pblntfPc"], "60000000")
        dong, ho = _parse_unit_from_address("서울특별시 강북구 수유동 1-2 한빛빌라 1층 101호")
        self.assertEqual(_pick_apart_unit(rows_b_first, dong, ho)["pblntfPc"], "150000000")


if __name__ == "__main__":
    unittest.main()
