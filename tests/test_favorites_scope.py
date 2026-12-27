import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from smelite.auth import User
from smelite.favorites import load_file
from smelite.server import favorites_add, favorites_delete, favorites_edit, favorites_get, favorites_run


async def _done():
    return None

SEED = """[general]
label[] = "East Coast"
cmd[] = "rpt cmd %node% ilink 3 27339"

[546055]
label = "KC5HWB Hub"
cmd = "rpt cmd %node% ilink 3 43136"

[546056]
label = "Other Hub"
cmd = "rpt cmd %node% ilink 3 43136"
"""


class FavoriteScopeTests(AioHTTPTestCase):
    """Adding and removing a favorite for every node or for one local node."""

    user = None

    async def get_application(self):
        @web.middleware
        async def as_user(request, handler):
            request["user"] = self.user
            try:
                return await handler(request)
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)

        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)
        (self.folder / "favorites.ini").write_text(SEED)
        self.recorded = []
        self.engine = SimpleNamespace(
            settings=SimpleNamespace(
                public="read", favorites_dir=self.folder, monitored_ids=lambda: ["546055", "546056", "546057"],
            ),
            favorite_file="favorites.ini",
            directory=SimpleNamespace(rows={}),
            hub=SimpleNamespace(activities={}),
            _echolink={},
            ensure_echolink=lambda nodes: _done(),
            record=lambda user, action, **fields: self.recorded.append((action, fields.get("target"), fields.get("detail"))),
        )
        self.user = User("op", "operator", None)
        app = web.Application(middlewares=[as_user])
        app["engine"] = self.engine
        app.router.add_get("/api/favorites", favorites_get)
        app.router.add_post("/api/favorites", favorites_add)
        app.router.add_post("/api/favorites/edit", favorites_edit)
        app.router.add_delete("/api/favorites", favorites_delete)
        app.router.add_post("/api/favorites/run", favorites_run)
        return app

    async def asyncTearDown(self):
        await super().asyncTearDown()
        self.tmp.cleanup()

    def sections(self):
        return sorted((item.node, item.section) for item in load_file(self.folder, "favorites.ini") if item.node)

    async def test_add_for_one_node_and_for_every_node(self):
        response = await self.client.post("/api/favorites", json={"node": "2135", "label": "WAN", "only": "546057"})
        self.assertEqual(response.status, 200, await response.text())
        response = await self.client.post("/api/favorites", json={"node": "28404", "label": "San Diego"})
        self.assertEqual(response.status, 200, await response.text())
        self.assertIn(("2135", "546057"), self.sections())
        self.assertIn(("28404", "general"), self.sections())
        self.assertEqual(self.recorded[0], ("add favorite", "2135", "favorites.ini · node 546057 only"))
        self.assertEqual(self.recorded[1], ("add favorite", "28404", "favorites.ini"))

        data = await (await self.client.get("/api/favorites")).json()
        only = {item["node"]: item["only"] for item in data["items"]}
        self.assertEqual((only["2135"], only["28404"], only["27339"]), ("546057", None, None))

    async def test_scope_must_be_a_node_the_account_controls(self):
        self.user = User("op", "operator", ("546055",))
        before = self.sections()
        for body in (
            {"node": "2135", "only": "546056"},
            {"node": "2135", "only": "999999"},
            {"node": "2135", "only": "ten; rm"},
        ):
            response = await self.client.post("/api/favorites", json=body)
            self.assertEqual(response.status, 403, body)
            response = await self.client.delete("/api/favorites", json={"node": "43136", "only": body["only"]})
            self.assertEqual(response.status, 403, body)
        self.assertEqual(self.sections(), before)

        response = await self.client.post("/api/favorites", json={"node": "2135", "only": "546055"})
        self.assertEqual(response.status, 200, await response.text())
        for user in (None, User("view", "viewer", None)):
            self.user = user
            self.assertEqual((await self.client.post("/api/favorites", json={"node": "7", "only": "546055"})).status, 401)
            self.assertEqual((await self.client.delete("/api/favorites", json={"node": "2135", "only": "546055"})).status, 401)

    async def test_remove_only_the_scope_asked_for(self):
        response = await self.client.delete("/api/favorites", json={"node": "43136", "only": "546055"})
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(self.sections(), [("27339", "general"), ("43136", "546056")])
        self.assertEqual(self.recorded[-1], ("remove favorite", "43136", "favorites.ini · node 546055 only"))
        response = await self.client.delete("/api/favorites", json={"node": "43136", "only": ""})
        self.assertEqual(response.status, 400)
        self.assertEqual(self.sections(), [("27339", "general"), ("43136", "546056")])
        response = await self.client.delete("/api/favorites", json={"node": "27339", "only": ""})
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(self.sections(), [("43136", "546056")])

    async def test_remove_without_a_scope_skips_other_nodes_lists(self):
        self.user = User("op", "operator", ("546055",))
        response = await self.client.delete("/api/favorites", json={"node": "43136"})
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(self.sections(), [("27339", "general"), ("43136", "546056")])
        response = await self.client.delete("/api/favorites", json={"node": "43136"})
        self.assertEqual(response.status, 400)
        self.user = User("admin", "operator", None)
        response = await self.client.delete("/api/favorites", json={"node": "43136"})
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(self.sections(), [("27339", "general")])

    async def test_rename_and_move_stay_in_their_own_list(self):
        response = await self.client.post("/api/favorites/edit", json={
            "node": "43136", "only": "546055", "label": "Radio 2.0",
        })
        self.assertEqual(response.status, 200, await response.text())
        items = load_file(self.folder, "favorites.ini")
        named = {(item.node, item.section): item.label for item in items}
        self.assertEqual(named[("43136", "546055")], "Radio 2.0")
        self.assertEqual(named[("43136", "546056")], "Other Hub")
        self.user = User("op", "operator", ("546055",))
        response = await self.client.post("/api/favorites/edit", json={
            "node": "43136", "only": "546056", "label": "Nope",
        })
        self.assertEqual(response.status, 403)

    async def test_favorite_command_runs_from_the_file(self):
        (self.folder / "favorites.ini").write_text(SEED + '\n[general]\nlabel[] = "Say time"\ncmd[] = "rpt cmd %node% status 12"\n')
        ran = []

        async def run_command(command, local):
            ran.append((command, local))
            return "OK"

        self.engine.run_command = run_command
        response = await self.client.post("/api/favorites/run", json={
            "label": "Say time", "only": "", "node": "546055",
        })
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(ran, [("rpt cmd 546055 status 12", "546055")])
        self.assertEqual(self.recorded[-1][0], "favorite command")

        response = await self.client.post("/api/favorites/run", json={
            "label": "Not in the file", "only": "", "node": "546055",
        })
        self.assertEqual(response.status, 400)
        self.user = User("view", "viewer", None)
        response = await self.client.post("/api/favorites/run", json={
            "label": "Say time", "only": "", "node": "546055",
        })
        self.assertEqual(response.status, 401)


if __name__ == "__main__":
    unittest.main()
