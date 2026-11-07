import unittest

from court_auction_crawler.geocoder import (
    _candidate_queries,
    _extract_building_hint,
    apply_swapped_eup_myeon,
    apply_dropped_eup_myeon,
    _lot_main_only,
    _district_only,
    _pnu_from_structure,
    _same_region,
    is_mappable_property,
    normalize_sido,
)


class IncheonSplitTests(unittest.TestCase):
    def test_split_districts_try_every_new_name(self):
        # 인천 2026-07 개편. 서해구·제물포구가 없어 구도심 약 500건이 대략 위치였다(11-08).
        self.assertIn("인천광역시 서해구 가좌동 123-4", _candidate_queries("인천광역시 서구 가좌동 123-4")[:4])
        queries = _candidate_queries("인천광역시 중구 항동7가 1-2 (항동7가)")[:4]
        self.assertIn("인천광역시 제물포구 항동7가 1-2", queries)
        self.assertIn("인천광역시 영종구 항동7가 1-2", queries)
        self.assertIn("인천광역시 제물포구 송림동 10", _candidate_queries("인천광역시 동구 송림동 10")[:4])


class GeocoderTests(unittest.TestCase):
    def test_candidate_queries_keep_specific_road_address(self):
        candidates = _candidate_queries(
            "서울특별시 관악구 남부순환로234길 57-10 2층202호 "
            "(봉천동,샤롯캐슬) [집합건물 철근콘크리트구조 29.28㎡]"
        )

        self.assertIn("서울특별시 관악구 남부순환로234길 57-10", candidates)
        self.assertNotIn("서울특별시 관악구 남부순환로234길", candidates)

    def test_candidate_queries_keep_specific_lot_address(self):
        candidates = _candidate_queries("경상북도 경주시 천군동 산266 [토지 임야 32992㎡]")

        self.assertEqual(candidates, ["경상북도 경주시 천군동 산266"])

    def test_candidate_queries_keep_numbered_dong_lot_address(self):
        candidates = _candidate_queries("부산광역시 서구 동대신동3가 446-4 [토지 대 66㎡]")

        self.assertEqual(candidates, ["부산광역시 서구 동대신동3가 446-4"])

    def test_candidate_queries_drop_administrative_area_only(self):
        self.assertEqual(_candidate_queries("경기도 성남시 분당구"), [])

    def test_same_region_accepts_road_result_when_parcel_is_short(self):
        item = {
            "address": {
                "parcel": "봉천동 1622-23",
                "road": "서울특별시 관악구 남부순환로234길 57-10 (봉천동,샤롯캐슬)",
            }
        }

        self.assertTrue(_same_region("서울특별시 관악구 남부순환로234길 57-10 2층202호", item))

    def test_same_region_normalizes_sido_aliases(self):
        renamed = {"address": {"parcel": "강원특별자치도 홍천군 화촌면 야시대리 694-2", "road": ""}}
        abbreviated = {"address": {"parcel": "서울특별시 도봉구 방학동 720", "road": ""}}
        other_region = {"address": {"parcel": "경상북도 경주시 천군동 266", "road": ""}}

        self.assertTrue(_same_region("강원도 홍천군 화촌면 야시대리 694-2", renamed))
        self.assertTrue(_same_region("서울 도봉구 방학로2길 27", abbreviated))
        self.assertFalse(_same_region("강원도 홍천군 화촌면 야시대리 694-2", other_region))

    def test_normalize_sido_maps_old_and_short_names(self):
        self.assertEqual(normalize_sido("강원도"), "강원")
        self.assertEqual(normalize_sido("강원특별자치도"), "강원")
        self.assertEqual(normalize_sido("전라북도"), "전북")
        self.assertEqual(normalize_sido("전북특별자치도"), "전북")
        self.assertEqual(normalize_sido("서울"), "서울")
        self.assertEqual(normalize_sido("서울특별시"), "서울")

    def test_candidate_queries_support_numbered_ga_dong(self):
        candidates = _candidate_queries("서울특별시 종로구 명륜3가 50-5 2층203호 [집합건물 29.98㎡]")

        self.assertIn("서울특별시 종로구 명륜3가 50-5", candidates)

    def test_pnu_from_structure_builds_19_digits(self):
        self.assertEqual(
            _pnu_from_structure({"level4LC": "5117034023", "level5": "694-2"}),
            "5117034023" + "1" + "0694" + "0002",
        )
        self.assertEqual(
            _pnu_from_structure({"level4LC": "4713025329", "level5": "산 266"}),
            "4713025329" + "2" + "0266" + "0000",
        )
        self.assertEqual(_pnu_from_structure({"level4LC": "", "level5": "1-2"}), "")
        self.assertEqual(_pnu_from_structure({"level4LC": "5117034023", "level5": ""}), "")

    def test_swap_eup_myeon_covers_promoted_names(self):
        # 법원은 승격 전 이름을, 지도는 승격 후 이름을 쓴다. 둘 다 던져야 지번이 잡힌다.
        self.assertEqual(
            apply_swapped_eup_myeon("충청북도 음성군 대소면 성본리 577-2"),
            "충청북도 음성군 대소읍 성본리 577-2",
        )
        self.assertEqual(
            apply_swapped_eup_myeon("전라남도 영암군 삼호읍 용당리 789"),
            "전라남도 영암군 삼호면 용당리 789",
        )
        # 읍면이 없는 주소는 건드리지 않는다
        self.assertEqual(apply_swapped_eup_myeon("서울특별시 도봉구 방학동 1-2"), "")
        # 도로명·리 이름은 바꾸지 않는다
        self.assertEqual(apply_swapped_eup_myeon("충청북도 청주시 서원구 산남동 1"), "")

    def test_drop_eup_myeon_covers_renamed_ones(self):
        # 승격이 아니라 개명된 경우(금수면→금수강산면)는 맞바꾸기로 못 잡는다
        self.assertEqual(
            apply_dropped_eup_myeon("경상북도 성주군 금수면 후평리 927-2"),
            "경상북도 성주군 후평리 927-2",
        )
        # 시도·시군구는 절대 빼지 않는다
        self.assertEqual(apply_dropped_eup_myeon("서울특별시 도봉구 방학동 1-2"), "")

    def test_candidate_queries_include_eup_myeon_swap(self):
        queries = _candidate_queries("충청북도 음성군 대소면 성본리 577-2 [토지 전 1809㎡]")
        # 상한(GEOCODER_MAX_QUERIES=4)에 잘리면 안 된다
        self.assertIn("충청북도 음성군 대소읍 성본리 577-2", queries[:4])

    def test_lot_main_only_drops_sub_number(self):
        # 새로 갈라진 필지는 지도에 없지만 본번은 있다
        self.assertEqual(
            _lot_main_only("경상북도 김천시 삼락동 891-171 [토지 전 1㎡]"),
            "경상북도 김천시 삼락동 891",
        )
        # 부번이 없으면 넓힐 것이 없다
        self.assertEqual(_lot_main_only("경상북도 김천시 삼락동 891"), "")

    def test_district_only_keeps_up_to_ri_or_dong(self):
        # 어업권은 지번이 아예 없다. 리 단위가 이 물건이 가질 수 있는 최선이다.
        self.assertEqual(
            _district_only("전라남도 완도군 고금면 상정리 상정 지선 [어업권 어류등양식]"),
            "전라남도 완도군 고금면 상정리",
        )
        self.assertEqual(
            _district_only("경상북도 김천시 삼락동 891-171"), "경상북도 김천시 삼락동"
        )
        # 리·동이 없으면 넓히지 않는다 — 시군구 단위 핀은 거짓말이다
        self.assertEqual(_district_only("서울특별시 도봉구 방학로2길 27"), "")

    def test_extract_building_hint(self):
        self.assertEqual(
            _extract_building_hint("인천광역시 중구 영종대로 196-26 1층105호 (운서동,응답하라1976)"),
            "응답하라1976",
        )
        self.assertEqual(
            _extract_building_hint(
                "인천광역시 서구 경서동 경서3구역도시개발지구25블록2로트 청라로데오시티포레안 16층1612호"
            ),
            "청라로데오시티포레안",
        )
        # 괄호가 법정동명뿐이면 건물명이 아니다
        self.assertEqual(_extract_building_hint("서울 도봉구 방학로2길 27 (방학동)"), "")
        # 괄호가 읍·면·리여도 마찬가지다
        self.assertEqual(_extract_building_hint("경기도 김포시 대곶면 대곶로 123 (석정리)"), "")
        # G12: 건물명이 없는 순수 토지에서 시도명이 새어나가면 같은 읍면의 모든 토지가
        # 한 점에 뭉친다. 빈 문자열이어야 폴백 자체를 포기한다.
        self.assertEqual(
            _extract_building_hint("전라남도 여수시 삼산면 덕촌리 1069 [토지 전 3498㎡]"), ""
        )
        self.assertEqual(
            _extract_building_hint("충청북도 음성군 대소면 삼호리 790 [토지 답 1058㎡]"), ""
        )

    def test_is_mappable_property_excludes_vehicles_and_ships(self):
        self.assertFalse(is_mappable_property("사용본거지 : 서울 도봉구 방학로2길 27", ""))
        self.assertFalse(is_mappable_property("서울 강남구 역삼동 123", "승용자동차"))
        self.assertFalse(is_mappable_property("경기 화성시 우정읍", "건설기계(덤프트럭)"))
        self.assertFalse(is_mappable_property("선적항 : 전라남도 완도군 완도읍 . [선박동력선 진솔호]", ""))
        self.assertFalse(is_mappable_property("소재지 : 전라남도 완도군 보길면 . [기타 동력선 제2화양호]", "기타"))
        self.assertTrue(is_mappable_property("서울특별시 중구 세종대로 110", "아파트"))


class VworldNedTests(unittest.TestCase):
    """브이월드 NED 거절(INCORRECT_KEY)을 '자료 없음' 으로 읽어 공시가격·토지이용계획이 한 달간 0건이었다
    (2026-08-31~09-30). 거절은 예외로, 자료 없음은 그대로 — 그리고 출처(Referer)를 붙인다."""

    def _get(self, body: str, domain: str = "http://127.0.0.1:4173"):
        import io, json  # noqa: E401
        from unittest import mock
        from court_auction_crawler import geocoder

        seen = {}

        def fake_urlopen(request, timeout, context):  # noqa: ARG001
            seen["headers"] = dict(request.header_items())
            seen["url"] = request.full_url
            return mock.MagicMock(__enter__=lambda s: io.BytesIO(body.encode()), __exit__=lambda *a: False)

        with mock.patch.object(geocoder, "urlopen", fake_urlopen), \
                mock.patch.object(geocoder, "env_value", lambda name: domain if name == "VWORLD_API_DOMAIN" else ""):
            result = geocoder.vworld_ned_get("https://api.vworld.kr/ned/data/x", {"pnu": "1"}, "landUses", timeout=1)
        return result, seen, json

    def test_거절은_예외다(self):
        with self.assertRaises(RuntimeError):
            self._get('{"landUses": {"resultCode": "INCORRECT_KEY", "resultMsg": "인증키 정보가 올바르지 않습니다."}}')

    def test_자료_없음은_그대로_돌려준다(self):
        result, _, _ = self._get('{"response": {"totalCount": "0", "resultCode": ""}}')
        self.assertEqual(result["response"]["totalCount"], "0")

    def test_출처를_붙이고_domain_인자는_안_보낸다(self):
        _, seen, _ = self._get('{"landUses": {"field": []}}')
        self.assertEqual(seen["headers"].get("Referer"), "http://127.0.0.1:4173")
        self.assertNotIn("domain=", seen["url"])


if __name__ == "__main__":
    unittest.main()
