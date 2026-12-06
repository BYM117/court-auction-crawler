from __future__ import annotations

import html

import asyncio
import base64
import binascii
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import mimetypes
from pathlib import Path
import re
import time
from typing import Any, Iterator
from urllib.parse import unquote

from playwright.async_api import Page, TimeoutError as PlaywrightTimeoutError, async_playwright

from .common import CASE_NO_RE, self_restart, singleton_lock, utc_now
from .crawler import _prefer_local_browser_cache
from .enrichment import parse_case_closing
from .store import NEAR_STATS_CAPTION, AuctionStore, filled_near_stats, is_vehicle_auction, representative_case_no


COURT_CASE_SEARCH_URL = (
    "https://www.courtauction.go.kr/pgj/index.on?"
    "w2xPath=/pgj/ui/pgj100/PGJ159M00.xml"
)
COURT_SELECTOR = "#mf_wfm_mainFrame_sbx_auctnCsSrchCortOfc"
CASE_YEAR_SELECTOR = "#mf_wfm_mainFrame_sbx_auctnCsSrchCsYear"
CASE_NUMBER_SELECTOR = "#mf_wfm_mainFrame_ibx_auctnCsSrchCsNo"
CASE_SEARCH_BUTTON_SELECTOR = "#mf_wfm_mainFrame_btn_auctnCsSrchBtn"
CASE_TAB_SELECTOR = "#mf_wfm_mainFrame_tac_srchRsltDvs_tab_tabs1_tabHTML"
SCHEDULE_TAB_SELECTOR = "#mf_wfm_mainFrame_tac_srchRsltDvs_tab_tabs2_tabHTML"
FILING_TAB_SELECTOR = "#mf_wfm_mainFrame_tac_srchRsltDvs_tab_tabs3_tabHTML"
# 사건 화면의 기일내역·문건송달 탭을 누르나. 2026-10-06 끔: 탭을 누르면 법원이 몇 건 만에 '비정상 접속' 으로 막는다
# (탐침: 기일내역만 9·문건송달만 4번째에 막힘, 탭 없이 나머지 전부는 40/40 무사 — 새벽 최악 시간대). 첫 화면(사건내역)
# 표는 그대로 읽는다. 잃는 것: 사건 화면 기일내역(낙찰가 보충·웹 '기일내역 원문'), 문건송달(안 씀). 매각결과 보충 모드
# (results_only)만 기일내역 탭을 누른다 — 그것만이 목적이라서.
CASE_TABS = False
# 종국 훑기(G03, store.CLOSING_SWEEP_SQL) 하루 상한. 10-06 에 껐다(2만 번에 종국 0건 — 실은 종국결과를 버리던 버그, 89c2ce3).
# 10-12 사용자 결정으로 다시 켠다: 기일 전에 사라진 것만, 3·30·90일에 한 번씩, 탭 없이. 밀린 11,005건(사건 8,558)을
# 3일에 풀고(하루 약 3,700) 새로 사라지는 하루 100~300건을 더해 4,500. 10-06~08 하루 4~5천 사건을 막힘 0~2번으로 처리했다.
# 다 풀린 뒤에는 상한에 닿지 않는다(하루 수백 건).
CLOSING_SWEEP_PER_DAY = 4500
# 요항표(감정평가 요약) 보충으로만 여는 물건의 하루 상한(사용자 결정 2026-10-04). 새 물건·진짜 바뀐 물건·서류 방문 때는
# 요항표가 어차피 같이 채워지므로, 이것은 '그것만 받으러 가는' 방문만 묶는다.
# 10-08 1000 → 3000(사용자 결정): 급한 일·새 물건을 다 받고 대기열이 572건으로 비어 일손이 남는다. 남은 8,646건을 약 3일에.
SUMMARY_BACKFILL_PER_DAY = 3000
ITEM_DETAIL_BUTTON_SELECTOR = "input[value='물건상세조회']"
# '인근매각물건사례' 절의 조회 버튼과, 그 결과로 나타나는 탭 묶음(G08).
NEAR_SALES_SEARCH_SELECTOR = "#mf_wfm_mainFrame_btn_srchNearHist"
NEAR_SALES_GROUP_SELECTOR = "#mf_wfm_mainFrame_tac_aroundGdsExmGrp"
# 인근매각 '검색' 버튼: "off" 안 누름 · "area" 동+종류마다 하루 한 번만(나머지는 그날 받은 표를 복사) · "every" 물건마다.
# 2026-10-03 "off"(시험). 물건마다 법원에 주변 매각 수백 건을 뒤지는 검색을 한 번 더
# 시켰다(09-17 19시~). 사람은 거의 안 누르는 버튼이고, 세션이 막히기 전 받는 물건 수가 09-18 193 → 10-02 8 로
# 무너진 시점과 겹친다. 끈 뒤 수명이 돌아오는지 보고 '동네별 하루 한 번' 으로 바꾼다. 받아 둔 통계는
# store.save_item_detail 이 지킨다(안 누르면 머리글만 온다).
NEAR_SALES_SEARCH = "area"  # 10-08 off → area(사용자 결정): 차단이 하루 넘게 0번으로 안정. 켠 뒤 하루 막힘을 다시 잰다
# "area" 일 때 받은 통계를 며칠 나눠 쓰나. 1 = 그날만(사용자 결정 '동네별 하루 한 번'). 통계는 3·6·12개월 평균이라 하루 새 거의
# 안 바뀐다. 활성 동네 키 11,589개에 물건 평균 2.8개라 하루 한 번이면 검색이 약 3분의 1만 준다 — 늘리면 더 준다.
NEAR_STATS_REUSE_DAYS = 1


def near_area_key(address: str, category: str) -> str:
    """인근매각통계를 나눠 쓸 동네 키 = 시도 시군구 동(읍·면·가·리) + 종류. 같은 날 같은 키의 표가 91% 똑같았다
    (09-17~10-02 23,004건; 시군구+종류는 80%, 동만은 24%). 동을 못 뽑으면 빈 문자열 — 그 물건은 직접 누른다."""
    parts = (address or "").split()
    dong = next((p for p in parts[2:5] if re.search(r"(동|읍|면|가|리)$", p)), "")
    return f"{' '.join(parts[:2])} {dong}|{category}" if dong and category else ""
CASE_DETAIL_BUTTON_SELECTOR = "input[value='사건상세조회']"
# 사이트가 '그런 사건 없다'고 할 때 띄우는 문구. 화면 중간에 나오므로 본문 끝만
# 잘라 보면 안 보인다. 이 문구가 곧 진실은 아니다 — 판단은 case_search_error 참고.
NO_SUCH_CASE_MARKER = "잘못된 번호"
# 사건 화면이 다 그려졌다는 표시. 이 화면은 통째로 한 번에 그려진다(실측: 물건이
# 있는 사건은 물건상세조회 버튼까지 0.25초에 같이 뜨고, 없는 사건은 20초를 봐도
# 안 뜬다). 그래서 이 문구가 있으면 '덜 그려진 것'이 아니라 다 그려진 것이다.
CASE_RENDERED_MARKER = "사건기본내역"
# 법원 보안 차단 창(SCMsgBox): "해당 IP는 비정상적인 접속으로 보안정책에의하여 차단되었습니다."
# 이 창이 뜨면 그 아래 사건 화면은 '잘못된 번호' 로 바뀐다. 문구는 IP 지만 실측으로는 세션(쿠키)
# 단위다 — 같은 쿠키는 계속 막히고 새 쿠키는 같은 IP 에서 곧바로 된다(2026-10-02 탐침).
# 9월 내내 이 창을 못 읽어 '받아둔 사건을 없다고 함' 으로만 기록됐다.
COURT_BLOCK_MARKER = "비정상적인 접속"


class DocumentUnavailable(Exception):
    """문서 창 대신 법원 알림창(WebSquare messagebox)이 떴다. 메시지는 그 문구."""


DATA_URI_RE = re.compile(r"^data:(?P<mime>[^;,]+)(?:;charset=[^;,]+)?;base64,(?P<data>.+)$", re.S)
# 감정평가서는 뺐다(2026-09-30). 본문은 한국감정평가사협회 서버에 있어 받을 수 없고(G06),
# 버튼을 누르면 협회 뷰어를 불러 하루 약 2,800번 협회 서버를 두드렸다. 화면에 쓰는 감정평가
# 내용은 법원 물건상세 화면의 요항표(appraisal_summary)에서 따로 받는다.
DOCUMENT_TYPES = {
    "매각물건명세서": 7,
    "현황조사서": 14,
}
# 매각물건명세서 본문이 그려지는 뷰어. 경매 사이트가 아니라 법원 문서열람 시스템이다.
STREAMDOCS_FRAME_HINT = "streamdocs"
# 뷰어가 이미 부른 `…/documents/{id}/document` 주소에서 같은 문서의 `/texts`(전문 평문)를
# 같은 출처로 부른다. 문서를 아직 안 불렀으면 빈 문자열.
STREAMDOCS_TEXTS_JS = """async () => {
  const e = performance.getEntriesByType('resource').map(r => r.name)
    .find(n => /\\/streamdocs\\/v4\\/documents\\/[^/]+\\/document(\\?|$)/.test(n));
  if (!e) return '';
  const r = await fetch(e.replace(/\\/document(\\?.*)?$/, '/texts'), {credentials: 'include'});
  return r.ok ? await r.text() : '';
}"""
# 본문으로 인정할 최소 길이. 뷰어가 덜 그려졌을 때는 페이지 표시('1/5')뿐이라 10자 안팎이고,
# 실제 명세서는 1,300자를 넘는다(실측).
STREAMDOCS_MIN_CHARS = 300
STREAMDOCS_MAX_WAIT = 20.0


# 상세 수집기를 쉬게 하는 시간대(맥 시계 = KST, [시작, 끝)). 자정~02시는 09-30·10-02·10-03 모두 최악이었다(10-02 시각별
# 거절 56~70%, 10-03 01시대 세션당 사건 3건). 이 시간에 법원에 가는 건 상세 수집기뿐이다 — 목록 02:30·08:00·12:30, 공고 05:40.
# 10-07: 패스 사이에만 봐서, 탭을 끈 뒤 패스가 길어지자(하루 넘게) 새벽에 안 쉬었다 — 이제 사건마다 본다(stop_in_quiet_hours).
DETAIL_QUIET_HOURS = (0, 2)


def quiet_seconds_left(now: datetime) -> float:
    """지금이 쉬는 시간대면 끝날 때까지 남은 초, 아니면 0."""
    start, end = DETAIL_QUIET_HOURS
    if not start <= now.hour < end:
        return 0
    return (now.replace(hour=end, minute=0, second=0, microsecond=0) - now).total_seconds()


class HealthGovernor:
    """연속 인프라 오류(타임아웃·네트워크)를 차단 징후로 보고 자동으로 감속한다.

    - 연속 distress가 임계치에 닿으면: 냉각(반복될수록 배증) 후 단일 워커 +
      delay 3배의 보수 모드로 내려간다.
    - 보수 모드에서 연속 성공이 쌓이면 정상 속도로 자동 복귀한다.
    '검색 결과 없음' 같은 정상 응답은 사이트가 멀쩡하다는 뜻이므로 세지 않는다."""

    def __init__(
        self,
        *,
        trip_threshold: int = 5,
        base_cooldown_seconds: float = 60.0,
        max_cooldown_seconds: float = 900.0,
        recovery_streak: int = 10,
        stall_limit_seconds: float = 1800.0,
        min_attempts_for_stall: int = 5,
        throughput_window_seconds: float = 900.0,
        min_throughput_attempts: int = 8,
        min_throughput_success_ratio: float = 0.25,
    ) -> None:
        self.trip_threshold = trip_threshold
        self.base_cooldown_seconds = base_cooldown_seconds
        self.max_cooldown_seconds = max_cooldown_seconds
        self.recovery_streak = recovery_streak
        self.stall_limit_seconds = stall_limit_seconds
        self.min_attempts_for_stall = min_attempts_for_stall
        self.throughput_window_seconds = throughput_window_seconds
        self.min_throughput_attempts = min_throughput_attempts
        self.min_throughput_success_ratio = min_throughput_success_ratio
        self.distress_count = 0
        self.success_streak = 0
        self.trips = 0
        self.degraded = False
        self.wants_fresh_browser = False
        self.cooldown_until = 0.0
        self.last_healthy_at = time.monotonic()
        self.attempts_since_healthy = 0
        self.abort_requested = False
        # 처리량(성공률) 측정 창: 반오염(느리게라도 간간이 성공)을 잡는다.
        self.window_start = time.monotonic()
        self.window_success = 0
        self.window_attempts = 0

    def record_healthy(self) -> None:
        self.distress_count = 0
        self.success_streak += 1
        self.last_healthy_at = time.monotonic()
        self.attempts_since_healthy = 0
        self.window_success += 1
        self.window_attempts += 1
        if self.degraded and self.success_streak >= self.recovery_streak:
            self.degraded = False
            self.success_streak = 0
            print("== 상태 양호: 정상 속도로 복귀합니다 ==")

    def record_distress(self, *, immediate: bool = False) -> None:
        """immediate: 세션이 죽은 게 확실한 신호(받아둔 사건을 '없다' 함)라 문턱을 안 기다린다.
        실측(09-22~10-02): 첫 세션 거절 뒤 같은 세션의 요청은 95~100% 거절이었다 — 문턱 5회를
        기다리는 동안 보낸 4번은 전부 헛걸음이었고, 10-02 엔 요청의 46%가 죽은 세션으로 갔다."""
        self.success_streak = 0
        self.distress_count += 1
        self.attempts_since_healthy += 1
        self.window_attempts += 1
        if not immediate and self.distress_count < self.trip_threshold:
            return
        streak = self.distress_count
        self.distress_count = 0
        self.trips += 1
        cooldown = min(
            self.base_cooldown_seconds * (2 ** (self.trips - 1)),
            self.max_cooldown_seconds,
        )
        self.cooldown_until = time.monotonic() + cooldown
        self.degraded = True
        # 듣는 처방을 먼저 쓴다. 실측(9/11~9/15, 자가 복구 167회): 냉각·보수 모드만
        # 거친 뒤 성공률은 48%인데 브라우저를 새로 열면 65%다. 그런데 냉각은
        # 60→120→240→480초로 올라가며 브라우저 교체를 15분씩 미뤘고, 하루 4~17시간을
        # 기다리는 데만 썼다. 이제 첫 차단 의심에서 바로 패스를 접고 새로 연다.
        # (냉각은 워치독이 패스를 접을 때까지의 짧은 브레이크로만 남는다.)
        self.wants_fresh_browser = True
        print(
            f"!! 차단 의심: 연속 오류 {streak}회 -> "
            f"브라우저를 새로 엽니다 (최대 {int(cooldown)}초 냉각)"
        )

    def delay_multiplier(self) -> float:
        return 3.0 if self.degraded else 1.0

    def is_stalled(self, now: float | None = None) -> bool:
        """정상 수집이 stall_limit 동안 한 건도 없으면(시도는 있었는데) 갇힌 상태다.
        브라우저 세션 오염 등으로 보수 모드에서 영원히 못 빠져나오는 경우를 잡는다."""
        current = time.monotonic() if now is None else now
        return (
            self.attempts_since_healthy >= self.min_attempts_for_stall
            and current - self.last_healthy_at > self.stall_limit_seconds
        )

    def is_throughput_degraded(self, now: float | None = None) -> bool:
        """측정 창이 찰 때마다 성공률을 평가한다. 완전 정체(is_stalled)는 아니지만
        느리게라도 간간이 성공하는 '반오염' 상태(맥 잠자기 복귀 후 흔함)를 잡는다.
        평가 시 창을 리셋하므로 워치독에서만 호출한다."""
        current = time.monotonic() if now is None else now
        if current - self.window_start < self.throughput_window_seconds:
            return False
        attempts = self.window_attempts
        success = self.window_success
        self.window_start = current
        self.window_attempts = 0
        self.window_success = 0
        if attempts < self.min_throughput_attempts:
            return False
        return success < attempts * self.min_throughput_success_ratio

    async def wait_turn(self, worker_index: int) -> None:
        while not self.abort_requested:
            remaining = self.cooldown_until - time.monotonic()
            if remaining > 0:
                await asyncio.sleep(min(remaining, 5.0))
                continue
            if self.degraded and worker_index != 0:
                # 보수 모드에서는 0번 워커만 진행하고 나머지는 복귀를 기다린다.
                await asyncio.sleep(5.0)
                continue
            return


def is_benign_case_error(exc: Exception) -> bool:
    """사이트가 정상 응답한 실패(사건 없음·형식 오류 등)는 차단 징후가 아니다."""
    return isinstance(exc, (LookupError, ValueError, KeyError))


# '사건 검색 결과 없음' 이 이만큼 잇따르면 창이 망가진 것으로 보고 차단 의심으로 센다.
# 받아본 적 없는 사건의 '잘못된 번호' 는 양성(아직 검색 색인 전)이라 거버너가 안 셌는데,
# 창이 망가지면 새 물건마다 그 답이 와서 전부 양성으로 샜다 — 2026-09-30 14:02~16:02
# 클릭 시간초과 뒤 사건 241건 중 131건, 브라우저 새로 열기 0회(관제실 발견). 진짜 색인 전
# 물건이 몰려 오판해도 브라우저를 한 번 새로 여는 값뿐이다.
# 10 → 3(2026-10-02): 정상 구간에서 '검색 결과 없음' 이 진짜로(색인 전) 난 것은 09-22~10-02 에 1번뿐이고
# 나머지는 전부 죽은 세션의 꼬리였다.
SEARCH_MISS_TRIP = 3


SESSION_REJECTION_MARK = "(세션 거절)"


def is_session_rejection(error: str) -> bool:
    """받아둔 사건을 '없다' 고 한 것 = 사건이 아니라 세션이 죽은 것(case_search_error 1번)."""
    return SESSION_REJECTION_MARK in error


def next_search_miss_streak(streak: int, exc: Exception | None) -> int:
    """성공(None)이면 0, '사건 검색 결과 없음' 이면 하나 늘리고, 그 밖의 실패는 그대로 둔다."""
    if exc is None:
        return 0
    return streak + 1 if str(exc).startswith("사건 검색 결과 없음") else streak


async def screen_text(page: Page) -> str:
    """화면 글자 전부 — 본문과 하위 프레임, 입력칸 값까지. 보안 차단 창 문구가 본문 글자(innerText)에는
    안 잡혔다(10-03 새벽 거절 18건 중 인식 0건) — 창이 입력칸·프레임에 문구를 담는 것으로 보고 넓게 읽는다."""
    parts = [await page.locator("main, body").first.inner_text(timeout=5_000)]
    for frame in page.frames:
        try:
            parts.append(await frame.evaluate(
                """() => [document.body ? document.body.innerText : '',
                          ...[...document.querySelectorAll('textarea, input')].map((el) => el.value || '')].join('\\n')"""))
        except Exception:  # noqa: BLE001 - 덤으로 읽는 프레임이다
            pass
    return "\n".join(parts)


BLOCK_EVIDENCE_DIR = Path("logs/blocks")
BLOCK_EVIDENCE_PER_DAY = 20


async def save_block_evidence(page: Page, court: str, case_no: str) -> None:
    """세션 거절 순간의 화면 사진·HTML(프레임 포함)을 남긴다. 차단 창이 어디에 무슨 문구로 뜨는지
    로그 글자로는 못 봤다 — 9월 내내 '없다고 함' 으로만 기록된 이유. 하루 BLOCK_EVIDENCE_PER_DAY 장까지."""
    try:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        BLOCK_EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
        if len(list(BLOCK_EVIDENCE_DIR.glob(f"{stamp[:8]}-*.png"))) >= BLOCK_EVIDENCE_PER_DAY:
            return
        base = BLOCK_EVIDENCE_DIR / f"{stamp}-{safe_path_part(court)}-{safe_path_part(case_no)}"
        await page.screenshot(path=str(base.with_suffix(".png")), full_page=True)
        html = [f"<!-- frame {frame.url} -->\n" + await frame.content() for frame in page.frames]
        base.with_suffix(".html").write_text("\n".join(html), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 - 증거 남기기가 수집을 멈추면 안 된다
        print(f"  (차단 증거 저장 실패: {exc})")


async def site_message(page: Page) -> str:
    """오류 화면이 실제로 뭐라고 하는지 읽는다.

    WebSquare는 안내·오류 문구를 processMsg.html?param=<EUC-KR 퍼센트인코딩>
    iframe으로 띄운다. 본문이 iframe 안이라 inner_text에는 '오류'라는 제목만
    잡히고 정작 사유가 안 남는다. src에서 직접 뽑아 붙인다.

    로딩 표시('조회중입니다.')는 정상 화면에도 늘 숨어 있으므로 보이는 것만
    읽는다. 숨은 것까지 세면 매번 로딩 문구가 사유인 양 남는다."""
    try:
        sources = await page.evaluate(
            """() => [...document.querySelectorAll('iframe')]
                 .filter((frame) => frame.offsetParent || frame.getClientRects().length)
                 .map((frame) => frame.src || '')
                 .filter((src) => src.includes('processMsg'))"""
        )
    except Exception:
        return ""
    messages = []
    for src in sources:
        match = re.search(r"[?&]param=([^&]*)", src)
        if match:
            decoded = unquote(match.group(1), encoding="euc-kr", errors="replace").strip()
            if decoded and decoded not in messages:
                messages.append(decoded)
    return " / ".join(messages)


def case_search_error(
    court: str,
    case_no: str,
    text: str,
    message: str,
    *,
    collected_before: bool,
) -> Exception:
    """물건상세조회 버튼이 0개인 화면을 세 갈래로 가른다.

    1. '잘못된 번호'인데 받아둔 적 있는 사건 -> 거짓말이다. 세션이 상하면
       사이트가 멀쩡한 사건에도 같은 문구로 둘러댄다(실측: 그 문구로 실패한
       사건의 59%가 같은 날 같은 데몬의 다른 시도에서 성공했다). 인프라 장애.
    2. '잘못된 번호'인데 받아본 적 없는 사건 -> 정말 없는 사건. 양성.
    3. 사건 화면은 멀쩡한데 물건 버튼만 없음 -> 지금 내줄 물건이 없는 것이다.
       실측으로 되는 사건과 안 되는 사건을 나란히 열어보면, 안 되는 쪽은
       물건상세조회·매각기일공고·매각물건명세서가 통째로 빠져 있다. 장애가
       아니므로 양성. 전체 실패의 절반쯤이 여기다.

    그 밖(사건 화면조차 안 뜸)은 인프라 장애로 올린다.

    양성이라고 물건을 버리는 것은 아니다. 재시도로 남고, 백오프는 기일을 넘지
    못하게 잘린다(store.mark_detail_failure). 3번 판단이 틀렸더라도 기일 전에
    반드시 한 번은 더 확인한다."""
    if COURT_BLOCK_MARKER in text:
        return RuntimeError(f"법원 보안 차단: {court} {case_no} '비정상적인 접속으로 차단' 창(세션 거절)")
    if NO_SUCH_CASE_MARKER in text:
        if collected_before:
            return RuntimeError(
                f"사건검색 거절: {court} {case_no} 받아둔 적 있는 사건을 '없다'고 함(세션 거절)"
            )
        return LookupError(f"사건 검색 결과 없음: {court} {case_no}")
    if CASE_RENDERED_MARKER in text:
        # 사건 화면은 멀쩡히 떴는데 물건상세조회 버튼만 없다. 지금 내줄 물건이
        # 없는 것이지 장애가 아니므로 거버너를 깨우지 않는다. 대신 물건을 버리지는
        # 않는다 — 재시도로 남고, 백오프는 기일을 넘지 못하게 잘린다
        # (store.mark_detail_failure). 판단이 틀렸어도 기일 전에 한 번은 더 본다.
        return LookupError(f"물건 목록 없음(사건 화면은 정상): {court} {case_no}")
    return RuntimeError(
        f"사건검색 화면 이상: {court} {case_no} "
        f"[{message or '메시지 못 읽음'}] {text[-120:]}"
    )


@dataclass(slots=True)
class DetailCollectionSummary:
    targets: int = 0
    cases: int = 0
    collected: int = 0
    failed: int = 0
    unavailable: int = 0
    documents_collected: int = 0
    documents_pending: int = 0
    results_filled: int = 0   # 사건 기일내역에서 뒤늦게 메운 매각결과 행
    aborted: bool = False  # 자가 복구로 패스를 중단함 — 곧바로 새 패스를 시작해야 한다


class CourtAuctionDetailCrawler:
    def __init__(
        self,
        store: AuctionStore,
        *,
        asset_dir: str | Path = "data/auction-assets",
        delay: float = 1.5,
        headful: bool = False,
        collect_documents: bool = True,
        download_document_files: bool = False,
    ) -> None:
        self.store = store
        self.asset_dir = Path(asset_dir)
        self.delay = max(delay, 0.3)
        self.headful = headful
        self.collect_documents = collect_documents
        self.download_document_files = download_document_files
        self.results_only = False
        self.closing_only = False
        self.stop_in_quiet_hours = False

    async def collect_due(
        self,
        *,
        limit: int | None = None,
        include_inactive: bool = False,
        force: bool = False,
        item_key: str = "",
        workers: int = 3,
        results_only: bool = False,
    ) -> DetailCollectionSummary:
        self.results_only = results_only
        # 평상 큐에서 온 사라진 물건 = 종국 훑기(G03). 손으로 --include-inactive·--item-key 로 부른 것은 상세까지 받는다.
        self.closing_only = not (results_only or include_inactive or item_key)
        targets = (
            self.store.list_missing_result_targets(limit=limit)
            if results_only
            else self.store.list_detail_targets(
                limit=limit,
                include_inactive=include_inactive,
                force=force,
                item_key=item_key,
                closing_sweep_per_day=CLOSING_SWEEP_PER_DAY,
                summary_backfill_per_day=SUMMARY_BACKFILL_PER_DAY,
            )
        )
        summary = DetailCollectionSummary(targets=len(targets))
        if not targets:
            return summary

        grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for target in targets:
            case_no = representative_case_no(target.get("case_no", ""))
            grouped[(target.get("court", ""), case_no)].append(target)

        self.asset_dir.mkdir(parents=True, exist_ok=True)
        _prefer_local_browser_cache()
        total_cases = len(grouped)
        queue: asyncio.Queue[tuple[tuple[str, str], list[dict[str, Any]]]] = asyncio.Queue()
        for entry in grouped.items():
            queue.put_nowait(entry)
        progress = {"index": 0}
        worker_count = max(1, min(workers, total_cases))
        governor = HealthGovernor()

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=not self.headful)

            # 워커마다 독립 컨텍스트(쿠키·세션 분리)를 써서 서로 다른 사건을
            # 동시에 처리한다. 워커별 예의 delay는 그대로 유지되므로 사이트
            # 입장에서는 동시 사용자 worker_count명 수준이다.
            async def run_worker(worker_index: int) -> None:
                context = await browser.new_context(viewport={"width": 1440, "height": 1100})
                page = await context.new_page()
                miss_streak = 0
                try:
                    while not governor.abort_requested:
                        await governor.wait_turn(worker_index)
                        if self.stop_in_quiet_hours and quiet_seconds_left(datetime.now()):
                            break  # 쉬는 시간이 되면 패스를 접는다 — cli 루프가 끝날 때까지 쉰다
                        if governor.abort_requested:
                            break
                        try:
                            (court, case_no), case_targets = queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                        progress["index"] += 1
                        summary.cases += 1
                        print(
                            f"[상세 {progress['index']}/{total_cases}] {court} {case_no} "
                            f"({len(case_targets)}개 물건) {datetime.now():%H:%M:%S}"
                        )
                        try:
                            result = await self._collect_case(page, court, case_no, case_targets)
                        except Exception as exc:
                            error = str(exc)[:500]
                            for target in case_targets:
                                self.store.mark_detail_failure(target["item_key"], error)
                                summary.failed += 1
                            print(f"  !! 상세 수집 실패: {error}")
                            if is_session_rejection(error):
                                await save_block_evidence(page, court, case_no)
                            # 양성 실패는 사이트 건강에 대한 정보가 아니다.
                            # 성공으로도 세지 않는다 — record_healthy가 성공률 창을
                            # 채우고 distress를 지우는 탓에, 실패가 아무리 쌓여도
                            # 거버너가 못 알아채고 자가 복구가 일주일간 0회였다.
                            miss_streak = next_search_miss_streak(miss_streak, exc)
                            if not is_benign_case_error(exc) or miss_streak >= SEARCH_MISS_TRIP:
                                governor.record_distress(immediate=is_session_rejection(error))
                            await page.wait_for_timeout(
                                int(self.delay * 1000 * governor.delay_multiplier())
                            )
                            continue
                        miss_streak = next_search_miss_streak(miss_streak, None)
                        governor.record_healthy()
                        summary.collected += result["collected"]
                        summary.failed += result["failed"]
                        summary.unavailable += result["unavailable"]
                        summary.documents_collected += result["documents_collected"]
                        summary.documents_pending += result["documents_pending"]
                        summary.results_filled += result["results_filled"]
                        await page.wait_for_timeout(
                            int(self.delay * 1000 * governor.delay_multiplier())
                        )
                finally:
                    await context.close()

            async def watchdog() -> None:
                # 브라우저 세션 오염 등으로 정상 수집이 장시간 끊기면 거버너의
                # 보수 모드만으로는 못 빠져나온다(실측: 이틀 정체). 이번 패스를
                # 중단시켜 새 브라우저로 재시작하고, 워커가 그마저 못 멈추면
                # 프로세스를 종료해 launchd가 깨끗하게 되살리게 한다.
                hard_deadline: float | None = None
                reason = ""  # 최초 트리거. 하드 데드라인 재시작 줄에 그대로 실어 준다.
                while True:
                    await asyncio.sleep(15)
                    now = time.monotonic()
                    if not governor.abort_requested:
                        stalled = governor.is_stalled(now)
                        throttled = governor.is_throughput_degraded(now)
                        tripped = governor.wants_fresh_browser
                        if stalled or throttled or tripped:
                            governor.abort_requested = True
                            summary.aborted = True
                            hard_deadline = now + 180
                            if stalled:
                                reason = f"{int(governor.stall_limit_seconds // 60)}분 이상 정상 수집 없음"
                            elif throttled:
                                reason = "성공률 급락(반오염 의심)"
                            else:
                                reason = "차단 의심"
                            print(
                                f"!! 자가 복구: {reason} -> 이번 패스를 중단하고 브라우저를 새로 엽니다"
                            )
                    if hard_deadline is not None and now > hard_deadline:
                        self_restart(
                            f"자가 복구 실패(워커가 180초 내 미정지, 최초 트리거: "
                            f"{reason or '알 수 없음'}) -> 프로세스 종료, launchd 재시작"
                        )

            watchdog_task = asyncio.create_task(watchdog())
            try:
                await asyncio.gather(*(run_worker(index) for index in range(worker_count)))
            finally:
                # 워치독은 browser.close()가 행에 걸리는 경우까지 지켜야 하므로
                # 브라우저를 닫은 뒤에 취소한다.
                try:
                    await browser.close()
                finally:
                    watchdog_task.cancel()
        return summary

    async def _collect_case(
        self,
        page: Page,
        court: str,
        case_no: str,
        targets: list[dict[str, Any]],
    ) -> dict[str, int]:
        match = CASE_NO_RE.search(case_no)
        if not match:
            raise ValueError(f"사건번호 형식 오류: {case_no}")

        await self._search_case(page, court, match)

        if self.closing_only and not any(row.get("is_active") for row in targets):
            # 종국 훑기(G03): 사라진 물건은 사건 첫 화면의 종국결과만 읽는다. 물건 버튼은 안 누른다 — 버튼이 살아 있는
            # 사건이면 물건 상세·사진·인근매각까지 다 열어 무거운 방문이 된다(9월 큐를 부풀렸다 막힌 모양). 탭도 안 누른다(⑪).
            # 종국결과를 못 읽으면 화면이 깨진 것이라 평소처럼 실패로 센다 — 차단 감지(세션 거절)가 그대로 돈다.
            case = {"case_tables": await extract_tables(page)}
            closing = parse_case_closing({"case": case})["result"]
            if not closing:
                raise case_search_error(
                    court,
                    case_no,
                    await screen_text(page),
                    await site_message(page),
                    collected_before=any(row.get("detail_collected_at") for row in targets),
                )
            for target in targets:
                self.store.mark_closing_checked(target["item_key"], case)
            print(f"  종국결과 {closing}")
            return {"collected": 0, "failed": 0, "unavailable": 0, "documents_collected": 0,
                    "documents_pending": 0, "results_filled": 0}

        buttons = page.locator(ITEM_DETAIL_BUTTON_SELECTOR)
        button_count = await buttons.count()

        if self.results_only:
            # 결과만 메우는 패스는 물건 버튼이 필요 없다. 종결된 사건은 버튼이
            # 통째로 없거나 비활성인데(실측: 대상의 88%), 기일내역은 그대로 남아 있다.
            # 여기서 버튼을 따지면 정작 메워야 할 물건을 전부 놓친다.
            shared = await self._extract_case_shared(page)
            if next(_schedule_tables(shared), None) is None:
                text = await screen_text(page)
                raise case_search_error(
                    court,
                    case_no,
                    text,
                    await site_message(page),
                    collected_before=any(row.get("detail_collected_at") for row in targets),
                )
            filled = self.store.backfill_sale_results(
                parse_case_schedule(shared, court, case_no)
            )
            self.store.mark_result_checked([row["item_key"] for row in targets])
            if filled["inserted"]:
                print(
                    f"  기일내역에서 매각결과 {filled['inserted']}건 보충 "
                    f"(낙찰 확정 {filled['sold']})"
                )
            return {
                "collected": 0,
                "failed": 0,
                "unavailable": 0,
                "documents_collected": 0,
                "documents_pending": 0,
                "results_filled": filled["inserted"],
            }

        if button_count == 0:
            # 종국 뒤 30일이 지나면 법원은 물건 목록 없이 '기본사항만' 보여 준다. 그 기본사항에
            # 종국결과가 남는다(10-12 탐침: 평택 2024타경1116·인천 2025타경1424 둘 다 '취하').
            # 실패로 세면 종국결과를 버리고 헛 재시도만 한다.
            case = {"case_tables": await extract_tables(page)}
            if parse_case_closing({"case": case})["result"] not in ("", "미종국"):
                for target in targets:
                    self.store.mark_detail_unavailable(target["item_key"], "사건 종국 — 물건 목록 없음", case)
                return {"collected": 0, "failed": 0, "unavailable": len(targets), "documents_collected": 0,
                        "documents_pending": 0, "results_filled": 0}
            text = await screen_text(page)
            raise case_search_error(
                court,
                case_no,
                text,
                await site_message(page),
                collected_before=any(row.get("detail_collected_at") for row in targets),
            )

        # 활성/비활성을 함께 스냅샷해서, 종결·취하로 버튼이 영구 비활성인 물건을
        # 실패(재시도 대상)가 아니라 unavailable(수집 불가)로 구분한다.
        button_states: list[tuple[str, bool]] = []
        for index in range(button_count):
            button = buttons.nth(index)
            button_states.append((await item_number_for_button(button), await button.is_disabled()))

        shared = await self._extract_case_shared(page)
        target_by_no = {str(row.get("item_no", "")): row for row in targets}
        seen_item_nos: set[str] = set()
        counts = {
            "collected": 0,
            "failed": 0,
            "unavailable": 0,
            "documents_collected": 0,
            "documents_pending": 0,
            "results_filled": 0,
        }

        # 사건 화면에는 물건별 기일결과가 금액까지 영구히 남는다. 여기까지 온 김에
        # 결과 화면에서 놓친 기일을 메운다. 이미 있는 행은 건드리지 않는다.
        filled = self.store.backfill_sale_results(parse_case_schedule(shared, court, case_no))
        counts["results_filled"] = filled["inserted"]
        if filled["inserted"]:
            print(f"  기일내역에서 매각결과 {filled['inserted']}건 보충 (낙찰 확정 {filled['sold']})")

        enabled_indices = [index for index, (_no, disabled) in enumerate(button_states) if not disabled]
        for position, button_index in enumerate(enabled_indices):
            button_item_no = button_states[button_index][0]
            if button_item_no and button_item_no not in target_by_no:
                # 받을 물건이 아니면 열지 않는다 — 물건 여러 개인 사건에서 대상 아닌 물건까지 다 열었다(하루 100~250번).
                continue
            current_buttons = page.locator(ITEM_DETAIL_BUTTON_SELECTOR)
            if button_index >= await current_buttons.count() and position > 0:
                # 앞 물건의 문서 창(명세서·현황조사서)을 열고 나면 '사건상세조회' 로 못 돌아와 검색 첫 화면에
                # 떨어진다(_return_to_case_detail 의 마지막 수). 그러면 남은 물건을 전부 '버튼을 찾지 못함' 으로
                # 실패시켜, 물건 여럿인 사건은 한 번에 하나씩만 받혔다(창원 2026타경10616 3·4번 13번 실패,
                # 10-05). 받을 물건이 남았으면 사건을 다시 연다 — 따로 다시 찾아오는 것보다 요청이 적다.
                await self._search_case(page, court, match)
                current_buttons = page.locator(ITEM_DETAIL_BUTTON_SELECTOR)
            if button_index >= await current_buttons.count():
                break
            button = current_buttons.nth(button_index)
            planned = target_by_no.get(button_item_no) or {}
            area = near_area_key(planned.get("address", ""), planned.get("category", ""))
            today = date.today().isoformat()
            since = (date.today() - timedelta(days=NEAR_STATS_REUSE_DAYS - 1)).isoformat()
            shared_stats = self.store.near_stats_for(area, since) if NEAR_SALES_SEARCH == "area" and area else None
            press = NEAR_SALES_SEARCH == "every" or (NEAR_SALES_SEARCH == "area" and shared_stats is None)
            try:
                await button.click(timeout=10_000)
                await page.wait_for_selector(CASE_DETAIL_BUTTON_SELECTOR, state="visible", timeout=15_000)
                detail = await self._extract_item_detail(page, near_sales=press)
            except Exception as exc:
                # 한 물건의 진입 실패가 사건 전체를 실패로 만들지 않게 격리한다.
                target = target_by_no.get(button_item_no)
                if target is not None:
                    seen_item_nos.add(button_item_no)
                    self.store.mark_detail_failure(
                        target["item_key"], f"상세 화면 진입 실패: {str(exc)[:300]}"
                    )
                    counts["failed"] += 1
                    print(f"  !! 물건 {button_item_no} 상세 진입 실패: {str(exc)[:200]}")
                await self._return_to_case_detail(page)
                continue
            item_no = button_item_no or str(detail.get("item_no", ""))
            detail["item_no"] = item_no
            target = target_by_no.get(item_no)
            if target is not None:
                seen_item_nos.add(item_no)
                if shared_stats is not None:
                    detail["tables"] = [shared_stats if NEAR_STATS_CAPTION in (t.get("caption") or "") else t
                                        for t in detail.get("tables") or []]
                elif press and area and (got := filled_near_stats(detail.get("tables"))) is not None:
                    self.store.save_near_stats(area, today, got)
                try:
                    photos = await self._save_photos(page, target["item_key"], detail.pop("photo_data", []))
                    detail["photos"] = photos
                    detail["case"] = shared
                    self.store.save_item_detail(target["item_key"], detail)
                    counts["collected"] += 1
                    if target.get("summary_backfill"):
                        self.store.spend_summary_backfill(date.today().isoformat())
                    if self.collect_documents:
                        doc_counts = await self._collect_item_documents(page, target)
                        counts["documents_collected"] += doc_counts["collected"]
                        counts["documents_pending"] += doc_counts["pending"]
                    else:
                        for document_type in DOCUMENT_TYPES:
                            self.store.save_document_status(
                                target["item_key"],
                                document_type,
                                status="pending",
                                next_retry_at=utc_now(),
                                error="이번 실행에서 문서 수집 생략",
                            )
                            counts["documents_pending"] += 1
                except Exception as exc:
                    self.store.mark_detail_failure(target["item_key"], str(exc)[:500])
                    counts["failed"] += 1
                    print(f"  !! 물건 {item_no} 상세 처리 실패: {str(exc)[:300]}")
            elif item_no:
                print(f"  -- 화면 물건번호 {item_no}는 이번 수집 대상이 아님")
            else:
                print("  !! 상세 화면에서 물건번호를 읽지 못함")

            if position < len(enabled_indices) - 1:
                await self._return_to_case_detail(page)

        disabled_by_no = {no: disabled for no, disabled in button_states if no}
        for item_no, target in target_by_no.items():
            if item_no in seen_item_nos:
                continue
            if disabled_by_no.get(item_no) is True:
                self.store.mark_detail_unavailable(
                    target["item_key"], "물건상세조회 버튼 비활성 (종결·취하 등으로 조회 불가)", shared
                )
                counts["unavailable"] += 1
            else:
                self.store.mark_detail_failure(
                    target["item_key"], f"물건번호 {item_no} 상세 버튼을 찾지 못함"
                )
                counts["failed"] += 1
        return counts

    async def _select_court_option(self, page: Page, court: str) -> None:
        """목록 화면은 '동부지원'처럼 축약된 법원명을 쓰는데 사건검색 셀렉트는
        '부산동부지원' 같은 전체 명칭이라 라벨 완전일치가 실패한다. 포함 관계로 매칭한다."""
        result = await page.evaluate(
            """
            ({ selector, court }) => {
              const select = document.querySelector(selector);
              if (!select) return { state: 'no_select', optionCount: 0 };
              const options = [...select.options];
              const labelOf = (option) => (option.textContent || '').trim();
              const option =
                options.find((item) => labelOf(item) === court)
                || options.find((item) => labelOf(item).includes(court))
                || options.find((item) => labelOf(item).length >= 3 && court.includes(labelOf(item)));
              if (!option) return { state: 'no_match', optionCount: options.length };
              select.value = option.value;
              select.dispatchEvent(new Event('change', { bubbles: true }));
              select.dispatchEvent(new Event('input', { bubbles: true }));
              return { state: 'ok', label: labelOf(option) };
            }
            """,
            {"selector": COURT_SELECTOR, "court": court},
        )
        state = result.get("state") if isinstance(result, dict) else ""
        if state == "ok":
            await page.wait_for_timeout(300)
            return
        if state == "no_match" and int(result.get("optionCount", 0)) > 1:
            # 옵션은 정상 로드됐는데 이름이 안 맞는 것 — 데이터 문제(양성 오류)
            raise LookupError(f"사건검색 법원 옵션에 없음: {court}")
        # 셀렉트가 없거나 옵션이 비어 있으면 화면 미로딩 — 인프라 장애로 취급해
        # 거버너가 차단 징후로 세도록 한다 (양성으로 분류하면 정체를 못 잡는다)
        raise RuntimeError(
            f"사건검색 화면 미로딩 (법원 옵션 {int(result.get('optionCount', 0))}개): {court}"
        )

    async def _open_case_search(self, page: Page) -> None:
        # SPA라 URL로는 화면 상태를 알 수 없다. 이전 사건의 상세 화면에 남아 있으면
        # 검색폼이 가려져 있으므로, 짧게 확인하고 바로 새로 연다.
        # (URL만 보고 goto를 생략하면 케이스마다 20초 타임아웃을 지불한다.)
        try:
            await page.wait_for_selector(COURT_SELECTOR, state="visible", timeout=2_000)
            return
        except PlaywrightTimeoutError:
            pass
        await page.goto(COURT_CASE_SEARCH_URL, wait_until="domcontentloaded", timeout=30_000)
        await page.wait_for_selector(COURT_SELECTOR, state="visible", timeout=20_000)

    async def _extract_case_shared(self, page: Page) -> dict[str, Any]:
        case_tables = await extract_tables(page)
        if not (CASE_TABS or self.results_only):
            return {"case_tables": case_tables, "schedule_tables": [], "filing_and_service_tables": []}
        await self._click_if_present(page, SCHEDULE_TAB_SELECTOR)
        schedule_tables = await extract_tables(page)
        await self._click_if_present(page, FILING_TAB_SELECTOR)
        filing_tables = await extract_tables(page)
        await self._click_if_present(page, CASE_TAB_SELECTOR)
        return {
            "case_tables": case_tables,
            "schedule_tables": schedule_tables,
            "filing_and_service_tables": filing_tables,
        }

    async def _extract_item_detail(self, page: Page, *, near_sales: bool = False) -> dict[str, Any]:
        try:
            await page.wait_for_selector(
                "img[alt*='전경도'], img[alt*='내부구조도']",
                state="attached",
                timeout=3_000,
            )
        except PlaywrightTimeoutError:
            pass
        if near_sales:
            await self._open_near_sales(page)
        tables = await extract_tables(page)
        sections = await extract_sections(page)
        appraisal_summary = html.unescape(await extract_appraisal_summary(page))
        photos = await page.evaluate(
            """
            () => [...document.querySelectorAll('img')]
              .map((img, domIndex) => ({
                label: (img.alt || img.title || '').trim(),
                src: img.src || '',
                dom_index: domIndex,
              }))
              .filter((item) => item.src && /전경도|내부구조도/.test(item.label))
            """
        )
        item_no = find_table_value(tables, "물건번호")
        return {
            "item_no": item_no,
            "tables": tables,
            "sections": sections,
            "appraisal_summary": appraisal_summary,
            "photo_data": photos,
            "source_url": page.url,
        }

    async def _open_near_sales(self, page: Page) -> bool:
        """'인근매각물건사례'를 조회해 표를 채운다. 안 하면 머리글만 받는다(G08).

        화면 구조가 문서에 적혀 있던 것과 다르다. `인근매각통계` 라는 버튼을 누르는
        게 아니라, 그 위 절의 **`검색` 버튼**(`btn_srchNearHist`)이 조회를 돌리고
        그제야 탭 묶음이 나타난다. 누르기 전에는 묶음 전체가 `display:none` 이라
        탭은 0x0이고, 그래서 탭을 직접 누르려 하면 영원히 기다린다.

        실측(제주 2025타경9291): 누른 뒤 묶음 높이 0 → 325, 표가 3개월·6개월·
        12개월 세 줄로 찬다. 누르기 전에는 머리글 한 줄뿐이다.

        **기다리는 조건을 잘못 고르면 안 기다린 것과 같다.** 묶음은 즉시 보이는데
        내용은 그 뒤에 온다. 조건을 세 번 틀렸고 셋 다 클릭 직후 이미 참이었다 —
        `보이면 끝`, 묶음에 `N개월`이 있으면 끝(기간 표기는 데이터 전부터 DOM에
        있다), 묶음에 `td`가 든 행이 있으면 끝(묶음 안에 **다른 표가 하나 더**
        있고 그것이 이미 `td`를 갖고 있다). 세 번 다 16건을 재면 16건 모두 머리글
        한 줄만 받고 성공으로 넘어갔다.

        그래서 DOM이 실제로 어떻게 변하는지 찍어 보고 조건을 정했다.

            [클릭 전]   통계표 tr 1 · td행 0      다른 표 tr 1 · td행 1
            [+0ms]     통계표 tr 1 · td행 0
            [+500ms]   통계표 tr 4 · td행 3      ← 데이터 도착

        **읽어 갈 그 표 하나**를 본다. 캡션에 `매각가율`이 든 표에 `td` 행이
        생길 때까지다. `extract_tables`가 읽어 가는 것과 같은 것이라 어긋날 수 없다.

        나머지 두 탭(`인근매각물건` 237행 · `인근진행물건` 196행)은 누르지 않는다.
        물건 하나에 수백 행이라 상세 payload가 감당이 안 되고, 우리가 원한 것은
        그것을 요약한 통계 네 줄이다.

        **소급은 안 된다.** 종국된 사건은 물건상세가 아예 안 열리므로 이미 쌓인
        빈 표는 그대로 남는다. 앞으로 수집하는 진행 물건부터 채워진다.

        못 눌러도 수집은 계속한다. 이건 덤이지 본체가 아니다.
        """
        try:
            button = page.locator(NEAR_SALES_SEARCH_SELECTOR)
            if not await button.count():
                return False
            await button.first.click(timeout=5_000)
            await page.wait_for_function(
                """(selector) => {
                  const group = document.querySelector(selector);
                  if (!group) return false;
                  const table = [...group.querySelectorAll('table')].find(
                    (item) => (item.caption ? item.caption.innerText : '').includes('매각가율'));
                  if (!table) return false;
                  return [...table.querySelectorAll('tr')].some(
                    (row) => row.querySelector('td'));
                }""",
                arg=NEAR_SALES_GROUP_SELECTOR,
                timeout=8_000,
            )
            return True
        except Exception:  # noqa: BLE001 - 덤이므로 실패해도 넘어간다
            return False

    async def _collect_item_documents(
        self,
        page: Page,
        target: dict[str, Any],
    ) -> dict[str, int]:
        result = {"collected": 0, "pending": 0}
        if is_vehicle_auction(target.get("category"), target.get("case_type")):
            return result  # 자동차·중기는 명세서·현황조사서를 찾지 않는다(store.VEHICLE_SQL)
        existing = self.store.document_statuses(target["item_key"], sale_date=target.get("sale_date", ""))
        pending_documents = [
            (document_type, lead_days)
            for document_type, lead_days in DOCUMENT_TYPES.items()
            if existing.get(document_type) != "collected"
        ]
        for document_type, lead_days in pending_documents:
            popup: Page | None = None
            try:
                button = page.locator(f"input[value='{document_type}'], button:has-text('{document_type}')")
                visible_button = None
                for index in range(await button.count()):
                    candidate = button.nth(index)
                    if await candidate.is_visible() and await candidate.is_enabled():
                        visible_button = candidate
                        break
                if visible_button is None:
                    next_retry = document_next_retry(target.get("sale_date", ""), lead_days)
                    self.store.save_document_status(
                        target["item_key"],
                        document_type,
                        status="pending",
                        error="문서 보기 버튼 없음",
                        next_retry_at=next_retry or retry_after(days=1),
                    )
                    result["pending"] += 1
                elif document_type == "현황조사서":
                    metadata = await self._collect_inline_document(page, visible_button)
                    has_content = document_has_body(metadata, None)
                    self.store.save_document_status(
                        target["item_key"],
                        document_type,
                        status="collected" if has_content else "metadata_only",
                        title=document_type,
                        source_url=page.url,
                        metadata=metadata,
                        next_retry_at="" if has_content else retry_after(hours=12),
                    )
                    result["collected" if has_content else "pending"] += 1
                else:
                    async with page.expect_popup(timeout=20_000) as popup_info:
                        await visible_button.click()
                    popup = await popup_info.value
                    await popup.wait_for_load_state("domcontentloaded", timeout=20_000)
                    try:
                        await popup.wait_for_function(
                            "() => document.body && document.body.innerText.trim().length > 40",
                            timeout=6_000,
                        )
                    except PlaywrightTimeoutError:
                        pass
                    await popup.wait_for_timeout(200)
                    metadata = await extract_tables(popup)
                    title = find_document_title(metadata) or document_type
                    # 이 팝업(매각물건명세서)은 본문이 표가 아니라 다른 시스템의
                    # StreamDocs 뷰어 iframe 안에 그려진다. 팝업 자체에서 뽑을 수 있는 건
                    # 사건 정보와 문서 목록뿐이라, 뷰어에서 본문 텍스트를 따로 가져온다.
                    body_text = await self._read_streamdocs_text(popup)
                    download = (
                        await self._download_document(popup, target["item_key"], document_type)
                        if self.download_document_files
                        else None
                    )
                    # 예전에는 파일을 받았을 때만 collected로 쳤다. 그래서 파일 저장을 끄고
                    # 돌리는 평소 운영에서는 이 문서가 영원히 collected가 되지 못했다.
                    # 다른 두 문서와 같이 '본문을 확보했는가'로 판정한다.
                    has_content = len(body_text) >= STREAMDOCS_MIN_CHARS or bool(download)
                    self.store.save_document_status(
                        target["item_key"],
                        document_type,
                        status="collected" if has_content else "metadata_only",
                        title=title,
                        source_url=popup.url,
                        file_path=download.get("file_path", "") if download else "",
                        content_type=download.get("content_type", "") if download else "",
                        file_size=download.get("file_size", 0) if download else 0,
                        sha256=download.get("sha256", "") if download else "",
                        metadata={
                            "tables": metadata,
                            "text": body_text,
                            "capture_method": (
                                download.get("capture_method", "") if download else
                                ("streamdocs_text" if body_text else "")
                            ),
                        },
                        next_retry_at="" if has_content else retry_after(hours=12),
                    )
                    result["collected" if has_content else "pending"] += 1
            except DocumentUnavailable as exc:
                # 법원이 '없다' 고 답한 것이다(현황조사서는 지목·건물·선박에만 있다, 함정 ⑦). 12시간마다 다시 묻지 않고
                # 이번 기일이 지난 뒤(유찰이면 새 기일 창)에 한 번만 다시 본다 — lead_days=-1 이 '기일 다음날'.
                # 문구는 error 에 남겨 감사한다(11-25: 활성 199건이 시간 초과로 적혀 최다 79번 다시 물었다).
                self.store.save_document_status(
                    target["item_key"],
                    document_type,
                    status="unavailable",
                    error=f"법원 알림창: {exc}"[:500],
                    next_retry_at=document_next_retry(target.get("sale_date", ""), -1) or retry_after(days=7),
                )
            except Exception as exc:
                self.store.save_document_status(
                    target["item_key"],
                    document_type,
                    status="pending",
                    error=str(exc)[:500],
                    next_retry_at=retry_after(hours=12),
                )
                result["pending"] += 1
            finally:
                if popup is not None and not popup.is_closed():
                    await popup.close()
            await page.wait_for_timeout(500)
        return result

    async def _read_streamdocs_text(self, popup: Page) -> str:
        """StreamDocs 뷰어 iframe에서 문서 본문 텍스트를 읽는다.

        뷰어는 문서를 그려 넣는 데 시간이 들쭉날쭉하다(실측 7~8초, 때로 그 이상).
        고정 대기로는 페이지 표시('1/5')만 잡히고 본문을 놓치므로, 내용이 임계치를
        넘고 두 번 연속 같아질 때까지 기다린다. 텍스트 레이어가 전 페이지를 한 번에
        담고 있어 페이지를 넘길 필요는 없다."""
        deadline = time.monotonic() + STREAMDOCS_MAX_WAIT
        last = ""
        stable = 0
        while time.monotonic() < deadline:
            frame = next((f for f in popup.frames if STREAMDOCS_FRAME_HINT in f.url), None)
            if frame is not None:
                # 2026-09-25 법원 점검 뒤 뷰어가 페이지를 그림으로만 그리고 글자 층을 안 깐다
                # (iframe 글자는 '1/2' 뿐). 그 뒤 명세서 1,331건이 전부 본문 없이 들어왔다.
                # 뷰어 검색이 쓰는 글자 API(`…/documents/{id}/texts`)는 살아 있어 문서 전체를
                # 평문으로 준다. 예전 글자 층 모양(줄 사이 빈 줄)에 맞춰 넘긴다.
                try:
                    api_text = await frame.evaluate(STREAMDOCS_TEXTS_JS)
                except Exception:  # noqa: BLE001 - 아직 문서를 안 불렀으면 다음 회차에
                    api_text = ""
                if len(api_text) >= STREAMDOCS_MIN_CHARS:
                    return "\n\n".join(api_text.splitlines()).strip()
                try:
                    text = await frame.evaluate(
                        "() => document.body ? document.body.innerText : ''"
                    )
                except Exception:  # noqa: BLE001 - 렌더 도중 프레임이 갈리면 다음 회차에 다시 본다
                    text = ""
                if len(text) >= STREAMDOCS_MIN_CHARS:
                    if text == last:
                        stable += 1
                        if stable >= 2:
                            return text.strip()
                    else:
                        stable = 0
                last = text
            await popup.wait_for_timeout(600)
        return last.strip() if len(last) >= STREAMDOCS_MIN_CHARS else ""

    async def _collect_inline_document(self, page: Page, button: Any) -> dict[str, Any]:
        await button.click()
        dialog = page.locator("[role='dialog']:visible").last
        await dialog.wait_for(state="visible", timeout=15_000)
        # 고정 대기 대신 다이얼로그에 내용이 붙는 것을 확인한다.
        try:
            await dialog.locator("table, iframe, p, pre").first.wait_for(state="attached", timeout=5_000)
        except PlaywrightTimeoutError:
            pass
        await page.wait_for_timeout(200)
        try:
            metadata: dict[str, Any] = {
                "tables": await extract_tables_from_locator(dialog),
                "text": (await dialog.inner_text()).strip(),
            }
            iframe_locator = dialog.locator("iframe")
            if await iframe_locator.count():
                handle = await iframe_locator.first.element_handle()
                frame = await handle.content_frame() if handle is not None else None
                if frame is not None:
                    await frame.wait_for_load_state("domcontentloaded", timeout=20_000)
                    try:
                        await frame.wait_for_function(
                            "() => (document.body && document.body.innerText.trim().length > 40)"
                            " || document.querySelector('table, embed, object, img')",
                            timeout=6_000,
                        )
                    except PlaywrightTimeoutError:
                        pass
                    await frame.wait_for_timeout(200)
                    metadata["iframe"] = {
                        "url": frame.url,
                        "tables": await extract_tables(frame),
                        "sections": await extract_sections(frame),
                        "text": (await frame.locator("body").inner_text()).strip(),
                        "resources": await frame.evaluate(
                            """
                            () => [...document.querySelectorAll('a,img,embed,object,iframe')]
                              .map((element) => element.href || element.src || element.data || '')
                              .filter((url) => /^https?:/.test(url))
                            """
                        ),
                    }
            return metadata
        finally:
            # 조사서 창 대신(또는 그 위에) 법원 알림창이 뜨면 '닫기' 가 아니라 '확인' 으로 닫힌다. 전에는 그걸 못 닫아
            # 아래 닫힘 대기가 시간 초과로 끝났고, 그 문구는 버려졌다. 문구는 textarea 의 value 에 있다(logs/blocks 실물).
            message = ""
            box = page.locator("[role='dialog'].messagebox:visible").last
            if await box.count():
                message = (await box.locator("textarea").first.input_value()).strip() or "문구 못 읽음"
                await box.locator("input[value='확인']:visible").first.click()
                await box.wait_for(state="hidden", timeout=10_000)
            close_buttons = dialog.locator("input[value='닫기'], button:has-text('닫기')")
            for index in range(await close_buttons.count()):
                candidate = close_buttons.nth(index)
                if await candidate.is_visible() and await candidate.is_enabled():
                    await candidate.click()
                    break
            await dialog.wait_for(state="hidden", timeout=10_000)
            if COURT_BLOCK_MARKER in message:  # 차단은 '없음' 이 아니다 — 평소처럼 12시간 뒤 다시
                raise RuntimeError(f"법원 알림창: {message}")
            if message:
                raise DocumentUnavailable(message)

    async def _download_document(
        self,
        popup: Page,
        item_key: str,
        document_type: str,
    ) -> dict[str, Any] | None:
        buttons = popup.locator("input[value='파일저장'], button:has-text('파일저장')")
        visible_button = None
        for index in range(await buttons.count()):
            candidate = buttons.nth(index)
            if await candidate.is_visible():
                visible_button = candidate
                break
        if visible_button is None:
            return await self._capture_rendered_document(popup, item_key, document_type)
        try:
            async with popup.expect_download(timeout=12_000) as download_info:
                await visible_button.click()
            download = await download_info.value
            suffix = Path(download.suggested_filename).suffix or ".pdf"
            target_dir = self.asset_dir / safe_path_part(item_key) / "documents"
            target_dir.mkdir(parents=True, exist_ok=True)
            target_path = target_dir / f"{safe_path_part(document_type)}{suffix}"
            await download.save_as(target_path)
            content = target_path.read_bytes()
            return {
                "file_path": str(target_path.resolve()),
                "content_type": mimetypes.guess_type(target_path.name)[0] or "application/octet-stream",
                "file_size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
                "capture_method": "original_download",
            }
        except PlaywrightTimeoutError:
            return await self._capture_rendered_document(popup, item_key, document_type)

    async def _capture_rendered_document(
        self,
        popup: Page,
        item_key: str,
        document_type: str,
    ) -> dict[str, Any] | None:
        target_dir = self.asset_dir / safe_path_part(item_key) / "documents"
        target_dir.mkdir(parents=True, exist_ok=True)
        pdf_path = target_dir / f"{safe_path_part(document_type)}-rendered.pdf"
        try:
            await popup.emulate_media(media="screen")
            await popup.pdf(
                path=pdf_path,
                format="A4",
                print_background=True,
                margin={"top": "8mm", "right": "8mm", "bottom": "8mm", "left": "8mm"},
            )
            if pdf_path.stat().st_size > 5_000:
                content = pdf_path.read_bytes()
                return {
                    "file_path": str(pdf_path.resolve()),
                    "content_type": "application/pdf",
                    "file_size": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "capture_method": "rendered_pdf",
                }
        except Exception as exc:
            print(f"  -- {document_type} PDF 대체 저장 실패: {str(exc)[:200]}")

        image_path = target_dir / f"{safe_path_part(document_type)}-rendered.png"
        try:
            await popup.screenshot(path=image_path, full_page=True)
            content = image_path.read_bytes()
            if len(content) <= 20_000:
                return None
            return {
                "file_path": str(image_path.resolve()),
                "content_type": "image/png",
                "file_size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
                "capture_method": "rendered_screenshot",
            }
        except Exception as exc:
            print(f"  -- {document_type} 화면 대체 저장 실패: {str(exc)[:200]}")
            return None

    async def _search_case(self, page: Page, court: str, match: re.Match[str]) -> None:
        """사건검색 화면에서 사건 하나를 연다."""
        await self._open_case_search(page)
        await self._select_court_option(page, court)
        await page.locator(CASE_YEAR_SELECTOR).select_option(label=match.group("year"))
        await page.locator(CASE_NUMBER_SELECTOR).fill(match.group("number"))
        await page.locator(CASE_SEARCH_BUTTON_SELECTOR).click()
        # 고정 1초 대기는 응답이 늦으면 '검색 결과 없음' 오탐으로 케이스 전체를
        # 실패 처리한다. 버튼이 붙을 때까지 기다린다.
        try:
            await page.wait_for_selector(ITEM_DETAIL_BUTTON_SELECTOR, state="attached", timeout=15_000)
        except PlaywrightTimeoutError:
            pass
        await page.wait_for_timeout(300)

    async def _return_to_case_detail(self, page: Page) -> None:
        button = page.locator(CASE_DETAIL_BUTTON_SELECTOR)
        try:
            if await button.count():
                await button.first.click(timeout=5_000)
                # 버튼이 다시 붙기 전에 다음 물건을 클릭하면 비활성 레이스가 난다.
                await page.wait_for_selector(ITEM_DETAIL_BUTTON_SELECTOR, state="attached", timeout=10_000)
                await page.wait_for_timeout(300)
                return
        except PlaywrightTimeoutError:
            pass
        await page.goto(COURT_CASE_SEARCH_URL, wait_until="domcontentloaded", timeout=30_000)

    async def _click_if_present(self, page: Page, selector: str) -> bool:
        locator = page.locator(selector)
        if not await locator.count():
            return False
        await locator.first.click()
        await page.wait_for_timeout(300)
        return True

    async def _save_photos(
        self,
        page: Page,
        item_key: str,
        photos: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        saved: list[dict[str, Any]] = []
        for index, photo in enumerate(photos, start=1):
            loaded = await self._load_photo(page, photo)
            if loaded is None:
                continue
            content, mime = loaded
            # 사이트가 JPEG를 image/png로 알려주는 경우가 많다(실측 표본 300건 중
            # 286건이 실제로는 JPEG). 알려준 값을 그대로 믿으면 파일 확장자와
            # Content-Type이 전부 어긋난다. 바이트가 말하는 쪽을 우선한다.
            mime = sniff_image_mime(content) or mime
            digest = hashlib.sha256(content).hexdigest()
            suffix = ".jpg" if "jpeg" in mime else ".png" if "png" in mime else ".gif" if "gif" in mime else ".bin"
            label = photo.get("label", "") or f"사진_{index}"
            target_dir = self.asset_dir / safe_path_part(item_key) / "photos"
            target_dir.mkdir(parents=True, exist_ok=True)
            target_path = target_dir / f"{index:02d}-{digest[:16]}{suffix}"
            if not target_path.exists():
                target_path.write_bytes(content)
            asset_id = self.store.save_asset(
                item_key,
                kind="photo",
                label=label,
                file_path=str(target_path.resolve()),
                content_type=mime,
                sha256=digest,
                file_size=len(content),
            )
            saved.append(
                {
                    "id": asset_id,
                    "label": label,
                    "content_type": mime,
                    "file_size": len(content),
                    "sha256": digest,
                    "source_url": photo.get("src", "") if str(photo.get("src", "")).startswith("http") else "",
                }
            )
        return saved

    async def _load_photo(self, page: Page, photo: dict[str, Any]) -> tuple[bytes, str] | None:
        source = str(photo.get("src", ""))
        match = DATA_URI_RE.match(source)
        if match:
            try:
                return base64.b64decode(match.group("data"), validate=False), match.group("mime").lower()
            except (ValueError, binascii.Error):
                return None

        if source.startswith(("http://", "https://")):
            try:
                response = await page.context.request.get(
                    source,
                    headers={"Referer": page.url},
                    timeout=20_000,
                )
                if response.ok:
                    content = await response.body()
                    mime = response.headers.get("content-type", "image/jpeg").split(";", 1)[0]
                    if content:
                        return content, mime
            except Exception:
                pass

        try:
            encoded = await page.evaluate(
                """
                async (url) => {
                  const response = await fetch(url);
                  const blob = await response.blob();
                  const bytes = new Uint8Array(await blob.arrayBuffer());
                  let binary = '';
                  for (let index = 0; index < bytes.length; index += 0x8000) {
                    binary += String.fromCharCode(...bytes.subarray(index, index + 0x8000));
                  }
                  return {mime: blob.type || 'image/jpeg', data: btoa(binary)};
                }
                """,
                source,
            )
            return base64.b64decode(encoded["data"]), str(encoded["mime"]).lower()
        except Exception:
            try:
                content = await page.locator("img").nth(int(photo.get("dom_index", -1))).screenshot()
                return content, "image/png"
            except Exception:
                return None


IMAGE_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)


def sniff_image_mime(content: bytes) -> str:
    """이미지 바이트 앞머리로 실제 형식을 판정한다. 모르면 빈 문자열."""
    for signature, mime in IMAGE_SIGNATURES:
        if content.startswith(signature):
            return mime
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return ""


# 뷰어 껍데기가 늘 붙여 보내는 안내 문구. 이것이 '내용'으로 세어지면 안 된다.
_VIEWER_BOILERPLATE = ("열람이 안될 경우", "아크로벳", "PDF Viewer")
DOCUMENT_BODY_MIN_CHARS = 200


def document_has_body(metadata: dict[str, Any], download: dict[str, Any] | None = None) -> bool:
    """문서 본문을 **실제로** 받았는가.

    예전 판정은 iframe 에 `text`·`tables`·`resources` 가 **하나라도** 있으면 참이었다.
    그런데 감정평가서 뷰어는 Adobe 안내 이미지(`getacro.gif`)와 "열람이 안될 경우…"
    문구를 **항상** 보낸다. 그래서 본문을 한 글자도 못 받은 56,123건이 `collected`
    로 적혔다 — 상태가 거짓말을 하니 아무도 문제를 몰랐다.

    껍데기는 내용이 아니다. **읽을 수 있는 본문이나 내려받은 파일**만 센다.

    PDF 주소를 아는 것도 내용이 아니다. 주소는 받아 올 실마리일 뿐 우리가 가진 것이
    아니므로 `metadata_only` 로 남긴다 — 주소는 metadata 에 그대로 있어 나중에 쓴다.

    **글자 수로 가르려 하면 또 틀린다.** 본문이 뷰어 안에 있을 때, 바깥 법원 화면에도
    글자가 있다 — 법원·사건번호·명령회차가 적힌 머리표다. 그것이 202~324자라
    threshold 를 어디에 두든 감정평가서가 '본문 있음' 으로 새어 나갔다(실측: 감정평가서
    최대 324자 · 현황조사서 최소 277자로 구간이 겹친다).

    그래서 길이가 아니라 **구조**로 가른다. 본문을 뷰어에 위임한 문서는 그 뷰어가
    비어 있으면 본문이 없는 것이다. 바깥 머리표가 몇 자든 상관없다.
    """
    if download and download.get("file_path"):
        return True

    iframe = metadata.get("iframe") or {}
    안쪽 = str(iframe.get("text") or "")
    껍데기뿐 = any(말 in 안쪽 for 말 in _VIEWER_BOILERPLATE)
    if iframe and (껍데기뿐 or not 안쪽.strip()):
        # 본문을 남의 뷰어에 맡겨 놓고 그 뷰어가 비었다. 바깥 글자는 머리표다.
        return False
    if len(안쪽) >= DOCUMENT_BODY_MIN_CHARS:
        return True
    return len(str(metadata.get("text") or "")) >= DOCUMENT_BODY_MIN_CHARS


async def extract_tables(page: Page) -> list[dict[str, Any]]:
    return await page.evaluate(
        r"""
        () => {
          const clean = (value) => (value || '').replace(/\s+/g, ' ').trim();
          const cellText = (cell) => {
            const visible = clean(cell.innerText);
            if (visible) return visible;
            const values = [...cell.querySelectorAll('input,select,textarea')]
              .map((control) => {
                if (control.tagName === 'SELECT') {
                  return clean(control.selectedOptions?.[0]?.textContent || control.value);
                }
                return clean(control.value);
              })
              .filter(Boolean);
            return values.join(' ') || clean(cell.textContent);
          };
          return [...document.querySelectorAll('table')]
            .map((table) => ({
              caption: clean(table.getAttribute('summary') || table.querySelector('caption')?.innerText || ''),
              rows: [...table.querySelectorAll('tr')]
                .map((tr) => [...tr.querySelectorAll('th,td')].map(cellText).filter(Boolean))
                .filter((row) => row.length),
            }))
            .filter((table) => table.rows.length);
        }
        """
    )


async def item_number_for_button(button: Any) -> str:
    return await button.evaluate(
        r"""
        (element) => {
          const clean = (value) => (value || '').replace(/\s+/g, ' ').trim();
          const group = element.closest('tbody') || element.closest('table');
          if (!group) return '';
          const cells = [...group.querySelectorAll('th,td')];
          const label = cells.find((cell) => clean(cell.innerText || cell.textContent) === '물건번호');
          if (!label) return '';
          const valueCell = label.nextElementSibling;
          const text = clean(valueCell?.innerText || valueCell?.textContent);
          const match = text.match(/\d+/);
          return match ? match[0] : '';
        }
        """
    )


async def extract_appraisal_summary(page: Page) -> str:
    """물건상세 화면의 '감정평가요항표 요약' 본문 (G06).

    **감정평가서 PDF 는 협회 서버라 못 받지만, 그 요약은 법원이 텍스트로 준다.**
    위치·주위환경·교통상황·건물의 구조(마감재·사용승인일)·이용상태·설비내역·
    토지의 형상까지 평가사가 쓴 문장 그대로다. 실측 1,361~1,715자.

    그런데 우리는 최근 400건 중 **0건** 을 긁고 있었다. `extract_sections` 가
    `h2,h3,h4` 제목만 보는데 이 블록은 제목도 내용도 `<div>` 이고,
    `extract_tables` 는 `<table>` 만 본다. **둘 사이로 통째로 빠졌다.**

    제목 div 의 다음 형제가 본문이다. 화면이 바뀌어 그 관계가 깨지면
    '위치 및 주위환경' 을 품은 가장 안쪽 요소로 되짚는다.
    """
    try:
        return await page.evaluate(
            r"""
            () => {
              const clean = (v) => (v || '').replace(/\s+/g, ' ').trim();
              for (const node of document.querySelectorAll('div,td,section')) {
                if (!/^감정평가요항표/.test(clean(node.innerText))) continue;
                if (clean(node.innerText).length > 40) continue;   // 제목만
                const body = node.nextElementSibling;
                if (body && clean(body.innerText).length > 80) return clean(body.innerText);
              }
              // 제목-본문 관계가 깨진 화면: 문구를 품은 가장 안쪽 요소를 쓴다
              let best = '';
              for (const node of document.querySelectorAll('div,td,section')) {
                const text = clean(node.innerText);
                if (!text.includes('위치 및 주위환경')) continue;
                if (!best || text.length < best.length) best = text;
              }
              return best;
            }
            """
        )
    except Exception:  # noqa: BLE001 - 덤이므로 실패해도 수집은 계속한다
        return ""


async def extract_sections(page: Page) -> list[dict[str, str]]:
    return await page.evaluate(
        r"""
        () => {
          const clean = (value) => (value || '').replace(/\s+/g, ' ').trim();
          return [...document.querySelectorAll('h2,h3,h4')].map((heading) => {
            const parts = [];
            let node = heading.nextElementSibling;
            while (node && !/^H[234]$/.test(node.tagName) && parts.join(' ').length < 30000) {
              const text = clean(node.innerText);
              if (text) parts.push(text);
              node = node.nextElementSibling;
            }
            return { title: clean(heading.innerText), text: parts.join(' ') };
          }).filter((section) => section.title && section.text);
        }
        """
    )


async def extract_tables_from_locator(locator: Any) -> list[dict[str, Any]]:
    return await locator.evaluate(
        r"""
        (root) => {
          const clean = (value) => (value || '').replace(/\s+/g, ' ').trim();
          const cellText = (cell) => {
            const visible = clean(cell.innerText);
            if (visible) return visible;
            const values = [...cell.querySelectorAll('input,select,textarea')]
              .map((control) => control.tagName === 'SELECT'
                ? clean(control.selectedOptions?.[0]?.textContent || control.value)
                : clean(control.value))
              .filter(Boolean);
            return values.join(' ') || clean(cell.textContent);
          };
          return [...root.querySelectorAll('table')]
            .map((table) => ({
              caption: clean(table.getAttribute('summary') || table.querySelector('caption')?.innerText || ''),
              rows: [...table.querySelectorAll('tr')]
                .map((tr) => [...tr.querySelectorAll('th,td')].map(cellText).filter(Boolean))
                .filter((row) => row.length),
            }))
            .filter((table) => table.rows.length);
        }
        """
    )


def find_table_value(tables: list[dict[str, Any]], label: str) -> str:
    for table in tables:
        for row in table.get("rows", []):
            for index, cell in enumerate(row[:-1]):
                if cell == label:
                    return str(row[index + 1])
    return ""


def find_document_title(tables: list[dict[str, Any]]) -> str:
    for table in tables:
        if "문서명" not in table.get("caption", ""):
            continue
        for row in table.get("rows", [])[1:]:
            if row:
                return str(row[-1])
    return ""


def document_next_retry(sale_date: str, lead_days: int) -> str:
    try:
        sale = date.fromisoformat(str(sale_date).replace(".", "-")[:10])
    except ValueError:
        return ""
    today = date.today()
    opens = sale - timedelta(days=lead_days)
    if today < opens:
        return datetime.combine(opens, datetime.min.time(), tzinfo=timezone.utc).isoformat(timespec="seconds")
    return ""


def retry_after(*, days: int = 0, hours: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days, hours=hours)).isoformat(timespec="seconds")


def safe_path_part(value: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z가-힣._-]+", "_", str(value)).strip("._")
    return cleaned[:160] or "unknown"


SCHEDULE_ROW_MIN = 7


def _schedule_tables(shared: dict[str, Any] | None) -> Iterator[dict[str, Any]]:
    """사건 화면에서 '기일 내역' 표를 찾아 준다. 탭을 옮겨 다니며 받은 스냅샷이라
    같은 표가 여러 묶음에 들어 있다."""
    for key in ("schedule_tables", "case_tables", "filing_and_service_tables"):
        for table in (shared or {}).get(key) or []:
            if (table.get("caption") or "").replace(" ", "") == "기일내역":
                yield table


def parse_case_schedule(
    shared: dict[str, Any] | None, court: str, case_no: str
) -> list[dict[str, str]]:
    """사건 화면의 '기일 내역' 표에서 물건별 매각기일 결과를 뽑는다.

    물건 상세 쪽 기일내역에는 결과 글자만 있고 금액이 없다. 사건 쪽에는
    '매각 (175,900,000원)'처럼 금액이 붙어 있고, 종결돼서 물건상세조회 버튼이
    막힌 물건도 여기에는 남는다. 한 번 조회로 그 사건 모든 물건이 나온다.

    표 모양: 물건번호 | 감정평가액 | 기일 | 기일종류 | 기일장소 | 최저매각가격 | 기일결과
    """
    rows: list[dict[str, str]] = []
    for table in _schedule_tables(shared):
        for row in table.get("rows") or []:
            if len(row) < SCHEDULE_ROW_MIN or row[3] != "매각기일":
                continue
            item_no = re.sub(r"\D", "", row[0] or "")
            date_match = re.search(r"\d{4}\.\d{2}\.\d{2}", row[2] or "")
            outcome = (row[6] or "").strip()
            # 결과가 빈 칸이면 법원이 아직 안 올린 것이다. 나중에 채워진다.
            if not (item_no and date_match and outcome):
                continue
            rows.append(
                {
                    "수집구분": "기일내역",
                    "법원": court,
                    "사건번호": case_no,
                    "물건번호": item_no,
                    "감정평가액": row[1] or "",
                    "매각기일": date_match.group(0),
                    "최저매각가격": row[5] or "",
                    "매각결과": outcome,
                }
            )
        if rows:
            return rows
    return rows


def collect_details_sync(
    store: AuctionStore,
    *,
    limit: int | None = None,
    include_inactive: bool = False,
    force: bool = False,
    item_key: str = "",
    asset_dir: str | Path = "data/auction-assets",
    delay: float = 1.5,
    headful: bool = False,
    collect_documents: bool = True,
    download_document_files: bool = False,
    workers: int = 3,
    results_only: bool = False,
    stop_in_quiet_hours: bool = False,
) -> DetailCollectionSummary:
    with singleton_lock(store.db_path.parent / "collect-details.pid") as acquired:
        if not acquired:
            print("상세 수집이 이미 실행 중이라 이번 실행은 건너뜁니다 (data/collect-details.pid).")
            return DetailCollectionSummary()
        crawler = CourtAuctionDetailCrawler(
            store,
            asset_dir=asset_dir,
            delay=delay,
            headful=headful,
            collect_documents=collect_documents,
            download_document_files=download_document_files,
        )
        crawler.stop_in_quiet_hours = stop_in_quiet_hours
        return asyncio.run(
            crawler.collect_due(
                limit=limit,
                include_inactive=include_inactive,
                force=force,
                item_key=item_key,
                workers=workers,
                results_only=results_only,
            )
        )
