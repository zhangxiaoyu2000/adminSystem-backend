# -*- coding: utf-8 -*-
"""issue #59 docker 安装步骤单元测试（无需 DB/SSH）。

覆盖：
- 直连安装命令：无 sudo 且非 root 时显式失败提示、官方脚本、安装后自检；
- build_install_steps：remote 主步骤 + on_fail_splice 平台中转 relay；
- uname -m 架构映射与不支持架构报错；
- 平台中转：按架构拼 URL、run_local 下载、SFTP 上传、远程安装命令含 systemd 单元；
- 下载失败不进入上传/安装。
"""
import unittest

from app.services import cd_docker, ssh_executor


class DockerStepsTest(unittest.TestCase):
    def setUp(self):
        self._orig_run_command = ssh_executor.run_command
        self._orig_upload = ssh_executor.upload_file
        self._orig_run_local = cd_docker.cd_queue.run_local

    def tearDown(self):
        ssh_executor.run_command = self._orig_run_command
        ssh_executor.upload_file = self._orig_upload
        cd_docker.cd_queue.run_local = self._orig_run_local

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

    def test_detect_arch_mapping(self):
        calls = []

        def fake_run_command(**kwargs):
            calls.append(kwargs)
            kwargs["on_stdout"]("aarch64\n")
            return 0, ""

        ssh_executor.run_command = fake_run_command
        self.assertEqual(cd_docker._detect_arch({"host": "h"}), "aarch64")
        self.assertEqual(calls[0]["command"], "uname -m")

    def test_detect_arch_unsupported(self):
        def fake_run_command(**kwargs):
            kwargs["on_stdout"]("mips64\n")
            return 0, ""

        ssh_executor.run_command = fake_run_command
        with self.assertRaises(ValueError):
            cd_docker._detect_arch({"host": "h"})

    def test_relay_downloads_uploads_and_installs(self):
        downloads, uploads, remotes = [], [], []

        ssh_executor.run_command = lambda **kw: (
            kw["on_stdout"]("x86_64\n"), 0, "")[1:]
        def fake_upload(**kw):
            uploads.append(kw)

        def fake_run_local(command, timeout, on_out, on_err):
            downloads.append(command)
            return 0

        ssh_executor.upload_file = fake_upload
        cd_docker.cd_queue.run_local = fake_run_local
        logs = []
        ctx = {"ssh": {"host": "h", "port": 22, "username": "u",
                       "password": "p", "sudo_password": "s"},
               "on_stdout": logs.append, "on_stderr": logs.append}
        self.assertEqual(cd_docker._platform_relay(ctx), 0)
        self.assertEqual(len(downloads), 1)
        self.assertIn("x86_64", downloads[0])
        self.assertIn(cd_docker.DOCKER_STATIC_VERSION, downloads[0])
        self.assertEqual(len(uploads), 1)
        self.assertTrue(uploads[0]["remote_path"].startswith("/tmp/docker-static"))

    def test_relay_download_failure_skips_upload(self):
        uploads = []
        ssh_executor.run_command = lambda **kw: (
            kw["on_stdout"]("x86_64\n"), 0, "")[1:]
        ssh_executor.upload_file = lambda **kw: uploads.append(kw)
        cd_docker.cd_queue.run_local = lambda *a, **k: 7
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
