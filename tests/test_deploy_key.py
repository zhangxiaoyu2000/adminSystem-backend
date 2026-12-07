# -*- coding: utf-8 -*-
"""issue #186 deploy key 生成/轮换/失败回滚单元测试。"""
import contextlib
import unittest
from unittest import mock

from app.services import github_api, github_app


class DeployKeyTest(unittest.TestCase):
    def _stack(self, old_row=None, save_ok=True):
        stack = contextlib.ExitStack()
        repo = {"id": 5, "repo_id": "repo_x", "project_id": 1,
                "full_name": "acme/a"}
        stack.enter_context(mock.patch.object(
            github_app.db, "resolve_project_repo_pk", return_value=5))
        stack.enter_context(mock.patch.object(
            github_app.db, "get_project_repo", return_value=repo))
        save = stack.enter_context(mock.patch.object(
            github_app.db, "save_deploy_key", return_value=save_ok))
        stack.enter_context(mock.patch.object(
            github_app.db, "get_deploy_key", return_value=old_row or {}))
        stack.enter_context(mock.patch.object(github_app.audit, "write_audit"))
        create = stack.enter_context(mock.patch.object(
            github_api, "create_deploy_key", return_value=9001))
        delete = stack.enter_context(mock.patch.object(
            github_api, "delete_deploy_key"))
        listed = stack.enter_context(mock.patch.object(
            github_api, "list_deploy_keys", return_value=[]))
        return stack, save, create, delete, listed

    def test_success(self):
        stack, save, create, delete, listed = self._stack()
        with stack:
            result = github_app.generate_deploy_key(1, 5, "tester")
        self.assertTrue(result["deploy_key_ref"].startswith("dk_"))
        self.assertTrue(result["public_key"].startswith("ssh-ed25519 "))
        self.assertNotIn("private_key_pem", result)
        create.assert_called_once()
        self.assertFalse(create.call_args.kwargs["read_only"])
        self.assertEqual(save.call_args.args[0], 5)
        self.assertEqual(save.call_args.args[4], 9001)
        delete.assert_not_called()
        listed.assert_not_called()

    def test_rotation_registers_new_before_deleting_old(self):
        old = {"deploy_key_github_id": 111,
               "deploy_key_public": "ssh-ed25519 OLD"}
        stack, save, create, delete, listed = self._stack(old_row=old)
        with stack:
            github_app.generate_deploy_key(1, 5, "tester")
        create.assert_called_once()
        save.assert_called_once()
        delete.assert_called_once()
        self.assertEqual(delete.call_args.args[1], 111)

    def test_github_create_failure_keeps_old_github_key(self):
        old = {"deploy_key_github_id": 111,
               "deploy_key_public": "ssh-ed25519 OLD"}
        stack, save, create, delete, listed = self._stack(old_row=old)
        create.side_effect = github_api.GitHubAPIError(
            502, "GITHUB_UNAVAILABLE", "github down")
        with stack:
            with self.assertRaises(github_app.DeployKeyError):
                github_app.generate_deploy_key(1, 5, "tester")
        save.assert_not_called()
        delete.assert_not_called()
        listed.assert_not_called()

    def test_old_key_delete_failure_does_not_block(self):
        old = {"deploy_key_github_id": 111,
               "deploy_key_public": "ssh-ed25519 OLD"}
        stack, save, create, delete, listed = self._stack(old_row=old)
        delete.side_effect = github_api.GitHubAPIError(
            502, "GITHUB_UNAVAILABLE", "delete down")
        with stack:
            result = github_app.generate_deploy_key(1, 5, "tester")
        self.assertTrue(result["deploy_key_ref"].startswith("dk_"))
        create.assert_called_once()
        save.assert_called_once()

    def test_legacy_key_without_github_id_cleaned_by_public_key(self):
        old = {"deploy_key_github_id": None,
               "deploy_key_public":
                   "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOLDKEY comment"}
        stack, save, create, delete, listed = self._stack(old_row=old)
        listed.return_value = [
            {"id": 77, "key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOLDKEY old"},
            {"id": 78, "key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOTHER"},
        ]
        with stack:
            github_app.generate_deploy_key(1, 5, "tester")
        delete.assert_called_once()
        self.assertEqual(delete.call_args.args[1], 77)

    def test_same_public_key_compares_core(self):
        self.assertTrue(github_app._same_public_key(
            "ssh-ed25519 AAAA comment1", "ssh-ed25519 AAAA"))
        self.assertFalse(github_app._same_public_key(
            "ssh-ed25519 AAAA", "ssh-ed25519 BBBB"))


if __name__ == "__main__":
    unittest.main()
