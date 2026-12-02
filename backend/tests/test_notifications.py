import unittest
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock
from backend.controllers.notification import (
    get_notification_service,
    get_my_notifications,
    mark_all_notifications_read,
)
from backend.dao.notification import NotificationDAO
from backend.dbmodels.notification import Notification
from backend.meta import UserRole
from backend.schemas.base.auth import UserDetails
from backend.services.notification import NotificationService


class TestNotificationDAO(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mock_session = AsyncMock()
        self.dao = NotificationDAO(self.mock_session)

    async def test_create_and_get_notifications(self):
        # Mock creating notification
        notif = await self.dao.create_notification(
            user_id=1,
            title="Objection Response Received",
            message="Citizen responded to objection",
            application_id=10,
        )
        self.mock_session.add.assert_called_once()
        self.mock_session.commit.assert_called_once()

    async def test_mark_all_as_read(self):
        res_mock = MagicMock()
        res_mock.rowcount = 3
        self.mock_session.execute.return_value = res_mock

        count = await self.dao.mark_all_as_read(user_id=1)
        self.assertEqual(count, 3)
        self.mock_session.commit.assert_called_once()


class TestNotificationServiceAndController(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mock_session = AsyncMock()
        self.user = UserDetails(
            user_id=7,
            role=UserRole.NODAL_OFFICER,
            mobile="9999999999",
            name="Nodal Officer",
        )

    def test_get_notification_service_initializes_without_type_error(self):
        service = get_notification_service(self.mock_session)
        self.assertIsInstance(service, NotificationService)
        self.assertIs(service.session, self.mock_session)

    async def test_get_my_notifications_and_mark_all_read(self):
        service = get_notification_service(self.mock_session)
        notif = Notification(
            id=1,
            user_id=7,
            application_id=42,
            title="Objection Response",
            message="Citizen responded",
            is_read=False,
            created_at=datetime.now(),
        )

        unread_res = MagicMock()
        unread_res.scalar.return_value = 1
        total_res = MagicMock()
        total_res.scalar.return_value = 1
        items_res = MagicMock()
        items_res.scalars.return_value.all.return_value = [notif]
        self.mock_session.execute.side_effect = [unread_res, total_res, items_res]

        resp = await get_my_notifications(limit=20, offset=0, user=self.user, service=service)
        self.assertEqual(resp.unread_count, 1)
        self.assertEqual(resp.total, 1)
        self.assertEqual(len(resp.items), 1)
        self.assertEqual(resp.items[0].application_id, 42)

        mark_res = MagicMock()
        mark_res.rowcount = 1
        self.mock_session.execute.side_effect = [mark_res]

        mark_resp = await mark_all_notifications_read(user=self.user, service=service)
        self.assertIn("Marked 1 notifications as read", mark_resp.message)
