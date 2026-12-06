"""MySQL integration tests; run only against a disposable, migrated database.

Set CD_CONCURRENCY_TEST=1 and DB_NAME to a name beginning with cd_verify,
plus the normal DB_HOST/DB_PORT/DB_USER/DB_PASSWORD connection variables.
The test inserts uniquely named fixtures and removes only those fixtures.
"""
import os
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier


@unittest.skipUnless(
    os.environ.get("CD_CONCURRENCY_TEST") == "1"
    and os.environ.get("DB_NAME", "").startswith("cd_verify"),
    "requires an explicitly selected disposable cd_verify database",
)
class HookConcurrencyTest(unittest.TestCase):
    def setUp(self):
        from app.db import database

        self.db = database
        self.prefix = "race_" + uuid.uuid4().hex[:12]
        self.projects = []
        conn = database.get_conn()
        try:
            with conn.cursor() as cur:
                for index, ip in enumerate(("192.0.2.1", "192.0.2.1", "192.0.2.2")):
                    cur.execute(
                        "INSERT INTO cd_projects (folder_id,name,project_type,server_ip) "
                        "VALUES (0,%s,'mono',%s)",
                        (self.prefix + str(index), ip),
                    )
                    self.projects.append(int(cur.lastrowid))
        finally:
            conn.close()

    def tearDown(self):
        conn = self.db.get_conn()
        try:
            with conn.cursor() as cur:
                for project_id in self.projects:
                    cur.execute("DELETE FROM cd_hooks WHERE project_id=%s", (project_id,))
                    cur.execute("DELETE FROM cd_projects WHERE id=%s AND name LIKE %s",
                                (project_id, self.prefix + "%"))
        finally:
            conn.close()

    def create_hook(self, project, name, container):
        return self.db.create_cd_hook(
            project, self.prefix + name, self.prefix + container,
            "registry.example/image", "latest", None, uuid.uuid4().hex,
        )

    def race(self, left, right):
        barrier = Barrier(2)

        def invoke(fn):
            barrier.wait(timeout=10)
            try:
                fn()
                return "ok"
            except ValueError:
                return "conflict"

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(invoke, (left, right)))
        self.assertCountEqual(outcomes, ["ok", "conflict"])

    def test_concurrent_creates(self):
        p1, p2, p3 = self.projects
        self.race(lambda: self.create_hook(p1, "same-name", "name-a"),
                  lambda: self.create_hook(p1, "same-name", "name-b"))
        self.race(lambda: self.create_hook(p1, "container-a", "same-container"),
                  lambda: self.create_hook(p2, "container-b", "same-container"))
        self.create_hook(p3, "different-server", "same-container")

    def test_concurrent_updates(self):
        p1, p2, _ = self.projects
        h1 = self.create_hook(p1, "update-a", "update-a")
        h2 = self.create_hook(p2, "update-b", "update-b")
        h3 = self.create_hook(p1, "update-c", "update-c")
        self.race(
            lambda: self.db.update_cd_hook_fields(h1, {"container_name": self.prefix + "new-container"}),
            lambda: self.db.update_cd_hook_fields(h2, {"container_name": self.prefix + "new-container"}),
        )
        self.race(
            lambda: self.db.update_cd_hook_fields(h1, {"name": self.prefix + "new-name"}),
            lambda: self.db.update_cd_hook_fields(h3, {"name": self.prefix + "new-name"}),
        )

    def test_server_move_cannot_bypass_uniqueness(self):
        p1, _, p3 = self.projects
        self.create_hook(p1, "move-a", "move-shared")
        self.create_hook(p3, "move-b", "move-shared")
        with self.assertRaises(ValueError):
            self.db.update_cd_project(p3, {"server_ip": "192.0.2.1"})

    def test_concurrent_move_and_create(self):
        p1, _, p3 = self.projects
        self.create_hook(p3, "move-race-a", "move-race")
        self.race(
            lambda: self.db.update_cd_project(p3, {"server_ip": "192.0.2.1"}),
            lambda: self.create_hook(p1, "move-race-b", "move-race"),
        )

    def test_existing_duplicate_blocks_move(self):
        _, _, p3 = self.projects
        name = self.prefix + "legacy-container"
        conn = self.db.get_conn()
        try:
            with conn.cursor() as cur:
                for suffix in ("a", "b"):
                    cur.execute(
                        "INSERT INTO cd_hooks (project_id,name,container_name,registry,tag,webhook_token) "
                        "VALUES (%s,%s,%s,'registry.example/image','latest',%s)",
                        (p3, self.prefix + "legacy-" + suffix, name, uuid.uuid4().hex),
                    )
        finally:
            conn.close()
        with self.assertRaises(ValueError):
            self.db.update_cd_project(p3, {"server_ip": "192.0.2.3"})


if __name__ == "__main__":
    unittest.main()
