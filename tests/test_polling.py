"""轮询、投递与订阅管理：真的插件与子进程，本机上的假源，按宿主真实形状回答的假宿主。"""

import asyncio
import os
import re
import threading
import time

import pytest

import plugin as plugin_module
import feed_child
from conftest import CHAT_A, CHAT_B, Bench, item, rss
from plugin import CONFIG_RELOAD_SCOPE_SELF, RssReaderPlugin, RssState

PAUSED = "聊天回复已暂停"


@pytest.fixture
def feed(server):
    """一个源，基线里有条目 1。"""
    server.pages["/feed"] = rss(item(1))
    return server.url("/feed")


def test_new_items_reach_every_chat_once(tmp_path, server, feed):
    async def main():
        bench = Bench(tmp_path, [(CHAT_A, feed), (CHAT_B, feed)])
        plugin = await bench.start()
        await plugin._poll_once()
        assert bench.host.appended == []
        server.pages["/feed"] = rss(item(2), item(1))
        await plugin._poll_once()
        await plugin._poll_once()
        assert sorted(stream for stream, _ in bench.host.appended) == [CHAT_A, CHAT_B]
        assert sorted(bench.host.triggered) == [CHAT_A, CHAT_B]
        text = bench.host.texts(CHAT_A)
        assert "条目2" in text and "条目1" not in text

    asyncio.run(main())


@pytest.mark.parametrize("failure", [PAUSED, TimeoutError("请求 cap.call 超时")])
def test_an_append_that_fails_is_tried_again_until_it_succeeds(tmp_path, server, feed, failure, caplog):
    """宿主的回答是 success=false，或者没有回答；插件中途重启也不丢。"""

    async def main():
        bench = Bench(tmp_path, [(CHAT_A, feed), (CHAT_B, feed)])
        plugin = await bench.start()
        await plugin._poll_once()
        bench.host.append_errors[CHAT_A] = failure
        server.pages["/feed"] = rss(item(2), item(1))
        await plugin._poll_once()
        assert "条目2" in bench.host.texts(CHAT_B)
        assert bench.host.triggered == [CHAT_B]
        assert len([record for record in caplog.records if CHAT_A in record.getMessage()]) == 1

        plugin = await bench.start()
        server.pages["/feed"] = rss(item(3), item(2), item(1))
        await plugin._poll_once()
        assert bench.host.texts(CHAT_A) == ""

        bench.host.append_errors.clear()
        await plugin._poll_once()
        await plugin._poll_once()
        for chat in (CHAT_A, CHAT_B):
            assert [bench.host.texts(chat).count(f"条目{n}") for n in (1, 2, 3)] == [0, 1, 1]

    asyncio.run(main())


def test_a_trigger_that_fails_does_not_bring_the_items_again(tmp_path, server, feed, caplog):
    async def main():
        bench = Bench(tmp_path, [(CHAT_A, feed)])
        plugin = await bench.start()
        await plugin._poll_once()
        bench.host.trigger_error = "未找到已存在的聊天流"
        server.pages["/feed"] = rss(item(2), item(1))
        await plugin._poll_once()
        await plugin._poll_once()
        assert len(bench.host.appended) == len(bench.host.triggered) == 1
        assert "没能触发主动处理" in caplog.text

    asyncio.run(main())


def test_a_feed_that_never_answers_does_not_stop_the_others(tmp_path, server, feed, monkeypatch):
    limits = getattr(plugin_module, "_CHILD_LIMITS", {})
    monkeypatch.setattr(plugin_module, "_CHILD_LIMITS", {**limits, "cpu_seconds": -1}, raising=False)

    def drip(request):
        request.send_response(200)
        request.end_headers()
        try:
            while True:
                request.wfile.write(b" ")
                time.sleep(0.05)
        except OSError:
            pass

    async def main():
        bench = Bench(
            tmp_path, [(CHAT_A, server.url("/drip")), (CHAT_A, feed)], request_timeout_seconds=1.5
        )
        plugin = await bench.start()
        await plugin._poll_once()
        server.pages.update({"/drip": drip, "/feed": rss(item(2), item(1))})
        await asyncio.wait_for(plugin._poll_once(), 10)
        assert "条目2" in bench.host.texts(CHAT_A)

    asyncio.run(main())


def test_an_answer_that_is_no_feed_leaves_everything_as_it_was(tmp_path, server):
    """第一次拉到的是登录页的话，不能拿它当基线：那样整个源都算新的。"""
    url = server.url("/feed")

    async def main():
        bench = Bench(tmp_path, [(CHAT_A, url)])
        plugin = await bench.start()
        for page in (b"<html><title>login</title></html>", rss(item(1), item(2)), b"<html></html>"):
            server.pages["/feed"] = page
            await plugin._poll_once()
        assert bench.host.appended == []
        assert "条目1" in (await plugin.handle_query_rss_feeds(stream_id=CHAT_A))["content"]

    asyncio.run(main())


def test_a_long_backlog_comes_in_portions_and_whole(tmp_path, server):
    """两个源一次来 80 条：同一轮里分三次送完，等得久的在前，一条不少一条不多。"""
    urls = [server.url("/one"), server.url("/two")]
    dated = [item(n, f"{n % 28 + 1:02d} Jan {2000 + n} 00:00:00 GMT") for n in range(90)]

    async def main():
        bench = Bench(tmp_path, [(CHAT_A, url) for url in urls], max_items_per_feed=40)
        plugin = await bench.start()
        server.pages.update({"/one": rss(dated[0]), "/two": rss(dated[1])})
        await plugin._poll_once()
        server.pages.update({"/one": rss(*dated[10:50]), "/two": rss(*dated[50:90])})
        await plugin._poll_once()
        assert [text.count("### ") for _, text in bench.host.appended] == [30, 30, 20]
        assert bench.host.triggered == [CHAT_A]
        await plugin._poll_once()
        assert len(bench.host.appended) == 3
        assert sorted(line for _, text in bench.host.appended for line in text.splitlines() if "### " in line) == sorted(
            f"### 条目{n}" for n in range(10, 90)
        )

    asyncio.run(main())


def _delivered(bench: Bench) -> list[tuple[str, str, str]]:
    """聊天收到的 ``条目<源>-<第几轮>-<第几条>``，按收到的先后。"""
    return re.findall(r"### 条目(\w)-(\d+)-(\d+)", bench.host.texts(CHAT_A))


def test_nothing_is_pushed_out_when_more_is_new_than_one_append_holds(tmp_path, server):
    """三个源每两轮之间各换一批 30 条。0.5.0 每轮只送 30 条，后来的把等着的挤掉了：180、0、0。"""

    async def main():
        bench = Bench(tmp_path, [(CHAT_A, server.url(f"/{name}")) for name in "ABC"])
        plugin = await bench.start()
        for turn in range(7):
            for name in "ABC":
                server.pages[f"/{name}"] = rss(*(item(f"{name}-{turn}-{n}") for n in range(30 if turn else 1)))
            await plugin._poll_once()
        got = _delivered(bench)
        assert len(got) == len(set(got)) == 540
        assert got == sorted(got, key=lambda entry: (int(entry[1]), entry[0]))  # 先来的先到
        assert len(bench.host.appended) == 18 and bench.host.triggered == [CHAT_A] * 6

    asyncio.run(main())


def test_an_append_that_fails_in_the_middle_keeps_the_rest(tmp_path, server, caplog):
    async def main():
        bench = Bench(tmp_path, [(CHAT_A, server.url(f"/{name}")) for name in "ABC"])
        plugin = await bench.start()
        for name in "ABC":
            server.pages[f"/{name}"] = rss(item(f"{name}-0-0"))
        await plugin._poll_once()
        for name in "ABC":
            server.pages[f"/{name}"] = rss(*(item(f"{name}-1-{n}") for n in range(30)))
        bench.host.append_errors[CHAT_A] = ["", PAUSED]
        await plugin._poll_once()
        # 第二份没进去就停下，不再试第三份；到了的那份触发一次
        assert [entry[0] for entry in _delivered(bench)] == ["A"] * 30
        assert len(bench.host.triggered) == 1 and caplog.text.count("下一轮再试") == 1

        plugin = await bench.start()  # 送到的那份已经记在盘上
        await plugin._poll_once()
        got = _delivered(bench)
        assert len(got) == len(set(got)) == 90

    asyncio.run(main())


@pytest.mark.parametrize(
    ("template", "appends"),
    [("", 3), ("### {title} {summary}" + "{summary}" * 100, 30)],
    ids=["long items", "one item over the limit"],
)
def test_an_append_is_limited_by_its_size_too(tmp_path, server, template, appends):
    """每一项都顶到截断长度的条目，三十条有九万多字；单独一条就超限的照样送。"""
    long = "".join(
        f"<item><guid>{n}</guid><title>{'题' * 400}</title><link>https://example.com/{'x' * 2100}</link>"
        f"<description>{'摘' * 600}</description></item>"
        for n in range(30)
    )
    server.pages["/feed"] = rss()

    async def main():
        bench = Bench(tmp_path, [(CHAT_A, server.url("/feed"))], item_template=template)
        plugin = await bench.start()
        await plugin._poll_once()
        server.pages["/feed"] = rss(long)
        await plugin._poll_once()
        assert len(bench.host.appended) == appends and plugin._state.pending(CHAT_A) == []
        if not template:  # 引导语不算在内，不到 200 字
            assert all(len(text) < 40_200 for _, text in bench.host.appended)

    asyncio.run(main())


def test_dates_written_with_slashes_still_order_two_feeds(tmp_path, server):
    """两个源各 30 条，只差一天：列出的 30 条应当全是新的那个源的。"""
    server.pages["/old"] = rss(*(item(f"old-{n}", "2026/12/24 10:00:00") for n in range(30)))
    server.pages["/new"] = rss(*(item(f"new-{n}", "2026/12/25 10:00:00") for n in range(30)))

    async def main():
        bench = Bench(tmp_path, [(CHAT_A, server.url("/old")), (CHAT_A, server.url("/new"))])
        plugin = await bench.start()
        await plugin._poll_once()
        content = (await plugin.handle_query_rss_feeds(stream_id=CHAT_A))["content"]
        assert content.count("### 条目new-") == 30 and "### 条目old-" not in content

    asyncio.run(main())


def _titles(bench: Bench) -> list[str]:
    return [line[4:] for line in bench.host.texts(CHAT_A).splitlines() if line.startswith("### ")]


async def _follow(bench: Bench, url: str, way: str) -> RssReaderPlugin:
    """第一次见到一个源：写在配置里，由轮询拉取；或者麦麦用工具添加。"""
    plugin = await bench.start()
    if way == "tool":
        assert "已为当前聊天流添加" in (await plugin.handle_add_rss_feed(url, stream_id=CHAT_A))["content"]
    await plugin._poll_once()
    return plugin


def test_duplicate_entries_do_not_displace_old_ids_from_baseline(tmp_path, monkeypatch):
    """离线源中重复的条目不应挤掉首次订阅时已存在的其他条目。"""
    url = "https://feed.example/rss"
    bodies = [
        rss(*(item("duplicate") for _ in range(50)), item("old")),
        rss(item("old")),
        rss(item("new"), item("old")),
        rss(item("new"), item("old")),
    ]

    async def fetch_fixture(url, cfg):
        answer = feed_child.parse(bodies.pop(0), url, max_items=cfg.max_items_per_feed,
                                  max_ids=cfg.max_seen_ids_per_feed)
        return answer["title"], [plugin_module._item_from_dict(item) for item in answer["items"]], answer["ids"]

    monkeypatch.setattr(plugin_module, "fetch_feed", fetch_fixture)

    async def main():
        bench = Bench(tmp_path, [(CHAT_A, url)], max_seen_ids_per_feed=50)
        plugin = await bench.start()
        await plugin._poll_once()
        await plugin._poll_once()
        assert bench.host.appended == []
        await plugin._poll_once()
        await plugin._poll_once()
        assert _titles(bench) == ["条目new"]

    asyncio.run(main())


@pytest.mark.parametrize("way", ["config", "tool"])
@pytest.mark.parametrize("dated", [True, False])
def test_an_old_entry_that_moves_up_is_not_new(tmp_path, server, way, dated):
    """源有 100 条，看的是前 30 条：删掉其中几条，后面的旧条目就顶上来。来了一条新的，只送它。"""
    url = server.url("/feed")
    entries = [item(n, f"01 Jan {2100 - n} 00:00:00 GMT" if dated else "") for n in range(100)]
    server.pages["/feed"] = rss(*entries)

    async def main():
        bench = Bench(tmp_path, [(CHAT_A, url)] if way == "config" else [])
        plugin = await _follow(bench, url, way)
        del entries[3], entries[5:15]
        server.pages["/feed"] = rss(*entries)
        await plugin._poll_once()
        assert bench.host.appended == []
        server.pages["/feed"] = rss(item("新来的", "01 Jan 2101 00:00:00 GMT" if dated else ""), *entries)
        await plugin._poll_once()
        await plugin._poll_once()
        assert _titles(bench) == ["条目新来的"]

    asyncio.run(main())


def test_the_baseline_of_a_very_long_feed_is_bounded(tmp_path, server):
    """源有 600 条：最多记 500 个，最新的在内；多出来的是最旧的，以后先忘掉的也是旧的。"""
    url = server.url("/feed")
    server.pages["/feed"] = rss(*(item(n, f"01 Jan {2600 - n} 00:00:00 GMT") for n in range(600)))

    async def main():
        plugin = await _follow(Bench(tmp_path, [(CHAT_A, url)]), url, "config")
        assert plugin._state.get_feed_state(url).seen_ids == [
            *(f"id-{n}" for n in reversed(range(30, 500))),
            *(f"id-{n}" for n in range(30)),  # 拉到的条目还是按原来的办法排在最后
        ]

    asyncio.run(main())


def test_a_hot_list_brings_everything_that_enters_it(tmp_path, server):
    """热榜：按名次排，日期是各条最早发表的时候。新上榜的排在最前，日期比榜上的都旧，或者没有日期。
    只看按日期最新的 30 条时，36 条新的只来得了一部分。"""
    board = [item(f"0-{n}", f"01 Jan {2060 - n} 00:00:00 GMT") for n in range(50)]
    server.pages["/hot"] = rss(*board)

    async def main():
        bench = Bench(tmp_path, [(CHAT_A, server.url("/hot"))])
        plugin = await bench.start()
        await plugin._poll_once()
        entered = []
        for turn in range(1, 13):
            entered += [f"条目{turn}-{n}" for n in range(3)]
            board[:] = [item(f"{turn}-{n}", "01 Jan 2000 00:00:00 GMT" if n else "") for n in range(3)] + board[:-3]
            server.pages["/hot"] = rss(*board)
            await plugin._poll_once()
        assert sorted(_titles(bench)) == sorted(entered)

    asyncio.run(main())


def test_one_poll_can_bring_twice_the_limit_and_all_of_it_arrives(tmp_path, server):
    """榜整个换了一遍，排在最前的 30 条和按日期最新的 30 条完全不同。"""
    server.pages["/hot"] = rss(item(0))

    async def main():
        bench = Bench(tmp_path, [(CHAT_A, server.url("/hot"))])
        plugin = await bench.start()
        await plugin._poll_once()
        server.pages["/hot"] = rss(
            *(item(f"top-{n}", "01 Jan 2000 00:00:00 GMT") for n in range(30)),
            *(item(f"late-{n}", "01 Jan 2030 00:00:00 GMT") for n in range(30)),
        )
        await plugin._poll_once()
        assert sorted(_titles(bench)) == sorted(f"条目{kind}-{n}" for kind in ("top", "late") for n in range(30))

    asyncio.run(main())


def test_what_waits_of_a_feed_taken_out_of_the_config_is_not_sent(tmp_path, server):
    """聊天 A 两个源拿掉一个，聊天 B 唯一的源拿掉；最后一个订阅都不剩。"""
    server.pages.update({"/x": rss(item("x0")), "/y": rss(item("y0"))})
    x, y = server.url("/x"), server.url("/y")

    async def main():
        bench = Bench(tmp_path, [(CHAT_A, x), (CHAT_B, x), (CHAT_A, y)])
        plugin = await bench.start()
        await plugin._poll_once()
        bench.host.append_errors = {CHAT_A: PAUSED, CHAT_B: PAUSED}
        server.pages.update({"/x": rss(item("x1"), item("x0")), "/y": rss(item("y1"), item("y0"))})
        await plugin._poll_once()
        everything = dict(bench.config["rss"])

        def configure(*feeds):
            bench.config["rss"] = {**everything, "feeds": [{"stream_id": chat, "url": url} for chat, url in feeds]}
            plugin.set_plugin_config(bench.config)

        configure((CHAT_A, y))
        bench.host.append_errors = {CHAT_A: PAUSED}
        await plugin._poll_once()
        assert plugin._state.pending(CHAT_B) == [] and len(plugin._state.pending(CHAT_A)) == 1

        configure()  # 一个订阅都没有了
        plugin = await bench.start()
        await plugin._poll_once()
        configure((CHAT_A, x), (CHAT_B, x), (CHAT_A, y))  # 再加回来也不翻旧账
        bench.host.append_errors = {}
        plugin = await bench.start()
        await plugin._poll_once()
        assert bench.host.appended == []

    asyncio.run(main())


def test_what_waited_longest_goes_first(tmp_path, server):
    urls = [server.url("/one"), server.url("/two")]
    server.pages.update({"/one": rss(item("a0")), "/two": rss(item("b0"))})

    async def main():
        bench = Bench(tmp_path, [(CHAT_A, url) for url in urls])
        plugin = await bench.start()
        await plugin._poll_once()
        bench.host.append_errors[CHAT_A] = PAUSED
        server.pages["/one"] = rss(*(item(f"a{n}") for n in range(1, 31)))
        await plugin._poll_once()
        server.pages["/two"] = rss(item("b1"), item("b0"))
        await plugin._poll_once()
        bench.host.append_errors.clear()
        await plugin._poll_once()
        first, second = (text for _, text in bench.host.appended)
        assert "条目b1" not in first and "条目b1" in second

    asyncio.run(main())


def test_removing_the_bot_copy_keeps_what_the_config_feed_has_waiting(tmp_path, server):
    server.pages["/feed"] = rss(item(1))
    url = server.url("/feed")

    async def main():
        plugin = await Bench(tmp_path, []).start()
        await plugin.handle_add_rss_feed(url, stream_id=CHAT_A)
        bench = Bench(tmp_path, [(CHAT_A, url)])  # 管理员把同一个源写进了配置
        plugin = await bench.start()
        bench.host.append_errors[CHAT_A] = PAUSED
        server.pages["/feed"] = rss(item(2), item(1))
        await plugin._poll_once()
        await plugin.handle_remove_rss_feed(url, stream_id=CHAT_A)
        bench.host.append_errors.clear()
        await plugin._poll_once()
        assert "条目2" in bench.host.texts(CHAT_A)

    asyncio.run(main())


def test_one_chat_removing_a_feed_leaves_the_others_their_new_items(tmp_path, server):
    server.pages["/feed"] = rss(item(1))
    url = server.url("/feed")

    async def main():
        bench = Bench(tmp_path, [])
        plugin = await bench.start()
        for chat in (CHAT_A, CHAT_B):
            await plugin.handle_add_rss_feed(url, stream_id=chat)
        await plugin.handle_remove_rss_feed(url, stream_id=CHAT_A)
        server.pages["/feed"] = rss(item(2), item(1))
        await plugin._poll_once()
        assert "条目2" in bench.host.texts(CHAT_B)

    asyncio.run(main())


def test_a_poll_that_raises_does_not_end_the_loop(tmp_path, server, monkeypatch, caplog):
    server.pages["/feed"] = rss(item(1))

    def full_disk(self):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(RssState, "save", full_disk)

    async def main():
        bench = Bench(tmp_path, [(CHAT_A, server.url("/feed"))])
        plugin = await bench.start()
        await plugin.on_load()  # 这一次让循环真的跑起来
        task = plugin._poll_task
        while not task.done() and "RSS 轮询异常" not in caplog.text:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0)
        assert not task.done()
        await plugin.on_unload()  # 卸载时循环结束
        await asyncio.wait([task])
        assert task.cancelled()

    asyncio.run(asyncio.wait_for(main(), 20))


def test_what_waits_is_bounded_and_a_flooding_feed_displaces_no_other(tmp_path, server, feed):
    async def main():
        bench = Bench(tmp_path, [(CHAT_A, server.url("/flood")), (CHAT_A, feed)], max_items_per_feed=5)
        plugin = await bench.start()
        server.pages["/flood"] = rss(item("洪0-0"))
        await plugin._poll_once()
        bench.host.append_errors[CHAT_A] = PAUSED
        server.pages["/feed"] = rss(item(2), item(1))
        for turn in range(1, 5):
            server.pages["/flood"] = rss(*(item(f"洪{turn}-{n}", "Fri, 01 Jan 2999 00:00:00 GMT") for n in range(5)))
            await plugin._poll_once()
        assert len(plugin._state.pending(CHAT_A)) == 11  # 每源两倍的 max_items_per_feed，加上另一个源的一条
        bench.host.append_errors.clear()
        await plugin._poll_once()
        text = bench.host.texts(CHAT_A)
        assert "条目2" in text and text.count("条目洪4-") == 5 and text.count("条目洪3-") == 5 and "洪2" not in text

    asyncio.run(main())


def test_a_config_change_during_a_delivery_does_not_repeat_it(tmp_path, server, feed):
    async def main():
        bench = Bench(tmp_path, [(CHAT_A, feed)])
        plugin = await bench.start()
        await plugin._poll_once()
        server.pages["/feed"] = rss(item(2), item(1))

        arrived, answer = asyncio.Event(), asyncio.Event()
        rpc = bench.host.rpc

        async def slow(method, plugin_id="", payload=None, **kwargs):
            result = await rpc(method, plugin_id, payload, **kwargs)
            arrived.set()
            await answer.wait()
            return result

        bench.host.rpc = slow
        plugin = await bench.start()
        await plugin.on_load()  # 这一次让循环真的跑起来
        await arrived.wait()
        await plugin.on_config_update(CONFIG_RELOAD_SCOPE_SELF, {}, "")
        await asyncio.sleep(0)
        answer.set()
        asked = len(server.requests)
        while len(server.requests) == asked:  # 配置变了：下一轮马上开始，不等 300 秒
            await asyncio.sleep(0.01)
        await plugin.on_unload()
        await plugin._poll_once()  # 打断了的话，没记上的那份这一轮会再送一次
        assert len(bench.host.appended) == 1

    asyncio.run(asyncio.wait_for(main(), 20))


def test_adding_a_feed_another_chat_already_has_loses_nothing(tmp_path, server, feed):
    """条目 2 在上次轮询之后、第二个聊天添加之前出现。"""

    async def main():
        bench = Bench(tmp_path, [(CHAT_A, feed)])
        plugin = await bench.start()
        await plugin._poll_once()
        server.pages["/feed"] = rss(item(2), item(1))
        answer = await plugin.handle_add_rss_feed(feed, name="B 起的名字", stream_id=CHAT_B)
        assert "已为当前聊天流添加" in answer["content"]
        await plugin._poll_once()
        assert "条目2" in bench.host.texts(CHAT_A) and "条目2" in bench.host.texts(CHAT_B)
        # 各聊天看到自己起的名字
        assert "来源：测试源" in bench.host.texts(CHAT_A)
        assert "来源：B 起的名字" in bench.host.texts(CHAT_B)

    asyncio.run(main())


def test_reading_the_feeds_takes_nothing_from_the_next_poll(tmp_path, server, feed):
    """/rss 与 query_rss_feeds 不去拉取：从前它们把刚出现的条目标成已见，谁也收不到通知。"""

    async def main():
        bench = Bench(tmp_path, [(CHAT_A, feed), (CHAT_B, feed)])
        plugin = await bench.start()
        await plugin._poll_once()
        server.pages["/feed"] = rss(item(2), item(1))
        plugin._state.get_feed_state(feed).last_fetch = "2020-01-01T00:00:00+00:00"
        assert "条目1" in (await plugin.handle_query_rss_feeds(stream_id=CHAT_A))["content"]
        await plugin._poll_once()
        assert "条目2" in bench.host.texts(CHAT_A) and "条目2" in bench.host.texts(CHAT_B)

    asyncio.run(main())


def test_an_address_that_cannot_be_added(tmp_path, server):
    async def main():
        bench = Bench(tmp_path, [], allow_private_networks=False)
        plugin = await bench.start()
        answer = await plugin.handle_add_rss_feed(server.url("/feed"), stream_id=CHAT_A)
        assert "内网/保留地址" in answer["content"]
        assert plugin._feeds_from_bot(CHAT_A) == [] and server.requests == []

    asyncio.run(main())


def test_adding_a_feed_gives_up_before_the_host_does(tmp_path, server, monkeypatch):
    """单次超时调到 50 秒时一次拉取可以用 130 秒，宿主 90 秒就不等了。"""
    declared = next(
        component["metadata"]["timeout_ms"]
        for component in RssReaderPlugin().get_components()
        if component["name"] == "add_rss_feed"
    )
    assert getattr(plugin_module, "_ADD_FETCH_SECONDS", declared) < declared / 1000
    monkeypatch.setattr(plugin_module, "_ADD_FETCH_SECONDS", 1, raising=False)
    gone = threading.Event()

    def drip(request):
        request.send_response(200)
        request.end_headers()
        try:
            for _ in range(200):  # 最多 10 秒
                request.wfile.write(b" ")
                time.sleep(0.05)
        except OSError:
            gone.set()

    server.pages["/drip"] = drip

    async def main():
        plugin = await Bench(tmp_path, [], request_timeout_seconds=50).start()
        answer = await asyncio.wait_for(plugin.handle_add_rss_feed(server.url("/drip"), stream_id=CHAT_A), 8)
        assert "1 秒内没有取回" in answer["content"]
        assert plugin._feeds_from_bot(CHAT_A) == []

    asyncio.run(main())
    assert gone.wait(5)  # 子进程也结束了


def test_each_portion_is_on_disk_before_the_next_goes(tmp_path, server):
    """两次追加之间被杀掉时，送到了的不会再来一遍。"""
    server.pages["/feed"] = rss(item(0))

    async def main():
        bench = Bench(tmp_path, [(CHAT_A, server.url("/feed"))], max_items_per_feed=40)
        plugin = await bench.start()
        await plugin._poll_once()
        rpc, on_disk = bench.host.rpc, []

        async def watch(method, plugin_id="", payload=None, **kwargs):
            if payload["capability"] == "maisaka.context.append":
                on_disk.append(len(RssState(bench.data / "rss_state.json").pending(CHAT_A)))
            return await rpc(method, plugin_id, payload, **kwargs)

        bench.host.rpc = watch
        plugin = await bench.start()
        server.pages["/feed"] = rss(*(item(n) for n in range(1, 41)))
        await plugin._poll_once()
        assert on_disk == [40, 10]

    asyncio.run(main())


def test_on_a_full_disk_the_tools_say_what_is_true(tmp_path, server, feed, monkeypatch, caplog):
    """订阅没能写盘就是没有改；只有状态没能写盘时，改动算数，日志里留一行。"""
    real = os.fsync
    writes = []

    def disk(*, fails_at: int):
        writes.clear()

        def fsync(fd):
            writes.append(fd)
            if len(writes) == fails_at:
                raise OSError(28, "No space left on device")
            real(fd)

        monkeypatch.setattr(os, "fsync", fsync)

    async def main():
        plugin = await Bench(tmp_path, []).start()

        async def add() -> str:
            return (await plugin.handle_add_rss_feed(feed, stream_id=CHAT_A))["content"]

        async def remove() -> str:
            return (await plugin.handle_remove_rss_feed(feed, stream_id=CHAT_A))["content"]

        for tool, done, before in ((add, "已为当前聊天流添加", []), (remove, "已取消", [feed])):
            disk(fails_at=1)
            assert "没能写盘" in await tool()
            assert [url for url, _ in plugin._feeds_from_bot(CHAT_A)] == before
            disk(fails_at=2)
            assert done in await tool() and len(writes) == 2
            assert "rss_state.json 没能写盘" in caplog.text
            caplog.clear()
            assert [url for url, _ in plugin._feeds_from_bot(CHAT_A)] != before

    asyncio.run(main())


def test_a_feed_the_bot_added_can_be_removed(tmp_path, server, feed):
    other = server.url("/other")

    async def main():
        bench = Bench(tmp_path, [(CHAT_A, feed)])
        plugin = await bench.start()
        server.pages["/other"] = rss(item(5), title="Other News")
        for chat in (CHAT_A, CHAT_B):
            assert "已为当前聊天流添加" in (await plugin.handle_add_rss_feed(other, stream_id=chat))["content"]
        await plugin._poll_once()
        bench.host.append_errors = {CHAT_A: PAUSED, CHAT_B: PAUSED}
        server.pages["/other"] = rss(item(6), item(5))
        await plugin._poll_once()

        async def remove(text: str, chat: str = CHAT_A) -> str:
            return (await plugin.handle_remove_rss_feed(text, stream_id=chat))["content"]

        # 配置文件里的留着，说清楚是谁的；不认识的列出能取消的
        assert "配置文件" in await remove(feed)
        assert "Other News" in await remove("没有这个")
        # 名称不看大小写与空白；还在等的条目不再送，别的聊天不受影响
        assert "已取消" in await remove(" other  news ")
        bench.host.append_errors = {}
        plugin = await bench.start()
        await plugin._poll_once()
        assert plugin._feeds_from_bot(CHAT_A) == []
        assert bench.host.texts(CHAT_A) == "" and "条目6" in bench.host.texts(CHAT_B)

        # 最后一个订阅也取消：不再拉取；以后重新添加从新的基线开始
        assert "已取消" in await remove(other, CHAT_B)
        server.requests.clear()
        await plugin._poll_once()
        assert server.requests == ["/feed"]
        server.pages["/other"] = rss(item(9), item(8))
        await plugin.handle_add_rss_feed(other, stream_id=CHAT_A)
        await plugin._poll_once()
        assert bench.host.texts(CHAT_A) == ""

    asyncio.run(main())


def test_two_feeds_with_one_name_are_told_apart_by_address(tmp_path, server):
    urls = [server.url("/one"), server.url("/two")]

    async def main():
        plugin = await Bench(tmp_path, []).start()
        for path, url in zip(("/one", "/two"), urls):
            server.pages[path] = rss(item(1), title="同名")
            await plugin.handle_add_rss_feed(url, stream_id=CHAT_A)
        answer = (await plugin.handle_remove_rss_feed("同名", stream_id=CHAT_A))["content"]
        assert all(url in answer for url in urls) and len(plugin._feeds_from_bot(CHAT_A)) == 2
        await plugin.handle_remove_rss_feed(urls[0], stream_id=CHAT_A)
        assert plugin._feeds_from_bot(CHAT_A) == [(urls[1], "同名")]

    asyncio.run(main())


@pytest.mark.parametrize("names", [("Same", "Same"), ("{1}", "{0}")], ids=["case of the address", "each other's address"])
def test_the_exact_address_always_removes_its_own_feed(tmp_path, server, names):
    """两个只差大小写的地址（同名），或两个拿对方地址当名称的源。"""
    urls = [server.url("/feed"), server.url("/Feed")]
    server.pages.update({"/feed": rss(item(1)), "/Feed": rss(item(1))})

    async def main():
        plugin = await Bench(tmp_path, []).start()
        for url, name in zip(urls, names):
            await plugin.handle_add_rss_feed(url, name=name.format(*urls), stream_id=CHAT_A)
        for url, left in ((urls[0], urls[1:]), (urls[1], [])):
            assert "已取消" in (await plugin.handle_remove_rss_feed(f" {url} ", stream_id=CHAT_A))["content"]
            assert [address for address, _ in plugin._feeds_from_bot(CHAT_A)] == left

    asyncio.run(main())


def test_a_feed_removed_while_a_delivery_is_under_way_stops_there(tmp_path, server):
    """两份要送：第一份在路上时取消那个源，第二份就不送了。"""
    server.pages.update({"/one": rss(item("a0")), "/two": rss(item("b0"))})
    one, two = server.url("/one"), server.url("/two")

    async def main():
        bench = Bench(tmp_path, [])
        plugin = await bench.start()
        for url in (one, two):
            await plugin.handle_add_rss_feed(url, stream_id=CHAT_A)
        rpc = bench.host.rpc

        async def remove_meanwhile(method, plugin_id="", payload=None, **kwargs):
            if payload["capability"] == "maisaka.context.append" and not bench.host.appended:
                await plugin.handle_remove_rss_feed(two, stream_id=CHAT_A)
            return await rpc(method, plugin_id, payload, **kwargs)

        bench.host.rpc = remove_meanwhile
        plugin = await bench.start()
        server.pages["/one"] = rss(*(item(f"a{n}") for n in range(1, 31)))
        server.pages["/two"] = rss(item("b1"), item("b0"))
        await plugin._poll_once()
        assert len(bench.host.appended) == 1 and "条目b1" not in bench.host.texts(CHAT_A)
        assert plugin._state.pending(CHAT_A) == []

    asyncio.run(main())


def test_a_feed_removed_while_it_is_being_fetched_stays_removed(tmp_path, server):
    url = server.url("/slow")

    async def main():
        bench = Bench(tmp_path, [])
        plugin = await bench.start()
        server.pages["/slow"] = rss(item(1))
        await plugin.handle_add_rss_feed(url, stream_id=CHAT_A)
        arrived, answer = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()

        def slow(request):
            loop.call_soon_threadsafe(arrived.set)
            answer.wait(10)
            body = rss(item(2), item(1))
            request.send_response(200)
            request.send_header("Content-Length", str(len(body)))
            request.end_headers()
            request.wfile.write(body)

        server.pages["/slow"] = slow
        poll = asyncio.create_task(plugin._poll_once())
        await arrived.wait()
        await plugin.handle_remove_rss_feed(url, stream_id=CHAT_A)
        answer.set()
        await poll
        assert bench.host.appended == [] and plugin._state._feeds == {} and plugin._state.pending(CHAT_A) == []

    asyncio.run(main())
