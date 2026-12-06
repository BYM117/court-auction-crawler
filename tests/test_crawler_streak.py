"""망가진 창이 연속 0건을 돌려줄 때 창을 새로 띄우고 연속 0건 구간을 전부 다시 치는지(2026-10-28 마산·진주)."""

import asyncio
import unittest
from datetime import date
from unittest import mock

from court_auction_crawler import crawler
from court_auction_crawler.models import AuctionItem, SearchOptions


class _Browser:
    async def new_page(self, **_):
        return object()

    async def close(self):
        pass


class _Playwright:
    def __init__(self):
        self.chromium = self

    async def launch(self, **_):
        return _Browser()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


class EmptyStreakRetryTest(unittest.TestCase):
    def test_refresh_retries_every_partition_in_the_empty_run(self):
        bot = crawler.CourtAuctionCrawler(SearchOptions())
        state = {"broken": True}

        async def noop(*_, **__):
            return None

        async def courts(*_):
            return ["A", "B", "C", "D"]

        async def restart(*_):
            state["broken"] = False
            return object()

        async def collect(_page, partition, _config):
            if state["broken"]:
                return []
            return [AuctionItem({"사건번호": f"{partition.court} 2026타경1", "물건번호": "1"})]

        bot._collection_configs = lambda: [crawler.CURRENT_SEARCH]
        bot._open_search_page = noop
        bot._get_court_options = courts
        bot._filter_courts = lambda c: c
        bot._date_range_for_config = lambda _: (date(2026, 10, 28), date(2026, 10, 28))
        bot._restart_page = restart
        bot._collect_partition = collect

        saved: list[tuple[str, int]] = []
        with mock.patch.object(crawler, "async_playwright", _Playwright), \
                mock.patch.object(crawler, "_prefer_local_browser_cache", lambda: None):
            items = asyncio.run(bot.collect_all(lambda p, got: saved.append((p.court, len(got)))))

        self.assertEqual(len(items), 4)
        self.assertEqual({court for court, n in saved if n}, {"A", "B", "C", "D"})


class ResultScreenEmptyStreakTest(unittest.TestCase):
    """매각결과 화면이 중간에 망가지면 남은 법원이 전부 0건이 되던 것(11-09 49곳 · 11-21 53곳)."""

    def test_broken_tail_is_retried_once_in_a_fresh_window(self):
        bot = crawler.CourtAuctionCrawler(SearchOptions())
        courts = [f"법원{i}" for i in range(8)]
        state = {"broken": False, "restarted": False, "court": "", "calls": []}

        async def noop(*_, **__):
            return None

        async def options(*_):
            return courts

        async def select(_page, court, _selector):
            state["court"] = court
            if court == "법원2" and not state["restarted"]:  # 여기서부터 창이 망가진다
                state["broken"] = True

        async def pages(*_):
            state["calls"].append(state["court"])
            if state["broken"]:
                return []
            return [AuctionItem({"사건번호": f"{state['court']} 2026타경1", "물건번호": "1"})]

        async def restart(*_):
            state["broken"], state["restarted"] = False, True
            return object()

        class _Page:
            async def goto(self, *_, **__):
                return None

        class _B(_Browser):
            async def new_page(self, **_):
                return _Page()

        class _P(_Playwright):
            async def launch(self, **_):
                return _B()

        bot._open_search_page = noop
        bot._get_court_options = options
        bot._filter_courts = lambda c: c
        bot._select_court = select
        bot._click_search = noop
        bot._collect_result_pages = pages
        bot._restart_page = restart

        saved: dict[str, int] = {}
        with mock.patch.object(crawler, "async_playwright", _P), \
                mock.patch.object(crawler, "_prefer_local_browser_cache", lambda: None):
            items = asyncio.run(bot.collect_results(lambda court, got: saved.__setitem__(court, len(got))))

        self.assertEqual(len(items), 8)
        self.assertEqual({court for court, n in saved.items() if n}, set(courts))
        # 재시도는 법원마다 한 번뿐이다
        self.assertTrue(all(state["calls"].count(court) <= 2 for court in courts))


class TruncatedPartitionRetryTest(unittest.TestCase):
    """끝까지 못 넘긴 구간을 새 창에서 한 번 더 치고 많은 쪽을 쓰는지(11-30 118/1,076 · 11-25 전주 예정 69 vs 361)."""

    def test_truncated_partition_is_retried_and_the_larger_result_kept(self):
        bot = crawler.CourtAuctionCrawler(SearchOptions())
        calls: list[str] = []

        async def noop(*_, **__):
            return None

        async def courts(*_):
            return ["A"]

        async def restart(*_):
            return object()

        async def collect(_page, partition, _config):
            calls.append(partition.court)
            first = len(calls) == 1
            bot.truncated = first
            n = 2 if first else 5
            return [AuctionItem({"사건번호": f"A 2026타경{i}", "물건번호": "1"}) for i in range(n)]

        bot._collection_configs = lambda: [crawler.CURRENT_SEARCH]
        bot._open_search_page = noop
        bot._get_court_options = courts
        bot._filter_courts = lambda c: c
        bot._date_range_for_config = lambda _: (date(2026, 11, 30), date(2026, 11, 30))
        bot._restart_page = restart
        bot._collect_partition = collect

        saved: list[int] = []
        with mock.patch.object(crawler, "async_playwright", _Playwright), \
                mock.patch.object(crawler, "_prefer_local_browser_cache", lambda: None):
            items = asyncio.run(bot.collect_all(lambda p, got: saved.append(len(got))))

        self.assertEqual(calls, ["A", "A"])  # 한 번만 다시 친다
        self.assertEqual(saved, [5])
        self.assertEqual(len(items), 5)

    def test_pager_stall_on_existing_page_link_marks_truncated(self):
        """예정 화면은 '총 N건' 을 못 쓰니 '다음 번호가 있는데 안 넘어감' 이 유일한 잘림 신호다."""
        bot = crawler.CourtAuctionCrawler(SearchOptions())

        class _Loc:
            def __init__(self, n):
                self.n = n
                self.first = self

            async def count(self):
                return self.n

            async def scroll_into_view_if_needed(self, **_):
                return None

            async def click(self, **_):
                return None

        class _Page:
            def __init__(self, has_next_link):
                self.has_next_link = has_next_link

            def locator(self, selector):
                if "_page_" in selector or "text-is" in selector:
                    return _Loc(1 if self.has_next_link else 0)
                return _Loc(1)  # 블록 화살표는 마지막 블록에도 보인다

        async def same_token(*_):
            return "같음"

        async def noop(*_, **__):
            return None

        bot._results_token = same_token
        bot._wait_for_results_change = noop

        self.assertFalse(asyncio.run(bot._go_next_page(_Page(True), 3)))
        self.assertTrue(bot.truncated)
        bot.truncated = False
        self.assertFalse(asyncio.run(bot._go_next_page(_Page(False), 3)))
        self.assertFalse(bot.truncated)


if __name__ == "__main__":
    unittest.main()
