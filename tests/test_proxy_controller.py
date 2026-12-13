from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from github_fix.core import proxy_controller


class ProxyStatusTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        patcher = mock.patch.object(proxy_controller, "data_dir", lambda: self.data)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write_state(self, pid: int, port: int = 17890) -> None:
        proxy_controller._write_state(
            {
                "active": True,
                "proxy_port": port,
                "pac_url": "http://127.0.0.1:50000/githubfix.pac",
                "previous_git_proxy": "",
                "pid": pid,
            }
        )

    def test_running_elsewhere_detects_live_port(self) -> None:
        self._write_state(pid=4242)
        with mock.patch.object(proxy_controller, "_port_open", lambda port: True):
            running, pid, message = proxy_controller.ProxyController.running_elsewhere()
        self.assertTrue(running)
        self.assertEqual(pid, 4242)
        self.assertIn("17890", message)

    def test_running_elsewhere_requires_open_port(self) -> None:
        self._write_state(pid=4242)
        with mock.patch.object(proxy_controller, "_port_open", lambda port: False):
            running, pid, _ = proxy_controller.ProxyController.running_elsewhere()
        self.assertFalse(running)
        self.assertEqual(pid, 0)

    def test_status_reports_background_instance(self) -> None:
        self._write_state(pid=4242)
        with mock.patch.object(proxy_controller, "_port_open", lambda port: True), mock.patch.object(
            proxy_controller.system_proxy, "read_settings"
        ) as read_settings, mock.patch.object(proxy_controller.git_tools, "_get_config", lambda key: ""):
            read_settings.return_value = mock.Mock(auto_config_url="http://127.0.0.1:50000/githubfix.pac")
            status = proxy_controller.ProxyController().status()
        self.assertTrue(status.running)
        self.assertEqual(status.proxy_port, 17890)
        self.assertEqual(status.pid, 4242)

    def test_stop_terminates_background_pid(self) -> None:
        self._write_state(pid=4242)
        controller = proxy_controller.ProxyController()
        with mock.patch.object(proxy_controller, "_port_open", lambda port: True), mock.patch.object(
            proxy_controller, "_terminate", return_value=True
        ) as terminate, mock.patch.object(
            proxy_controller.system_proxy, "disable_pac", lambda restore=True: (True, "已恢复")
        ), mock.patch.object(proxy_controller.git_tools, "_get_config", lambda key: ""):
            ok, message = controller.stop()
        terminate.assert_called_once_with(4242)
        self.assertTrue(ok)
        self.assertIn("已结束后台", message)


if __name__ == "__main__":
    unittest.main()
