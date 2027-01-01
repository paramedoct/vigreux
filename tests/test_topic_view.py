import json
import tempfile
import unittest
from http.client import HTTPConnection
from ipaddress import IPv4Address
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from memory.topics import Entry
from ollama_client import Ollama, Reply
from web.topics import Monitor, TopicServer


class TopicViewTest(unittest.TestCase):
    def test_default_http_port_and_no_chat_proxy(self) -> None:
        client = Ollama("http://localhost", "chat", "embed")
        with tempfile.TemporaryDirectory() as directory:
            monitor = Monitor(Path(directory) / "journal.db", client, 0.5)
            with TopicServer(IPv4Address("127.0.0.1"), 0, monitor) as server:
                # Exercise default-port headers without binding a privileged port.
                port = server.server_port
                server.server_port = 80
                for host, origin, status in (
                    ("127.0.0.1", "http://127.0.0.1", 404),
                    ("localhost:80", "http://localhost", 404),
                    ("localhost", "http://localhost:80", 404),
                    ("localhost:81", "http://localhost:81", 403),
                    ("localhost", "http://localhost:81", 403),
                    ("localhost", "http://example.org", 403),
                    ("example.org", "http://example.org", 403),
                ):
                    with self.subTest(host=host, origin=origin):
                        connection = HTTPConnection("127.0.0.1", port, timeout=5)
                        try:
                            connection.request(
                                "POST",
                                "/api/chat",
                                body="{}",
                                headers={"Host": host, "Origin": origin},
                            )
                            server.handle_request()
                            response = connection.getresponse()
                            self.assertEqual(response.status, status)
                            response.read()
                        finally:
                            connection.close()

    def test_saved_minimum_takes_precedence_after_legacy_import(self) -> None:
        client = Ollama("http://localhost", "chat", "embed")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "journal.db"
            legacy = path.with_name("memory.sqlite3.recall.json")
            legacy.write_text('{"min_score": 0.4}')
            monitor = Monitor(path, client, 0.5)
            self.assertEqual(monitor.minimum, 0.4)
            self.assertEqual(json.loads(monitor.settings.read_text()), {"min_score": 0.4})
            monitor.set_minimum({"min_score": 0.7})
            with self.assertRaises(ValueError):
                monitor.set_minimum({"min_score": True})
            self.assertEqual(Monitor(path, client, 0.5).minimum, 0.7)

    def test_snapshot_reads_collection_progress_with_the_topics(self) -> None:
        client = Ollama("http://localhost", "chat", "embed")
        with tempfile.TemporaryDirectory() as directory:
            monitor = Monitor(Path(directory) / "journal.db", client, 0.5)
            self.assertEqual(monitor.snapshot()["error"], "")
            with monitor.store.connect() as db:
                db.execute("UPDATE progress SET checked=1")
            with patch.object(
                monitor.store, "connect", wraps=monitor.store.connect
            ) as connect:
                snapshot = monitor.snapshot()
                connect.assert_called_once_with()
            self.assertEqual(snapshot["error"], "Collector delayed")
            self.assertNotIn("checked", snapshot)
            monitor.store.mark_checked()
            self.assertEqual(monitor.snapshot()["error"], "")

    def test_entries_are_paged_by_topic_and_original_compaction_after_merge(self) -> None:
        client = Ollama("http://localhost", "chat", "embed", 1)
        with tempfile.TemporaryDirectory() as directory:
            monitor = Monitor(Path(directory) / "journal.db", client, 0.5)
            entries = [Entry(str(i), i, "boot", "wifi", f"log {i}") for i in range(51)]
            entries.append(Entry("other", 51, "boot", "disk", "disk full"))
            with (
                patch.object(Ollama, "embed_many", return_value=[(1, 0)] * 51 + [(0, 1)]),
                patch.object(Ollama, "chat", return_value=Reply('{"summary":"status"}', 1)),
            ):
                monitor.store.process_entries(client, entries, 0.5)
            with TopicServer(IPv4Address("127.0.0.1"), 0, monitor) as server:
                thread = Thread(target=server.serve_forever)
                thread.start()
                connection = HTTPConnection("127.0.0.1", server.server_port)
                try:
                    def get(path: str, status: int = 200) -> dict:
                        connection.request("GET", path)
                        response = connection.getresponse()
                        self.assertEqual(response.status, status)
                        return json.loads(response.read())

                    snapshot = get("/api/topics")
                    self.assertNotIn("disk full", json.dumps(snapshot))
                    page = get("/api/topics/1/entries")
                    self.assertEqual(page["total"], 51)
                    self.assertEqual(len(page["entries"]), 50)
                    self.assertEqual(page["entries"][0], {
                        "timestamp": 50, "source": "wifi", "message": "log 50",
                    })
                    older = get(f"/api/topics/1/entries?before={page['before']}")
                    self.assertEqual([e["message"] for e in older["entries"]], ["log 0"])
                    self.assertIsNone(older["before"])
                    self.assertEqual(monitor.store.merge_similar_topics(0), 1)
                    self.assertEqual(get("/api/topics/1/entries")["entries"][0]["source"], "disk")
                    batch = snapshot["compactions"][0]["id"]
                    logs = get(f"/api/compactions/{batch}/entries")
                    self.assertEqual([e["message"] for e in logs["entries"]], ["disk full"])
                    get("/api/topics/2/entries", 404)
                    get("/api/topics/1/entries?before=-1", 400)
                finally:
                    connection.close()
                    server.shutdown()
                    thread.join()

    def test_topic_pages_follow_local_midnight_and_skip_empty_dates(self) -> None:
        client = Ollama("http://localhost", "chat", "embed")
        with tempfile.TemporaryDirectory() as directory:
            monitor = Monitor(Path(directory) / "journal.db", client, 0.5)
            with monitor.store.connect() as db:
                db.executemany(
                    "INSERT INTO topics(vector_sum,count,updated,summary) VALUES('[1]',2,?,?)",
                    [
                        (0, "old"),
                        (226_799_999_999, "before midnight"),
                        (226_800_000_000, "midnight"),
                        (226_800_000_000, "latest"),
                    ],
                )
            with TopicServer(IPv4Address("127.0.0.1"), 0, monitor) as server:
                def get(params: str, status: int = 200) -> dict:
                    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    try:
                        connection.request("GET", "/api/topics?tz=Asia%2FSeoul" + params)
                        server.handle_request()
                        response = connection.getresponse()
                        self.assertEqual(response.status, status)
                        return json.loads(response.read())
                    finally:
                        connection.close()

                first = get("")
                self.assertEqual([t["id"] for t in first["topics"]], [4, 3])
                self.assertEqual(first["total_topics"], 4)
                self.assertEqual(first["total_entries"], 8)
                self.assertEqual(first["through"], "1970-01-04")
                self.assertTrue(first["has_more"])
                second = get("&after=1970-01-04")
                self.assertEqual([t["id"] for t in second["topics"]], [2])
                self.assertEqual(second["through"], "1970-01-03")
                last = get("&after=1970-01-03")
                self.assertEqual([t["id"] for t in last["topics"]], [1])
                self.assertFalse(last["has_more"])
                refresh = get("&through=1970-01-03")
                self.assertEqual([t["id"] for t in refresh["topics"]], [4, 3, 2])
                self.assertEqual(get("&q=missing")["topics"], [])
                # A topic can move out of the loaded range on a new entry.
                with monitor.store.connect() as db:
                    db.execute("UPDATE topics SET updated=300000000000 WHERE id=1")
                moved = get("&order=oldest&through=1970-01-01")
                self.assertEqual([t["id"] for t in moved["topics"]], [2])
                self.assertEqual(moved["through"], "1970-01-03")
                get("&after=invalid", 400)
                get("&after=1970-01-04&through=1970-01-03", 400)

    def test_feed_loads_days_on_scroll_and_fills_the_viewport(self) -> None:
        try:
            from playwright.sync_api import expect, sync_playwright
        except ModuleNotFoundError:
            self.skipTest("Install Playwright and Chromium for browser tests")

        client = Ollama("http://localhost", "chat", "embed")
        with tempfile.TemporaryDirectory() as directory, sync_playwright() as playwright:
            monitor = Monitor(Path(directory) / "journal.db", client, 0.5)
            with monitor.store.connect() as db:
                db.executemany(
                    "INSERT INTO topics(vector_sum,count,updated,summary) VALUES('[1]',1,?,?)",
                    [(0, "oldest"), (86_400_000_000, "middle")]
                    + [(259_200_000_000, f"latest {i}") for i in range(12)],
                )
                db.execute(
                    """INSERT INTO entries(cursor,timestamp,boot,source,message,topic,pending_since)
                       VALUES('a',0,'boot','source','message',1,1)"""
                )
            monitor.backlog_entries = 3
            monitor.store.enqueue([Entry("b", 1, "boot", "source", "message")])
            with TopicServer(IPv4Address("127.0.0.1"), 0, monitor) as server:
                thread = Thread(target=server.serve_forever)
                thread.start()
                try:
                    browser = playwright.chromium.launch()
                    page = browser.new_page(timezone_id="UTC", viewport={"width": 1024, "height": 400})
                    page.goto(f"http://127.0.0.1:{server.server_port}/")
                    groups = page.locator("#feed .group")
                    rows = page.locator("#feed details")
                    expect(rows).to_have_count(12)
                    expect(groups).to_have_count(1)
                    expect(page.locator("#total")).to_contain_text("14")
                    rows.first.locator("summary").click()
                    expect(rows.first.locator(".extra")).to_contain_text("oldest")
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    expect(groups).to_have_count(2)
                    expect(rows.last.locator("summary")).to_contain_text("middle")
                    with monitor.store.connect() as db:
                        db.execute("UPDATE topics SET summary='updated' WHERE id=2")
                    expect(rows.last.locator("summary")).to_contain_text("updated", timeout=6500)
                    expect(rows).to_have_count(13)
                    expect(rows.first.locator(".extra")).to_be_visible()
                    query = page.get_by_role("searchbox")
                    query.fill("OLDEST")
                    expect(rows).to_have_count(1)
                    expect(rows.first).to_contain_text("oldest")
                    page.click("#monitor")
                    expect(page.locator("#monitor span")).to_have_text("대기")
                    expect(page.locator("#pending")).to_have_text("5건")
                    expect(page.locator("#collection-queue")).to_have_text("3건")
                    expect(page.locator("#assignment-queue")).to_have_text("1건")
                    expect(page.locator("#queue")).to_have_text("토픽 1개 · 로그 1건")
                    page.click("#consolidation-queue button")
                    expect(query).to_have_value("")
                    expect(rows).to_have_count(14)
                    expect(rows.last.locator("summary")).to_be_focused()
                    page.click("#monitor")
                    page.click("#sort")
                    expect(rows.first.locator("summary")).to_contain_text("oldest")
                    expect(rows.first.locator(".extra")).to_be_visible()
                    rows.first.locator("summary").click()
                    expect(groups).to_have_count(3)
                    page.click("#sort")
                    expect(groups).to_have_count(1)
                    page.set_viewport_size({"width": 1024, "height": 1000})
                    expect(groups).to_have_count(3)
                    expect(rows).to_have_count(14)
                    browser.close()
                finally:
                    server.shutdown()
                    thread.join()

    def test_dashboard(self) -> None:
        try:
            from playwright.sync_api import expect, sync_playwright
        except ModuleNotFoundError:
            self.skipTest("Install Playwright and Chromium for browser tests")

        client = Ollama("http://localhost", "chat", "embed", 1)
        with (
            tempfile.TemporaryDirectory() as directory,
            sync_playwright() as playwright,
        ):
            database = Path(directory) / "journal.db"
            monitor = Monitor(database, client, 0.5)
            monitor.energy.record(0, 3.6)
            monitor.energy.record(5, 3.6)
            wifi = [
                Entry(str(i), i * 1_000_000, "boot", "wifi", f"<b>lost</b> {i}")
                for i in range(51)
            ]
            disk = Entry("disk", 200_000_000_000, "boot", "disk", "disk full")
            disk_summary = "Low space. " + "Disk usage remains above the threshold. " * 10 + "Still full."
            with (
                patch.object(Ollama, "embed_many", side_effect=[[(1, 0)] * 51, [(0, 1)]]),
                patch.object(Ollama, "chat", side_effect=[
                    Reply('{"summary":"Offline"}', 1),
                    Reply('{"summary":"Offline"}', 1),
                    Reply(json.dumps({"summary": disk_summary}), 1),
                ]),
            ):
                monitor.store.process_entries(client, wifi, 0.5)
                monitor.store.process_entries(client, [disk], 0.5)

            with TopicServer(IPv4Address("127.0.0.1"), 0, monitor) as server:
                thread = Thread(target=server.serve_forever)
                thread.start()
                try:
                    browser = playwright.chromium.launch()
                    page = browser.new_page(timezone_id="UTC")
                    page.goto(f"http://127.0.0.1:{server.server_port}/")
                    expect(page).to_have_title("vigreux")
                    expect(page.locator("#settings")).to_be_enabled()
                    query = page.get_by_role("searchbox")
                    expect(query).to_be_visible()
                    sort = page.locator("#sort")
                    expect(sort).to_have_text("")
                    sort_label = sort.get_attribute("aria-label")
                    self.assertTrue(sort_label)
                    self.assertTrue(page.locator("#tools").evaluate("""tools => {
                        const [query, sort, settings] = Array.from(
                            tools.children, item => item.getBoundingClientRect()
                        );
                        return query.left > tools.getBoundingClientRect().left
                            && settings.right === tools.getBoundingClientRect().right
                            && sort.left - query.right === settings.left - sort.right
                            && sort.width === settings.width
                            && sort.height === settings.height
                            && settings.bottom < document.querySelector("#day").getBoundingClientRect().top;
                    }"""))
                    first_day = page.locator(".vitals #day")
                    next_day = page.locator("#feed .group h2")
                    expect(first_day).to_be_visible()
                    expect(next_day).to_have_count(1)
                    latest, earliest = first_day.inner_text(), next_day.inner_text()
                    self.assertNotEqual(latest, earliest)
                    expect(page.locator(".host-metrics")).to_be_visible()
                    self.assertEqual(
                        page.locator(".vitals b").evaluate_all("xs => xs.map(x => x.id)"),
                        ["pending", "host-ram", "host-sd", "host-temp", "host-pmic"],
                    )
                    page.click("#monitor")
                    expect(page.locator("#pmic-power")).to_have_text("3.60 W")
                    expect(page.locator("#pmic-average")).to_have_text("3.60 W")
                    expect(page.locator("#pmic-energy")).to_have_text("0.005 Wh")
                    expect(page.locator("#service-uptime")).to_contain_text("00:00:")
                    self.assertEqual(page.evaluate("formatUptime(93784)"), "1일 02:03:04")
                    expect(page.locator("#model")).to_have_text("chat")
                    expect(page.locator("#embedding-model")).to_have_text("embed")
                    states = page.evaluate("""() => {
                        function showWork(error, processing) {
                            monitor({error, processing, model: "chat", embedding_model: "embed",
                                     host_metrics: {}}, [], null);
                            const alert = document.getElementById("alert");
                            return [alert.hidden ? "" : alert.textContent,
                                    document.getElementById("work").textContent];
                        }
                        return [
                            showWork("timeout", {topic_id: 4, retry_in: 15}),
                            showWork("", {topic_id: 4, retrying: "split"}),
                            showWork("", {batch_entries: 2, retrying: "retry"}),
                        ];
                    }""")
                    self.assertIn("시간 초과", states[0][0])
                    self.assertEqual(states[0][1], "15초 후 재시도")
                    self.assertEqual(states[1][0], "")
                    self.assertIn("분할 재시도 중", states[1][1])
                    self.assertIn("재시도 중", states[2][1])
                    page.click("#monitor")

                    rows = page.locator("#feed summary .text")
                    expect(rows).to_have_text([disk_summary, "Offline"])
                    extra = page.locator("#feed details").first.locator(".extra")
                    expect(extra).to_be_hidden()
                    self.assertTrue(rows.first.evaluate(
                        "el => el.scrollHeight <= el.clientHeight && el.scrollWidth <= el.clientWidth"
                    ))
                    height = rows.first.evaluate("el => el.clientHeight")
                    rows.first.click()
                    expect(extra).to_be_visible()
                    expect(extra).to_contain_text("Offline")
                    self.assertEqual(rows.first.evaluate("el => el.clientHeight"), height)
                    rows.first.click()
                    expect(extra).to_be_hidden()
                    expect(page.locator("#feed .group")).to_have_count(2)
                    sort.click()
                    self.assertNotEqual(sort.get_attribute("aria-label"), sort_label)
                    expect(rows).to_have_text(["Offline", disk_summary])
                    expect(first_day).to_have_text(earliest)
                    expect(next_day).to_have_text(latest)
                    page.click("#search")
                    expect(query).to_be_focused()
                    query.fill("other")
                    expect(rows).to_have_count(0)
                    page.click("#clear")
                    expect(query).to_have_value("")
                    expect(rows).to_have_count(2)
                    query.fill("OFF")
                    query.press("Enter")
                    expect(rows).to_have_text(["Offline"])
                    expect(first_day).to_have_text(earliest)
                    expect(next_day).to_have_count(0)
                    query.press("Escape")
                    expect(query).to_be_visible()
                    expect(query).to_have_value("")
                    expect(rows).to_have_count(2)

                    entries = page.locator("#entries-dialog")
                    page.locator(".logs").first.click()
                    lines = entries.locator("li")
                    expect(lines).to_have_count(50)
                    expect(lines.first).to_have_text("Jan 01 00:00:01 wifi: <b>lost</b> 1")
                    expect(lines.last).to_have_text("Jan 01 00:00:50 wifi: <b>lost</b> 50")
                    expect(lines.last).to_be_in_viewport()
                    expect(entries.locator("b")).to_have_count(0)
                    expect(entries.locator("h2")).to_have_count(0)
                    expect(entries).to_have_css("border-radius", "0px")
                    content = entries.locator("#entries-content")
                    self.assertTrue(content.evaluate(
                        "el => el.clientHeight === el.parentElement.clientHeight"
                    ))
                    page.evaluate("""() => {
                        navigator.clipboard.writeText = async text => { window.copied = text; };
                    }""")
                    more = entries.locator("#entries-actions #entries-more")
                    expect(more.locator("svg")).to_be_visible()
                    expect(more).to_have_text("")
                    self.assertTrue(more.get_attribute("aria-label"))
                    copy = entries.locator("#entries-copy")
                    position = content.evaluate("el => el.scrollTop")
                    copy.click()
                    expect(copy.locator(".check")).to_be_visible()
                    self.assertEqual(page.evaluate("window.copied").splitlines(), [
                        f"Jan 01 00:00:{i:02d} wifi: <b>lost</b> {i}" for i in range(51)
                    ])
                    self.assertEqual(content.evaluate("el => el.scrollTop"), position)
                    expect(lines).to_have_count(50)
                    more.click()
                    expect(lines).to_have_count(51)
                    expect(lines.first).to_have_text("Jan 01 00:00:00 wifi: <b>lost</b> 0")
                    expect(lines.first).to_be_in_viewport()
                    expect(lines.last).to_contain_text("<b>lost</b> 50")
                    expect(more).to_be_hidden()
                    self.assertEqual(entries.evaluate(
                        "dialog => getComputedStyle(dialog, '::after').content"
                    ), "none")
                    log_width = lines.first.evaluate("el => el.clientWidth")
                    page.keyboard.press("Escape")
                    page.route("**/entries", lambda route: route.fulfill(json={
                        "entries": [{"timestamp": 0, "source": "disk", "message": "disk full"}],
                        "before": None, "total": 2,
                    }), times=1)
                    page.locator(".logs").last.click()
                    expect(lines).to_have_count(1)
                    expect(entries.locator("#entries-status")).to_have_text("")
                    self.assertEqual(lines.first.evaluate("el => el.clientWidth"), log_width)
                    page.wait_for_function("""() => {
                        const dialog = document.querySelector("#entries-dialog");
                        const thumb = getComputedStyle(dialog, "::after");
                        return thumb.content !== "none" && Math.round(parseFloat(thumb.height)) === dialog.clientHeight;
                    }""", timeout=3000)
                    expect(entries.locator("#entries-actions")).to_have_css("right", "22px")
                    page.keyboard.press("Escape")
                    expect(page.locator("#feed details[open]")).to_have_count(0)
                    rows.first.click()
                    detail = page.locator("details[open] .extra")
                    expect(detail).to_contain_text("Low space")
                    expect(detail).to_contain_text("Offline")
                    expect(detail.locator("h3 button")).to_have_count(2)
                    detail.locator("h3 button").first.click()
                    expect(entries).to_contain_text("<b>lost</b> 50")
                    entries.locator(".close").click()

                    page.click("#settings")
                    preferences = page.locator("#preferences")
                    expect(preferences.locator("input")).to_have_count(7)
                    expect(preferences.locator("section")).to_have_count(3)
                    expect(preferences.locator("#undo")).to_have_count(0)
                    expect(page.locator("#save")).to_be_disabled()
                    page.fill("#batch_size", "64")
                    page.press("#batch_size", "Enter")
                    page.fill("#merge_score", "0.65")
                    expect(page.locator("#feedback")).to_be_visible()
                    self.assertEqual(monitor.options.batch_size, 128)
                    page.click("#close")
                    page.click("#settings")
                    expect(page.locator("#batch_size")).to_have_value("128")
                    expect(page.locator("#merge_score")).to_have_value("0.75")
                    expect(page.locator("#minimum")).to_have_value("0.5")
                    page.fill("#minimum", "1.2")
                    page.click("#save")
                    self.assertEqual(monitor.minimum, 0.5)
                    page.fill("#minimum", "0.8")
                    page.fill("#merge_score", "0.9")
                    page.fill("#batch_size", "64")
                    page.fill("#poll_interval", "7")
                    page.fill("#collection_max_delay", "12")
                    page.fill("#summary_max_chars", "350")
                    with page.expect_response("**/api/topics?*", timeout=6000):
                        pass
                    expect(page.locator("#minimum")).to_have_value("0.8")
                    with page.expect_response("**/api/recall/settings") as saved:
                        page.click("#save")
                    self.assertEqual(saved.value.status, 200)
                    expect(preferences).to_be_hidden()
                    self.assertEqual(len(saved.value.request.post_data_json), 7)
                    restart = Monitor(database, client, 0.5)
                    self.assertEqual(restart.minimum, 0.8)
                    self.assertEqual(restart.options.merge_score, 0.9)
                    self.assertEqual(restart.options.batch_size, 64)
                    self.assertEqual(restart.options.poll_interval, 7)
                    self.assertEqual(restart.options.collection_max_delay, 12)
                    self.assertEqual(restart.options.summary_max_chars, 350)

                    page.set_viewport_size({"width": 320, "height": 780})
                    page.click("#settings")
                    self.assertTrue(preferences.locator(".layout").evaluate(
                        "el => el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight"
                    ))
                    page.click("#reset")
                    expect(page.locator("#minimum")).to_have_value("0.5")
                    expect(page.locator("#batch_size")).to_have_value("128")
                    expect(page.locator("#collection_max_delay")).to_have_value("30")
                    page.keyboard.press("Escape")
                    self.assertEqual(monitor.options, restart.options)
                    page.click("#settings")
                    expect(page.locator("#minimum")).to_have_value("0.8")
                    page.click("#reset")
                    with page.expect_response("**/api/recall/settings"):
                        page.click("#save")
                    expect(preferences).to_be_hidden()
                    self.assertEqual(monitor.options, monitor.defaults)
                    expect(first_day).to_be_visible()
                    expect(page.locator(".host-metrics")).to_be_hidden()
                    page.click("#monitor")
                    expect(page.locator(".host-metrics")).to_be_visible()
                    self.assertTrue(page.evaluate("document.body.scrollWidth <= innerWidth"))
                    page.click("#monitor")
                    detail.locator("p button").click()
                    expect(entries).to_contain_text("<b>lost</b>")
                    self.assertTrue(content.evaluate(
                        "el => el.clientHeight === el.parentElement.clientHeight"
                        " && el.scrollWidth === el.clientWidth"
                    ))
                    self.assertTrue(copy.evaluate(
                        "button => button.getBoundingClientRect().right <="
                        " button.nextElementSibling.getBoundingClientRect().left"
                    ))
                    entries.locator(".close").click()
                    self.assertTrue(page.evaluate("document.body.scrollWidth <= innerWidth"))

                    monitor.store.enqueue([Entry("new", 52_000_000, "boot", "wifi", "reconnecting")])
                    with patch.object(Ollama, "embed_many", return_value=[(1, 0)]):
                        monitor.store.assign(client, monitor.minimum)
                    page.click("#search")
                    query.fill("space")
                    expect(rows).to_have_text([disk_summary])
                    self.assertTrue(rows.first.evaluate(
                        "el => el.scrollHeight <= el.clientHeight && el.scrollWidth <= el.clientWidth"
                    ))
                    page.click("#monitor")
                    queued = page.locator("#consolidation-queue button")
                    expect(queued).to_contain_text("Offline", timeout=6500)
                    expect(page.locator("#pending")).to_contain_text("1")
                    queued.click()
                    expect(page.locator("details[open] summary")).to_contain_text("Offline")
                    expect(query).to_be_visible()
                    expect(query).to_have_value("")
                    browser.close()
                finally:
                    server.shutdown()
                    thread.join()
