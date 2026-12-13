import datetime
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.api.router import (
    DownloadSyncRequest,
    DownloadSyncResponse,
    get_downloads,
    sync_downloads,
)
from backend.core.downloader import DownloadManager
from backend.database.models import Base, DownloadTask


class DownloadSyncTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)
        self.manager = self.enterContext(patch.object(DownloadManager, "get_instance")).return_value
        self.manager.priority_task_id = None
        self.db.add_all([
            DownloadTask(
                id=task_id, status=status, url="https://example.com",
                created_at=datetime.datetime(2025, 1, day),
                updated_at=datetime.datetime(2025, 1, day),
                details='{"Media":{"total":2}}',
            )
            for day, (task_id, status) in enumerate(
                [("a", "downloading"), ("b", "completed"), ("c", "deleted")], 1
            )
        ])
        self.db.commit()

    def test_sync_skips_unchanged_details_and_tracks_order_and_removals(self):
        initial = sync_downloads(DownloadSyncRequest(), self.db)
        full = get_downloads(limit=250, offset=0, db=self.db)
        self.assertEqual(initial["ids"], [task["id"] for task in full])
        self.assertEqual(initial["ids"], ["a", "b"])
        payload = DownloadSyncResponse.model_validate(initial).model_dump(mode="json")
        request = DownloadSyncRequest(
            versions={task["id"]: task["updated_at"] for task in payload["changed"]}
        )
        with patch("backend.api.router._parse_details") as parse:
            self.assertEqual(sync_downloads(request, self.db)["changed"], [])
            parse.assert_not_called()

        self.db.get(DownloadTask, "a").status = "completed"
        self.db.commit()
        delta = sync_downloads(request, self.db)
        self.assertEqual(delta["ids"], ["b", "a"])
        self.assertEqual([task["id"] for task in delta["changed"]], ["a"])
        self.assertEqual(delta["changed"][0]["details"]["Media"]["total"], 2)
        self.db.delete(self.db.get(DownloadTask, "a"))
        self.db.commit()
        self.assertEqual(sync_downloads(request, self.db), {"ids": ["b"], "changed": []})

    def test_priority_change_without_database_write(self):
        rows = get_downloads(limit=250, offset=0, db=self.db)
        request = DownloadSyncRequest(versions={row["id"]: row["updated_at"] for row in rows})
        self.manager.priority_task_id = "a"
        delta = sync_downloads(request, self.db)
        self.assertEqual([row["id"] for row in delta["changed"] if row["priority"]], ["a"])
        request.priority_id = "a"
        self.assertFalse(sync_downloads(request, self.db)["changed"])
        self.manager.priority_task_id = None
        self.assertFalse(sync_downloads(request, self.db)["changed"][0]["priority"])
