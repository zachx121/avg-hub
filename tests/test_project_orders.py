import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agy_hub import web


class TestProjectItemOrders(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._path = Path(self._tmp.name) / "session-projects.json"
        self._patch = mock.patch.object(web, "_PROJECTS_PATH", self._path)
        self._patch.start()

    def tearDown(self) -> None:
        self._patch.stop()
        self._tmp.cleanup()

    def test_reorder_items_and_move_with_order(self) -> None:
        web._set_session_project("c1", "Alpha")
        web._set_session_project("c2", "Alpha")
        web._set_session_project("c3", "Beta")

        saved = web._manage_project("reorder_items", project="Alpha", item_order=["c2", "c1", "c2"])
        self.assertEqual(saved["item_orders"]["Alpha"], ["c2", "c1"])

        # Move c3 from Beta into Alpha at index 1 with explicit order
        moved = web._set_session_project("c3", "Alpha", order=["c2", "c3", "c1"])
        self.assertEqual(moved["assignments"]["c3"], "Alpha")
        self.assertEqual(moved["item_orders"]["Alpha"], ["c2", "c3", "c1"])

        # Rename Alpha -> Gamma preserves item_orders
        renamed = web._manage_project("rename", name="Alpha", new_name="Gamma")
        self.assertNotIn("Alpha", renamed["item_orders"])
        self.assertEqual(renamed["item_orders"]["Gamma"], ["c2", "c3", "c1"])

        # Migrate session id updates item_orders
        web._migrate_session_project("c3", "c3-new")
        reloaded = web._load_session_projects()
        self.assertEqual(reloaded["assignments"]["c3-new"], "Gamma")
        self.assertEqual(reloaded["item_orders"]["Gamma"], ["c2", "c3-new", "c1"])

        # Delete project cleans up item_orders
        deleted = web._manage_project("delete", name="Gamma")
        self.assertNotIn("Gamma", deleted["item_orders"])


if __name__ == "__main__":
    unittest.main()
