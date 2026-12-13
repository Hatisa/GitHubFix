from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from github_fix.core import heal
from github_fix.core.models import DOMAINS, DiagnosisReport, ProbeResult


BLOCK = """# user
127.0.0.1 localhost
# >>> GitHubFix managed block >>>
{lines}
# <<< GitHubFix managed block <<<
"""


def write_hosts(path: Path, entries: dict[str, str]) -> None:
    lines = "\n".join(f"{ip}\t{host}" for host, ip in entries.items())
    path.write_text(BLOCK.format(lines=lines), encoding="utf-8")


def fake_probe(dead: set[str]):
    def probe(host, ip, timeout=4.0):
        ok = host not in dead
        return ProbeResult(host=host, ip=ip, ok=ok, status=200 if ok else None, error="" if ok else "连接超时")

    return probe


class HealTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.hosts = self.root / "hosts"
        self.env = mock.patch.dict(
            os.environ,
            {
                "GITHUBFIX_DATA_DIR": str(self.root / "data"),
                "GITHUBFIX_HOSTS_PATH": str(self.hosts),
            },
        )
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_health_detects_dead_github_entry(self):
        write_hosts(self.hosts, {"github.com": "20.205.243.166", "api.github.com": "20.205.243.168"})
        with mock.patch.object(heal, "probe_ip", side_effect=fake_probe({"github.com"})):
            health = heal.check_hosts_health()
        self.assertTrue(health.managed)
        self.assertFalse(health.ok)
        self.assertTrue(health.stale)
        self.assertIn("github.com", health.dead)
        self.assertIn("api.github.com", health.reachable)

    def test_health_reports_ok_when_all_reachable(self):
        write_hosts(self.hosts, {"github.com": "20.205.243.166", "api.github.com": "20.205.243.168"})
        with mock.patch.object(heal, "probe_ip", side_effect=fake_probe(set())):
            health = heal.check_hosts_health()
        self.assertTrue(health.ok)
        self.assertEqual(health.dead, [])

    def test_health_without_managed_block(self):
        self.hosts.write_text("# nothing here\n127.0.0.1 localhost\n", encoding="utf-8")
        health = heal.check_hosts_health()
        self.assertFalse(health.managed)
        self.assertFalse(health.ok)

    def test_heal_repairs_when_stale(self):
        write_hosts(self.hosts, {"github.com": "20.205.243.166"})
        report = DiagnosisReport(
            generated_at="2026-01-01T00:00:00+08:00",
            admin=True,
            hosts_path="",
            hosts_managed=True,
            hosts_legacy=False,
            best={spec.host: ProbeResult(host=spec.host, ip="140.82.113.3", ok=True, status=200) for spec in DOMAINS},
        )
        state = {"dead": True}

        def probe(host, ip, timeout=4.0):
            ok = not (state["dead"] and host == "github.com")
            return ProbeResult(host=host, ip=ip, ok=ok, status=200 if ok else None, error="" if ok else "连接超时")

        def fake_repair(report_arg, **kwargs):
            state["dead"] = False
            return mock.Mock(applied=True, message="ok")

        with mock.patch.object(heal, "is_admin", return_value=True), mock.patch(
            "github_fix.core.diagnostics.diagnose", return_value=report
        ), mock.patch("github_fix.core.service.repair", side_effect=fake_repair) as repair_mock, mock.patch.object(
            heal, "probe_ip", side_effect=probe
        ):
            outcome = heal.heal()
        self.assertTrue(outcome.checked)
        self.assertTrue(outcome.healed)
        self.assertTrue(outcome.healthy)
        repair_mock.assert_called_once()

    def test_heal_check_only_never_writes(self):
        write_hosts(self.hosts, {"github.com": "20.205.243.166"})
        with mock.patch.object(heal, "probe_ip", side_effect=fake_probe({"github.com"})), mock.patch(
            "github_fix.core.service.repair"
        ) as repair_mock:
            outcome = heal.heal(check_only=True)
        self.assertFalse(outcome.healed)
        repair_mock.assert_not_called()
        self.assertIn("github.com", outcome.message)


    def test_flaky_domain_triggers_repair_even_when_reachable(self):
        write_hosts(self.hosts, {"github.com": "20.205.243.166"})
        # 历史：最近几轮反复失败，但这一次探测恰好成功 —— 真实网络里的“时通时断”。
        heal.save_history({"github.com": [0, 0, 1, 0]})
        report = DiagnosisReport(
            generated_at="2026-01-01T00:00:00+08:00",
            admin=True,
            hosts_path="",
            hosts_managed=True,
            hosts_legacy=False,
            best={spec.host: ProbeResult(host=spec.host, ip="140.82.113.3", ok=True, status=200) for spec in DOMAINS},
        )
        with mock.patch.object(heal, "probe_ip", side_effect=fake_probe(set())), mock.patch.object(
            heal, "is_admin", return_value=True
        ), mock.patch("github_fix.core.diagnostics.diagnose", return_value=report), mock.patch(
            "github_fix.core.service.repair", return_value=mock.Mock(applied=True, message="ok", entries={"github.com": "140.82.113.3"})
        ) as repair_mock:
            outcome = heal.heal()
        self.assertTrue(outcome.healed)
        self.assertTrue(outcome.healthy)
        # 修复后旧历史被清空，抖动标记随之消失。
        self.assertEqual(outcome.health.flaky, [])
        repair_mock.assert_called_once()

    def test_reset_history_forgets_old_failures(self):
        heal.save_history({"github.com": [0, 0, 0]})
        heal.reset_history({"github.com": "140.82.113.3"})
        self.assertEqual(heal.load_history(), {})

    def test_flaky_detection_threshold(self):
        history = {"github.com": [0, 0, 1], "api.github.com": [1, 1, 1]}
        flaky = heal.flaky_domains(history, {"github.com": True, "api.github.com": True})
        self.assertEqual(flaky, ["github.com"])
        # 当前这次已经失败时，问题归到 dead，不重复算抖动。
        self.assertEqual(heal.flaky_domains(history, {"github.com": False}), [])

    def test_heal_check_only_reports_flaky(self):
        write_hosts(self.hosts, {"github.com": "20.205.243.166"})
        heal.save_history({"github.com": [0, 0, 1]})
        with mock.patch.object(heal, "probe_ip", side_effect=fake_probe(set())), mock.patch(
            "github_fix.core.service.repair"
        ) as repair_mock:
            outcome = heal.heal(check_only=True)
        repair_mock.assert_not_called()
        self.assertFalse(outcome.healthy)
        self.assertIn("反复失效", outcome.message)


    def test_heal_retries_when_first_round_finds_no_working_ip(self):
        write_hosts(self.hosts, {"github.com": "20.205.243.166"})
        report = DiagnosisReport(
            generated_at="2026-01-01T00:00:00+08:00",
            admin=True,
            hosts_path="",
            hosts_managed=True,
            hosts_legacy=False,
            best={spec.host: ProbeResult(host=spec.host, ip="140.82.113.3", ok=True, status=200) for spec in DOMAINS},
        )
        calls = {"n": 0}

        def flaky_repair(report_arg, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return mock.Mock(applied=False, message="可用 IP 不足或验证失败")
            return mock.Mock(applied=True, message="ok", entries={"github.com": "140.82.113.3"})

        with mock.patch.object(heal, "probe_ip", side_effect=fake_probe({"github.com"})), mock.patch.object(
            heal, "is_admin", return_value=True
        ), mock.patch("github_fix.core.diagnostics.diagnose", return_value=report), mock.patch(
            "github_fix.core.service.repair", side_effect=flaky_repair
        ), mock.patch.object(heal.time, "sleep", return_value=None):
            outcome = heal.heal()
        self.assertEqual(calls["n"], 2)
        self.assertTrue(outcome.healed)


if __name__ == "__main__":
    unittest.main()
