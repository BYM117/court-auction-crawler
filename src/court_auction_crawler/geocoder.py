from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import ssl
from typing import Any
from urllib.parse import urlencode
from urllib.error import URLError
from urllib.request import Request, urlopen


BRACKET_RE = re.compile(r"\[[^\]]+]")
PAREN_RE = re.compile(r"\(([^)]*)\)")
UNIT_RE = re.compile(r"\b(?:제)?\d+\s*층\s*(?:제)?\d+[A-Za-z]?\s*호\b")
AREA_RE = re.compile(r"\b\d+(?:\.\d+)?\s*㎡")
ROAD_CORE_RE = re.compile(
    r"^(.+?(?:로|길|대로|번길|순환로|중앙로|해안로|산업로|테크노밸리로|국회단지길|국회단지\d+길)\s+\d+(?:-\d+)?)\b"
)
# 명륜3가·종로1가처럼 '동' 없이 숫자+가로 끝나는 법정동도 지번 코어로 인정한다.
LOT_CORE_RE = re.compile(r"^(.+?(?:읍|면|동(?:\d+가)?|\d+가|리)\s+산?\s*\d+(?:-\d+)?)\b")

# 법원 주소는 구명칭(강원도·전라북도)·약칭(서울)이 흔한데 VWorld는 현행
# 공식 명칭을 반환하므로, 시도 비교는 정규화를 거쳐야 한다.
SIDO_ALIASES = {
    "서울": ("서울", "서울시", "서울특별시"),
    "부산": ("부산", "부산시", "부산광역시"),
    "대구": ("대구", "대구시", "대구광역시"),
    "인천": ("인천", "인천시", "인천광역시"),
    # 광주광역시와 전라남도는 전남광주통합특별시로 합쳐졌다. 지도 API가 통합명으로
    # 답하는데 우리가 옛 이름과 비교하면 멀쩡한 좌표를 지역 불일치로 버리게 된다.
    # 셋을 한 정규형으로 묶어 두 이름 모두 통과시킨다(시군구까지 비교하므로 안전).
    "전남광주": ("광주", "광주시", "광주광역시", "전남", "전라남도", "전남광주통합특별시"),
    "대전": ("대전", "대전시", "대전광역시"),
    "울산": ("울산", "울산시", "울산광역시"),
    "세종": ("세종", "세종시", "세종특별자치시"),
    "경기": ("경기", "경기도"),
    "강원": ("강원", "강원도", "강원특별자치도"),
    "충북": ("충북", "충청북도"),
    "충남": ("충남", "충청남도"),
    "전북": ("전북", "전라북도", "전북특별자치도"),
    "경북": ("경북", "경상북도"),
    "경남": ("경남", "경상남도"),
    "제주": ("제주", "제주도", "제주특별자치도"),
}
_SIDO_CANONICAL = {alias: canonical for canonical, aliases in SIDO_ALIASES.items() for alias in aliases}

# 자동차·중기 등 동산 경매의 주소는 물건 위치가 아니라 사용본거지라서
# 지도에 올리면 오해를 부른다. 지오코딩과 지도 노출 대상에서 제외한다.
MOVABLE_CATEGORY_KEYWORDS = (
    "자동차", "승용", "승합", "화물", "차량", "중기", "건설기계",
    "덤프", "지게차", "굴삭기", "선박", "항공기",
)


def normalize_sido(token: str) -> str:
    return _SIDO_CANONICAL.get(str(token or "").strip(), str(token or "").strip())


MOVABLE_ADDRESS_KEYWORDS = ("사용본거지", "선적항", "[선박", "동력선", "어선", "부선", "예인선")


def is_mappable_property(address: str, category: str = "") -> bool:
    address_text = str(address or "")
    if any(word in address_text for word in MOVABLE_ADDRESS_KEYWORDS):
        return False
    category_text = str(category or "")
    return not any(word in category_text for word in MOVABLE_CATEGORY_KEYWORDS)


@dataclass(slots=True)
class GeocodeResult:
    lat: float
    lng: float
    pnu: str = ""
    normalized_address: str = ""
    query: str = ""
    source: str = "address"
    quality: str = "verified"


def normalize_auction_address(address: str) -> str:
    text = str(address or "").strip()
    text = re.sub(r"^\s*(사용본거지|소재지|물건소재지)\s*:\s*", "", text)
    text = BRACKET_RE.sub(" ", text)
    text = UNIT_RE.sub(" ", text)
    text = AREA_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def geocode_address(address: str) -> GeocodeResult | None:
    key = env_value("VWORLD_API_KEY") or env_value("PUBLIC_DATA_SERVICE_KEY")
    if not key:
        return None

    max_queries = int(env_value("GEOCODER_MAX_QUERIES") or "4")
    queries = _candidate_queries(address)[:max_queries]
    for query in queries:
        for category in ("PARCEL", "ROAD"):
            try:
                item = _request_vworld_address(key, query, category)
            except (TimeoutError, OSError, URLError, json.JSONDecodeError):
                continue
            point = item.get("point") if isinstance(item, dict) else None
            if not point or not point.get("x") or not point.get("y"):
                continue
            # 원본이 아니라 실제로 물어본 쿼리와 비교한다. 시도·시군구를 우리가
            # 일부러 통합·개명한 경우 원본과 대면 늘 불일치가 되어 버려진다.
            if not _same_region(query, item):
                continue
            return GeocodeResult(
                lat=float(point["y"]),
                lng=float(point["x"]),
                pnu=str(item.get("id") or "") if re.fullmatch(r"\d{19}", str(item.get("id") or "")) else "",
                normalized_address=str(item.get("address", {}).get("parcel") or item.get("address", {}).get("road") or query),
                query=query,
                source="address",
                quality="verified",
            )

    # 검색 API가 놓치는 주소를 좌표 변환(getcoord) API로 한 번 더 시도한다.
    # 매칭 엔진이 달라 회수율이 올라가고, 법정동코드로 PNU도 조립할 수 있다.
    for query in queries:
        for category in ("PARCEL", "ROAD"):
            result = _try_getcoord(key, query, category, query)
            if result:
                return result

    # 지번이 없는 블록·로트형 주소는 건물명 장소 검색으로 근사 좌표라도 확보한다.
    # 건물명이 없으면(순수 토지·어업권·건설기계) 범위를 넓혀 근사 핀을 만든다.
    return _try_place_search(key, address) or _try_coarse_address(key, address)


def _try_getcoord(key: str, query: str, category: str, address: str) -> GeocodeResult | None:
    try:
        payload = _request_vworld_getcoord(key, query, category)
    except (TimeoutError, OSError, URLError, json.JSONDecodeError):
        return None
    result = payload.get("result") if isinstance(payload, dict) else None
    point = (result or {}).get("point") or {}
    if not point.get("x") or not point.get("y"):
        return None
    refined = payload.get("refined") or {}
    refined_text = str(refined.get("text") or "")
    if not _matches_region(address, [refined_text]):
        return None
    return GeocodeResult(
        lat=float(point["y"]),
        lng=float(point["x"]),
        pnu=_pnu_from_structure(refined.get("structure") or {}),
        normalized_address=refined_text or query,
        query=query,
        source="address",
        quality="verified",
    )


def _lot_main_only(address: str) -> str:
    """지번의 부번을 떼어 본번만 남긴다. 해당 없으면 빈 문자열.

    891-171처럼 새로 갈라진 필지는 지도에 아직 없지만 본번 891은 있다.
    같은 본번은 바로 옆 필지라 오차가 수십 m다.
    """
    core = _extract_lot_core(address)
    if not core:
        return ""
    stripped = re.sub(r"(\d+)-\d+\s*$", r"\1", core)
    return stripped if stripped != core else ""


def _district_only(address: str) -> str:
    """리·동까지만 남기고 뒤를 버린다. 해당 없으면 빈 문자열.

    어업권('상정리 상정 지선')이나 건설기계처럼 **애초에 지번이 없는 물건**이 있다.
    못 찾은 게 아니라 없는 것이라, 리 단위가 이 물건이 가질 수 있는 가장 정확한 위치다.

    **법정동은 지번 앞에만 온다.** 숫자가 섞인 토막을 지나쳐 계속 찾으면 건물 동을
    집는다 — `탁옥로74번길 3 202동` 에서 `202동` 을 리 단위라고 내놓았다. 지번을
    만나면 멈추고, 거기까지 못 찾았으면 도로명주소의 괄호를 읽는 `legal_dong` 에
    맡긴다(`(심곡동,한국아파트)` → `인천광역시 서구 심곡동`).
    """
    parts = normalize_auction_address(address).split()
    for i, part in enumerate(_before_lot_number(normalize_auction_address(address))):
        if i >= 2 and len(part) >= 2 and part[-1] in ("리", "동", "가"):
            return " ".join(parts[: i + 1]) if i + 1 >= 3 else ""
    dong = legal_dong(address)
    return " ".join([*parts[:2], dong]) if dong and len(parts) >= 2 else ""


def _try_coarse_address(key: str, address: str) -> GeocodeResult | None:
    """지번이 정확히 안 잡히면 범위를 넓혀 가며 정직한 근사 핀을 만든다.

    핀을 없애는 것은 답이 아니다. 다만 **어디까지 맞는 핀인지 밝힌다** —
    source='lot'(옆 필지) · 'district'(리 단위), quality는 둘 다 approximate다.
    PNU는 절대 싣지 않는다. 옆 필지의 PNU를 그대로 쓰면 공시가격·건축물대장·
    실거래가가 남의 땅 것으로 채워진다.
    """
    for source, narrowed in (("lot", _lot_main_only(address)), ("district", _district_only(address))):
        if not narrowed:
            continue
        # _candidate_queries는 행정구역만 있는 쿼리를 일부러 버린다(지번 검색의 정책).
        # 여기는 마지막 수단이라 그 필터를 우회하되, 이름 보정은 똑같이 얹는다.
        variants = [
            narrowed,
            apply_merged_sido(narrowed),
            apply_swapped_eup_myeon(narrowed),
            apply_dropped_eup_myeon(narrowed),
        ]
        seen: set[str] = set()
        for query in [q for q in variants if q and not (q in seen or seen.add(q))]:
            for category in ("PARCEL", "ROAD"):
                try:
                    item = _request_vworld_address(key, query, category)
                except (TimeoutError, OSError, URLError, json.JSONDecodeError):
                    continue
                point = item.get("point") if isinstance(item, dict) else None
                if not point or not point.get("x") or not point.get("y"):
                    continue
                if not _same_region(query, item):
                    continue
                return GeocodeResult(
                    lat=float(point["y"]),
                    lng=float(point["x"]),
                    pnu="",
                    normalized_address=str(
                        item.get("address", {}).get("parcel") or item.get("address", {}).get("road") or query
                    ),
                    query=query,
                    source=source,
                    quality="approximate",
                )
        # 주소 검색은 지번이 있어야 답한다. `인천광역시 서구 가좌동` 처럼 동까지만
        # 물으면 빈손이고, 본번만 붙이면 **다른 시도의 같은 이름 동**이 온다
        # (`서구 가좌동 146` → 고양시 일산서구 가좌동 485-2). 장소 검색은 동 이름만으로도
        # 그 동 안의 지점을 돌려주므로 마지막에 그것으로 한 번 더 건진다.
        if source == "district":
            try:
                items = _request_vworld_search_items(key, narrowed, request_type="PLACE", size=5)
            except (TimeoutError, OSError, URLError, json.JSONDecodeError):
                items = []
            for item in items:
                point = item.get("point") if isinstance(item, dict) else None
                if not point or not point.get("x") or not point.get("y"):
                    continue
                if not _same_region(narrowed, item):
                    continue
                return GeocodeResult(
                    lat=float(point["y"]),
                    lng=float(point["x"]),
                    pnu="",
                    normalized_address=str(item.get("address", {}).get("parcel") or narrowed),
                    query=narrowed,
                    source="district",
                    quality="approximate",
                )
    return None


def _try_place_search(key: str, address: str) -> GeocodeResult | None:
    """신규 분할 필지처럼 주소 검색이 모르는 물건을 건물명 장소 검색으로 구제한다.

    시군구+법정동까지 붙인 쿼리를 먼저 시도하고, 같은 지역 결과 중에서
    주소의 동 표기(비동→B동 등)와 맞는 항목을 우선 고른다.
    """
    building = _extract_building_hint(address)
    if not building:
        return None
    normalized = normalize_auction_address(address)
    tokens = re.sub(r"\s+", " ", PAREN_RE.sub(" ", normalized)).strip().split()
    queries: list[str] = []
    for width in (3, 2):
        query = " ".join([*tokens[:width], building]).strip()
        if query and query not in queries:
            queries.append(query)

    dong_variants = _extract_building_dong_variants(address)
    for query in queries:
        try:
            items = _request_vworld_search_items(key, query, request_type="PLACE", size=5)
        except (TimeoutError, OSError, URLError, json.JSONDecodeError):
            continue
        candidates = [
            item
            for item in items
            if isinstance(item, dict)
            and (item.get("point") or {}).get("x")
            and (item.get("point") or {}).get("y")
            and _same_region(address, item)
        ]
        if not candidates:
            continue
        picked = next(
            (item for item in candidates if any(v in str(item.get("title") or "") for v in dong_variants)),
            candidates[0],
        )
        point = picked["point"]
        return GeocodeResult(
            lat=float(point["y"]),
            lng=float(point["x"]),
            pnu="",
            normalized_address=str(picked.get("address", {}).get("parcel") or picked.get("address", {}).get("road") or query),
            query=query,
            source="building",
            quality="approximate",
        )
    return None


# 건물 동 표기(비동, 에이동, 107동)를 장소검색 결과 제목과 대조하기 위한 변환표.
_DONG_LATIN = {
    "에이": "A", "비": "B", "씨": "C", "디": "D", "이": "E", "에프": "F",
    "지": "G", "에이치": "H", "아이": "I", "제이": "J", "케이": "K",
    "엘": "L", "엠": "M", "엔": "N",
}
BUILDING_DONG_RE = re.compile(r"(?:^|\s)(?:제)?([0-9]+|[가-힣]{1,2}|[A-Za-z])동(?=\s|$)")


def _extract_building_dong_variants(address: str) -> list[str]:
    normalized = normalize_auction_address(address)
    without_paren = PAREN_RE.sub(" ", normalized)
    matches = BUILDING_DONG_RE.findall(without_paren)
    if not matches:
        return []
    token = matches[-1]
    variants = [f"{token}동"]
    latin = _DONG_LATIN.get(token)
    if latin:
        variants.append(f"{latin}동")
    return variants


def _pnu_from_structure(structure: dict[str, Any]) -> str:
    """getcoord refined 구조에서 PNU(법정동코드10+산1+본번4+부번4)를 결정적으로 조립한다."""
    code = str(structure.get("level4LC") or "").strip()
    if not re.fullmatch(r"\d{10}", code):
        return ""
    parcel = str(structure.get("level5") or "").strip()
    match = re.fullmatch(r"(산)?\s*(\d{1,4})(?:-(\d{1,4}))?", parcel)
    if not match:
        return ""
    mountain = "2" if match.group(1) else "1"
    main = match.group(2).zfill(4)
    sub = (match.group(3) or "0").zfill(4)
    return f"{code}{mountain}{main}{sub}"


def _extract_building_hint(address: str) -> str:
    normalized = normalize_auction_address(address)
    # "(운서동,응답하라1976)" 같은 괄호의 마지막 항목이 건물명인 경우가 많다.
    paren_groups = PAREN_RE.findall(normalized)
    for group in reversed(paren_groups):
        candidate = group.split(",")[-1].strip()
        if len(candidate) >= 3 and not re.fullmatch(r"[가-힣]{1,3}(?:동|읍|면|리)", candidate):
            return candidate
    # 블록·로트형/신규 필지 주소는 지번 대신 건물명이 위치 단서다.
    # 동 표기(107동·비동·에이동)와 행정구역명(당하동·삼산면·전라남도)은 건물명이 아니므로
    # 건너뛴다. '도'를 빼면 순수 토지 주소에서 맨 앞 시도명까지 흘러가 가짜 좌표가 된다(G12).
    without_paren = re.sub(r"\s+", " ", PAREN_RE.sub(" ", normalized)).strip()
    for token in reversed(without_paren.split()):
        if re.search(r"(?:층|호)$", token) or re.fullmatch(r"(?:제)?(?:\d+[A-Za-z가-힣]?|[가-힣]{1,2}|[A-Za-z])동", token):
            continue
        if (
            len(token) >= 3
            and re.search(r"[가-힣]{3,}", token)
            and not re.search(r"(?:시|도|군|구|읍|면|동|리|로|길)$", token)
        ):
            return token
    return ""


# 행정구역 개편으로 광주광역시와 전라남도가 전남광주통합특별시로 합쳐졌다.
# 법원경매정보는 옛 이름을 그대로 주고 지도 API는 새 이름만 받아, 이 두 지역
# 지오코딩이 통째로 실패했다(광주 44%, 전남 25.5%가 좌표 없음).
# 옛 이름도 남겨 두 이름을 모두 시도한다.
MERGED_SIDO = (
    ("광주광역시", "전남광주통합특별시"),
    ("전라남도", "전남광주통합특별시"),
    ("전남 ", "전남광주통합특별시 "),
)


# 행정구역 개편으로 이름이 바뀌거나 갈라져 나온 시군구. 법원경매정보는 옛 이름을
# 그대로 준다. 같은 '서구'·'남구'가 여러 시도에 있으므로 반드시 시도와 짝지어 판단한다.
# 갈라진 곳은 새 이름을 다 던진다 — 인천 2026-07 개편: 서구 → 서해구·검단구, 중구 → 제물포구(내륙)·
# 영종구, 동구 → 제물포구. 서해구·제물포구가 빠져 있어 인천 구도심 약 500건이 대략 위치에 머물렀다(11-08).
# 갈라진 경우 옛 이름이 여전히 맞는 물건도 있어 원본도 그대로 시도한다.
RENAMED_SIGUNGU = {
    ("인천", "남구"): ("미추홀구",),
    ("인천", "서구"): ("서해구", "검단구"),
    ("인천", "중구"): ("제물포구", "영종구"),
    ("인천", "동구"): ("제물포구",),
}


def apply_dropped_eup_myeon(address: str) -> str:
    """읍면 토큰을 빼고 시군구+리로 만든다. 해당 없으면 빈 문자열.

    승격(대소면→대소읍)이 아니라 **아예 개명·전환**된 경우는 맞바꾸기로 못 잡는다.
    읍면을 빼면 지도가 새 이름으로 찾아 준다.

        경상북도 성주군 금수면 후평리 927-2 → 없음
        경상북도 성주군 후평리 927-2        → 금수강산면 후평리 927-2 (지번 일치)

    같은 시군구 안에 이름이 같은 리가 둘 있으면 엉뚱한 곳이 잡힐 수 있다. 법정동명은
    시군구 안에서 좀처럼 겹치지 않고, 겹치더라도 _same_region이 시도·시군구는 막는다.
    """
    parts = str(address or "").split()
    # 시도(0)·시군구(1)는 절대 빼지 않는다. 읍면은 보통 2번째 자리다.
    for i, part in enumerate(parts[:4]):
        if i >= 2 and len(part) >= 2 and part[-1] in ("읍", "면"):
            return " ".join([*parts[:i], *parts[i + 1:]])
    return ""


def apply_renamed_sigungu(address: str) -> list[str]:
    """옛 시군구명을 새 이름(들)로 바꾼다. 해당 없으면 빈 목록."""
    parts = str(address or "").split()
    if len(parts) < 3:
        return []
    return [" ".join([parts[0], renamed, *parts[2:]])
            for renamed in RENAMED_SIGUNGU.get((normalize_sido(parts[0]), parts[1]), ())]


def apply_swapped_eup_myeon(address: str) -> str:
    """읍↔면 승격으로 어긋난 이름을 바꾼다. 해당 없으면 빈 문자열.

    법원경매정보는 승격 전 이름(대소면)을 그대로 주고 지도 API는 새 이름(대소읍)만
    안다. 시도·시군구와 같은 병인데 여기는 읍면이라 RENAMED_SIGUNGU가 못 잡는다.
    승격은 계속 일어나므로 목록을 두지 않고 두 이름을 다 던진다.

        충청북도 음성군 대소면 성본리 577-2  → 없음
        충청북도 음성군 대소읍 성본리 577-2  → 36.962750, 127.528336 (지번 일치)
    """
    parts = str(address or "").split()
    # 시도·시군구를 지나 읍면이 나오는 자리만 본다. 리·동·도로명은 건드리지 않는다.
    for i, part in enumerate(parts[:4]):
        if len(part) >= 2 and part[-1] in ("읍", "면"):
            swapped = part[:-1] + ("면" if part[-1] == "읍" else "읍")
            return " ".join([*parts[:i], swapped, *parts[i + 1:]])
    return ""


def apply_merged_sido(address: str) -> str:
    """옛 시도명으로 시작하는 주소를 통합 시도명으로 바꾼다. 해당 없으면 그대로."""
    text = str(address or "")
    for old_name, new_name in MERGED_SIDO:
        if text.startswith(old_name):
            return new_name + text[len(old_name):]
    return text


def _candidate_queries(address: str) -> list[str]:
    normalized = normalize_auction_address(address)
    candidates = [normalized]
    # 통합 시도명 후보를 옛 이름보다 앞에 둔다. 후보 수에 상한이 있어 뒤에 두면
    # 정작 유일하게 통하는 이름이 잘려나간다.
    merged = apply_merged_sido(normalized)
    if merged != normalized:
        candidates.insert(0, merged)
    without_paren = PAREN_RE.sub(" ", normalized)
    without_paren = re.sub(r"\s+", " ", without_paren).strip()
    candidates.append(without_paren)
    merged_wp = apply_merged_sido(without_paren)
    if merged_wp != without_paren:
        candidates.append(merged_wp)
    # 읍면 승격 이름은 후보 상한에 잘리지 않게 시군구 개명보다 앞에 둔다. 지번 검색은
    # 읍면 이름이 어긋나면 통째로 실패해서, 이게 없으면 그 면의 토지가 전부 폴백으로 샌다.
    for value in (normalized, without_paren):
        swapped = apply_swapped_eup_myeon(value)
        if swapped:
            candidates.append(swapped)
    # 읍면이 개명된 경우는 맞바꾸기로 안 잡힌다. 토큰을 빼서 한 번 더 던진다.
    for value in (normalized, without_paren):
        dropped = apply_dropped_eup_myeon(value)
        if dropped:
            candidates.append(dropped)
    # 옛 시군구명은 원본 뒤에 둔다. 갈라져 나간 경우 옛 이름이 여전히 맞는 물건이 있다.
    # 괄호 뺀 쪽을 먼저 — 새 이름이 둘이면 후보 상한(4)에 괄호 붙은 쪽만 남는다.
    for value in (without_paren, normalized):
        candidates.extend(apply_renamed_sigungu(value))

    for value in (merged, merged_wp, normalized, without_paren):
        road_core = _extract_road_core(value)
        if road_core:
            candidates.append(road_core)
        lot_core = _extract_lot_core(value)
        if lot_core:
            candidates.append(lot_core)

    seen: set[str] = set()
    return [
        value
        for value in candidates
        if value and _is_specific_query(value) and not (value in seen or seen.add(value))
    ]


def _extract_road_core(address: str) -> str:
    match = ROAD_CORE_RE.search(address)
    return re.sub(r"\s+", " ", match.group(1)).strip() if match else ""


def _extract_lot_core(address: str) -> str:
    match = LOT_CORE_RE.search(address)
    if not match:
        return ""
    return re.sub(r"\s+", " ", match.group(1)).replace("산 ", "산").strip()


def _is_specific_query(query: str) -> bool:
    return bool(_extract_road_core(query) or _extract_lot_core(query))


def _request_vworld_address(key: str, query: str, category: str) -> dict[str, Any]:
    return _request_vworld_search(key, query, request_type="ADDRESS", category=category)


def _request_vworld_search(
    key: str,
    query: str,
    request_type: str = "ADDRESS",
    category: str | None = None,
) -> dict[str, Any]:
    items = _request_vworld_search_items(key, query, request_type=request_type, category=category, size=1)
    return items[0] if items else {}


def _request_vworld_search_items(
    key: str,
    query: str,
    request_type: str = "ADDRESS",
    category: str | None = None,
    size: int = 1,
) -> list[dict[str, Any]]:
    params = {
        "service": "search",
        "request": "search",
        "version": "2.0",
        "crs": "EPSG:4326",
        "size": str(size),
        "page": "1",
        "type": request_type,
        "format": "json",
        "query": query,
        "key": key,
    }
    if category:
        params["category"] = category
    payload = _request_vworld("https://api.vworld.kr/req/search", params)
    items = payload.get("response", {}).get("result", {}).get("items", []) or []
    return [item for item in items if isinstance(item, dict)]


def _request_vworld_getcoord(key: str, address: str, category: str) -> dict[str, Any]:
    params = {
        "service": "address",
        "request": "getcoord",
        "version": "2.0",
        "crs": "EPSG:4326",
        "type": category,
        "address": address,
        "refine": "true",
        "simple": "false",
        "format": "json",
        "key": key,
    }
    payload = _request_vworld("https://api.vworld.kr/req/address", params)
    return payload.get("response", {}) or {}


def _request_vworld(base_url: str, params: dict[str, str]) -> dict[str, Any]:
    domain = env_value("VWORLD_API_DOMAIN")
    if domain:
        params = {**params, "domain": domain}
    url = f"{base_url}?{urlencode(params)}"
    request = Request(url, headers={"User-Agent": "court-auction-crawler/0.1"})
    timeout = float(env_value("GEOCODER_TIMEOUT") or "3")
    with urlopen(request, timeout=timeout, context=ssl_context()) as response:
        return json.loads(response.read().decode("utf-8"))


def ssl_context() -> ssl.SSLContext | None:
    """정부 API를 부르는 모듈들이 함께 쓴다.

    building_registry·land_use·official_price·transactions 에 각각 복사돼 있었는데
    land_use 판본에만 GEOCODER_INSECURE_SSL 탈출구가 빠져 있었다. 한 곳으로 모은다.
    """
    if env_value("GEOCODER_INSECURE_SSL") == "1":
        return ssl._create_unverified_context()
    try:
        # macOS 기본 파이썬은 CA 번들이 비어 있어 검증에 실패하는 경우가 있다.
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return None


# 법정동을 뽑는다. **법정동은 지번 앞에 오고 건물 동은 지번 뒤에 온다** — 이 위치
# 규칙이 글자수 규칙보다 안전하다. 글자수로 거르면 '가좌동'·'강제동' 같은 진짜
# 법정동까지 건물 동으로 오인한다.
_ADMIN_TAIL_RE = re.compile(r"^[가-힣]+(?:동|리|가|읍|면)$")
# 도로명주소의 괄호는 `(법정동, 건물명)` 순서다. **쉼표 앞만** 본다. 통째로 뒤지면
# `(연동,신제주연동트리플시티)` 에서 건물명 조각 `신제주연동` 을 법정동으로 집는다.
# `연동`·`외동` 처럼 두 자짜리 법정동도 있으므로 한 자 이상이면 받는다.
_PAREN_DONG_RE = re.compile(r"\(\s*([가-힣]+(?:동|리|가))\s*[,)]")
_ROAD_PART_RE = re.compile(r"[가-힣]+\d*(?:번길|로|길)")     # 족동2길 · 대산로247번길


def _before_lot_number(text: str) -> list[str]:
    """지번을 만나기 전까지의 토막들. 법정동은 지번 앞에만 온다."""
    tokens: list[str] = []
    for token in str(text or "").split():
        if any(ch.isdigit() for ch in token):
            break
        tokens.append(token)
    return tokens


def legal_dong(text: str) -> str | None:
    """주소에서 법정동/리만 골라낸다. 못 고르면 None(=비교하지 않는다).

    **숫자를 만나면 토막 자체를 버린다.** 첫 숫자 앞에서 문자열을 자르면 없던
    단어가 생긴다 — `루원시티공동2블록` 이 `루원시티공동` 이 되어 법정동으로
    뽑혔다. 길이로는 못 거른다. 진짜 법정동에도 `등억알프스리`(6자)가 있다.
    """
    cleaned = _ROAD_PART_RE.sub(" ", str(text or ""))
    head = _before_lot_number(cleaned)
    for token in reversed(head):
        if _ADMIN_TAIL_RE.match(token):
            return token
    match = _PAREN_DONG_RE.search(str(text or ""))
    return match.group(1) if match else None


def same_place(left: str, right: str) -> bool | None:
    """두 주소가 같은 법정동인가. 판단 못 하면 None.

    **읍·면은 리의 상위 단위라 비교하지 않는다.** 도로명주소에는 리가 없어 면까지만
    잡히는데(`곤명면 막골길 267`), 이것을 `금성리`와 맞대면 멀쩡한 좌표가 틀린 것으로
    잡힌다 — 금성리가 곤명면 안에 있을 수 있다.
    """
    x, y = legal_dong(left), legal_dong(right)
    if not x or not y:
        return None
    if x == y:
        return True
    upper = lambda s: s.endswith(("읍", "면"))       # noqa: E731
    leaf = lambda s: s.endswith(("리", "동", "가"))  # noqa: E731
    if (upper(x) and leaf(y)) or (leaf(x) and upper(y)):
        return None
    trim = lambda s: re.sub(r"(동|리|가|읍|면)$", "", s)  # noqa: E731
    return trim(x) == trim(y) or trim(x) == y or x == trim(y)


def _same_region(address: str, item: dict[str, Any]) -> bool:
    address_payload = item.get("address") if isinstance(item.get("address"), dict) else {}
    return _matches_region(
        address,
        [
            str(item.get("title") or ""),
            str(address_payload.get("road") or ""),
            str(address_payload.get("parcel") or ""),
        ],
    )


def _matches_region(address: str, returned_texts: list[str]) -> bool:
    source_parts = normalize_auction_address(address).split()
    if len(source_parts) < 2:
        return False
    # 시도·시군구만 보면 얕다. '경상남도 하동군 고전면'을 물었는데 '고전면 고하리'가
    # 와도 통과해 **다른 리의 좌표가 verified로 박힌다**(실측 55건). 양쪽이 모두
    # 법정동을 말하고 그것이 다르면 거른다. 한쪽이 못 말하면(도로명주소·읍면까지만)
    # 판단하지 않고 기존대로 둔다.
    #
    # 거부는 **항목 단위**여야 한다. 줄마다 따로 보면 동을 말하지 않는 줄 하나가
    # 항목 전체를 통과시킨다 — 장소검색 결과의 road 가 비어 있어서 `서구 영동빌라`가
    # 가좌동 대신 심곡동에 찍힌 채로 들어왔다. 한 줄이라도 다른 동을 말하면 버린다.
    if any(same_place(address, str(t or "")) is False for t in returned_texts):
        return False
    for returned in returned_texts:
        returned_parts = str(returned or "").split()
        if (
            len(returned_parts) >= 2
            and normalize_sido(source_parts[0]) == normalize_sido(returned_parts[0])
            and source_parts[1] == returned_parts[1]
        ):
            return True
    return False


def env_value(name: str) -> str:
    value = os.getenv(name)
    if value:
        return value

    for env_path in (Path.cwd() / ".env", Path.cwd().parent / ".env"):
        if not env_path.exists():
            continue
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if not line or line.lstrip().startswith("#") or "=" not in line:
                continue
            key, raw = line.split("=", 1)
            if key.strip() == name:
                return raw.strip().strip("\"'")
    return ""


def vworld_ned_get(url: str, params: dict[str, str], bucket: str, *, timeout: float) -> dict[str, Any]:
    """브이월드 NED(공시가격·토지이용계획) 조회. 거절은 예외로 올린다 — '자료 없음' 과 가르기 위해서다.

    2026-08-31 무렵부터 NED 는 요청 출처(Referer)가 없으면 멀쩡한 키도 `INCORRECT_KEY` 로 거절하고,
    `domain` 인자를 같이 보내면 들쭉날쭉 거절한다(09-30 실측: 출처만 → 매번 성공, 둘 다 → 섞임).
    그래서 출처만 붙인다. 우리는 이 거절을 '행 없음' 으로 읽어 한 달간 전부 miss 로 저장했다(함정 ④).
    정말 자료가 없으면 `{"response": {"totalCount": "0", "resultCode": ""}}` 로 와서 bucket 이 없다."""
    headers = {"User-Agent": "court-auction-crawler/0.1"}
    referer = env_value("VWORLD_API_DOMAIN")
    if referer:
        headers["Referer"] = referer
    request = Request(f"{url}?{urlencode(params)}", headers=headers)
    with urlopen(request, timeout=timeout, context=ssl_context()) as response:
        payload = json.loads(response.read().decode("utf-8"))
    part = (payload or {}).get(bucket)
    if isinstance(part, dict) and part.get("resultCode"):
        raise RuntimeError(f"브이월드 거절 {part.get('resultCode')}: {part.get('resultMsg', '')}")
    return payload
