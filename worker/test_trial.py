from __future__ import annotations

import importlib
import json
import threading
import unittest
from contextlib import contextmanager
from datetime import datetime
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from unittest.mock import patch


def stamp(value):
    return int(datetime.fromisoformat(value).timestamp())


def message(message_id, epoch, text, user_id=42):
    return {
        "message_id": message_id, "time": epoch, "user_id": user_id,
        "message_type": "group", "group_id": 123, "sender": {"nickname": "试验成员"},
        "message": [{"type": "text", "data": {"text": text}}],
    }


FINAL_ANSWER = """【短总结】
周五前交报名表。

【长总结】
群内约定周五前提交报名表。

【我关注的事情】
[{"category":"待办","title":"交报名表","content":"周五前提交","importance":"high","source_message_ids":["1"]}]"""


@contextmanager
def local_api(route):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            status, payload = route(self.path, self.headers, data)
            if isinstance(payload, bytes):
                result, kind = payload, "text/event-stream"
            else:
                result, kind = json.dumps(payload).encode(), "application/json"
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(result)))
            self.end_headers()
            self.wfile.write(result)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        runner = threading.Thread(target=server.serve_forever, daemon=True)
        runner.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}"
        finally:
            server.shutdown()
            runner.join()


class TrialTests(unittest.TestCase):
    def setUp(self):
        try:
            self.state = importlib.import_module("state")
            self.adapters = importlib.import_module("adapters")
            self.app = importlib.import_module("qq_summary")
        except ModuleNotFoundError as error:
            self.fail(f"摘要部署模块还未实现：{error.name}")
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / "trial.sqlite3"

    def rule(self, **changes):
        values = {"group_id": "123", "interval_minutes": 1, "start": 120,
                  "title": "试验群"}
        values.update(changes)
        return self.state.Rule(**values)

    def jobs(self, ledger):
        return ledger.recent("123", limit=50)

    def test_windows_continue_across_midnight_and_period_change(self):
        start = stamp("2026-12-01T23:20:00+08:00")
        now = stamp("2026-12-02T02:50:00+08:00")
        with self.state.Ledger(self.db_path) as ledger:
            ledger.enqueue(self.rule(interval_minutes=100, start=start), now)
            ledger.enqueue(self.rule(interval_minutes=60, start=start), now)
            ledger.enqueue(self.rule(interval_minutes=60, start=start), now + 9000)
            windows = sorted((j["start"], j["end"]) for j in self.jobs(ledger))
        self.assertEqual(windows, [
            (start, start + 6000),
            (start + 6000, start + 12000),
            (start + 12000, start + 18000),
            (start + 18000, start + 21600),
        ])

    def test_snowluma_paging_uses_message_id_and_excludes_its_own_summary(self):
        calls = []
        pages = {
            None: [message(4, 190, "下一周期"), message(3, 160, "待办"),
                   message(2, 120, "正文")],
            2: [message(2, 120, "正文"), message(8, 120, "【QQ 定时总结】旧摘要", 99),
                message(1, 119, "上一周期")],
        }

        def route(path, headers, data):
            if path == "/get_status":
                return 200, {"retcode": 0, "data": {"online": True}}
            if path == "/get_login_info":
                return 200, {"retcode": 0, "data": {"user_id": 99}}
            calls.append(data)
            return 200, {"retcode": 0, "data": {"messages": pages[data.get("message_id")]}}

        with local_api(route) as address:
            bot = self.adapters.OneBot(address, "local-onebot-token")
            result = bot.collect("123", 120, 180)
        self.assertEqual([item["id"] for item in result], ["2", "3"])
        self.assertEqual(calls[1]["message_id"], 2)
        self.assertEqual(calls[1]["group_id"], 123)
        self.assertNotIn("message_seq", calls[1])

    def test_incomplete_history_is_not_an_empty_window(self):
        def route(path, _headers, _data):
            if path == "/get_status":
                return 200, {"retcode": 0, "data": {"online": True}}
            return 200, {"retcode": 0, "data": {"messages": [message(4, 170, "正文")]}}
        with local_api(route) as address:
            with self.assertRaises(self.adapters.HistoryGap):
                self.adapters.OneBot(address, "").collect("123", 120, 180)

    def test_api_key_summary_is_saved_once_across_restarts(self):
        seen = []
        def route(path, headers, data):
            if path == "/get_status":
                return 200, {"retcode": 0, "data": {"online": True}}
            if path == "/get_group_msg_history":
                return 200, {"retcode": 0, "data": {"messages":
                    [message(2, 119, "旧消息"), message(1, 122, "周五前交报名表")]}}
            seen.append((path, headers.get("Authorization"), data))
            return 200, {"choices": [{"message": {"content": FINAL_ANSWER}, "finish_reason": "stop"}]}

        with local_api(route) as address:
            rule = self.rule()
            for now in (180, 181):
                with self.state.Ledger(self.db_path) as ledger:
                    bot = self.adapters.OneBot(address, "")
                    model = self.adapters.ModelAPI(address + "/v1", "trial-model", "trial-key")
                    self.app.Engine(ledger, bot, model).run([rule], now)
                    job = self.jobs(ledger)[0]
                    self.assertEqual(job["state"], "archived")
                    self.assertIn("周五前交报名表", job["rendered"])
                    self.assertIsNone(job["input_json"])
            self.assertEqual(len(seen), 1)
            self.assertEqual(seen[0][:2], ("/v1/chat/completions", "Bearer trial-key"))
            self.assertEqual(seen[0][2]["model"], "trial-model")
            self.assertIn("周五前交报名表", seen[0][2]["messages"][1]["content"])

    def test_offline_fetch_resumes_after_restart(self):
        api = self.adapters
        class Bot:
            online = False
            def collect(self, _group, _start, _end):
                if not self.online:
                    raise api.TemporaryFailure("QQ offline")
                return []
        class Model:
            def complete(self, *_):
                raise AssertionError("off-line groups must not call the model")
        bot = Bot()
        with self.state.Ledger(self.db_path) as ledger:
            self.app.Engine(ledger, bot, Model()).run([self.rule()], 180)
            job = self.jobs(ledger)[0]
            self.assertEqual(job["state"], "fetch_retry")
            self.assertGreater(job["next_at"], 180)
        bot.online = True
        with self.state.Ledger(self.db_path) as ledger:
            self.app.Engine(ledger, bot, Model()).run([self.rule()], 210)
            self.assertEqual(self.jobs(ledger)[0]["state"], "empty")

    def test_snowluma_roster_enables_all_groups_by_default(self):
        requests = []

        def route(path, _headers, data):
            if path == "/get_status":
                return 200, {"retcode": 0, "data": {"online": True}}
            requests.append((path, data))
            return 200, {"retcode": 0, "data": [
                {"group_id": 123, "group_name": "试验一群"},
                {"group_id": 456, "group_name": "试验二群"},
            ]}
        with local_api(route) as address:
            bot = self.adapters.OneBot(address, "")
            with self.state.Ledger(self.db_path) as ledger:
                rules = self.app.rules_for({}, self.app.roster_for(ledger, bot, 180))
        self.assertEqual(requests, [("/get_group_list", {"no_cache": True})])
        self.assertEqual([(r.group_id, r.interval_minutes, r.delivery) for r in rules],
                         [("123", 60, "archive"), ("456", 60, "archive")])

    def test_group_refresh_respects_period_and_manual_refresh_discovers_new_groups(self):
        class Bot:
            calls = 0

            def groups(self):
                self.calls += 1
                ids = ["123", "456", "789"]
                return [{"group_id": group_id} for group_id in ids[:self.calls]]

        bot = Bot()
        enabled = {"roster_refresh": {"enabled": True, "interval_minutes": 2}}
        disabled = {"roster_refresh": {"enabled": False, "interval_minutes": 2}}
        with self.state.Ledger(self.db_path) as ledger:
            def read(now, config, force=False):
                return self.app.roster_for(ledger, bot, now, config, force=force)
            self.assertEqual(len(read(600, enabled)), 1)
            self.assertEqual(len(read(719, enabled)), 1)
            self.assertEqual(bot.calls, 1)
            self.assertEqual(len(read(720, enabled)), 2)
            self.assertEqual(len(read(900, disabled)), 2)
            self.assertEqual(bot.calls, 2)
            rules = self.app.rules_for(disabled, read(901, disabled, force=True))
            self.assertEqual(bot.calls, 3)
            self.assertEqual([(item.group_id, item.interval_minutes, item.delivery) for item in rules],
                             [("123", 60, "archive"), ("456", 60, "archive"), ("789", 60, "archive")])
            self.assertEqual([item.start for item in rules], [600, 720, 901])
            self.assertEqual(ledger.get_setting("roster_refresh_status")["at"], 901)

    def test_failed_refresh_retains_the_last_successful_roster(self):
        online = True

        def route(path, _headers, _data):
            if path == "/get_status":
                return 200, {"retcode": 0, "data": {"online": online}}
            return 200, {"retcode": 0, "data": [{"group_id": 123, "group_name": "试验群"}]}

        config = {"roster_refresh": {"enabled": True, "interval_minutes": 1}}
        with local_api(route) as address, self.state.Ledger(self.db_path) as ledger:
            bot = self.adapters.OneBot(address, "")
            roster = self.app.roster_for(ledger, bot, 600, config)
            online = False
            self.assertEqual(self.app.roster_for(ledger, bot, 660, config), roster)
            self.assertEqual(ledger.get_setting("roster")["at"], 600)
            status = ledger.get_setting("roster_refresh_status")
            self.assertEqual((status["at"], status["ok"]), (660, False))
            online = True
            self.app.roster_for(ledger, bot, 719, config)
            self.assertEqual(ledger.get_setting("roster_refresh_status"), status)
            self.app.roster_for(ledger, bot, 720, config)
            self.assertEqual(ledger.get_setting("roster")["at"], 720)

    def test_inherited_start_does_not_backfill_a_new_group(self):
        discovered = stamp("2026-12-01T16:00:00+08:00")
        config = {"defaults": {"start_at": "2026-12-01T13:00:00+08:00"}}
        roster = [{"group_id": "123", "discovered_at": discovered}]
        with self.state.Ledger(self.db_path) as ledger:
            rule, = self.app.rules_for(config, roster)
            ledger.enqueue(rule, discovered)
            self.assertEqual(self.jobs(ledger), [])
            ledger.enqueue(rule, discovered + 3600)
            self.assertEqual([job["start"] for job in self.jobs(ledger)], [discovered])

    def test_model_configuration_failure_does_not_prevent_group_refresh(self):
        def route(path, _headers, _data):
            if path == "/get_status":
                return 200, {"retcode": 0, "data": {"online": True}}
            return 200, {"retcode": 0, "data": [{"group_id": 123}]}

        @contextmanager
        def unlocked(*_args, **_kwargs):
            yield True

        state_dir = self.db_path.parent
        with local_api(route) as address:
            config = {"onebot_url": address, "enabled": True, "model": []}
            (state_dir / "config.json").write_text(json.dumps(config), encoding="utf-8")
            argv = ["qq_summary.py", "--config-dir", str(state_dir), "--state-dir", str(state_dir)]
            with patch("sys.argv", argv), patch.object(self.app, "execution_lock", unlocked):
                self.assertEqual(self.app.main(), 2)
        with self.state.Ledger(state_dir / "summary.sqlite3") as ledger:
            self.assertEqual([group["group_id"] for group in ledger.get_setting("roster", {}).get("groups", [])],
                             ["123"])

    def test_panel_requires_authentication_and_same_origin_to_save_refresh_settings(self):
        try:
            panel = importlib.import_module("summary_panel")
        except ModuleNotFoundError:
            self.fail("7788 控制台尚未接入群列表设置")
        config_path = self.db_path.with_name("config.json")
        config_path.write_text('{"defaults":{"delivery":"archive"}}', encoding="utf-8")

        class Handler(BaseHTTPRequestHandler):
            def _authorized(self, *, required_password=False):
                return required_password and self.headers.get("Authorization") == "Basic test-admin"

            def _unauthorized(self):
                self.send_error(401)

            def do_GET(self):
                panel.handle_get(self, self.path)

            def do_POST(self):
                panel.handle_post(self, self.path)

            def log_message(self, *_):
                pass

        with (patch.multiple(panel, CONFIG_PATH=config_path, STATE_DB=self.db_path),
              ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server):
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            host, port = server.server_address
            http = HTTPConnection(host, port, timeout=4)
            auth = {"Authorization": "Basic test-admin"}
            body = json.dumps({"enabled": False, "interval_minutes": 25})
            try:
                http.request("GET", "/summary/roster")
                self.assertEqual(http.getresponse().status, 401)
                http.request("GET", "/summary/roster", headers=auth)
                response = http.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(json.load(response)["settings"], {"enabled": True, "interval_minutes": 15})

                headers = {**auth, "Content-Type": "application/json", "Origin": "https://elsewhere.invalid"}
                http.request("POST", "/summary/roster/settings", body, headers)
                response = http.getresponse()
                self.assertEqual(response.status, 403)
                response.read()
                self.assertNotIn("roster_refresh", json.loads(config_path.read_text(encoding="utf-8")))

                headers["Origin"] = f"https://{host}:{port}"
                http.request("POST", "/summary/roster/settings", body, headers)
                response = http.getresponse()
                self.assertEqual(response.status, 200)
                response.read()
                self.assertEqual(json.loads(config_path.read_text(encoding="utf-8")),
                                 {"defaults": {"delivery": "archive"},
                                  "roster_refresh": {"enabled": False, "interval_minutes": 25}})
            finally:
                http.close()
                server.shutdown()
                worker.join()

    def test_responses_reads_a_completed_stream_from_the_harness_endpoint(self):
        seen = []
        completed = {"type": "response.completed", "response": {"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": FINAL_ANSWER}]}
        ]}}
        wire = ("event: response.completed\n" + "data: " + json.dumps(completed) + "\n\n").encode()
        def route(path, headers, data):
            seen.append((path, headers.get("Authorization"), data))
            return 200, wire
        with local_api(route) as address:
            api = self.adapters.ModelAPI(address + "/v1", "gpt-6.2-sol", "trial-key", "responses")
            self.assertEqual(api.complete("只总结给出的内容", "模拟群聊"), FINAL_ANSWER)
        self.assertEqual(seen[0][:2], ("/v1/responses", "Bearer trial-key"))
        self.assertEqual(seen[0][2]["input"][0]["content"][0]["text"], "模拟群聊")
        self.assertTrue(seen[0][2]["stream"])

    def test_codex_model_uses_only_its_own_configuration_and_requires_completed_turn(self):
        root = Path(self.temp.name)
        (root / "codex-config").write_text(
            'model = "gpt-6.2-sol"\nmodel_provider = "custom"\n'
            '[model_providers.custom]\nbase_url = "https://example.test/v1"\n'
            'wire_api = "responses"\nexperimental_bearer_token = "test-summary-key"\n',
            encoding="utf-8",
        )
        client = self.app.make_model({"model": {"interface": "codex"}}, root)

        def fake_run(command, env, directory, prompt):
            self.assertEqual(command[:2], [
                "/opt/qqsummarizer/ops/with-proxy", "/opt/qqsummarizer/codex/bin/codex",
            ])
            self.assertEqual(env["QQ_SUMMARY_MODEL_KEY"], "test-summary-key")
            self.assertNotIn("CREDENTIALS_DIRECTORY", env)
            self.assertNotIn("test-summary-key", " ".join(command))
            self.assertEqual(prompt, "模拟讨论")
            cfg = (directory / "config.toml").read_text(encoding="utf-8")
            self.assertIn("shell_tool = false", cfg)
            self.assertIn('web_search = "disabled"', cfg)
            self.assertNotIn("test-summary-key", cfg)
            self.assertEqual((directory / "instructions.md").read_text(encoding="utf-8"), "只总结")
            events = [
                {"type": "item.completed", "item": {"type": "agent_message", "text": FINAL_ANSWER}},
                {"type": "turn.completed"},
            ]
            return CompletedProcess(command, 0, "\n".join(map(json.dumps, events)), "")

        with patch("codex_model.run_codex", side_effect=fake_run):
            self.assertEqual(client.complete("只总结", "模拟讨论"), FINAL_ANSWER)
        failed = CompletedProcess([], 1, '{"type":"turn.failed","error":{"message":"HTTP 401"}}', "")
        with patch("codex_model.run_codex", return_value=failed):
            with self.assertRaises(self.adapters.ConfigurationFailure):
                client.complete("只总结", "模拟讨论")
        truncated = CompletedProcess([], 0, '{"type":"item.completed","item":{"type":"agent_message","text":"partial"}}', "")
        with patch("codex_model.run_codex", return_value=truncated):
            with self.assertRaises(self.adapters.TemporaryFailure):
                client.complete("只总结", "模拟讨论")

    def test_failed_send_retry_reuses_the_saved_summary(self):
        api = self.adapters
        class Bot:
            sent = []
            def collect(self, _group, _start, _end):
                return [{"id": "1", "time": 122, "text": "周五前交报名表", "has_text": True}]
            def send(self, mode, target, text):
                self.sent.append((mode, target, text))
                if len(self.sent) == 1:
                    raise api.TemporaryFailure("受理前限流")
        class Model:
            calls = 0
            def complete(self, *_):
                self.calls += 1
                return FINAL_ANSWER

        bot, model = Bot(), Model()
        rule = self.rule(delivery="private", recipient="456")
        with self.state.Ledger(self.db_path) as ledger:
            self.app.Engine(ledger, bot, model).run([rule], 180)
            first = self.jobs(ledger)[0]
            self.assertEqual(first["state"], "send_retry")
        with self.state.Ledger(self.db_path) as ledger:
            self.app.Engine(ledger, bot, model).run([rule], 210)
            self.assertEqual(self.jobs(ledger)[0]["state"], "sent")
        self.assertEqual(model.calls, 1)
        self.assertEqual(len(bot.sent), 2)
        self.assertEqual(bot.sent[0], bot.sent[1])
        self.assertEqual(bot.sent[0][:2], ("private", "456"))

    def test_result_unknown_after_restart_is_not_sent_again(self):
        api = self.adapters
        class Bot:
            count = 0
            def collect(self, *_):
                return [{"id": "1", "time": 122, "text": "周五前交报名表", "has_text": True}]
            def send(self, *_):
                self.count += 1
                raise KeyboardInterrupt
        class Model:
            def complete(self, *_):
                return FINAL_ANSWER
        model, bot = Model(), Bot()
        rule = self.rule(delivery="group")
        with self.state.Ledger(self.db_path) as ledger:
            with self.assertRaises(KeyboardInterrupt):
                self.app.Engine(ledger, bot, model).run([rule], 180)
            self.assertEqual(self.jobs(ledger)[0]["state"], "sending")
        with self.state.Ledger(self.db_path) as ledger:
            self.app.Engine(ledger, bot, model).run([rule], 181)
            self.assertEqual(self.jobs(ledger)[0]["state"], "send_uncertain")
        self.assertEqual(bot.count, 1)


if __name__ == "__main__":
    unittest.main()
