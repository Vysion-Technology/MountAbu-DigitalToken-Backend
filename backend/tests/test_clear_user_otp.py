"""Tests for Superadmin Clear Mobile OTP & Purge Account features."""

import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import datetime, timedelta

from backend.meta import UserRole
from backend.controllers.superadmin import (
    check_user_mobile,
    send_clear_otp,
    verify_and_delete_user,
    SendClearOTPRequest,
    VerifyClearOTPRequest,
)
from backend.schemas.base.auth import UserDetails


class TestSuperadminClearMobile(unittest.IsolatedAsyncioTestCase):
    """Tests for clear mobile inspection, OTP generation, and account purge."""

    async def asyncSetUp(self):
        self.mock_db = AsyncMock()
        self.superadmin_user = UserDetails(
            user_id=1,
            role=UserRole.SUPERADMIN,
            mobile="9999999999",
            name="Super Admin",
        )

    @patch("backend.controllers.superadmin.user_service.get_user_deletion_preview")
    async def test_check_mobile_success(self, mock_preview):
        mock_preview.return_value = {
            "user_id": 10,
            "name": "Accidental Citizen",
            "mobile": "9876543210",
            "role": "CITIZEN",
            "is_active": True,
            "created_at": "2026-01-01T10:00:00",
            "applications_count": 2,
            "complaints_count": 1,
            "tokens_count": 1,
            "schedules_count": 1,
            "has_active_data": True,
        }

        res = await check_user_mobile("9876543210", self.mock_db, self.superadmin_user)
        self.assertEqual(res.mobile, "9876543210")
        self.assertEqual(res.applications_count, 2)
        self.assertTrue(res.has_active_data)

    @patch("backend.controllers.superadmin.user_service.get_user_by_mobile")
    @patch("backend.controllers.superadmin.user_dao.get_otp_record")
    @patch("backend.controllers.superadmin.user_dao.get_valid_otp_record")
    @patch("backend.controllers.superadmin.user_dao.create_otp")
    @patch("backend.controllers.superadmin.sms_service.send_otp")
    async def test_send_clear_otp_success(self, mock_send_sms, mock_create_otp, mock_get_valid_otp, mock_get_otp, mock_get_user):
        mock_user = MagicMock()
        mock_user.id = 10
        mock_user.mobile = "9876543210"
        mock_get_user.return_value = mock_user

        mock_get_otp.return_value = None
        mock_get_valid_otp.return_value = None
        mock_send_sms.return_value = True

        req = SendClearOTPRequest(mobile="9876543210")
        res = await send_clear_otp(req, self.mock_db, self.superadmin_user)
        self.assertIn("OTP sent successfully", res.message)
        mock_create_otp.assert_awaited_once()
        mock_send_sms.assert_awaited_once()

    @patch("backend.controllers.superadmin.user_dao.get_otp_record")
    @patch("backend.controllers.superadmin.user_service.purge_and_delete_user")
    async def test_verify_and_delete_user_success(self, mock_purge, mock_get_otp):
        mock_otp = MagicMock()
        mock_otp.otp = "123456"
        mock_otp.valid_till = datetime.now() + timedelta(minutes=5)
        mock_get_otp.return_value = mock_otp

        mock_purge.return_value = True

        req = VerifyClearOTPRequest(mobile="9876543210", otp="123456")
        res = await verify_and_delete_user(req, self.mock_db, self.superadmin_user)
        self.assertIn("deleted successfully", res.message)
        mock_purge.assert_awaited_once_with(self.mock_db, "9876543210")

    @patch("backend.controllers.superadmin.user_dao.get_otp_record")
    @patch("backend.controllers.superadmin.user_service.purge_and_delete_user")
    async def test_verify_and_delete_user_fk_error_returns_400(self, mock_purge, mock_get_otp):
        from fastapi import HTTPException

        mock_otp = MagicMock()
        mock_otp.otp = "123456"
        mock_otp.valid_till = datetime.now() + timedelta(minutes=5)
        mock_get_otp.return_value = mock_otp
        mock_purge.side_effect = Exception("violates foreign key constraint")

        req = VerifyClearOTPRequest(mobile="9876543210", otp="123456")
        with self.assertRaises(HTTPException) as ctx:
            await verify_and_delete_user(req, self.mock_db, self.superadmin_user)

        self.assertEqual(ctx.exception.status_code, 400)
        self.mock_db.rollback.assert_awaited_once()

    async def test_purge_and_delete_user_deletion_order_and_proofs(self):
        from backend.services.user import UserService

        service = UserService()
        mock_user = MagicMock()
        mock_user.id = 55

        executed_sql = []

        async def fake_execute(stmt):
            executed_sql.append(str(stmt))
            res = MagicMock()
            if len(executed_sql) == 1:  # app_ids
                res.fetchall.return_value = [(101,)]
            elif len(executed_sql) == 2:  # schedule_ids
                res.fetchall.return_value = [(201,)]
            elif len(executed_sql) == 3:  # entry_ids
                res.fetchall.return_value = [(301,)]
            elif len(executed_sql) == 19:  # complaint_ids
                res.fetchall.return_value = []
            else:
                res.fetchall.return_value = []
            return res

        mock_session = AsyncMock()
        mock_session.execute.side_effect = fake_execute

        with patch.object(service.user_dao, "get_by_mobile", AsyncMock(return_value=mock_user)):
            result = await service.purge_and_delete_user(mock_session, "9876543210")

        self.assertTrue(result)
        mock_session.delete.assert_awaited_once_with(mock_user)
        mock_session.commit.assert_awaited_once()

        joined = "\n".join(executed_sql)
        self.assertIn("phase_utilization_proofs", joined)
        self.assertIn("notifications", joined)
        self.assertIn("active_user_otps", joined)

        # Ensure vehicle_entries are cleared/deleted BEFORE vehicle_schedules are deleted
        entry_del_idx = next(i for i, s in enumerate(executed_sql) if s.startswith("DELETE FROM vehicle_entries"))
        sched_del_idx = next(i for i, s in enumerate(executed_sql) if s.startswith("DELETE FROM vehicle_schedules"))
        self.assertLess(entry_del_idx, sched_del_idx)


if __name__ == "__main__":
    unittest.main()
