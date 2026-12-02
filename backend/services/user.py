from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from backend.core.security import get_password_hash
from backend.dao.user import UserDAO
from backend.dbmodels.user import User
from backend.meta import UserRole, JurisdictionZone


class UserService:
    def __init__(self):
        self.user_dao = UserDAO()

    async def create_user(
        self,
        session: AsyncSession,
        mobile: str,
        role: UserRole,
        name: str = "",
        password: Optional[str] = None,
        username: Optional[str] = None,
        jurisdiction_zone: Optional[JurisdictionZone] = None,
    ) -> User:
        hashed_password = get_password_hash(password) if password else None
        user = await self.user_dao.create_user(
            session,
            mobile=mobile,
            name=name,
            role=role,
            password=hashed_password,
            username=username,
            jurisdiction_zone=jurisdiction_zone,
        )
        # We might want to commit here if this is a standalone action, or let the caller (API) commit.
        # Assuming API handles commit via dependency or middleware, but explicit flush was done.
        # Let's simple return user.
        return user

    async def update_user(
        self,
        session: AsyncSession,
        user_id: int,
        name: Optional[str] = None,
        mobile: Optional[str] = None,
        username: Optional[str] = None,
        is_active: Optional[bool] = None,
        jurisdiction_zone: Optional[JurisdictionZone] = None,
    ) -> Optional[User]:
        user = await self.user_dao.get_by_id(session, user_id)
        if not user:
            return None

        should_invalidate_sessions = False

        if name is not None and user.name != name:
            user.name = name

        if mobile is not None and user.mobile != mobile:
            user.mobile = mobile
            should_invalidate_sessions = True

        if username is not None and user.username != username:
            user.username = username
            should_invalidate_sessions = True

        if is_active is not None and user.is_active != is_active:
            user.is_active = is_active
            should_invalidate_sessions = True

        if jurisdiction_zone is not None and user.jurisdiction_zone != jurisdiction_zone:
            user.jurisdiction_zone = jurisdiction_zone
            should_invalidate_sessions = True

        if should_invalidate_sessions:
            user.token_version += 1

        session.add(user)
        return user

    async def delete_user(self, session: AsyncSession, user_id: int) -> bool:
        """Soft delete a user by setting is_active to False and invalidating active sessions."""
        user = await self.user_dao.get_by_id(session, user_id)
        if user:
            user.is_active = False
            user.token_version += 1
            session.add(user)
            return True
        return False

    async def hard_delete_user(self, session: AsyncSession, user_id: int) -> bool:
        """Hard delete a user from the database."""
        user = await self.user_dao.get_by_id(session, user_id)
        if user:
            await session.delete(user)
            return True
        return False

    async def get_user_by_mobile(
        self, session: AsyncSession, mobile: str
    ) -> Optional[User]:
        return await self.user_dao.get_by_mobile(session, mobile)

    async def get_user_by_username(
        self, session: AsyncSession, username: str
    ) -> Optional[User]:
        return await self.user_dao.get_by_username(session, username)

    async def get_user_by_id(
        self, session: AsyncSession, user_id: int
    ) -> Optional[User]:
        return await self.user_dao.get_by_id(session, user_id)

    async def change_password(
        self, session: AsyncSession, user_id: int, new_password: str
    ):
        user = await self.user_dao.get_by_id(session, user_id)
        if user:
            user.password = get_password_hash(new_password)
            user.token_version += 1
            session.add(user)
            await session.commit()
            return True
        return False

    async def create_superadmin_if_not_exists(
        self,
        session: AsyncSession,
        username: str,
        password: str,
        mobile: str = "0000000000",
    ):
        existing = await self.user_dao.get_by_username(session, username)
        if not existing:
            await self.create_user(
                session,
                mobile=mobile,
                name="Super Admin",
                role=UserRole.SUPERADMIN,
                password=password,
                username=username,
            )
            await session.commit()
            print(f"Superadmin created with username: {username}")
        else:
            print("Superadmin already exists")


    async def get_user_deletion_preview(self, session: AsyncSession, mobile: str) -> Optional[dict]:
        from sqlalchemy import select, func, or_
        from backend.dbmodels.application import (
            Application,
            ApprovedApplicationPhase,
            VehicleSchedule,
        )
        from backend.dbmodels.complaint import Complaint

        user = await self.user_dao.get_by_mobile(session, mobile)
        if not user:
            return None

        # Check applications count
        app_stmt = select(func.count(Application.id)).where(Application.user_id == user.id)
        app_res = await session.execute(app_stmt)
        apps_count = app_res.scalar() or 0

        # Check complaints count
        complaint_stmt = select(func.count(Complaint.id)).where(
            or_(Complaint.user_id == user.id, Complaint.applicant_mobile == mobile)
        )
        complaint_res = await session.execute(complaint_stmt)
        complaints_count = complaint_res.scalar() or 0

        # Check tokens / phases
        phase_stmt = (
            select(func.count(ApprovedApplicationPhase.id))
            .join(Application, ApprovedApplicationPhase.application_id == Application.id)
            .where(Application.user_id == user.id)
        )
        phase_res = await session.execute(phase_stmt)
        tokens_count = phase_res.scalar() or 0

        # Check vehicle schedules
        sched_stmt = select(func.count(VehicleSchedule.id)).where(VehicleSchedule.user_id == user.id)
        sched_res = await session.execute(sched_stmt)
        schedules_count = sched_res.scalar() or 0

        return {
            "user_id": user.id,
            "name": user.name,
            "mobile": user.mobile,
            "role": user.role.value if hasattr(user.role, "value") else str(user.role),
            "is_active": user.is_active,
            "created_at": user.created_at.isoformat() if getattr(user, "created_at", None) else None,
            "applications_count": apps_count,
            "complaints_count": complaints_count,
            "tokens_count": tokens_count,
            "schedules_count": schedules_count,
            "has_active_data": (apps_count > 0 or complaints_count > 0 or tokens_count > 0 or schedules_count > 0),
        }

    async def purge_and_delete_user(self, session: AsyncSession, mobile: str) -> bool:
        from sqlalchemy import select, delete, update, or_
        from backend.dbmodels.application import (
            Application,
            ApplicationMaterial,
            ApplicationComment,
            ApplicationDocument,
            ApprovedApplicationPhase,
            ApplicationPhaseMaterial,
            ApplicationApproval,
            VehicleSchedule,
            VehicleEntry,
            VehicleMaterial,
            VehicleEntryDumpingPhoto,
            InspectionReport,
            ApplicationActionLog,
            ApplicationObjection,
            PhaseUtilizationProof,
        )
        from backend.dbmodels.complaint import (
            Complaint,
            ComplaintMedia,
            ComplaintComment,
        )
        from backend.dbmodels.notification import Notification
        from backend.dbmodels.user import ActiveUserOTP

        user = await self.user_dao.get_by_mobile(session, mobile)
        if not user:
            return False

        user_id = user.id

        # 1. Fetch user application ids
        app_stmt = select(Application.id).where(Application.user_id == user_id)
        app_res = await session.execute(app_stmt)
        app_ids = [row[0] for row in app_res.fetchall()]

        # 2. Fetch schedule ids belonging to the user or their applications
        schedule_filter = (
            or_(VehicleSchedule.user_id == user_id, VehicleSchedule.application_id.in_(app_ids))
            if app_ids
            else (VehicleSchedule.user_id == user_id)
        )
        sched_stmt = select(VehicleSchedule.id).where(schedule_filter)
        sched_res = await session.execute(sched_stmt)
        schedule_ids = [row[0] for row in sched_res.fetchall()]

        if app_ids:
            entry_stmt = select(VehicleEntry.id).where(VehicleEntry.application_id.in_(app_ids))
            entry_res = await session.execute(entry_stmt)
            entry_ids = [row[0] for row in entry_res.fetchall()]

            if entry_ids:
                await session.execute(
                    delete(VehicleEntryDumpingPhoto).where(VehicleEntryDumpingPhoto.vehicle_entry_id.in_(entry_ids))
                )
                await session.execute(
                    delete(VehicleMaterial).where(VehicleMaterial.vehicle_entry_id.in_(entry_ids))
                )
                await session.execute(
                    delete(VehicleEntry).where(VehicleEntry.id.in_(entry_ids))
                )

        # Detach any remaining VehicleEntry rows referencing user's schedules before deleting schedules
        if schedule_ids:
            await session.execute(
                update(VehicleEntry)
                .where(VehicleEntry.schedule_id.in_(schedule_ids))
                .values(schedule_id=None)
            )
            await session.execute(
                delete(VehicleSchedule).where(VehicleSchedule.id.in_(schedule_ids))
            )

        # Delete utilization proofs submitted by user or linked to user's applications
        proof_filter = (
            or_(
                PhaseUtilizationProof.submitted_by_id == user_id,
                PhaseUtilizationProof.application_id.in_(app_ids),
            )
            if app_ids
            else (PhaseUtilizationProof.submitted_by_id == user_id)
        )
        await session.execute(delete(PhaseUtilizationProof).where(proof_filter))

        # Delete notifications for user or user's applications
        notif_filter = (
            or_(Notification.user_id == user_id, Notification.application_id.in_(app_ids))
            if app_ids
            else (Notification.user_id == user_id)
        )
        await session.execute(delete(Notification).where(notif_filter))

        if app_ids:
            await session.execute(
                delete(ApplicationPhaseMaterial).where(ApplicationPhaseMaterial.application_id.in_(app_ids))
            )
            await session.execute(
                delete(ApprovedApplicationPhase).where(ApprovedApplicationPhase.application_id.in_(app_ids))
            )
            await session.execute(
                delete(ApplicationApproval).where(ApplicationApproval.application_id.in_(app_ids))
            )
            await session.execute(
                delete(ApplicationDocument).where(ApplicationDocument.application_id.in_(app_ids))
            )
            await session.execute(
                delete(ApplicationComment).where(ApplicationComment.application_id.in_(app_ids))
            )
            await session.execute(
                delete(ApplicationMaterial).where(ApplicationMaterial.application_id.in_(app_ids))
            )
            await session.execute(
                delete(InspectionReport).where(InspectionReport.application_id.in_(app_ids))
            )
            await session.execute(
                delete(ApplicationActionLog).where(ApplicationActionLog.application_id.in_(app_ids))
            )
            await session.execute(
                delete(ApplicationObjection).where(ApplicationObjection.application_id.in_(app_ids))
            )
            await session.execute(
                delete(Application).where(Application.id.in_(app_ids))
            )

        # 3. Fetch and delete user complaints
        complaint_stmt = select(Complaint.id).where(
            or_(Complaint.user_id == user_id, Complaint.applicant_mobile == mobile)
        )
        complaint_res = await session.execute(complaint_stmt)
        complaint_ids = [row[0] for row in complaint_res.fetchall()]

        if complaint_ids:
            await session.execute(
                delete(ComplaintMedia).where(ComplaintMedia.complaint_id.in_(complaint_ids))
            )
            await session.execute(
                delete(ComplaintComment).where(ComplaintComment.complaint_id.in_(complaint_ids))
            )
            await session.execute(
                delete(Complaint).where(Complaint.id.in_(complaint_ids))
            )

        # Detach nullable references on any remaining complaints
        await session.execute(
            update(Complaint).where(Complaint.assigned_to_id == user_id).values(assigned_to_id=None)
        )
        await session.execute(
            update(ComplaintMedia).where(ComplaintMedia.uploaded_by == user_id).values(uploaded_by=None)
        )
        await session.execute(
            update(ComplaintComment).where(ComplaintComment.comment_by == user_id).values(comment_by=None)
        )

        # 4. Delete OTP records in the same transaction
        await session.execute(
            delete(ActiveUserOTP).where(ActiveUserOTP.mobile == mobile)
        )

        # 5. Hard delete user
        await session.delete(user)
        await session.commit()
        return True


async def get_user_service() -> UserService:
    return UserService()