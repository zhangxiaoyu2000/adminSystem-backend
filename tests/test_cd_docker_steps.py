# -*- coding: utf-8 -*-
"""issue #59 docker 安装步骤单元测试（无需 DB/SSH）。

覆盖：
- 直连安装命令：无 sudo 且非 root 时显式失败提示、官方脚本、安装后自检；
- build_install_steps：remote 主步骤 + on_fail_splice 平台中转 relay；
- uname -m 架构映射（含 armv7l→armhf、armv6l→armel）与不支持架构报错；
- 平台中转：按架构拼 URL、Python urllib 下载（本地 HTTP 服务真实下载）、
  SFTP 上传、远程安装命令含 systemd 单元；
- 下载失败不进入上传/安装。
"""
import http.server
import os
import tempfile
import threading
import unittest

from app.services import cd_docker, ssh_executor


class _OneShotHandler(http.server.BaseHTTPRequestHandler):
    payload = b"docker-static-package-bytes"

    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.payload)))
        self.end_headers()
        self.wfile.write(self.payload)

    def log_message(self, *_args):
        pass


class DockerStepsTest(unittest.TestCase):
    def setUp(self):
        self._orig_run_command = ssh_executor.run_command
        self._orig_upload = ssh_executor.upload_file
        self._orig_download = cd_docker._download_file

    def tearDown(self):
        ssh_executor.run_command = self._orig_run_command
        ssh_executor.upload_file = self._orig_upload
        cd_docker._download_file = self._orig_download

    def test_direct_command_has_root_guard_and_self_check(self):
        cmd = cd_docker.direct_install_command()
        self.assertIn("id -u", cmd)
        self.assertIn("未配置 sudo 密码", cmd)
        self.assertIn("https://get.docker.com", cmd)
        self.assertTrue(cmd.rstrip().endswith("docker -v"))

    def test_build_steps_structure(self):
        steps = cd_docker.build_install_steps({"host": "h", "port": 22})
        self.assertEqual(len(steps), 1)
        step = steps[0]
        self.assertEqual(step["kind"], "remote")
        self.assertEqual(step["timeout"], cd_docker.DIRECT_TIMEOUT)
        splice = step["on_fail_splice"]
        self.assertEqual(len(splice), 1)
        self.assertEqual(splice[0]["kind"], "relay")
        self.assertIs(splice[0]["handler"], cd_docker._platform_relay)

    def test_arch_mapping_and_url_dirs(self):
        cases = [("x86_64", "x86_64"), ("aarch64", "aarch64"),
                 ("armv7l", "armhf"), ("armv6l", "armel"),
                 ("ppc64le", "ppc64le"), ("s390x", "s390x")]
        for machine, directory in cases:
            self.assertEqual(cd_docker._ARCH_MAP[machine], directory)
            url = cd_docker.DOCKER_STATIC_URL % {
                "arch": directory, "version": cd_docker.DOCKER_STATIC_VERSION}
            self.assertIn("/%s/" % directory, url)
            self.assertIn("docker-%s.tgz" % cd_docker.DOCKER_STATIC_VERSION, url)

    def test_detect_arch_armv7(self):
        def fake_run_command(**kwargs):
            kwargs["on_stdout"]("armv7l\n")
            return 0, ""

        ssh_executor.run_command = fake_run_command
        self.assertEqual(cd_docker._detect_arch({"host": "h"}), "armhf")

    def test_detect_arch_unsupported(self):
        def fake_run_command(**kwargs):
            kwargs["on_stdout"]("mips64\n")
            return 0, ""

        ssh_executor.run_command = fake_run_command
        with self.assertRaises(ValueError):
            cd_docker._detect_arch({"host": "h"})

    def test_download_file_real_http(self):
        """真实 urllib 下载（本地 HTTP 服务），不 mock 下载实现。"""
        server = http.server.HTTPServer(("127.0.0.1", 0), _OneShotHandler)
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        dest = os.path.join(tempfile.gettempdir(),
                            "cd59-download-%s.tgz" % os.urandom(4).hex())
        logs = []
        try:
            rc = cd_docker._download_file(
                "http://127.0.0.1:%d/pkg.tgz" % server.server_address[1],
                dest, logs.append, logs.append)
            self.assertEqual(rc, 0)
            with open(dest, "rb") as fh:
                self.assertEqual(fh.read(), _OneShotHandler.payload)
        finally:
            server.server_close()
            if os.path.exists(dest):
                os.remove(dest)

    def test_relay_downloads_uploads_and_installs(self):
        downloads, uploads = [], []

        def fake_download(url, dest, on_out, on_err, timeout=0):
            downloads.append(url)
            with open(dest, "wb") as fh:
                fh.write(b"x")
            return 0

        def fake_run_command(**kwargs):
            if kwargs.get("command") == "uname -m":
                kwargs["on_stdout"]("x86_64\n")
            return 0, ""

        ssh_executor.run_command = fake_run_command
        ssh_executor.upload_file = lambda **kw: uploads.append(kw)
        cd_docker._download_file = fake_download
        ctx = {"ssh": {"host": "h", "port": 22, "username": "u",
                       "password": "p", "sudo_password": "s"},
               "on_stdout": lambda _l: None, "on_stderr": lambda _l: None}
        self.assertEqual(cd_docker._platform_relay(ctx), 0)
        self.assertEqual(len(downloads), 1)
        self.assertIn("/x86_64/docker-", downloads[0])
        self.assertEqual(len(uploads), 1)
        self.assertTrue(uploads[0]["remote_path"].startswith("/tmp/docker-static"))

    def test_relay_download_failure_skips_upload(self):
        uploads = []

        def fake_run_command(**kwargs):
            if kwargs.get("command") == "uname -m":
                kwargs["on_stdout"]("x86_64\n")
            return 0, ""

        ssh_executor.run_command = fake_run_command
        cd_docker._download_file = lambda *a, **k: 7
        ssh_executor.upload_file = lambda **kw: uploads.append(kw)
        ctx = {"ssh": {"host": "h"}, "on_stdout": lambda _l: None,
               "on_stderr": lambda _l: None}
        self.assertEqual(cd_docker._platform_relay(ctx), 7)
        self.assertEqual(uploads, [])

    def test_relay_install_command_contains_systemd_unit(self):
        cmd = cd_docker._relay_install_command("/tmp/docker.tgz")
        self.assertIn("ExecStart=/usr/local/bin/dockerd", cmd)
        self.assertIn("systemctl enable --now docker", cmd)
        self.assertIn("/tmp/docker.tgz", cmd)
        self.assertNotIn("%(tgz)", cmd)


if __name__ == "__main__":
    unittest.main()
