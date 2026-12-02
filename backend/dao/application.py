"""Application DAO."""

from fastapi import HTTPException
from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func
from typing import List, Optional
from sqlalchemy import insert, select, update, delete, exists, and_, or_, String
from sqlalchemy.orm import selectinload, joinedload
from datetime import datetime, timedelta

from backend.database import get_db
from backend.services.sms import sms_service
from backend.dbmodels.application import (
    ApplicationComment,
    ApplicationActionLog,
    InspectionReport,
    VehicleSchedule,
    VehicleEntry,
    VehicleMaterial,
    VehicleEntryDumpingPhoto,
)
from backend.dao.base import BaseDAO
from backend.meta import (
    ApplicationStatus,
    CommentType,
    WorkflowAction,
    ObjectionStatus,
    UserRole,
    ApplicationFlags,
    ApplicationType,
    ApplicationPhaseStatus,
    PropertyUsageType,
    VehicleScheduleStatus,
    ScheduleComplianceStatus,
)
from backend.schemas.request.application import ApplicationCreate, PhaseUtilizationProofCreate
from backend.schemas.response.application import ApplicationResponse, PhaseUtilizationProofResponse
from backend.schemas.response.meta import SuccessResponse
from backend.dbmodels.application import (
    Application,
    ApplicationDocument,
    ApplicationApproval,
    ApplicationMaterial,
    ApplicationPhaseMaterial,
    ApprovedApplicationPhase,
    Material,
    ApplicationObjection,
    PhaseUtilizationProof,
)
from backend.dbmodels.notification import Notification
from backend.dbmodels.user import User
from backend.meta import (
    ApplicationDocumentType,
    ApplicationFlags,
    UserRole,
    ApplicationType,
    ApplicationPhaseStatus,
    PropertyUsageType,
    JurisdictionZone,
)
from backend.core.workflow import validate_transition, RENOVATION_DEPT_ROLES


# ── Eager-loading options reused across queries ──────────────────────────
_APPLICATION_LOAD_OPTIONS = [
    joinedload(Application.ward_rel),
    joinedload(Application.department_rel),
    selectinload(Application.documents),
    selectinload(Application.materials).selectinload(ApplicationMaterial.material),
    selectinload(Application.comments).selectinload(ApplicationComment.commenter),
    selectinload(Application.phases).selectinload(ApprovedApplicationPhase.utilization_proof),
    selectinload(Application.phase_materials).selectinload(ApplicationPhaseMaterial.material),
    selectinload(Application.inspections).selectinload(InspectionReport.inspector),
    selectinload(Application.vehicle_entries).selectinload(VehicleEntry.materials).selectinload(VehicleMaterial.material),
    selectinload(Application.action_logs).selectinload(ApplicationActionLog.performer),
    selectinload(Application.objections).selectinload(ApplicationObjection.objected_by_user),
    selectinload(Application.objections).selectinload(ApplicationObjection.resolved_by_user),
    selectinload(Application.utilization_proofs).selectinload(PhaseUtilizationProof.submitted_by),
]


def _get_app_last_updated_at(app: Application) -> datetime:
    if hasattr(app, "action_logs") and app.action_logs:
        log_ts = [log.performed_at for log in app.action_logs if log.performed_at]
        if log_ts:
            return max(log_ts)
    return app.created_at


class ApplicationDAO(BaseDAO):
    """Application DAO."""

    @staticmethod
    def is_pending_token_generation(application: Application) -> bool:
        """
        Check if an application requires token generation by Nodal Officer:
        1. Status is APPROVED or TOKEN_GENERATED with phase materials defined.
        2. If no tokens/phases generated yet, Phase 1 is pending generation.
        3. If previous phases exist and the latest phase is COMPLETED or TERMINATED,
           it is only pending next phase token generation if there are subsequent phases remaining
           (i.e. latest phase < total_phases).
        """
        st = application.status
        if st not in (ApplicationStatus.APPROVED, ApplicationStatus.TOKEN_GENERATED):
            return False

        tp = application.type
        is_emergency = getattr(application, "is_emergency_repair", False) is True
        is_gov = getattr(application, "property_usage", None) == PropertyUsageType.GOVERNMENT
        is_eligible_to_skip_jen = is_gov or (tp == ApplicationType.RENOVATION and is_emergency)

        has_inspection = len(application.inspections or []) > 0
        has_phase_materials = bool(application.phase_materials and len(application.phase_materials) > 0)

        # Must have phase materials (and inspection unless eligible to skip JEN)
        if not has_phase_materials:
            return False
        if not is_eligible_to_skip_jen and not has_inspection:
            return False

        phases = sorted(application.phases, key=lambda p: p.phase) if application.phases else []
        if not phases:
            return True

        # Total phases determination
        max_mat_phase = max((pm.phase for pm in application.phase_materials if getattr(pm, "phase", None) is not None), default=1)
        total_phases = max(getattr(application, "num_stages", 1) or 1, max_mat_phase)

        last_phase = phases[-1]
        # Only pending next phase if last_phase.phase < total_phases
        if last_phase.phase < total_phases and last_phase.status in (
            ApplicationPhaseStatus.COMPLETED,
            ApplicationPhaseStatus.TERMINATED,
        ):
            return True

        return False

    # ── Flag computation ──────────────────────────────────────────────────
    def get_required_flags(self, application: Application, user_role: Optional[UserRole] = None) -> list[ApplicationFlags]:
        """Compute which dashboard-flags an application should appear under."""
        flags: list[ApplicationFlags] = []
        st = application.status
        tp = application.type

        is_emergency = getattr(application, "is_emergency_repair", False) is True
        is_gov = getattr(application, "property_usage", None) == PropertyUsageType.GOVERNMENT
        is_eligible_to_skip_jen = is_gov or (tp == ApplicationType.RENOVATION and is_emergency)

        # ── OBJECTED (both flows) ─────────────────────────────────────
        if st == ApplicationStatus.OBJECTED:
            if not application.objection_to_role or application.objection_to_role == UserRole.CITIZEN:
                flags.append(ApplicationFlags.OBJECTED_CITIZEN_ACTION)

        # ── NEW flow ──────────────────────────────────────────────────
        if tp == ApplicationType.NEW:
            if st == ApplicationStatus.SUBMITTED:
                flags.append(
                    ApplicationFlags.NEW_APPLICATION_REQUIRES_NODAL_OFFICER_ACTION
                )

            elif st == ApplicationStatus.APPROVED:
                has_inspection = len(application.inspections) > 0
                if not has_inspection and not is_gov:
                    flags.append(
                        ApplicationFlags.NEW_APPLICATION_REQUIRES_JEN_INSPECTION
                    )
                elif not application.phase_materials:
                    flags.append(
                        ApplicationFlags.NEW_APPLICATION_REQUIRES_JEN_MATERIAL_ENTRY
                    )
                else:
                    flags.append(
                        ApplicationFlags.NEW_APPLICATION_REQUIRES_NODAL_OFFICER_TOKEN_GENERATION
                    )

            elif st == ApplicationStatus.TOKEN_GENERATED:
                self._add_phase_flags(application, flags)

        # ── RENOVATION flow ───────────────────────────────────────────
        elif tp == ApplicationType.RENOVATION:
            if st == ApplicationStatus.SUBMITTED:
                flags.append(ApplicationFlags.RENOVATION_REQUIRES_COMMISSIONER_FORWARD)
                if is_emergency or is_gov:
                    flags.append(ApplicationFlags.RENOVATION_REQUIRES_NODAL_OFFICER_ACTION)

            elif st == ApplicationStatus.FORWARDED:
                # Check which depts have commented with DEPT_REVIEW type
                dept_review_roles = {
                    c.commenter.role
                    for c in application.comments
                    if c.comment_type == CommentType.DEPT_REVIEW
                }
                # Inspection report satisfies the JEN review requirement
                if len(application.inspections) > 0:
                    dept_review_roles.add(UserRole.JEN)

                missing_depts = RENOVATION_DEPT_ROLES - dept_review_roles
                
                # Check for inspection requirement in FORWARDED state
                has_inspection = len(application.inspections) > 0
                if not has_inspection:
                    flags.append(
                        ApplicationFlags.RENOVATION_REQUIRES_JEN_FIELD_INSPECTION
                    )
                elif not application.phase_materials:
                    flags.append(
                        ApplicationFlags.RENOVATION_REQUIRES_JEN_MATERIAL_ENTRY
                    )

                if missing_depts:
                    flags.append(ApplicationFlags.RENOVATION_REQUIRES_DEPT_COMMENT)
                    # Check overdue (> 7 days since forward)
                    forward_actions = [
                        a
                        for a in application.action_logs
                        if a.action == WorkflowAction.FORWARD
                    ]
                    if forward_actions:
                        latest = max(forward_actions, key=lambda a: a.performed_at)
                        if datetime.now() - latest.performed_at > timedelta(days=7):
                            flags.append(ApplicationFlags.RENOVATION_OVERDUE_COMMENTS)
                            for dept in missing_depts:
                                suffix = dept.value.split("_")[-1]
                                flag_name = f"RENOVATION_OVERDUE_COMMENTS_{suffix}"
                                if hasattr(ApplicationFlags, flag_name):
                                    flags.append(ApplicationFlags(flag_name))
                else:
                    # All depts commented (and JEN inspected/commented) → Commissioner can act
                    flags.append(
                        ApplicationFlags.RENOVATION_REQUIRES_COMMISSIONER_ACTION
                    )

            elif st == ApplicationStatus.APPROVED:
                has_inspection = len(application.inspections) > 0
                if not has_inspection and not is_eligible_to_skip_jen:
                    flags.append(
                        ApplicationFlags.RENOVATION_REQUIRES_JEN_FIELD_INSPECTION
                    )
                elif not application.phase_materials:
                    flags.append(
                        ApplicationFlags.RENOVATION_REQUIRES_JEN_MATERIAL_ENTRY
                    )
                else:
                    flags.append(
                        ApplicationFlags.RENOVATION_REQUIRES_NODAL_OFFICER_TOKEN_GENERATION
                    )

            elif st == ApplicationStatus.TOKEN_GENERATED:
                self._add_phase_flags(application, flags)

        # ── ALL_DEPT flag ──────────────────────────────────────────────
        # NEW application is visible forever under ALL_DEPT if it has ever been APPROVED or TOKEN_GENERATED.
        # RENOVATION application is visible forever under ALL_DEPT if it has ever been FORWARDED, APPROVED, or TOKEN_GENERATED.
        is_new_approved = (
            st in (ApplicationStatus.APPROVED, ApplicationStatus.TOKEN_GENERATED) or
            any(log.to_status in (ApplicationStatus.APPROVED, ApplicationStatus.TOKEN_GENERATED) for log in getattr(application, "action_logs", []))
        )
        is_renovation_forwarded = (
            st in (ApplicationStatus.FORWARDED, ApplicationStatus.APPROVED, ApplicationStatus.TOKEN_GENERATED) or
            any(log.to_status in (ApplicationStatus.FORWARDED, ApplicationStatus.APPROVED, ApplicationStatus.TOKEN_GENERATED) for log in getattr(application, "action_logs", []))
        )

        if st not in (ApplicationStatus.PENDING, ApplicationStatus.WITHDRAWN):
            if (tp == ApplicationType.NEW and is_new_approved) or \
               (tp == ApplicationType.RENOVATION and is_renovation_forwarded):
                flags.append(ApplicationFlags.ALL_DEPT)

        # ── PENDING_WITH_ME flag ─────────────────────────────────────────
        if user_role:
            is_pending_with_me = False
            if st == ApplicationStatus.OBJECTED:
                if application.objection_to_role == user_role:
                    is_pending_with_me = True
                elif not application.objection_to_role and user_role == UserRole.CITIZEN:
                    is_pending_with_me = True
            else:
                if user_role == UserRole.NODAL_OFFICER:
                    # 1. NEW in SUBMITTED (needing approval)
                    # 2. RENOVATION in SUBMITTED (if emergency repair or government, needing approval)
                    # 3. NEW/RENOVATION in APPROVED (has inspection + phase materials, or eligible to skip JEN, needs token generation)
                    # 4. Next phase token generation (previous phase COMPLETED/TERMINATED, next phase not generated)
                    if tp == ApplicationType.NEW and st == ApplicationStatus.SUBMITTED:
                        is_pending_with_me = True
                    elif tp == ApplicationType.RENOVATION and st == ApplicationStatus.SUBMITTED and (is_emergency or is_gov):
                        is_pending_with_me = True
                    elif st in (ApplicationStatus.APPROVED, ApplicationStatus.TOKEN_GENERATED):
                        if self.is_pending_token_generation(application):
                            is_pending_with_me = True
                
                elif user_role == UserRole.COMMISSIONER:
                    # 1. RENOVATION in SUBMITTED (needing forwarding)
                    # 2. RENOVATION in FORWARDED where all depts commented and JEN inspected (needing approval)
                    if tp == ApplicationType.RENOVATION:
                        if st == ApplicationStatus.SUBMITTED:
                            is_pending_with_me = True
                        elif st == ApplicationStatus.FORWARDED:
                            dept_review_roles = {
                                c.commenter.role
                                for c in application.comments
                                if c.comment_type == CommentType.DEPT_REVIEW
                            }
                            if len(application.inspections) > 0:
                                dept_review_roles.add(UserRole.JEN)
                            
                            missing_depts = RENOVATION_DEPT_ROLES - dept_review_roles
                            if not missing_depts:
                                is_pending_with_me = True
                
                elif user_role == UserRole.JEN:
                    # 1. NEW in APPROVED and (no inspection or no phase materials)
                    # 2. RENOVATION in FORWARDED and (no inspection or no phase materials)
                    if tp == ApplicationType.NEW and st == ApplicationStatus.APPROVED:
                        if not is_eligible_to_skip_jen and (len(application.inspections) == 0 or not application.phase_materials):
                            is_pending_with_me = True
                    elif tp == ApplicationType.RENOVATION and st == ApplicationStatus.FORWARDED:
                        if not is_eligible_to_skip_jen and (len(application.inspections) == 0 or not application.phase_materials):
                            is_pending_with_me = True
                
                elif user_role in (UserRole.DEPT_ATP, UserRole.DEPT_LAND, UserRole.DEPT_LEGAL):
                    # RENOVATION in FORWARDED and has NOT commented yet with DEPT_REVIEW
                    if tp == ApplicationType.RENOVATION and st == ApplicationStatus.FORWARDED:
                        has_commented = any(
                            c.commenter.role == user_role and c.comment_type == CommentType.DEPT_REVIEW
                            for c in application.comments
                        )
                        if not has_commented:
                            is_pending_with_me = True

            if is_pending_with_me:
                flags.append(ApplicationFlags.PENDING_WITH_ME)

        return flags

    @staticmethod
    def _add_phase_flags(application: Application, flags: list[ApplicationFlags]):
        """Append phase-level and naka flags for TOKEN_GENERATED applications."""
        active_phases = [
            p for p in application.phases if p.status == ApplicationPhaseStatus.ACTIVE
        ]
        if active_phases:
            flags.append(ApplicationFlags.PHASE_READY_FOR_NAKA)
            flags.append(ApplicationFlags.NAKA_INCHARGE_ACTION)

    async def update_application(
        self, application_id: int, application: ApplicationCreate
    ) -> Optional[ApplicationResponse]:
        """Update application."""
        # For simplicity, only allow updating the basic fields, not materials or documents here
        application_data = application.model_dump(exclude={"material_requirements"})
        await self.session.execute(
            update(Application)
            .where(Application.id == application_id)
            .values(**application_data)
        )
        await self.session.commit()

        return await self.get_application(application_id)
    async def _validate_materials_active(self, material_ids: list[int]):
        """Validate that all material IDs exist and are active."""
        if not material_ids:
            return

        stmt = select(Material.id, Material.name, Material.status).where(
            Material.id.in_(material_ids)
        )
        result = await self.session.execute(stmt)
        rows = result.all()

        existing_ids = {r[0] for r in rows}
        invalid_ids = [mid for mid in material_ids if mid not in existing_ids]
        if invalid_ids:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid material IDs: {invalid_ids}. These materials do not exist.",
            )

        inactive_materials = [r[1] for r in rows if not r[2]]
        if inactive_materials:
            raise HTTPException(
                status_code=400,
                detail=f"The following materials are deactivated and cannot be used for new entries: {', '.join(inactive_materials)}",
            )

    async def create_application(
        self, application: ApplicationCreate, user_id: int, mobile: str
    ) -> ApplicationResponse:
        """Create application."""
        # Extract material requirements before creating application
        material_requirements = application.material_requirements or []
        application_data = application.model_dump(exclude={"material_requirements"})
        application_data["user_id"] = user_id
        application_data["mobile"] = mobile

        # Validate that all material IDs exist and are active
        if material_requirements:
            material_ids = [
                m.material_id for m in material_requirements if m.material_id is not None
            ]
            await self._validate_materials_active(material_ids)

        # Create the application
        result = await self.session.execute(
            insert(Application).values(**application_data).returning(Application.id)
        )
        new_application_id = result.scalar_one()

        # Insert material requirements into ApplicationMaterial table
        if material_requirements:
            for material in material_requirements:
                await self.session.execute(
                    insert(ApplicationMaterial).values(
                        application_id=new_application_id,
                        material_id=material.material_id,
                        custom_name=material.custom_name,
                        custom_unit=material.custom_unit,
                        quantity=material.material_qty,
                    )
                )

        await self.session.commit()

        # Re-fetch the application with all relationships loaded
        stmt = (
            select(Application)
            .where(Application.id == new_application_id)
            .options(*_APPLICATION_LOAD_OPTIONS)
        )
        result = await self.session.execute(stmt)
        new_application = result.scalar_one()

        return ApplicationResponse.model_validate(new_application)

    async def get_application(
        self, application_id: int
    ) -> Optional[ApplicationResponse]:
        """Get application."""
        stmt = (
            select(Application)
            .where(Application.id == application_id)
            .options(*_APPLICATION_LOAD_OPTIONS)
        )
        result = await self.session.execute(stmt)
        application = result.scalar_one_or_none()

        if not application:
            return None  # Handle outside

        response = ApplicationResponse.model_validate(application)

        # Attach token details if phases exist
        if application.phases:
            from backend.schemas.response.application import TokenResponse

            token_dicts = await self._build_token_list_dicts(application.phases)
            response.tokens = [TokenResponse.model_validate(t) for t in token_dicts]

        return response

    async def get_applications(
        self,
        flag: Optional[ApplicationFlags] = None,
        offset: int = 0,
        limit: int = 10,
        user_id: Optional[int] = None,
        search: Optional[str] = None,
        ward_id: Optional[int] = None,
        ward_ids: Optional[list[int]] = None,
        property_usage: Optional[PropertyUsageType] = None,
        jurisdiction_zone: Optional[JurisdictionZone] = None,
        user_role: Optional[UserRole] = None,
        primary_tab: Optional[str] = None,  # "PENDING", "COMPLETED", "SUBMISSION_DAYS"
        authority_role: Optional[UserRole] = None,
        action_name: Optional[str] = None,
        pending_days: Optional[int] = None,
        submitted_days: Optional[int] = None,
        app_type: Optional[ApplicationType] = None,
        app_status: Optional[ApplicationStatus] = None,
    ) -> tuple[list[ApplicationResponse], int]:
        """Get applications with primary workflow filters, secondary filters, pagination, and total count."""
        query = select(Application).options(*_APPLICATION_LOAD_OPTIONS).order_by(Application.created_at.desc())
        
        # ── Global & Secondary filters ───────────────────────────────────
        if user_id:
            query = query.where(Application.user_id == user_id)
        if ward_ids and len(ward_ids) > 0:
            query = query.where(Application.ward_id.in_(ward_ids))
        elif ward_id:
            query = query.where(Application.ward_id == ward_id)
        if property_usage:
            query = query.where(Application.property_usage == property_usage)
        if jurisdiction_zone:
            query = query.where(Application.jurisdiction_zone == jurisdiction_zone)
        if app_type:
            query = query.where(Application.type == app_type)
        if app_status:
            query = query.where(Application.status == app_status)
            
        if user_role and user_role != UserRole.CITIZEN:
            query = query.where(
                and_(
                    Application.status != ApplicationStatus.PENDING,
                    Application.status != ApplicationStatus.WITHDRAWN,
                )
            )
            
        # ── Search logic ──────────────────────────────────────────────────
        if search:
            search_filters = []
            search_filters.append(Application.applicant_name.ilike(f"%{search}%"))
            search_filters.append(Application.mobile.ilike(f"%{search}%"))
            if search.isdigit():
                search_filters.append(Application.id == int(search))
            elif search.upper().startswith("APP-"):
                try:
                    parts = search.split("-")
                    app_id = int(parts[-1])
                    search_filters.append(Application.id == app_id)
                except (ValueError, IndexError):
                    pass
            query = query.where(or_(*search_filters))

        # ── Primary Tab C: SUBMISSION_DAYS ────────────────────────────────
        if primary_tab == "SUBMISSION_DAYS" and submitted_days is not None:
            cutoff = datetime.now() - timedelta(days=submitted_days)
            query = query.where(
                and_(
                    Application.created_at <= cutoff,
                    Application.status != ApplicationStatus.TOKEN_GENERATED,
                    Application.status != ApplicationStatus.WITHDRAWN,
                    Application.status != ApplicationStatus.REJECTED,
                )
            )

        # Execute base query to get all candidate applications
        all_applications = list((await self.session.scalars(query)).unique().all())

        # ── Primary Tab Filtering ─────────────────────────────────────────
        matched_apps = []
        now = datetime.now()

        for app in all_applications:
            # Legacy flag filter if present
            if flag and flag != ApplicationFlags.ALL and flag not in self.get_required_flags(app, user_role):
                continue

            # Primary Tab A: PENDING with Authority
            if primary_tab == "PENDING" and authority_role:
                is_pending_for_role = False
                pending_start_ts: Optional[datetime] = None

                # Rule 6.2/Workflow check for role
                if authority_role in (UserRole.NODAL_OFFICER, UserRole.SUPERADMIN):
                    is_pending_approval = (app.type == ApplicationType.NEW and app.status == ApplicationStatus.SUBMITTED)
                    
                    # Token generation is needed if:
                    # 1) Approved, JEN has entered inspection + phase materials, and phase 1 not generated yet
                    # 2) Token generated, previous phase is COMPLETED or TERMINATED, and next phase remaining (last_phase < total_phases)
                    is_pending_token_gen = self.is_pending_token_generation(app)

                    is_pending_objection = False
                    if app.status == ApplicationStatus.OBJECTED:
                        pending_objs = [o for o in app.objections if o.status == ObjectionStatus.PENDING and o.objected_to_role in (UserRole.CITIZEN, UserRole.JEN)]
                        if pending_objs:
                            is_pending_objection = True

                    if action_name == "PENDING_APPROVAL":
                        if is_pending_approval:
                            is_pending_for_role = True
                            pending_start_ts = app.created_at
                    elif action_name == "PENDING_TOKEN_GENERATION":
                        if is_pending_token_gen:
                            is_pending_for_role = True
                            phases = sorted(app.phases, key=lambda p: p.phase) if app.phases else []
                            if phases and phases[-1].completed_at:
                                pending_start_ts = phases[-1].completed_at
                            else:
                                insp_ts = [i.inspected_at for i in app.inspections if i.inspected_at]
                                pending_start_ts = max(insp_ts) if insp_ts else _get_app_last_updated_at(app)
                    elif action_name == "PENDING_OBJECTION_CLEAR":
                        if is_pending_objection:
                            is_pending_for_role = True
                            pending_start_ts = min([o.created_at for o in pending_objs if o.created_at])
                    else:
                        if is_pending_approval:
                            is_pending_for_role = True
                            pending_start_ts = app.created_at
                        elif is_pending_token_gen:
                            is_pending_for_role = True
                            phases = sorted(app.phases, key=lambda p: p.phase) if app.phases else []
                            if phases and phases[-1].completed_at:
                                pending_start_ts = phases[-1].completed_at
                            else:
                                insp_ts = [i.inspected_at for i in app.inspections if i.inspected_at]
                                pending_start_ts = max(insp_ts) if insp_ts else _get_app_last_updated_at(app)
                        elif is_pending_objection:
                            is_pending_for_role = True
                            pending_start_ts = min([o.created_at for o in pending_objs if o.created_at])

                elif authority_role == UserRole.COMMISSIONER:
                    comm_objs = [o for o in app.objections if o.status == ObjectionStatus.PENDING and o.objected_to_role == UserRole.COMMISSIONER]
                    is_pending_comm_obj = bool(comm_objs)

                    if action_name == "PENDING_OBJECTION_CLEAR":
                        if app.status == ApplicationStatus.OBJECTED and is_pending_comm_obj:
                            is_pending_for_role = True
                            pending_start_ts = min([o.created_at for o in comm_objs if o.created_at])
                    else:
                        if app.status == ApplicationStatus.OBJECTED:
                            # If there is a pending objection specifically sent to the Commissioner
                            if comm_objs:
                                is_pending_for_role = True
                                pending_start_ts = min([o.created_at for o in comm_objs if o.created_at])
                            elif app.type == ApplicationType.RENOVATION:
                                is_pending_for_role = True
                                pending_start_ts = _get_app_last_updated_at(app)
                        elif app.type == ApplicationType.RENOVATION:
                            if app.status == ApplicationStatus.SUBMITTED:
                                is_pending_for_role = True
                                pending_start_ts = app.created_at
                            elif app.status == ApplicationStatus.FORWARDED:
                                is_pending_for_role = True
                                pending_start_ts = _get_app_last_updated_at(app)

                elif authority_role == UserRole.JEN:
                    if app.status in (ApplicationStatus.SUBMITTED, ApplicationStatus.FORWARDED, ApplicationStatus.APPROVED) and (not app.inspections or not app.phase_materials):
                        is_pending_for_role = True
                        pending_start_ts = _get_app_last_updated_at(app)
                    elif app.status == ApplicationStatus.OBJECTED:
                        pending_objs = [o for o in app.objections if o.status == ObjectionStatus.PENDING and o.objected_to_role == UserRole.JEN]
                        if pending_objs:
                            is_pending_for_role = True
                            pending_start_ts = min([o.created_at for o in pending_objs if o.created_at])

                elif authority_role in (UserRole.DEPT_LAND, UserRole.DEPT_LEGAL, UserRole.DEPT_ATP):
                    if app.type == ApplicationType.RENOVATION and app.status == ApplicationStatus.FORWARDED:
                        commented_roles = {c.commenter.role for c in app.comments if c.commenter and c.commenter.role}
                        if authority_role not in commented_roles:
                            is_pending_for_role = True
                            pending_start_ts = _get_app_last_updated_at(app)
                    elif app.status == ApplicationStatus.OBJECTED:
                        pending_objs = [o for o in app.objections if o.status == ObjectionStatus.PENDING and o.objected_to_role == authority_role]
                        if pending_objs:
                            is_pending_for_role = True
                            pending_start_ts = min([o.created_at for o in pending_objs if o.created_at])

                if not is_pending_for_role:
                    continue

                # Filter by pending_days if provided
                if pending_days is not None and pending_days > 0 and pending_start_ts:
                    days_elapsed = (now - pending_start_ts).days
                    if days_elapsed < pending_days:
                        continue

            # Primary Tab B: COMPLETED by Authority
            elif primary_tab == "COMPLETED" and authority_role:
                is_completed_by_role = False
                if authority_role in (UserRole.NODAL_OFFICER, UserRole.COMMISSIONER):
                    # Check action logs / approvals
                    if hasattr(app, "action_logs") and app.action_logs:
                        if any(log.performer and log.performer.role == authority_role for log in app.action_logs if hasattr(log, "performer")):
                            is_completed_by_role = True
                elif authority_role == UserRole.JEN:
                    if app.inspections and len(app.inspections) > 0 and app.phase_materials and len(app.phase_materials) > 0:
                        is_completed_by_role = True
                elif authority_role in (UserRole.DEPT_LAND, UserRole.DEPT_LEGAL, UserRole.DEPT_ATP):
                    if app.comments:
                        if any(c.commenter and c.commenter.role == authority_role for c in app.comments if hasattr(c, "commenter")):
                            is_completed_by_role = True

                if not is_completed_by_role:
                    continue

            # Primary Tab D: OVERDUE (>21 Days) with Department (Land, Legal, ATP, JEN)
            elif primary_tab == "OVERDUE":
                from backend.core.overdue import compute_overdue_info, DEPT_DISPLAY_NAMES
                is_overdue, overdue_depts, _ = compute_overdue_info(app, now)
                if not is_overdue:
                    continue
                if authority_role:
                    try:
                        role_enum = authority_role if isinstance(authority_role, UserRole) else UserRole(authority_role)
                        target_name = DEPT_DISPLAY_NAMES.get(role_enum)
                        if target_name and target_name not in overdue_depts:
                            continue
                    except (ValueError, KeyError):
                        pass

            matched_apps.append(app)

        total_count = len(matched_apps)
        paginated_apps = matched_apps[offset : offset + limit]

        responses = [ApplicationResponse.model_validate(app) for app in paginated_apps]

        # Attach tokens for applications that have phases
        apps_with_phases = [app for app in paginated_apps if app.phases]
        if apps_with_phases:
            from backend.schemas.response.application import TokenResponse
            from backend.core.transport_code import encode_transport_code as _enc

            all_phases = [p for app in apps_with_phases for p in app.phases]
            token_dicts = await self._build_token_list_dicts(all_phases)
            tc_to_app: dict[str, int] = {}
            for app in apps_with_phases:
                for p in app.phases:
                    tc_to_app[_enc(p.application_id, p.phase)] = p.application_id
            tokens_by_app: dict[int, list] = {}
            for td in token_dicts:
                app_id = tc_to_app.get(td["transport_code"])
                if app_id:
                    tokens_by_app.setdefault(app_id, []).append(td)
            for resp in responses:
                if resp.id in tokens_by_app:
                    resp.tokens = [
                        TokenResponse.model_validate(t) for t in tokens_by_app[resp.id]
                    ]

        return responses, total_count

    async def get_batch_authority_pending_stats(
        self,
        target_roles: list[UserRole],
        ward_id: Optional[int] = None,
        application_type: Optional[ApplicationType] = None,
        jurisdiction_zone: Optional[JurisdictionZone] = None,
    ) -> list[dict]:
        """Compute pending, objected, and over 15 days application counts for multiple authority roles in a single pass."""
        query = select(Application).options(*_APPLICATION_LOAD_OPTIONS).where(
            and_(
                Application.status != ApplicationStatus.PENDING,
                Application.status != ApplicationStatus.WITHDRAWN,
                Application.status != ApplicationStatus.REJECTED,
            )
        )
        if ward_id:
            query = query.where(Application.ward_id == ward_id)
        if application_type:
            query = query.where(Application.type == application_type)
        if jurisdiction_zone:
            query = query.where(Application.jurisdiction_zone == jurisdiction_zone)

        all_applications = list((await self.session.scalars(query)).unique().all())
        now = datetime.now()

        role_stats: dict[UserRole, dict[str, int]] = {
            r: {"pending": 0, "objected": 0, "over15days": 0} for r in target_roles
        }

        for app in all_applications:
            is_obj = (app.status == ApplicationStatus.OBJECTED)
            for authority_role in target_roles:
                is_pending_for_role = False
                pending_start_ts: Optional[datetime] = None

                if authority_role in (UserRole.NODAL_OFFICER, UserRole.SUPERADMIN):
                    is_pending_approval = (app.type == ApplicationType.NEW and app.status == ApplicationStatus.SUBMITTED)
                    is_pending_token_gen = self.is_pending_token_generation(app)

                    if is_pending_approval:
                        is_pending_for_role = True
                        pending_start_ts = app.created_at
                    elif is_pending_token_gen:
                        is_pending_for_role = True
                        phases = sorted(app.phases, key=lambda p: p.phase) if app.phases else []
                        if phases and phases[-1].completed_at:
                            pending_start_ts = phases[-1].completed_at
                        else:
                            insp_ts = [i.inspected_at for i in app.inspections if i.inspected_at]
                            pending_start_ts = max(insp_ts) if insp_ts else _get_app_last_updated_at(app)
                    elif is_obj:
                        pending_objs = [o for o in app.objections if o.status == ObjectionStatus.PENDING and o.objected_to_role in (UserRole.CITIZEN, UserRole.JEN)]
                        if pending_objs:
                            is_pending_for_role = True
                            pending_start_ts = min([o.created_at for o in pending_objs if o.created_at])

                elif authority_role == UserRole.COMMISSIONER:
                    if is_obj:
                        comm_objs = [o for o in app.objections if o.status == ObjectionStatus.PENDING and o.objected_to_role == UserRole.COMMISSIONER]
                        if comm_objs:
                            is_pending_for_role = True
                            pending_start_ts = min([o.created_at for o in comm_objs if o.created_at])
                        elif app.type == ApplicationType.RENOVATION:
                            is_pending_for_role = True
                            pending_start_ts = _get_app_last_updated_at(app)
                    elif app.type == ApplicationType.RENOVATION:
                        if app.status == ApplicationStatus.SUBMITTED:
                            is_pending_for_role = True
                            pending_start_ts = app.created_at
                        elif app.status == ApplicationStatus.FORWARDED:
                            is_pending_for_role = True
                            pending_start_ts = _get_app_last_updated_at(app)

                elif authority_role == UserRole.JEN:
                    if app.status in (ApplicationStatus.SUBMITTED, ApplicationStatus.FORWARDED, ApplicationStatus.APPROVED) and (not app.inspections or not app.phase_materials):
                        is_pending_for_role = True
                        pending_start_ts = _get_app_last_updated_at(app)
                    elif is_obj:
                        pending_objs = [o for o in app.objections if o.status == ObjectionStatus.PENDING and o.objected_to_role == UserRole.JEN]
                        if pending_objs:
                            is_pending_for_role = True
                            pending_start_ts = min([o.created_at for o in pending_objs if o.created_at])

                elif authority_role in (UserRole.DEPT_LAND, UserRole.DEPT_LEGAL, UserRole.DEPT_ATP):
                    if app.type == ApplicationType.RENOVATION and app.status == ApplicationStatus.FORWARDED:
                        commented_roles = {c.commenter.role for c in app.comments if c.commenter and c.commenter.role}
                        if authority_role not in commented_roles:
                            is_pending_for_role = True
                            pending_start_ts = _get_app_last_updated_at(app)
                    elif is_obj:
                        pending_objs = [o for o in app.objections if o.status == ObjectionStatus.PENDING and o.objected_to_role == authority_role]
                        if pending_objs:
                            is_pending_for_role = True
                            pending_start_ts = min([o.created_at for o in pending_objs if o.created_at])

                if is_pending_for_role:
                    if is_obj:
                        role_stats[authority_role]["objected"] += 1
                    else:
                        role_stats[authority_role]["pending"] += 1

                    if pending_start_ts:
                        days_elapsed = (now - pending_start_ts).days
                        if days_elapsed > 15:
                            role_stats[authority_role]["over15days"] += 1

        authority_role_display = {
            UserRole.NODAL_OFFICER: "Nodal Officer",
            UserRole.COMMISSIONER: "Commissioner",
            UserRole.JEN: "Junior Engineer (JEN)",
            UserRole.DEPT_LAND: "Land Department",
            UserRole.DEPT_LEGAL: "Legal Department",
            UserRole.DEPT_ATP: "Town Planning (ATP)",
        }

        results = []
        for role in target_roles:
            st = role_stats[role]
            results.append({
                "role": role.value,
                "name": authority_role_display.get(role, role.value),
                "pending_count": st["pending"],
                "objected_count": st["objected"],
                "over_15_days_count": st["over15days"],
                "total_count": st["pending"] + st["objected"],
            })
        return results

    async def get_authority_pending_stats(
        self, authority_role: UserRole
    ) -> dict[str, int]:
        """Compute pending, objected, and over 15 days application counts for a role."""
        results = await self.get_batch_authority_pending_stats([authority_role])
        if results:
            return {
                "pending": results[0]["pending_count"],
                "objected": results[0]["objected_count"],
                "over15days": results[0]["over_15_days_count"],
            }
        return {"pending": 0, "objected": 0, "over15days": 0}

    async def approve_application(self, application_id: int) -> SuccessResponse:
        """Approve an Application (legacy simple path, use perform_workflow_action instead)."""
        application = await self.session.get(Application, application_id)
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")
        application.status = ApplicationStatus.APPROVED
        await self.session.commit()
        return SuccessResponse(message="Application approved successfully")

    async def delete_application(self, application_id: int) -> SuccessResponse:
        """Delete an Application."""
        application = await self.session.get(Application, application_id)
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")
        await self.session.delete(application)
        await self.session.commit()
        return SuccessResponse(message=None)

    async def get_organization_suggestions(self, property_usage: PropertyUsageType) -> list[str]:
        """Fetch unique list of organization names for property usage type (COMMERCIAL / GOVERNMENT)."""
        stmt = (
            select(Application.organization_name)
            .where(Application.property_usage == property_usage)
            .where(Application.organization_name.isnot(None))
            .distinct()
            .order_by(Application.organization_name.asc())
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def withdraw_application(
        self, application_id: int, user_id: int
    ) -> SuccessResponse:
        """Withdraw an application by the applicant."""
        application = await self.session.get(Application, application_id)
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        if application.user_id != user_id:
            raise HTTPException(
                status_code=403, detail="You can only withdraw your own applications"
            )

        # Allow withdrawal only if PENDING or SUBMITTED
        if application.status not in (
            ApplicationStatus.PENDING,
            ApplicationStatus.SUBMITTED,
        ):
            raise HTTPException(
                status_code=400,
                detail=f"Cannot withdraw application in '{application.status.value}' status. Only PENDING or SUBMITTED applications can be withdrawn.",
            )

        old_status = application.status
        print(
            f"DEBUG: old_status={old_status}, user_id={user_id}, application_id={application_id}"
        )
        application.status = ApplicationStatus.WITHDRAWN

        # Log the action
        self.session.add(
            ApplicationActionLog(
                application_id=application_id,
                action=WorkflowAction.WITHDRAW,
                from_status=old_status,
                to_status=ApplicationStatus.WITHDRAWN,
                performed_by=user_id,
                performed_at=datetime.now(),
                remarks="Withdrawn by applicant",
            )
        )

        await self.session.commit()
        return SuccessResponse(message="Application withdrawn successfully")

    async def add_document(
        self,
        application_id: int,
        document_path: str,
        document_type: ApplicationDocumentType,
        user_id: int,
        document_name: Optional[str] = None,
    ) -> SuccessResponse:
        """Add document record."""
        await self.session.execute(
            insert(ApplicationDocument).values(
                application_id=application_id,
                document_path=document_path,
                document_type=document_type,
                document_by=user_id,
                document_name=document_name,
            )
        )
        await self.session.commit()
        return SuccessResponse(message=None)

    async def add_materials(
        self, application_id: int, material_requirements: list
    ) -> SuccessResponse:
        """Add materials to an existing application."""
        material_ids = [
            m.material_id for m in material_requirements if m.material_id is not None
        ]

        if material_ids:
            await self._validate_materials_active(material_ids)

        # Insert material requirements into ApplicationMaterial table
        for material in material_requirements:
            await self.session.execute(
                insert(ApplicationMaterial).values(
                    application_id=application_id,
                    material_id=material.material_id,
                    custom_name=material.custom_name,
                    custom_unit=material.custom_unit,
                    quantity=material.material_qty,
                )
            )
        await self.session.commit()

        return SuccessResponse(message=None)

    async def submit_application(
        self, application_id: int, user_id: int
    ) -> SuccessResponse:
        """Submit an application (change status from PENDING to SUBMITTED).

        Validates that the application has the required document types:
        AADHAAR, PERMISSION_DOCUMENTS, and OWNERSHIP_DOCUMENTS.
        Only the owning CITIZEN can submit.
        """
        # Load application with documents
        stmt = (
            select(Application)
            .where(Application.id == application_id)
            .options(selectinload(Application.documents))
        )
        result = await self.session.execute(stmt)
        application = result.scalar_one_or_none()

        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        if application.user_id != user_id:
            raise HTTPException(
                status_code=403, detail="You can only submit your own applications"
            )

        if application.status != ApplicationStatus.PENDING:
            raise HTTPException(
                status_code=400,
                detail=f"Application is in '{application.status.value}' status and cannot be submitted. Only PENDING applications can be submitted.",
            )

        # Validate required document types
        existing_doc_types = {doc.document_type for doc in application.documents}
        required_doc_types = {
            ApplicationDocumentType.AADHAAR,
            ApplicationDocumentType.PERMISSION_DOCUMENTS,
            ApplicationDocumentType.OWNERSHIP_DOCUMENTS,
        }
        missing = required_doc_types - existing_doc_types
        if missing:
            missing_names = [dt.value for dt in missing]
            raise HTTPException(
                status_code=400,
                detail=f"Cannot submit: missing required documents: {', '.join(sorted(missing_names))}. "
                f"Please upload AADHAAR, PERMISSION_DOCUMENTS, and OWNERSHIP_DOCUMENTS before submitting.",
            )

        # Update status
        application.status = ApplicationStatus.SUBMITTED
        await self.session.commit()

        # Trigger SMS notification
        try:
            year = application.created_at.year if application.created_at else datetime.now().year
            app_number = f"APP-{year}-{application_id:05d}"
            await sms_service.send_application_sms(
                mobile=application.mobile,
                app_id=app_number,
                status="successfully submitted"
            )
        except Exception as e:
            print(f"Error sending application submission SMS: {e}")

        return SuccessResponse(message="Application submitted successfully")

    async def get_comments(self, application_id: int) -> list[ApplicationComment]:
        """Get all comments for an application."""
        stmt = (
            select(ApplicationComment)
            .where(ApplicationComment.application_id == application_id)
            .options(selectinload(ApplicationComment.commenter))
            .order_by(ApplicationComment.id)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    # ── Workflow action (approve / reject / object / forward / generate-tokens) ─
    async def perform_workflow_action(
        self,
        application_id: int,
        action: WorkflowAction,
        user_id: int,
        user_role: UserRole,
        remarks: Optional[str] = None,
        phase: Optional[int] = None,
        phase_materials: Optional[list] = None,
        objection_to_role: Optional[UserRole] = None,
        objection_to_roles: Optional[list[UserRole]] = None,
        role_remarks: Optional[dict] = None,
        reverted_document_url: Optional[str] = None,
        clear_objection_role: Optional[UserRole] = None,
    ) -> SuccessResponse:
        """
        Execute a workflow action on an application.
        Uses the state machine to validate the transition and update status.
        For GENERATE_TOKENS also creates phases + phase materials.
        """
        stmt = (
            select(Application)
            .where(Application.id == application_id)
            .options(*_APPLICATION_LOAD_OPTIONS)
        )
        result = await self.session.execute(stmt)
        application = result.scalar_one_or_none()
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        # ── RENOVATION flow validation ───────────────────────────────────────────
        if (
            application.type == ApplicationType.RENOVATION
            and application.status == ApplicationStatus.SUBMITTED
            and action == WorkflowAction.APPROVE
        ):
            is_eligible_direct = (
                application.property_usage == PropertyUsageType.GOVERNMENT
                or application.is_emergency_repair
            )
            if not is_eligible_direct:
                raise HTTPException(
                    status_code=400,
                    detail="Only Government or Emergency Repair renovation applications can be approved directly.",
                )

        if (
            application.type == ApplicationType.RENOVATION
            and application.status == ApplicationStatus.FORWARDED
            and action == WorkflowAction.APPROVE
        ):
            is_eligible_to_skip_jen = (
                application.property_usage == PropertyUsageType.GOVERNMENT
                or application.is_emergency_repair
            )
            if not is_eligible_to_skip_jen:
                # A department review is any comment from a required role, 
                # ideally of type DEPT_REVIEW but we accept GENERAL too for robustness.
                dept_review_roles = {
                    c.commenter.role
                    for c in application.comments
                    if c.commenter.role in RENOVATION_DEPT_ROLES
                }
                if len(application.inspections) > 0:
                    dept_review_roles.add(UserRole.JEN)
                
                missing_depts = RENOVATION_DEPT_ROLES - dept_review_roles
                if missing_depts:
                    missing_names = [r.value for r in sorted(list(missing_depts))]
                    raise HTTPException(
                        status_code=400,
                        detail=f"Cannot approve: missing department reviews from: {', '.join(missing_names)}",
                    )

                # Require JEN inspection for RENOVATION flow before approval
                if len(application.inspections) == 0:
                    raise HTTPException(
                        status_code=400,
                        detail="Cannot approve: JEN field inspection is not completed.",
                    )

                # Require phase materials for RENOVATION flow before approval
                if len(application.phase_materials) == 0:
                    raise HTTPException(
                        status_code=400,
                        detail="Cannot approve: phase materials have not been entered.",
                    )

        # Validate via state machine (raises ValueError on failure)
        try:
            next_status = validate_transition(
                application.status, action, application.type, user_role
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        old_status = application.status

        # ── GENERATE_TOKENS specific logic ────────────────────────────────
        if action == WorkflowAction.GENERATE_TOKENS:
            if not phase or phase < 1:
                raise HTTPException(
                    status_code=400,
                    detail="phase is required for GENERATE_TOKENS and must be >= 1",
                )
            # Require JEN inspection for NEW and RENOVATION flow (unless eligible for JEN skip)
            is_eligible_to_skip_jen = (
                application.property_usage == PropertyUsageType.GOVERNMENT
                or (application.type == ApplicationType.RENOVATION and application.is_emergency_repair)
            )
            if (
                application.type in (ApplicationType.NEW, ApplicationType.RENOVATION)
                and not application.inspections
                and not is_eligible_to_skip_jen
            ):
                raise HTTPException(
                    status_code=400,
                    detail="JEN inspection must be completed before generating tokens",
                )

            if not phase:
                raise HTTPException(
                    status_code=400,
                    detail="phase is required for GENERATE_TOKENS action",
                )

            # Check duplicates
            existing_phase = next((p for p in application.phases if p.phase == phase), None)
            if existing_phase:
                raise HTTPException(
                    status_code=400,
                    detail=f"Phase {phase} has already been generated.",
                )

            # Validate sequential generation
            if phase > 1:
                prev_phase = next((p for p in application.phases if p.phase == phase - 1), None)
                if not prev_phase:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Cannot generate Phase {phase}: Phase {phase - 1} has not been generated yet.",
                    )
                if prev_phase.status not in (ApplicationPhaseStatus.COMPLETED, ApplicationPhaseStatus.TERMINATED):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Cannot generate Phase {phase}: Phase {phase - 1} is '{prev_phase.status.value}', must be COMPLETED or TERMINATED.",
                    )
                if prev_phase.status == ApplicationPhaseStatus.COMPLETED:
                    has_proof = any(
                        up.phase == phase - 1 for up in (application.utilization_proofs or [])
                    )
                    if not has_proof:
                        raise HTTPException(
                            status_code=400,
                            detail=f"Cannot generate Phase {phase}: Utilization proof (photos & self-assessment) for Phase {phase - 1} has not been submitted by user yet.",
                        )

            if not application.num_stages or phase > application.num_stages:
                application.num_stages = phase

            # Create the requested phase directly with ACTIVE status
            self.session.add(
                ApprovedApplicationPhase(
                    application_id=application_id,
                    phase=phase,
                    name=f"Phase {phase}",
                    status=ApplicationPhaseStatus.ACTIVE,
                    activated_at=datetime.now(),
                )
            )

            # Create phase materials if provided for this phase
            if phase_materials:
                existing_pm_stmt = select(ApplicationPhaseMaterial).where(
                    ApplicationPhaseMaterial.application_id == application_id,
                )
                existing_pm_result = await self.session.execute(existing_pm_stmt)
                existing_pm_rows = existing_pm_result.scalars().all()
                
                # Composite key: (phase, material_id, custom_name)
                existing_keys = {
                    (pm.phase, pm.material_id, pm.custom_name)
                    for pm in existing_pm_rows
                }
                for pm in phase_materials:
                    if pm.phase != phase:
                        continue
                    key = (pm.phase, pm.material_id, pm.custom_name)
                    if key in existing_keys:
                        continue  # already created by JEN inspection
                    self.session.add(
                        ApplicationPhaseMaterial(
                            application_id=application_id,
                            phase=pm.phase,
                            material_id=pm.material_id,
                            custom_name=pm.custom_name,
                            custom_unit=pm.custom_unit,
                            quantity=pm.quantity,
                        )
                    )

        # Handle objection redirection validation and assignment
        if action == WorkflowAction.OBJECT:
            # Save the pre-objection status if not already saved
            if not application.objected_from_status:
                application.objected_from_status = application.status

            # Consolidate target roles
            target_roles: list[UserRole] = []
            if objection_to_roles:
                target_roles = [r for r in objection_to_roles if r]
            elif objection_to_role:
                target_roles = [objection_to_role]

            if not target_roles:
                raise HTTPException(
                    status_code=400,
                    detail="objection_to_roles is required when raising an objection",
                )

            # If target role is COMMISSIONER, only NODAL_OFFICER (or SUPERADMIN) can raise the objection
            if UserRole.COMMISSIONER in target_roles:
                if user_role not in (UserRole.NODAL_OFFICER, UserRole.SUPERADMIN):
                    raise HTTPException(
                        status_code=400,
                        detail="Only Nodal Officer can raise an objection to the Commissioner.",
                    )

            # Rule 6.1: In New Construction at SUBMITTED state (before inspection), Nodal Officer can ONLY object to CITIZEN or COMMISSIONER
            if application.type == ApplicationType.NEW and application.status == ApplicationStatus.SUBMITTED:
                for r in target_roles:
                    if r not in (UserRole.CITIZEN, UserRole.COMMISSIONER):
                        raise HTTPException(
                            status_code=400,
                            detail="For new construction in submitted state, objection can only be sent to CITIZEN or COMMISSIONER before inspection.",
                        )

            # Rule 6.8 & 6.9: In Renovation workflow, Commissioner can only object to lower authorities who have commented or inspected
            if application.type == ApplicationType.RENOVATION and user_role == UserRole.COMMISSIONER:
                participated_roles = {
                    c.commenter.role for c in application.comments if c.commenter and c.commenter.role
                }
                for insp in application.inspections:
                    if hasattr(insp, "inspector") and insp.inspector and hasattr(insp.inspector, "role"):
                        participated_roles.add(insp.inspector.role)
                
                for r in target_roles:
                    if r != UserRole.CITIZEN and r not in participated_roles:
                        raise HTTPException(
                            status_code=400,
                            detail=f"Cannot object to {r.value} because they have not commented or inspected yet.",
                        )

            application.objection_to_role = target_roles[0]

            # Process each target role in application_objections table
            for role in target_roles:
                r_remark = (role_remarks or {}).get(role.value) or (role_remarks or {}).get(str(role)) or remarks
                
                # Check for existing pending objection for this role
                existing_obj = next(
                    (o for o in application.objections if o.objected_to_role == role and o.status == ObjectionStatus.PENDING),
                    None
                )
                if existing_obj:
                    existing_obj.remarks = r_remark
                    if role == UserRole.CITIZEN and reverted_document_url:
                        existing_obj.reverted_document_url = reverted_document_url
                else:
                    self.session.add(
                        ApplicationObjection(
                            application_id=application_id,
                            objected_by_id=user_id,
                            objected_by_role=user_role,
                            objected_to_role=role,
                            remarks=r_remark,
                            reverted_document_url=reverted_document_url if role == UserRole.CITIZEN else None,
                            status=ObjectionStatus.PENDING,
                            created_at=datetime.now(),
                        )
                    )

            # Rule 6.2 & 6.3: Log comment with proper privacy type
            if remarks:
                if UserRole.CITIZEN in target_roles:
                    c_type = CommentType.OBJECTION_COMMENT
                else:
                    c_type = CommentType.DEPT_REVIEW  # Hidden from CITIZEN

                self.session.add(
                    ApplicationComment(
                        application_id=application_id,
                        comment=f"Objection [{', '.join([r.value for r in target_roles])}]: {remarks}",
                        comment_by=user_id,
                        comment_type=c_type,
                        media_paths=[reverted_document_url] if (UserRole.CITIZEN in target_roles and reverted_document_url) else None,
                        created_at=datetime.now(),
                    )
                )

        elif action == WorkflowAction.CLEAR_OBJECTION:
            # Rule 6.13: Only Nodal Officer, Commissioner, and Superadmin can clear objections
            if user_role not in (UserRole.NODAL_OFFICER, UserRole.COMMISSIONER, UserRole.SUPERADMIN):
                raise HTTPException(
                    status_code=403,
                    detail="Only Nodal Officer, Commissioner, or Superadmin can verify and clear objections.",
                )

            # Mark matching pending objections as RESOLVED
            pending_objs = [o for o in application.objections if o.status == ObjectionStatus.PENDING]
            if clear_objection_role:
                pending_objs = [o for o in pending_objs if o.objected_to_role == clear_objection_role]

            # If any of the pending objections being cleared is to COMMISSIONER, only NODAL_OFFICER or SUPERADMIN can clear it
            if any(obj.objected_to_role == UserRole.COMMISSIONER for obj in pending_objs):
                if user_role not in (UserRole.NODAL_OFFICER, UserRole.SUPERADMIN):
                    raise HTTPException(
                        status_code=403,
                        detail="Only Nodal Officer can verify and clear objections sent to the Commissioner.",
                    )

            for obj in pending_objs:
                obj.status = ObjectionStatus.RESOLVED
                obj.resolved_at = datetime.now()
                obj.resolved_by_id = user_id
                obj.resolved_by_role = user_role
                obj.resolution_remarks = remarks or f"Objection cleared by {user_role.value}"

            # Check if any pending objections remain
            remaining_pending = [o for o in application.objections if o.status == ObjectionStatus.PENDING and o not in pending_objs]
            if not remaining_pending:
                if application.objected_from_status:
                    next_status = application.objected_from_status
                else:
                    next_status = ApplicationStatus.FORWARDED if application.type == ApplicationType.RENOVATION else ApplicationStatus.SUBMITTED
                
                application.objected_from_status = None
                application.objection_to_role = None
            else:
                next_status = ApplicationStatus.OBJECTED
                application.objection_to_role = remaining_pending[0].objected_to_role
        else:
            # Clear target role for other actions
            application.objection_to_role = None

        # Update application status
        application.status = next_status

        # Record approval row
        self.session.add(
            ApplicationApproval(
                application_id=application_id,
                action=action,
                remarks=remarks,
                approved_by=user_id,
                approved_at=datetime.now(),
            )
        )

        # Audit log
        self.session.add(
            ApplicationActionLog(
                application_id=application_id,
                action=action,
                from_status=old_status,
                to_status=next_status,
                performed_by=user_id,
                performed_at=datetime.now(),
                remarks=remarks,
            )
        )

        await self.session.commit()

        # Trigger SMS notification
        try:
            year = application.created_at.year if application.created_at else datetime.now().year
            app_number = f"APP-{year}-{application_id:05d}"
            
            if action == WorkflowAction.APPROVE and next_status == ApplicationStatus.APPROVED:
                await sms_service.send_application_sms(application.mobile, app_number, "approved")
            elif action == WorkflowAction.REJECT:
                await sms_service.send_application_sms(application.mobile, app_number, "rejected")
            elif action == WorkflowAction.OBJECT:
                target_roles = []
                if objection_to_roles:
                    target_roles = [r for r in objection_to_roles if r]
                elif objection_to_role:
                    target_roles = [objection_to_role]
                if UserRole.CITIZEN in target_roles:
                    await sms_service.send_application_sms(application.mobile, app_number, "objected")
            elif action == WorkflowAction.GENERATE_TOKENS:
                # Notify that tokens are generated for the application
                await sms_service.send_token_sms(application.mobile, app_number, "generated")
        except Exception as e:
            print(f"Error sending workflow SMS: {e}")

        return SuccessResponse(
            message=f"Application {action.value.lower()}d successfully"
        )

    async def update_phase_materials(
        self, application_id: int, phase_materials: list
    ) -> SuccessResponse:
        """Update or add phase materials for an application.

        Used by JEN to add/update materials if they were forgotten during inspection.
        """
        application = await self.session.get(Application, application_id)
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        # Get all unique phases in the incoming payload
        phases_to_update = {pm_data.phase for pm_data in phase_materials}

        if phases_to_update:
            # Check if any of these phases have already been generated/approved
            generated_phases_stmt = select(ApprovedApplicationPhase.phase).where(
                ApprovedApplicationPhase.application_id == application_id,
                ApprovedApplicationPhase.phase.in_(list(phases_to_update))
            )
            generated_phases_result = await self.session.execute(generated_phases_stmt)
            generated_phases = generated_phases_result.scalars().all()
            if generated_phases:
                phases_str = ", ".join(map(str, sorted(generated_phases)))
                raise HTTPException(
                    status_code=400,
                    detail=f"Cannot update materials for Phase(s) {phases_str} because token(s) have already been generated.",
                )

            # Delete existing phase materials for these phases
            delete_stmt = delete(ApplicationPhaseMaterial).where(
                ApplicationPhaseMaterial.application_id == application_id,
                ApplicationPhaseMaterial.phase.in_(list(phases_to_update))
            )
            await self.session.execute(delete_stmt)

            max_phase = max(phases_to_update)
            current_num_stages = getattr(application, "num_stages", None)
            if not isinstance(current_num_stages, int) or max_phase > current_num_stages:
                application.num_stages = max_phase

        # Insert new/edited phase materials
        for pm_data in phase_materials:
            self.session.add(
                ApplicationPhaseMaterial(
                    application_id=application_id,
                    phase=pm_data.phase,
                    material_id=pm_data.material_id,
                    custom_name=pm_data.custom_name,
                    custom_unit=pm_data.custom_unit,
                    quantity=pm_data.quantity,
                )
            )

        await self.session.commit()
        return SuccessResponse(message="Phase materials updated successfully")

    # ── JEN inspection ────────────────────────────────────────────────────
    async def create_inspection_report(
        self,
        application_id: int,
        user_id: int,
        latitude: Optional[float],
        longitude: Optional[float],
        remarks: str,
        media_paths: Optional[list] = None,
        recommended_phases: Optional[int] = None,
        phase_materials: Optional[list] = None,
    ) -> SuccessResponse:
        """Create a JEN inspection report for an application."""
        application = await self.session.get(Application, application_id)
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")
        if application.type == ApplicationType.RENOVATION:
            if application.status != ApplicationStatus.FORWARDED and not (
                application.status == ApplicationStatus.OBJECTED and application.objection_to_role == UserRole.JEN
            ):
                raise HTTPException(
                    status_code=400,
                    detail="Inspection is only allowed on FORWARDED applications for renovation",
                )
        else:
            if application.status != ApplicationStatus.APPROVED and not (
                application.status == ApplicationStatus.OBJECTED and application.objection_to_role == UserRole.JEN
            ):
                raise HTTPException(
                    status_code=400,
                    detail="Inspection is only allowed on APPROVED applications",
                )

        self.session.add(
            InspectionReport(
                application_id=application_id,
                inspected_by=user_id,
                inspected_at=datetime.now(),
                latitude=latitude,
                longitude=longitude,
                remarks=remarks,
                media_paths=media_paths,
                recommended_phases=recommended_phases,
            )
        )

        # If JEN also provides phase material recommendations, save them
        if phase_materials:
            # Upsert logic: check existing materials for this application
            existing_stmt = select(ApplicationPhaseMaterial).where(
                ApplicationPhaseMaterial.application_id == application_id
            )
            existing_result = await self.session.execute(existing_stmt)
            existing_materials = {
                (pm.phase, pm.material_id, pm.custom_name): pm
                for pm in existing_result.scalars().all()
            }

            for pm in phase_materials:
                key = (pm.phase, pm.material_id, pm.custom_name)
                if key in existing_materials:
                    # Update quantity
                    existing_materials[key].quantity = pm.quantity
                else:
                    # Insert new
                    self.session.add(
                        ApplicationPhaseMaterial(
                            application_id=application_id,
                            phase=pm.phase,
                            material_id=pm.material_id,
                            custom_name=pm.custom_name,
                            custom_unit=pm.custom_unit,
                            quantity=pm.quantity,
                        )
                    )

        # If application is in OBJECTED state with objection to JEN, notify the objector(s)
        if application.status == ApplicationStatus.OBJECTED:
            year = application.created_at.year if application.created_at else datetime.now().year
            app_number = f"APP-{year}-{application_id:05d}"
            obj_stmt = select(ApplicationObjection).where(
                ApplicationObjection.application_id == application_id,
                ApplicationObjection.status == ObjectionStatus.PENDING,
                ApplicationObjection.objected_to_role == UserRole.JEN,
            )
            obj_res = await self.session.execute(obj_stmt)
            for pending_obj in obj_res.scalars().all():
                if pending_obj.objected_by_id:
                    self.session.add(
                        Notification(
                            user_id=pending_obj.objected_by_id,
                            application_id=application_id,
                            title="Objection Response Received",
                            message=f"JEN has submitted inspection for application {app_number}.",
                            is_read=False,
                            created_at=datetime.now(),
                        )
                    )

        await self.session.commit()
        return SuccessResponse(message="Inspection report created successfully")

    async def update_inspection_report(
        self,
        application_id: int,
        user_id: int,
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
        remarks: Optional[str] = None,
        media_paths: Optional[list] = None,
        recommended_phases: Optional[int] = None,
    ) -> SuccessResponse:
        """Update an existing site inspection report by JEN."""
        application = await self.session.get(Application, application_id)
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        if application.type == ApplicationType.RENOVATION:
            if application.status not in (ApplicationStatus.FORWARDED, ApplicationStatus.APPROVED, ApplicationStatus.TOKEN_GENERATED) and not (
                application.status == ApplicationStatus.OBJECTED and application.objection_to_role == UserRole.JEN
            ):
                raise HTTPException(
                    status_code=400,
                    detail="Inspection update is only allowed on FORWARDED, APPROVED, or TOKEN_GENERATED applications for renovation",
                )
        else:
            if application.status not in (ApplicationStatus.APPROVED, ApplicationStatus.TOKEN_GENERATED) and not (
                application.status == ApplicationStatus.OBJECTED and application.objection_to_role == UserRole.JEN
            ):
                raise HTTPException(
                    status_code=400,
                    detail="Inspection update is only allowed on APPROVED or TOKEN_GENERATED applications",
                )

        stmt = (
            select(InspectionReport)
            .where(InspectionReport.application_id == application_id)
            .order_by(InspectionReport.id.desc())
        )
        result = await self.session.execute(stmt)
        inspection = result.scalars().first()
        if not inspection:
            raise HTTPException(status_code=404, detail="Inspection report not found")

        if latitude is not None:
            inspection.latitude = latitude
        if longitude is not None:
            inspection.longitude = longitude
        if remarks is not None:
            inspection.remarks = remarks
        if media_paths is not None:
            inspection.media_paths = media_paths
        if recommended_phases is not None:
            inspection.recommended_phases = recommended_phases

        inspection.inspected_by = user_id
        inspection.inspected_at = datetime.now()

        # If application is in OBJECTED state with objection to JEN, notify the objector(s)
        if application.status == ApplicationStatus.OBJECTED:
            year = application.created_at.year if application.created_at else datetime.now().year
            app_number = f"APP-{year}-{application_id:05d}"
            # Find active objections to JEN
            obj_stmt = select(ApplicationObjection).where(
                ApplicationObjection.application_id == application_id,
                ApplicationObjection.status == ObjectionStatus.PENDING,
                ApplicationObjection.objected_to_role == UserRole.JEN,
            )
            obj_res = await self.session.execute(obj_stmt)
            for pending_obj in obj_res.scalars().all():
                if pending_obj.objected_by_id:
                    self.session.add(
                        Notification(
                            user_id=pending_obj.objected_by_id,
                            application_id=application_id,
                            title="Objection Response Received",
                            message=f"JEN has updated inspection for application {app_number}.",
                            is_read=False,
                            created_at=datetime.now(),
                        )
                    )

        await self.session.commit()
        return SuccessResponse(message="Inspection report updated successfully")

    # ── Naka checkpoint entry ─────────────────────────────────────────────
    async def create_naka_entry(
        self,
        application_id: int,
        phase: int,
        user_id: int,
        materials: list[dict],
        vehicle_number: Optional[str] = None,
        vehicle_type: Optional[str] = None,
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
        remarks: Optional[str] = None,
        media: Optional[dict] = None,
        schedule_id: Optional[int] = None,
        schedule_compliance_status: Optional[ScheduleComplianceStatus] = None,
    ) -> SuccessResponse:
        """Log a material checkpoint entry at Naka."""
        # Verify application status
        application = await self.session.get(Application, application_id)
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")
        if application.status != ApplicationStatus.TOKEN_GENERATED:
            raise HTTPException(
                status_code=400,
                detail="Naka entries are only allowed on TOKEN_GENERATED applications",
            )

        # Verify phase is ACTIVE
        stmt = select(ApprovedApplicationPhase).where(
            ApprovedApplicationPhase.application_id == application_id,
            ApprovedApplicationPhase.phase == phase,
        )
        result = await self.session.execute(stmt)
        phase_record = result.scalar_one_or_none()
        if not phase_record:
            raise HTTPException(status_code=404, detail=f"Phase {phase} not found")
        if phase_record.status != ApplicationPhaseStatus.ACTIVE:
            raise HTTPException(
                status_code=400,
                detail=f"Phase {phase} is '{phase_record.status.value}', must be ACTIVE for naka entry",
            )

        # Check token validity / expiry at time of Naka entry
        from backend.schemas.response.application import TOKEN_VALIDITY_DAYS
        current_valid_till = getattr(phase_record, "valid_till", None)
        if not current_valid_till and getattr(phase_record, "activated_at", None):
            if isinstance(phase_record.activated_at, datetime):
                current_valid_till = phase_record.activated_at + timedelta(days=TOKEN_VALIDITY_DAYS)

        if isinstance(current_valid_till, datetime) and datetime.now() > current_valid_till:
            phase_record.status = ApplicationPhaseStatus.EXPIRED
            await self.session.commit()
            raise HTTPException(
                status_code=400,
                detail=f"Token for Phase {phase} has expired on {current_valid_till.strftime('%d %b %Y, %I:%M %p')}. Vehicle entry cannot be logged. Please contact Nodal Officer.",
            )

        # Validate each material against phase allocation and quantity limits
        for mat in materials:
            mid = mat.get("material_id")
            cname = mat.get("custom_name")
            cunit = mat.get("custom_unit")
            qty = mat["quantity_brought"]

            pm_stmt = select(ApplicationPhaseMaterial).where(
                ApplicationPhaseMaterial.application_id == application_id,
                ApplicationPhaseMaterial.phase == phase,
                ApplicationPhaseMaterial.material_id == mid,
                ApplicationPhaseMaterial.custom_name == cname,
            )
            pm_result = await self.session.execute(pm_stmt)
            phase_mat = pm_result.scalar_one_or_none()
            if not phase_mat:
                label = f"Material {mid}" if mid else f"Custom Material '{cname}'"
                raise HTTPException(
                    status_code=400,
                    detail=f"{label} is not allocated for phase {phase}",
                )

            # Sum existing naka entries for this material in this phase
            used_stmt = (
                select(func.coalesce(func.sum(VehicleMaterial.quantity), 0))
                .select_from(VehicleEntry)
                .join(VehicleMaterial)
                .where(
                    VehicleEntry.application_id == application_id,
                    VehicleEntry.phase == phase,
                    VehicleMaterial.material_id == mid,
                    VehicleMaterial.custom_name == cname,
                )
            )
            used_result = await self.session.execute(used_stmt)
            already_brought = used_result.scalar() or 0

            if already_brought + qty > phase_mat.quantity:
                remaining = phase_mat.quantity - already_brought
                label = mid if mid else cname
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Quantity exceeds limit. Phase {phase} allows {phase_mat.quantity} "
                        f"of material {label}, already brought {already_brought}, "
                        f"remaining {remaining}. Requested: {qty}."
                    ),
                )

        # Match schedule if provided or auto-detect active schedule
        matched_schedule_id = schedule_id
        matched_compliance = schedule_compliance_status

        if not matched_schedule_id:
            sched_stmt = select(VehicleSchedule).where(
                VehicleSchedule.application_id == application_id,
                VehicleSchedule.phase == phase,
                VehicleSchedule.status == VehicleScheduleStatus.SCHEDULED,
            )
            sched_res = await self.session.execute(sched_stmt)
            active_sched = sched_res.scalars().first()
            if active_sched:
                matched_schedule_id = active_sched.id
                if not matched_compliance:
                    today_date = datetime.now().date()
                    if active_sched.schedule_date.date() == today_date:
                        matched_compliance = ScheduleComplianceStatus.ON_TIME
                    else:
                        matched_compliance = ScheduleComplianceStatus.SLOT_MISMATCH

        if not matched_compliance:
            matched_compliance = (
                ScheduleComplianceStatus.UNSCHEDULED_WALK_IN
                if not matched_schedule_id
                else ScheduleComplianceStatus.ON_TIME
            )

        # Create 1 vehicle entry
        vehicle_entry = VehicleEntry(
            application_id=application_id,
            phase=phase,
            entry_by=user_id,
            entry_at=datetime.now(),
            vehicle_number=vehicle_number or "UNKNOWN",
            vehicle_type=vehicle_type,
            latitude=latitude,
            longitude=longitude,
            remarks=remarks,
            media=media,
            schedule_id=matched_schedule_id,
            schedule_compliance_status=matched_compliance,
        )
        self.session.add(vehicle_entry)
        await self.session.flush()  # Get ID

        # Mark matched schedule as COMPLETED
        if matched_schedule_id:
            sched_obj = await self.session.get(VehicleSchedule, matched_schedule_id)
            if sched_obj and sched_obj.status == VehicleScheduleStatus.SCHEDULED:
                sched_obj.status = VehicleScheduleStatus.COMPLETED


        # Create N vehicle materials
        for mat in materials:
            vm = VehicleMaterial(
                vehicle_entry_id=vehicle_entry.id,
                material_id=mat.get("material_id"),
                custom_name=mat.get("custom_name"),
                custom_unit=mat.get("custom_unit"),
                quantity=float(mat["quantity_brought"]),
            )
            self.session.add(vm)

        await self.session.flush()

        # Check if all allocated materials for the current phase are fully completed (remaining is zero or less)
        pm_stmt = select(ApplicationPhaseMaterial).where(
            ApplicationPhaseMaterial.application_id == application_id,
            ApplicationPhaseMaterial.phase == phase,
        )
        pm_result = await self.session.execute(pm_stmt)
        allocated_materials = pm_result.scalars().all()

        phase_fully_utilized = True
        for pm in allocated_materials:
            used_stmt = (
                select(func.coalesce(func.sum(VehicleMaterial.quantity), 0))
                .select_from(VehicleEntry)
                .join(VehicleMaterial)
                .where(
                    VehicleEntry.application_id == application_id,
                    VehicleEntry.phase == phase,
                    VehicleMaterial.material_id == pm.material_id,
                    VehicleMaterial.custom_name == pm.custom_name,
                )
            )
            used_result = await self.session.execute(used_stmt)
            total_brought = used_result.scalar() or 0
            
            if total_brought < pm.quantity:
                phase_fully_utilized = False
                break

        if phase_fully_utilized:
            phase_record.status = ApplicationPhaseStatus.COMPLETED
            phase_record.completed_at = datetime.now()

            # Log the automatic completion log entry
            self.session.add(
                ApplicationActionLog(
                    application_id=application_id,
                    action=WorkflowAction.APPROVE,
                    from_status=ApplicationStatus.TOKEN_GENERATED,
                    to_status=ApplicationStatus.TOKEN_GENERATED,
                    performed_by=user_id,
                    performed_at=datetime.now(),
                    remarks=f"Phase {phase} auto-completed: all materials exhausted",
                    phase=phase,
                )
            )

        await self.session.commit()
        return SuccessResponse(message="Naka entry recorded successfully")

    async def add_dumping_photo(
        self, application_id: int, entry_id: int, photo_path: str, user_id: int
    ) -> SuccessResponse:
        """Add a dumping photo to a vehicle entry with a limit of 5 photos."""
        # 1. Verify application ownership (CITIZEN must own it, or be SUPERADMIN)
        app_stmt = (
            select(Application)
            .where(Application.id == application_id)
            .options(selectinload(Application.documents))
        )
        app_result = await self.session.execute(app_stmt)
        application = app_result.scalar_one_or_none()

        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        # Get user details for role check
        from backend.dbmodels.user import User

        user_stmt = select(User).where(User.id == user_id)
        user_res = await self.session.execute(user_stmt)
        user = user_res.scalar_one_or_none()

        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        if user.role != UserRole.SUPERADMIN and application.user_id != user_id:
            raise HTTPException(
                status_code=403,
                detail="You can only upload photos for your own applications",
            )

        # 2. Verify VehicleEntry exists and belongs to this application
        entry_stmt = select(VehicleEntry).where(
            VehicleEntry.id == entry_id, VehicleEntry.application_id == application_id
        )
        entry_result = await self.session.execute(entry_stmt)
        entry = entry_result.scalar_one_or_none()

        if not entry:
            raise HTTPException(
                status_code=404,
                detail=f"Vehicle entry {entry_id} not found for application {application_id}",
            )

        # 3. Check existing photo count (Limit 5)
        count_stmt = select(func.count(VehicleEntryDumpingPhoto.id)).where(
            VehicleEntryDumpingPhoto.vehicle_entry_id == entry_id
        )
        count_result = await self.session.execute(count_stmt)
        photo_count = count_result.scalar() or 0

        if photo_count >= 5:
            raise HTTPException(
                status_code=400,
                detail="Maximum of 5 dumping photos allowed per vehicle entry",
            )

        # 4. Save the record
        self.session.add(
            VehicleEntryDumpingPhoto(
                vehicle_entry_id=entry_id,
                photo_path=photo_path,
                uploaded_at=datetime.now(),
            )
        )
        await self.session.commit()
        return SuccessResponse(message="Dumping photo uploaded successfully")

    async def get_naka_entries(self, application_id: int) -> list[VehicleEntry]:
        """Get all naka entries for an application."""
        stmt = (
            select(VehicleEntry)
            .where(VehicleEntry.application_id == application_id)
            .options(selectinload(VehicleEntry.materials))
            .order_by(VehicleEntry.entry_at.desc())
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def get_vehicle_entry_detail(self, entry_id: int) -> dict:
        """Get full details for a single vehicle entry."""
        from backend.dbmodels.user import User
        from backend.dbmodels.application import (
            ApprovedApplicationPhase,
            Material,
            ApplicationApproval,
            ApplicationPhaseMaterial,
        )
        from backend.schemas.response.application import TOKEN_VALIDITY_DAYS
        from backend.services.storage import generate_signed_file_url

        # 1. Fetch main vehicle entry with its relations
        stmt = (
            select(VehicleEntry, Application, User, ApprovedApplicationPhase)
            .join(Application, VehicleEntry.application_id == Application.id)
            .join(User, VehicleEntry.entry_by == User.id)
            .outerjoin(
                ApprovedApplicationPhase,
                and_(
                    ApprovedApplicationPhase.application_id == VehicleEntry.application_id,
                    ApprovedApplicationPhase.phase == VehicleEntry.phase,
                ),
            )
            .where(VehicleEntry.id == entry_id)
            .options(
                selectinload(VehicleEntry.materials).selectinload(
                    VehicleMaterial.material
                ),
                selectinload(VehicleEntry.dumping_photos),
            )
        )
        result = await self.session.execute(stmt)
        row = result.first()
        if not row:
            raise HTTPException(status_code=404, detail="Vehicle entry not found")

        ve, app, incharge, phase_rec = row

        # 2. Get "issued_by" (The Nodal officer who approved the most recent GENERATE_TOKENS action)
        issued_by = "Authority"
        issued_stmt = (
            select(User.name)
            .join(ApplicationApproval, User.id == ApplicationApproval.approved_by)
            .where(
                ApplicationApproval.application_id == ve.application_id,
                ApplicationApproval.action == WorkflowAction.GENERATE_TOKENS,
            )
            .order_by(ApplicationApproval.approved_at.desc())
            .limit(1)
        )
        issued_result = await self.session.execute(issued_stmt)
        issued_name = issued_result.scalar()
        if issued_name:
            issued_by = issued_name

        # 3. Compute derived fields
        year = (
            phase_rec.activated_at.year
            if (phase_rec and phase_rec.activated_at)
            else datetime.now().year
        )
        token_number = (
            f"TKN-{year}-{phase_rec.id:03d}" if phase_rec else f"APP-{app.id}-P{ve.phase}"
        )
        app_number = f"APP-{year}-{app.id:05d}"
        valid_till = None
        if phase_rec:
            if phase_rec.valid_till:
                valid_till = phase_rec.valid_till
            elif phase_rec.activated_at:
                valid_till = phase_rec.activated_at + timedelta(days=TOKEN_VALIDITY_DAYS)

        # 4. Fetch phase material limits and total brought quantities for this phase
        phase_limits = {}
        phase_units = {}
        brought_so_far = {}

        # 4.1. Get limits and units
        pm_stmt = (
            select(ApplicationPhaseMaterial, Material.unit)
            .outerjoin(Material, ApplicationPhaseMaterial.material_id == Material.id)
            .where(
                ApplicationPhaseMaterial.application_id == ve.application_id,
                ApplicationPhaseMaterial.phase == ve.phase,
            )
        )
        pm_results = await self.session.execute(pm_stmt)
        for pm, m_unit in pm_results.all():
            key = (pm.material_id, pm.custom_name)
            phase_limits[key] = pm.quantity
            phase_units[key] = m_unit or pm.custom_unit or ""

        # 4.2. Get total brought quantities for this phase
        brought_stmt = (
            select(
                VehicleMaterial.material_id,
                VehicleMaterial.custom_name,
                func.sum(VehicleMaterial.quantity).label("total"),
            )
            .join(VehicleEntry, VehicleMaterial.vehicle_entry_id == VehicleEntry.id)
            .where(
                VehicleEntry.application_id == ve.application_id,
                VehicleEntry.phase == ve.phase,
            )
            .group_by(VehicleMaterial.material_id, VehicleMaterial.custom_name)
        )
        brought_results = await self.session.execute(brought_stmt)
        for row in brought_results.all():
            key = (row.material_id, row.custom_name)
            brought_so_far[key] = row.total

        # 5. Material entry details (flattened list for schema)
        material_details = []
        for vm in ve.materials:
            m_name = vm.material.name if vm.material else (vm.custom_name or "Unknown")
            key = (vm.material_id, vm.custom_name)
            
            approved = phase_limits.get(key, 0.0)
            brought = brought_so_far.get(key, 0.0)
            unit = (vm.material.unit if vm.material else None) or vm.custom_unit or phase_units.get(key, "")

            material_details.append(
                {
                    "material_id": vm.material_id,
                    "custom_name": vm.custom_name,
                    "custom_unit": vm.custom_unit,
                    "material_name": m_name,
                    "unit": unit,
                    "approved_quantity": approved,
                    "consumed_quantity": vm.quantity,
                    "remaining_quantity": approved - brought,
                }
            )

        # 6. Media signed URLs
        vehicle_image = None
        entry_proof = []
        if ve.media:
            plate = ve.media.get("vehicle_plate")
            if plate:
                vehicle_image = generate_signed_file_url(plate)
            proofs = ve.media.get("entry_proofs", [])
            if proofs and isinstance(proofs, list):
                entry_proof = [generate_signed_file_url(p) for p in proofs if p]

        # 7. Dumping photos
        dumping_photos = []
        for dp in ve.dumping_photos:
            dumping_photos.append(
                {
                    "id": dp.id,
                    "photo_path": dp.photo_path,
                    "uploaded_at": dp.uploaded_at,
                    "access_url": generate_signed_file_url(dp.photo_path),
                }
            )

        return {
            "id": ve.id,
            "token_number": token_number,
            "issued_by": issued_by,
            "application_number": app_number,
            "token_validity": valid_till,
            "vehicle_number": ve.vehicle_number,
            "vehicle_type": ve.vehicle_type,
            "latitude": ve.latitude,
            "longitude": ve.longitude,
            "entry_at": ve.entry_at,
            "naka_incharge_name": incharge.name,
            "material_entry_details": material_details,
            "vehicle_image": vehicle_image,
            "entry_proof": entry_proof,
            "dumping_photos": dumping_photos,
            "application_user_id": app.user_id,  # For authorization check
        }

    async def get_all_vehicle_entries(
        self,
        search: Optional[str] = None,
        vehicle_number: Optional[List[str]] = None,
        material_name: Optional[List[str]] = None,
        token_number: Optional[List[str]] = None,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[dict], int]:
        """Get all vehicle entries for authority view, grouped by trip with advanced filtering."""
        from backend.dbmodels.user import User
        from backend.dbmodels.application import (
            ApprovedApplicationPhase,
            Material,
            VehicleMaterial,
            ApplicationPhaseMaterial,
        )

        # Base query for VehicleEntry
        stmt = (
            select(
                VehicleEntry,
                Application,
                User,
                ApprovedApplicationPhase,
                exists()
                .where(VehicleEntryDumpingPhoto.vehicle_entry_id == VehicleEntry.id)
                .label("has_dumping_photos"),
            )
            .join(Application, VehicleEntry.application_id == Application.id)
            .join(User, VehicleEntry.entry_by == User.id)
            .outerjoin(
                ApprovedApplicationPhase,
                and_(
                    ApprovedApplicationPhase.application_id == VehicleEntry.application_id,
                    ApprovedApplicationPhase.phase == VehicleEntry.phase,
                ),
            )
        )

        # ── Explicit Filters ─────────────────────────────────────────────
        filters = []
        if vehicle_number:
            v_filters = [VehicleEntry.vehicle_number.ilike(f"%{vn}%") for vn in vehicle_number]
            filters.append(or_(*v_filters))

        if material_name:
            m_or_filters = []
            for mn in material_name:
                material_match_exists = exists().where(
                    and_(
                        VehicleMaterial.vehicle_entry_id == VehicleEntry.id,
                        or_(
                            VehicleMaterial.custom_name.ilike(f"%{mn}%"),
                            exists().where(
                                and_(
                                    Material.id == VehicleMaterial.material_id,
                                    Material.name.ilike(f"%{mn}%"),
                                )
                            ),
                        ),
                    )
                )
                m_or_filters.append(material_match_exists)
            filters.append(or_(*m_or_filters))

        if token_number:
            t_or_filters = []
            for tn in token_number:
                if tn.upper().startswith("TKN-"):
                    try:
                        parts = tn.split("-")
                        phase_id = int(parts[-1])
                        t_or_filters.append(ApprovedApplicationPhase.id == phase_id)
                    except (ValueError, IndexError):
                        pass
                elif tn.upper().startswith("APP-"):
                    try:
                        parts = tn.split("-")
                        app_id = int(parts[-1])
                        t_or_filters.append(Application.id == app_id)
                    except (ValueError, IndexError):
                        pass
                elif tn.isdigit():
                    val = int(tn)
                    t_or_filters.append(
                        or_(Application.id == val, ApprovedApplicationPhase.id == val)
                    )
            if t_or_filters:
                filters.append(or_(*t_or_filters))

        if start_date:
            filters.append(VehicleEntry.entry_at >= start_date)
        if end_date:
            filters.append(VehicleEntry.entry_at <= end_date)

        # ── Fuzzy Search Filters (Legacy) ─────────────────────────────────
        if search:
            search_filters = []
            search_filters.append(VehicleEntry.vehicle_number.ilike(f"%{search}%"))

            material_match_exists = exists().where(
                and_(
                    VehicleMaterial.vehicle_entry_id == VehicleEntry.id,
                    or_(
                        VehicleMaterial.custom_name.ilike(f"%{search}%"),
                        exists().where(
                            and_(
                                Material.id == VehicleMaterial.material_id,
                                Material.name.ilike(f"%{search}%"),
                            )
                        ),
                    ),
                )
            )
            search_filters.append(material_match_exists)
            search_filters.append(
                func.cast(VehicleEntry.entry_at, String).ilike(f"%{search}%")
            )

            if search.isdigit():
                val = int(search)
                search_filters.append(Application.id == val)
                search_filters.append(ApprovedApplicationPhase.id == val)
            elif search.upper().startswith("TKN-"):
                try:
                    parts = search.split("-")
                    phase_id = int(parts[-1])
                    search_filters.append(ApprovedApplicationPhase.id == phase_id)
                except (ValueError, IndexError):
                    pass
            elif search.upper().startswith("APP-"):
                try:
                    parts = search.split("-")
                    app_id = int(parts[-1])
                    search_filters.append(Application.id == app_id)
                except (ValueError, IndexError):
                    pass

            filters.append(or_(*search_filters))

        if filters:
            stmt = stmt.where(and_(*filters))

        # Count total matching vehicle entries
        count_stmt = (
            select(func.count(VehicleEntry.id))
            .join(Application, VehicleEntry.application_id == Application.id)
            .join(User, VehicleEntry.entry_by == User.id)
            .outerjoin(
                ApprovedApplicationPhase,
                and_(
                    ApprovedApplicationPhase.application_id == VehicleEntry.application_id,
                    ApprovedApplicationPhase.phase == VehicleEntry.phase,
                ),
            )
        )
        if filters:
            count_stmt = count_stmt.where(and_(*filters))
        total = (await self.session.execute(count_stmt)).scalar() or 0

        stmt = stmt.order_by(VehicleEntry.entry_at.desc()).offset(offset).limit(limit)

        result = await self.session.execute(stmt)
        rows = result.all()

        # Batch fetch phase material limits and total brought quantities for efficiency
        app_phase_pairs = set((ve.application_id, ve.phase) for ve, _, _, _, _ in rows)
        phase_material_limits = {}  # (app_id, phase, material_id, custom_name) -> qty
        phase_material_units = {}   # (app_id, phase, material_id, custom_name) -> unit
        total_brought_so_far = {}   # (app_id, phase, material_id, custom_name) -> total_qty

        if app_phase_pairs:
            # 1. Get Phase Material Limits and Units
            pm_filters = [
                and_(
                    ApplicationPhaseMaterial.application_id == aid,
                    ApplicationPhaseMaterial.phase == ph,
                )
                for aid, ph in app_phase_pairs
            ]
            pm_stmt = (
                select(ApplicationPhaseMaterial, Material.unit)
                .outerjoin(Material, ApplicationPhaseMaterial.material_id == Material.id)
                .where(or_(*pm_filters))
            )
            pm_results = await self.session.execute(pm_stmt)
            for pm, m_unit in pm_results.all():
                key = (pm.application_id, pm.phase, pm.material_id, pm.custom_name)
                phase_material_limits[key] = pm.quantity
                phase_material_units[key] = m_unit or pm.custom_unit or ""

            # 2. Get Total Brought Quantities for these phases
            brought_stmt = (
                select(
                    VehicleEntry.application_id,
                    VehicleEntry.phase,
                    VehicleMaterial.material_id,
                    VehicleMaterial.custom_name,
                    func.sum(VehicleMaterial.quantity).label("total"),
                )
                .join(
                    VehicleMaterial, VehicleEntry.id == VehicleMaterial.vehicle_entry_id
                )
                .where(
                    or_(
                        *[
                            and_(
                                VehicleEntry.application_id == aid,
                                VehicleEntry.phase == ph,
                            )
                            for aid, ph in app_phase_pairs
                        ]
                    )
                )
                .group_by(
                    VehicleEntry.application_id,
                    VehicleEntry.phase,
                    VehicleMaterial.material_id,
                    VehicleMaterial.custom_name,
                )
            )
            brought_results = await self.session.execute(brought_stmt)
            for row in brought_results.all():
                key = (row.application_id, row.phase, row.material_id, row.custom_name)
                total_brought_so_far[key] = row.total

        grouped_results = []
        for ve, app, incharge, phase_rec, has_photos in rows:
            # Generate token_number
            if phase_rec:
                year = (
                    phase_rec.activated_at.year
                    if phase_rec.activated_at
                    else datetime.now().year
                )
                token_number = f"TKN-{year}-{phase_rec.id:03d}"
            else:
                token_number = f"APP-{app.id}-P{ve.phase}"

            # Fetch all materials for this vehicle entry
            mat_stmt = (
                select(VehicleMaterial, Material.name, Material.unit)
                .outerjoin(Material, VehicleMaterial.material_id == Material.id)
                .where(VehicleMaterial.vehicle_entry_id == ve.id)
            )
            mat_result = await self.session.execute(mat_stmt)
            mat_rows = mat_result.all()

            materials_list = []
            for vm, catalog_name, m_unit in mat_rows:
                key = (ve.application_id, ve.phase, vm.material_id, vm.custom_name)
                permitted = phase_material_limits.get(key, 0.0)
                brought = total_brought_so_far.get(key, 0.0)
                unit = m_unit or vm.custom_unit or phase_material_units.get(key, "")

                materials_list.append(
                    {
                        "id": vm.id,
                        "material_name": catalog_name or vm.custom_name or "Unknown",
                        "quantity": vm.quantity,
                        "unit": unit,
                        "permitted_material_quantity": permitted,
                        "remaining_material_quantity": permitted - brought,
                    }
                )

            grouped_results.append(
                {
                    "id": ve.id,
                    "application_id": ve.application_id,
                    "token_number": token_number,
                    "vehicle_number": ve.vehicle_number,
                    "vehicle_type": ve.vehicle_type,
                    "entry_at": ve.entry_at,
                    "naka_incharge_name": incharge.name,
                    "has_dumping_photos": has_photos,
                    "materials": materials_list,
                    "media": ve.media,
                }
            )

        return grouped_results, total

    async def get_phase_material_summary(self, application_id: int, phase: int) -> dict:
        """Get material summary for a phase at the naka checkpoint.

        Returns dict with phase info and per-material allowed/brought/remaining.
        Validates application is TOKEN_GENERATED and phase exists.
        """
        # Verify application status
        application = await self.session.get(Application, application_id)
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")
        if application.status != ApplicationStatus.TOKEN_GENERATED:
            raise HTTPException(
                status_code=400,
                detail="This transport code is not currently active",
            )

        # Get phase record
        phase_stmt = select(ApprovedApplicationPhase).where(
            ApprovedApplicationPhase.application_id == application_id,
            ApprovedApplicationPhase.phase == phase,
        )
        phase_result = await self.session.execute(phase_stmt)
        phase_record = phase_result.scalar_one_or_none()
        if not phase_record:
            raise HTTPException(status_code=404, detail="Phase not found")

        # Check if active token has expired and update status
        from backend.schemas.response.application import TOKEN_VALIDITY_DAYS
        current_valid_till = phase_record.valid_till or (
            phase_record.activated_at + timedelta(days=TOKEN_VALIDITY_DAYS)
            if phase_record.activated_at
            else None
        )
        if (
            phase_record.status == ApplicationPhaseStatus.ACTIVE
            and current_valid_till
            and datetime.now() > current_valid_till
        ):
            phase_record.status = ApplicationPhaseStatus.EXPIRED
            await self.session.commit()

        # Get phase materials with material details (outer join for custom)
        pm_stmt = (
            select(ApplicationPhaseMaterial, Material)
            .outerjoin(Material, ApplicationPhaseMaterial.material_id == Material.id)
            .where(
                ApplicationPhaseMaterial.application_id == application_id,
                ApplicationPhaseMaterial.phase == phase,
            )
        )
        pm_result = await self.session.execute(pm_stmt)
        phase_materials = pm_result.all()

        # Sum brought quantities per material from naka entries
        brought_stmt = (
            select(
                VehicleMaterial.material_id,
                VehicleMaterial.custom_name,
                func.coalesce(func.sum(VehicleMaterial.quantity), 0).label(
                    "total_brought"
                ),
            )
            .select_from(VehicleEntry)
            .join(VehicleMaterial)
            .where(
                VehicleEntry.application_id == application_id,
                VehicleEntry.phase == phase,
            )
            .group_by(VehicleMaterial.material_id, VehicleMaterial.custom_name)
        )
        brought_result = await self.session.execute(brought_stmt)
        # Map using (material_id, custom_name) as key
        brought_map = {
            (row.material_id, row.custom_name): row.total_brought
            for row in brought_result
        }

        materials = []
        for pm, mat in phase_materials:
            key = (pm.material_id, pm.custom_name)
            brought = brought_map.get(key, 0)
            
            m_id = pm.material_id
            m_name = mat.name if mat else pm.custom_name
            m_unit = mat.unit if mat else pm.custom_unit
            
            materials.append(
                {
                    "material_id": m_id,
                    "custom_name": pm.custom_name,
                    "material_name": m_name,
                    "unit": m_unit,
                    "allowed_qty": pm.quantity,
                    "brought_qty": brought,
                    "remaining_qty": pm.quantity - brought,
                }
            )

        # Check active schedule for this phase
        sched_stmt = (
            select(VehicleSchedule)
            .where(
                VehicleSchedule.application_id == application_id,
                VehicleSchedule.phase == phase,
                VehicleSchedule.status == VehicleScheduleStatus.SCHEDULED,
            )
            .options(
                selectinload(VehicleSchedule.slot),
                selectinload(VehicleSchedule.vehicle_type),
            )
            .order_by(VehicleSchedule.schedule_date.asc())
        )
        sched_res = await self.session.execute(sched_stmt)
        active_sched = sched_res.scalars().first()

        schedule_info = None
        if active_sched:
            today_date = datetime.now().date()
            is_today = active_sched.schedule_date.date() == today_date
            schedule_info = {
                "schedule_id": active_sched.id,
                "schedule_code": active_sched.schedule_code,
                "schedule_date": active_sched.schedule_date.strftime("%Y-%m-%d"),
                "slot_name": active_sched.slot.name if active_sched.slot else "Custom Slot",
                "start_time": active_sched.slot.start_time if active_sched.slot else "",
                "end_time": active_sched.slot.end_time if active_sched.slot else "",
                "vehicle_number": active_sched.vehicle_number,
                "vehicle_type": active_sched.vehicle_type.name if active_sched.vehicle_type else None,
                "is_today": is_today,
                "status": active_sched.status.value,
            }

        return {
            "phase": phase_record.phase,
            "phase_status": phase_record.status,
            "materials": materials,
            "schedule_info": schedule_info,
        }


    # ── Phase management ──────────────────────────────────────────────────
    async def get_phases(self, application_id: int) -> list[ApprovedApplicationPhase]:
        """Get all phases for an application."""
        stmt = (
            select(ApprovedApplicationPhase)
            .where(ApprovedApplicationPhase.application_id == application_id)
            .options(
                selectinload(ApprovedApplicationPhase.utilization_proof).selectinload(
                    PhaseUtilizationProof.submitted_by
                )
            )
            .order_by(ApprovedApplicationPhase.phase)
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def complete_phase(
        self,
        application_id: int,
        phase_num: int,
        user_id: int,
        remarks: Optional[str] = None,
    ) -> SuccessResponse:
        """Mark a phase as COMPLETED, roll over remaining materials to next phase, and unlock next phase."""
        stmt = select(ApprovedApplicationPhase).where(
            ApprovedApplicationPhase.application_id == application_id,
            ApprovedApplicationPhase.phase == phase_num,
        )
        result = await self.session.execute(stmt)
        phase_record = result.scalar_one_or_none()
        if not phase_record:
            raise HTTPException(status_code=404, detail=f"Phase {phase_num} not found")
        if phase_record.status == ApplicationPhaseStatus.COMPLETED:
            raise HTTPException(
                status_code=400,
                detail=f"Phase {phase_num} is already COMPLETED",
            )
        if phase_record.status == ApplicationPhaseStatus.TERMINATED:
            raise HTTPException(
                status_code=400,
                detail=f"Phase {phase_num} is TERMINATED and cannot be completed",
            )

        # 1. Calculate consumed materials for this phase
        brought_stmt = (
            select(
                VehicleMaterial.material_id,
                VehicleMaterial.custom_name,
                func.coalesce(func.sum(VehicleMaterial.quantity), 0).label("total_brought"),
            )
            .select_from(VehicleEntry)
            .join(VehicleMaterial)
            .where(
                VehicleEntry.application_id == application_id,
                VehicleEntry.phase == phase_num,
            )
            .group_by(VehicleMaterial.material_id, VehicleMaterial.custom_name)
        )
        brought_res = await self.session.execute(brought_stmt)
        brought_map = {
            (row.material_id, row.custom_name): row.total_brought
            for row in brought_res
        }

        # 2. Fetch current phase allocated materials
        cur_pm_stmt = select(ApplicationPhaseMaterial).where(
            ApplicationPhaseMaterial.application_id == application_id,
            ApplicationPhaseMaterial.phase == phase_num,
        )
        cur_pm_res = await self.session.execute(cur_pm_stmt)
        cur_phase_materials = cur_pm_res.scalars().all()

        # Check if this is the final phase
        app_stmt = select(Application.num_stages).where(Application.id == application_id)
        app_res = await self.session.execute(app_stmt)
        total_phases = app_res.scalar() or 1
        is_final_phase = phase_num >= total_phases

        rolled_over_items = []
        if not is_final_phase:
            # 3. Check next phase allocated materials
            next_pm_stmt = select(ApplicationPhaseMaterial).where(
                ApplicationPhaseMaterial.application_id == application_id,
                ApplicationPhaseMaterial.phase == phase_num + 1,
            )
            next_pm_res = await self.session.execute(next_pm_stmt)
            next_pm_rows = next_pm_res.scalars().all()
            next_pm_map = {
                (pm.material_id, pm.custom_name): pm
                for pm in next_pm_rows
            }

            for pm in cur_phase_materials:
                consumed = brought_map.get((pm.material_id, pm.custom_name), 0)
                remaining = max(0, pm.quantity - int(consumed))

                if remaining > 0:
                    key = (pm.material_id, pm.custom_name)
                    if key in next_pm_map:
                        next_pm_map[key].quantity += remaining
                    else:
                        new_pm = ApplicationPhaseMaterial(
                            application_id=application_id,
                            phase=phase_num + 1,
                            material_id=pm.material_id,
                            custom_name=pm.custom_name,
                            custom_unit=pm.custom_unit,
                            quantity=remaining,
                        )
                        self.session.add(new_pm)
                        next_pm_map[key] = new_pm

                    label = pm.custom_name or f"Material #{pm.material_id}"
                    unit = pm.custom_unit or "units"
                    rolled_over_items.append(f"{remaining} {unit} of {label}")
                    # Adjust current phase allocation to consumed quantity
                    pm.quantity = int(consumed)
        else:
            # Final phase: cap allocation to consumed quantity so excess quota is closed
            for pm in cur_phase_materials:
                consumed = brought_map.get((pm.material_id, pm.custom_name), 0)
                pm.quantity = int(consumed)

        phase_record.status = ApplicationPhaseStatus.COMPLETED
        phase_record.completed_at = datetime.now()

        # Next phase remains PENDING until citizen submits utilization proof for this completed phase

        # Audit log
        log_remarks = remarks
        if not log_remarks:
            if is_final_phase:
                log_remarks = f"Final Phase {phase_num} token completed. Project material transit finalized."
            elif rolled_over_items:
                log_remarks = f"Phase {phase_num} token completed. Rolled over to Phase {phase_num + 1}: {', '.join(rolled_over_items)}."
            else:
                log_remarks = f"Phase {phase_num} token completed."

        self.session.add(
            ApplicationActionLog(
                application_id=application_id,
                action=WorkflowAction.APPROVE,
                from_status=ApplicationStatus.TOKEN_GENERATED,
                to_status=ApplicationStatus.TOKEN_GENERATED,
                performed_by=user_id,
                performed_at=datetime.now(),
                remarks=log_remarks,
                phase=phase_num,
            )
        )

        await self.session.commit()
        return SuccessResponse(message=f"Phase {phase_num} completed successfully")

    async def update_phase_status(
        self,
        application_id: int,
        phase_num: int,
        status: ApplicationPhaseStatus,
        user_id: int,
    ) -> SuccessResponse:
        """Manually update a phase's status (HOLD/TERMINATE/ACTIVATE)."""
        stmt = select(ApprovedApplicationPhase).where(
            ApprovedApplicationPhase.application_id == application_id,
            ApprovedApplicationPhase.phase == phase_num,
        )
        result = await self.session.execute(stmt)
        phase_record = result.scalar_one_or_none()
        if not phase_record:
            raise HTTPException(status_code=404, detail=f"Phase {phase_num} not found")

        if phase_record.status in (ApplicationPhaseStatus.TERMINATED, ApplicationPhaseStatus.COMPLETED):
            raise HTTPException(
                status_code=400,
                detail=f"Phase {phase_num} is {phase_record.status.value} and cannot be changed.",
            )

        old_status = phase_record.status
        phase_record.status = status

        if status == ApplicationPhaseStatus.ACTIVE and old_status != ApplicationPhaseStatus.ACTIVE:
            if phase_num > 1:
                prev_stmt = select(ApprovedApplicationPhase).where(
                    ApprovedApplicationPhase.application_id == application_id,
                    ApprovedApplicationPhase.phase == phase_num - 1,
                )
                prev_res = await self.session.execute(prev_stmt)
                prev_phase = prev_res.scalar_one_or_none()
                if prev_phase and prev_phase.status == ApplicationPhaseStatus.COMPLETED:
                    proof_stmt = select(PhaseUtilizationProof).where(
                        PhaseUtilizationProof.application_id == application_id,
                        PhaseUtilizationProof.phase == phase_num - 1,
                    )
                    proof_res = await self.session.execute(proof_stmt)
                    if not proof_res.scalar_one_or_none():
                        raise HTTPException(
                            status_code=400,
                            detail=f"Cannot activate Phase {phase_num}: Utilization proof for Phase {phase_num - 1} has not been submitted by user yet.",
                        )
            if not phase_record.activated_at:
                phase_record.activated_at = datetime.now()

        if status == ApplicationPhaseStatus.COMPLETED and old_status != ApplicationPhaseStatus.COMPLETED:
            if not phase_record.completed_at:
                phase_record.completed_at = datetime.now()

        # Audit log using a generic changed action
        self.session.add(
            ApplicationActionLog(
                application_id=application_id,
                action=WorkflowAction.APPROVE, # Generic action for log
                from_status=ApplicationStatus.TOKEN_GENERATED,
                to_status=ApplicationStatus.TOKEN_GENERATED,
                performed_by=user_id,
                performed_at=datetime.now(),
                remarks=f"Phase {phase_num} status changed from {old_status.value} to {status.value}",
                phase=phase_num,
            )
        )

        await self.session.commit()

        # Trigger SMS for specific phase status changes
        try:
            if status in (ApplicationPhaseStatus.WITHHELD, ApplicationPhaseStatus.TERMINATED):
                # We need the application's mobile number
                app_stmt = select(Application.mobile, Application.created_at).where(Application.id == application_id)
                app_res = await self.session.execute(app_stmt)
                app_row = app_res.one_or_none()
                
                if app_row:
                    year = app_row.created_at.year if app_row.created_at else datetime.now().year
                    token_number = f"TKN-{year}-{phase_record.id:03d}"
                    status_text = "put on hold" if status == ApplicationPhaseStatus.WITHHELD else "terminated"
                    await sms_service.send_token_sms(app_row.mobile, token_number, status_text)
        except Exception as e:
            print(f"Error sending phase status SMS: {e}")

        return SuccessResponse(message=f"Phase {phase_num} status updated to {status.value}")

    async def extend_token_validity(
        self,
        application_id: int,
        phase_num: int,
        user_id: int,
        remarks: Optional[str] = None,
    ) -> SuccessResponse:
        """Extend a token's validity by 30 days if it is active and expiring within the next 15 days."""
        from backend.schemas.response.application import TOKEN_VALIDITY_DAYS

        stmt = select(ApprovedApplicationPhase).where(
            ApprovedApplicationPhase.application_id == application_id,
            ApprovedApplicationPhase.phase == phase_num,
        )
        result = await self.session.execute(stmt)
        phase_record = result.scalar_one_or_none()
        if not phase_record:
            raise HTTPException(status_code=404, detail=f"Phase {phase_num} not found")

        if phase_record.status not in (ApplicationPhaseStatus.ACTIVE, ApplicationPhaseStatus.EXPIRED):
            raise HTTPException(
                status_code=400,
                detail=f"Only ACTIVE or EXPIRED tokens can be extended. Current status is {phase_record.status.value}",
            )

        now = datetime.now()
        current_valid_till = phase_record.valid_till or (
            phase_record.activated_at + timedelta(days=TOKEN_VALIDITY_DAYS)
            if phase_record.activated_at
            else None
        )

        is_already_expired = (
            phase_record.status == ApplicationPhaseStatus.EXPIRED
            or (current_valid_till is not None and current_valid_till < now)
        )

        if not is_already_expired:
            if not current_valid_till:
                raise HTTPException(
                    status_code=400,
                    detail="Token has not been activated yet or has no valid expiry date",
                )

            time_to_expiry = current_valid_till - now
            if time_to_expiry > timedelta(days=15):
                raise HTTPException(
                    status_code=400,
                    detail="Token validity can only be extended when expiring within the next 15 days",
                )

            # Extend by 30 days from current expiry date
            new_valid_till = current_valid_till + timedelta(days=30)
        else:
            # Token is expired: Revive validity by +30 days from now (T+30) and reactivate status
            new_valid_till = now + timedelta(days=30)
            phase_record.status = ApplicationPhaseStatus.ACTIVE

        phase_record.valid_till = new_valid_till

        # Audit log
        action_desc = "revived and extended by 30 days" if is_already_expired else "validity extended by 30 days"
        log_remarks = remarks or f"Phase {phase_num} token {action_desc} until {new_valid_till.strftime('%d %b %Y, %I:%M %p')}"
        self.session.add(
            ApplicationActionLog(
                application_id=application_id,
                action=WorkflowAction.APPROVE,
                from_status=ApplicationStatus.TOKEN_GENERATED,
                to_status=ApplicationStatus.TOKEN_GENERATED,
                performed_by=user_id,
                performed_at=datetime.now(),
                remarks=log_remarks,
                phase=phase_num,
            )
        )

        await self.session.commit()

        # Send token extension SMS notification to citizen
        try:
            app_stmt = select(Application).where(Application.id == application_id)
            app_res = await self.session.execute(app_stmt)
            app_obj = app_res.scalar_one_or_none()
            if app_obj and app_obj.mobile:
                act_year = phase_record.activated_at.year if phase_record.activated_at else (
                    app_obj.created_at.year if app_obj.created_at else now.year
                )
                token_num_str = f"TKN-{act_year}-{phase_record.id:03d}"
                formatted_expiry = new_valid_till.strftime("%d-%m-%Y")
                await sms_service.send_token_validity_extension_sms(
                    mobile=app_obj.mobile,
                    token_no=token_num_str,
                    expiry_date=formatted_expiry,
                )
        except Exception as e:
            print(f"Error sending token validity extension SMS: {e}")

        return SuccessResponse(
            message=f"Phase {phase_num} token validity successfully extended to {new_valid_till.strftime('%d %b %Y')}"
        )

    # ── Comment (enhanced) ────────────────────────────────────────────────
    async def comment_on_application(
        self,
        application_id: int,
        comment: str,
        user_id: int,
        comment_type: CommentType = CommentType.GENERAL,
        media_paths: Optional[list] = None,
    ) -> SuccessResponse:
        """Comment on application."""
        application = await self.session.get(Application, application_id)
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        self.session.add(
            ApplicationComment(
                application_id=application_id,
                comment=comment,
                comment_by=user_id,
                comment_type=comment_type,
                media_paths=media_paths,
                created_at=datetime.now(),
            )
        )

        # If application is in OBJECTED status and commenter is the respondent (citizen or objected role),
        # push a notification to the authority who raised the objection.
        if application.status == ApplicationStatus.OBJECTED:
            commenter = await self.session.get(User, user_id)
            if commenter:
                year = application.created_at.year if application.created_at else datetime.now().year
                app_number = f"APP-{year}-{application_id:05d}"
                is_citizen_owner = (application.user_id == user_id)
                
                # Check pending objections matching this respondent
                obj_stmt = select(ApplicationObjection).where(
                    ApplicationObjection.application_id == application_id,
                    ApplicationObjection.status == ObjectionStatus.PENDING,
                )
                obj_res = await self.session.execute(obj_stmt)
                for pending_obj in obj_res.scalars().all():
                    is_targeted = False
                    if is_citizen_owner and pending_obj.objected_to_role == UserRole.CITIZEN:
                        is_targeted = True
                    elif pending_obj.objected_to_role == commenter.role:
                        is_targeted = True

                    if is_targeted and pending_obj.objected_by_id and pending_obj.objected_by_id != user_id:
                        responder_name = commenter.name or commenter.role.value
                        self.session.add(
                            Notification(
                                user_id=pending_obj.objected_by_id,
                                application_id=application_id,
                                title="Objection Response Received",
                                message=f"{responder_name} responded to objection on application {app_number}.",
                                is_read=False,
                                created_at=datetime.now(),
                            )
                        )

        await self.session.commit()
        return SuccessResponse(message="Comment added successfully")

    # ── Token queries ─────────────────────────────────────────────────────
    async def _build_token_list_dicts(
        self, phases: list[ApprovedApplicationPhase]
    ) -> list[dict]:
        """Build lightweight token dicts for the listing table.

        Returns only the 5 columns shown in the token list screen:
        transport_code, token_number, application_number,
        remaining_quantity_pct, valid_till, status.
        """
        from backend.core.transport_code import encode_transport_code
        from backend.schemas.response.application import TOKEN_VALIDITY_DAYS

        if not phases:
            return []

        # Gather all application_ids
        app_ids = list({p.application_id for p in phases})

        # Bulk-fetch phase materials
        pm_stmt = select(ApplicationPhaseMaterial).where(
            ApplicationPhaseMaterial.application_id.in_(app_ids)
        )
        pm_result = await self.session.execute(pm_stmt)
        pm_rows = list(pm_result.scalars().all())

        # Index: (app_id, phase) -> total approved qty
        pm_map: dict[tuple[int, int], int] = {}
        for pm in pm_rows:
            key = (pm.application_id, pm.phase)
            pm_map[key] = pm_map.get(key, 0) + pm.quantity

        # Bulk-fetch consumed quantities from vehicle_entries
        brought_stmt = (
            select(
                VehicleEntry.application_id,
                VehicleEntry.phase,
                func.coalesce(func.sum(VehicleMaterial.quantity), 0).label(
                    "total_brought"
                ),
            )
            .select_from(VehicleEntry)
            .join(VehicleMaterial)
            .where(VehicleEntry.application_id.in_(app_ids))
            .group_by(VehicleEntry.application_id, VehicleEntry.phase)
        )
        brought_result = await self.session.execute(brought_stmt)
        brought_map: dict[tuple[int, int], int] = {}
        for row in brought_result:
            brought_map[(row.application_id, row.phase)] = row.total_brought

        # Bulk-fetch applicant name and mobile to avoid lazy-loading phase_rec.application
        app_stmt = select(Application.id, Application.applicant_name, Application.mobile).where(
            Application.id.in_(app_ids)
        )
        app_result = await self.session.execute(app_stmt)
        app_map: dict[int, tuple[str, str]] = {
            row.id: (row.applicant_name or "", row.mobile or "") for row in app_result
        }

        # Bulk-fetch utilization proof existence for all app_ids
        proof_stmt = select(
            PhaseUtilizationProof.application_id, PhaseUtilizationProof.phase
        ).where(PhaseUtilizationProof.application_id.in_(app_ids))
        proof_result = await self.session.execute(proof_stmt)
        proof_set = {(row.application_id, row.phase) for row in proof_result}

        tokens: list[dict] = []
        for phase_rec in phases:
            key = (phase_rec.application_id, phase_rec.phase)
            year = (
                phase_rec.activated_at.year
                if phase_rec.activated_at
                else datetime.now().year
            )
            token_number = f"TKN-{year}-{phase_rec.id:03d}"
            application_number = f"APP-{year}-{phase_rec.application_id:05d}"

            valid_till = None
            if phase_rec.valid_till:
                valid_till = phase_rec.valid_till
            elif phase_rec.activated_at:
                valid_till = phase_rec.activated_at + timedelta(
                    days=TOKEN_VALIDITY_DAYS
                )

            total_approved = pm_map.get(key, 0)
            total_brought = brought_map.get(key, 0)
            remaining_pct = None
            if total_approved > 0:
                remaining_pct = round(
                    ((total_approved - total_brought) / total_approved) * 100, 1
                )

            token_status = phase_rec.status
            if (
                phase_rec.status == ApplicationPhaseStatus.ACTIVE
                and valid_till
                and datetime.now() > valid_till
            ):
                token_status = ApplicationPhaseStatus.EXPIRED

            transport_code = encode_transport_code(
                phase_rec.application_id, phase_rec.phase
            )

            has_proof = key in proof_set
            applicant_name, mobile = app_map.get(phase_rec.application_id, ("", ""))

            tokens.append(
                {
                    "transport_code": transport_code,
                    "token_number": token_number,
                    "application_number": application_number,
                    "phase": phase_rec.phase,
                    "remaining_quantity_pct": remaining_pct,
                    "valid_till": valid_till,
                    "status": token_status,
                    "has_utilization_proof": has_proof,
                    "applicant_name": applicant_name,
                    "mobile": mobile,
                }
            )

        return tokens

    async def get_token_detail(self, application_id: int, phase: int) -> dict:
        """Build a full token-detail dict for a single phase.

        Includes application info, authority info, material summary,
        and vehicle (naka) entries — everything shown on the
        Token Detail screen.
        """
        from backend.core.transport_code import encode_transport_code
        from backend.schemas.response.application import TOKEN_VALIDITY_DAYS
        from backend.dbmodels.user import User
        from backend.dbmodels.master import Ward

        # ── Phase record ──────────────────────────────────────────────
        phase_stmt = select(ApprovedApplicationPhase).where(
            ApprovedApplicationPhase.application_id == application_id,
            ApprovedApplicationPhase.phase == phase,
        )
        phase_result = await self.session.execute(phase_stmt)
        phase_rec = phase_result.scalar_one_or_none()
        if not phase_rec:
            raise HTTPException(status_code=404, detail="Token not found")

        # Auto-update status to EXPIRED if past validity
        current_valid_till = phase_rec.valid_till or (
            phase_rec.activated_at + timedelta(days=TOKEN_VALIDITY_DAYS)
            if phase_rec.activated_at
            else None
        )
        if (
            phase_rec.status == ApplicationPhaseStatus.ACTIVE
            and current_valid_till
            and datetime.now() > current_valid_till
        ):
            phase_rec.status = ApplicationPhaseStatus.EXPIRED
            await self.session.commit()

        # ── Application record ────────────────────────────────────────
        app_stmt = (
            select(Application)
            .where(Application.id == application_id)
            .options(
                selectinload(Application.approvals).selectinload(
                    ApplicationApproval.approver
                ),
            )
        )
        app_result = await self.session.execute(app_stmt)
        application = app_result.scalar_one_or_none()
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        # ── Formatted numbers ─────────────────────────────────────────
        year = (
            phase_rec.activated_at.year
            if phase_rec.activated_at
            else datetime.now().year
        )
        token_number = f"TKN-{year}-{phase_rec.id:03d}"
        application_number = f"APP-{year}-{application_id:05d}"

        valid_till = None
        if phase_rec.valid_till:
            valid_till = phase_rec.valid_till
        elif phase_rec.activated_at:
            valid_till = phase_rec.activated_at + timedelta(days=TOKEN_VALIDITY_DAYS)

        transport_code = encode_transport_code(application_id, phase)

        # ── Authority info ────────────────────────────────────────────
        # Find who generated the tokens (GENERATE_TOKENS action approval)
        issued_by = None
        issued_on = phase_rec.activated_at
        for approval in application.approvals:
            if approval.action == WorkflowAction.GENERATE_TOKENS:
                # Build label like "Nodal Officer (Ward 3)"
                approver_name = (
                    approval.approver.name if approval.approver else "Unknown"
                )
                ward_label = ""
                if application.ward_id:
                    ward_stmt = select(Ward).where(Ward.id == application.ward_id)
                    ward_res = await self.session.execute(ward_stmt)
                    ward = ward_res.scalar_one_or_none()
                    if ward:
                        ward_label = f" ({ward.name})"
                issued_by = f"{approver_name}{ward_label}"
                issued_on = approval.approved_at
                break

        token_generated_from = (
            f"Approved {application.type.value.capitalize()} Application"
        )

        # ── Phase materials with consumed quantities ──────────────────
        pm_stmt = (
            select(ApplicationPhaseMaterial, Material)
            .outerjoin(Material, ApplicationPhaseMaterial.material_id == Material.id)
            .where(
                ApplicationPhaseMaterial.application_id == application_id,
                ApplicationPhaseMaterial.phase == phase,
            )
        )
        pm_result = await self.session.execute(pm_stmt)
        phase_materials = pm_result.all()

        brought_stmt = (
            select(
                VehicleMaterial.material_id,
                VehicleMaterial.custom_name,
                func.coalesce(func.sum(VehicleMaterial.quantity), 0).label(
                    "total_brought"
                ),
            )
            .select_from(VehicleEntry)
            .join(VehicleMaterial)
            .where(
                VehicleEntry.application_id == application_id,
                VehicleEntry.phase == phase,
            )
            .group_by(VehicleMaterial.material_id, VehicleMaterial.custom_name)
        )
        brought_result = await self.session.execute(brought_stmt)
        # Map using (material_id, custom_name) as key
        brought_map = {
            (row.material_id, row.custom_name): row.total_brought
            for row in brought_result
        }

        materials_list = []
        total_approved = 0
        total_remaining = 0
        for pm, mat in phase_materials:
            key = (pm.material_id, pm.custom_name)
            brought = brought_map.get(key, 0)
            remaining = pm.quantity - brought
            total_approved += pm.quantity
            total_remaining += remaining

            m_id = pm.material_id
            m_name = mat.name if mat else pm.custom_name
            m_unit = mat.unit if mat else pm.custom_unit

            materials_list.append(
                {
                    "material_id": m_id,
                    "custom_name": pm.custom_name,
                    "custom_unit": pm.custom_unit,
                    "material_name": m_name,
                    "unit": m_unit,
                    "approved_quantity": pm.quantity,
                    "consumed_quantity": brought,
                    "remaining_quantity": remaining,
                }
            )

        remaining_pct = None
        if total_approved > 0:
            remaining_pct = round((total_remaining / total_approved) * 100, 1)

        # ── Vehicle entries (naka entries) ────────────────────────────
        from backend.services.storage import generate_signed_file_url

        naka_stmt = (
            select(VehicleEntry, Material, VehicleMaterial)
            .select_from(VehicleEntry)
            .join(VehicleMaterial)
            .outerjoin(Material, VehicleMaterial.material_id == Material.id)
            .where(
                VehicleEntry.application_id == application_id,
                VehicleEntry.phase == phase,
            )
            .order_by(VehicleEntry.entry_at.desc())
        )
        naka_result = await self.session.execute(naka_stmt)
        vehicle_entries = []
        for entry, mat, vmat in naka_result.all():
            access_urls = {}
            if entry.media:
                plate = entry.media.get("vehicle_plate")
                if plate:
                    access_urls["vehicle_plate"] = generate_signed_file_url(plate)

                proofs = entry.media.get("entry_proofs", [])
                if proofs:
                    access_urls["entry_proofs"] = [
                        generate_signed_file_url(p) for p in proofs if p
                    ]

            m_name = mat.name if mat else vmat.custom_name
            m_unit = mat.unit if mat else vmat.custom_unit

            vehicle_entries.append(
                {
                    "id": entry.id,
                    "vehicle_number": entry.vehicle_number,
                    "material_id": vmat.material_id,
                    "custom_name": vmat.custom_name,
                    "material_name": m_name,
                    "material_unit": m_unit,
                    "quantity_entered": vmat.quantity,
                    "entry_at": entry.entry_at,
                    "remarks": entry.remarks,
                    "media": entry.media,
                    "access_urls": access_urls,
                }
            )

        return {
            "token_id": phase_rec.id,
            "transport_code": transport_code,
            "token_number": token_number,
            "phase": phase_rec.phase,

            "status": phase_rec.status,
            "valid_from": phase_rec.activated_at,
            "valid_till": valid_till,
            "application_id": application_id,
            "application_number": application_number,
            "applicant_name": application.applicant_name,
            "property_address": application.property_address,
            "property_usage": application.property_usage,
            "application_type": application.type,
            "total_phases": application.num_stages or 1,
            "authority": {
                "issued_by": issued_by,
                "issued_on": issued_on,
                "token_generated_from": token_generated_from,
            },
            "materials": materials_list,
            "remaining_quantity_pct": remaining_pct,
            "vehicle_entries": vehicle_entries,
        }

    async def get_tokens(
        self,
        user_id: Optional[int] = None,
        status_filter: Optional[str] = None,
        search: Optional[str] = None,
        offset: int = 0,
        limit: int = 10,
    ) -> tuple[list[dict], int]:
        """Get all tokens (phases) with optional user_id filtering.

        Supports filtering by phase status and searching by token/application number.
        """
        # Fetch phases
        stmt = (
            select(ApprovedApplicationPhase)
            .options(joinedload(ApprovedApplicationPhase.application))
            .join(
                Application, ApprovedApplicationPhase.application_id == Application.id
            )
            .order_by(ApprovedApplicationPhase.id.desc())
        )
        if user_id is not None:
            stmt = stmt.where(Application.user_id == user_id)

        if status_filter:
            try:
                phase_status = ApplicationPhaseStatus(status_filter)
                stmt = stmt.where(ApprovedApplicationPhase.status == phase_status)
            except ValueError:
                pass  # ignore invalid status filter

        # Load all (Search happens in memory due to complex generated fields in build_token_list_dicts)
        result = await self.session.execute(stmt)
        phases = list(result.scalars().all())

        # Build lightweight token dicts for listing
        tokens = await self._build_token_list_dicts(phases)

        # Search filter (on token_number, application_number, applicant_name, or mobile)
        if search:
            search_lower = search.lower()
            tokens = [
                t
                for t in tokens
                if search_lower in t["token_number"].lower()
                or search_lower in t["application_number"].lower()
                or search_lower in (t["applicant_name"] or "").lower()
                or search_lower in (t["mobile"] or "").lower()
            ]

        # Paginate
        return tokens[offset : offset + limit], len(tokens)

    async def get_application_tokens(self, application_id: int) -> list[dict]:
        """Get all tokens (phases) for a single application with material summaries."""
        stmt = (
            select(ApprovedApplicationPhase)
            .options(joinedload(ApprovedApplicationPhase.application))
            .where(ApprovedApplicationPhase.application_id == application_id)
            .order_by(ApprovedApplicationPhase.phase)
        )
        result = await self.session.execute(stmt)
        phases = list(result.scalars().all())
        return await self._build_token_list_dicts(phases)

    async def verify_toll_plaza_entry(
        self, application_id: int, phase: int, vehicle_number: str
    ) -> dict:
        """Verify the latest Naka vehicle entry at the toll plaza."""
        import re
        normalized_vehicle = re.sub(r'[^A-Z0-9]', '', vehicle_number.upper())

        stmt = (
            select(VehicleEntry)
            .where(
                VehicleEntry.application_id == application_id,
                VehicleEntry.phase == phase,
            )
            .order_by(VehicleEntry.entry_at.desc())
        )
        result = await self.session.execute(stmt)
        entries = result.scalars().all()

        matched_entry = None
        for entry in entries:
            entry_norm = re.sub(r'[^A-Z0-9]', '', (entry.vehicle_number or "").upper())
            if entry_norm == normalized_vehicle:
                matched_entry = entry
                break

        if not matched_entry:
            raise HTTPException(
                status_code=404,
                detail=f"No Naka vehicle entry found for vehicle {vehicle_number}"
            )

        if matched_entry.plaza_verified_at is not None:
            raise HTTPException(
                status_code=400,
                detail=f"Naka entry for vehicle {vehicle_number} has already been verified at the Toll Plaza"
            )

        now = datetime.now()
        if now - matched_entry.entry_at > timedelta(hours=2):
            raise HTTPException(
                status_code=400,
                detail="Naka verification window has expired (validity is 2 hours from checkpoint entry)"
            )

        matched_entry.plaza_verified_at = now
        await self.session.flush()
        await self.session.commit()

        materials_stmt = (
            select(VehicleMaterial)
            .where(VehicleMaterial.vehicle_entry_id == matched_entry.id)
        )
        mat_result = await self.session.execute(materials_stmt)
        vehicle_materials = mat_result.scalars().all()

        materials_list = []
        for vm in vehicle_materials:
            m_name = vm.custom_name
            m_unit = vm.custom_unit
            if vm.material_id:
                mat = await self.session.get(Material, vm.material_id)
                if mat:
                    m_name = mat.name
                    m_unit = mat.unit
            materials_list.append({
                "material_id": vm.material_id,
                "material_name": m_name or "Unknown",
                "unit": m_unit or "Units",
                "quantity": vm.quantity
            })

        # Retrieve phase record for formatted token number (TKN-YYYY-ID)
        phase_stmt = (
            select(ApprovedApplicationPhase)
            .where(
                ApprovedApplicationPhase.application_id == application_id,
                ApprovedApplicationPhase.phase == phase,
            )
        )
        phase_res = await self.session.execute(phase_stmt)
        phase_rec = phase_res.scalar_one_or_none()

        if phase_rec and hasattr(phase_rec, "id") and isinstance(phase_rec.id, int):
            year = (
                phase_rec.activated_at.year
                if phase_rec.activated_at and hasattr(phase_rec.activated_at, "year")
                else datetime.now().year
            )
            token_number = f"TKN-{year}-{phase_rec.id:03d}"
        elif phase_rec and hasattr(phase_rec, "id"):
            token_number = f"TKN-{datetime.now().year}-{str(phase_rec.id).zfill(3)}"
        else:
            token_number = f"TKN-{datetime.now().year}-{phase:03d}"

        return {
            "verified": True,
            "token_number": token_number,
            "naka_entry_id": matched_entry.id,
            "vehicle_number": matched_entry.vehicle_number,
            "entry_at": matched_entry.entry_at,
            "verified_at": matched_entry.plaza_verified_at,
            "materials": materials_list
        }

    async def submit_phase_utilization_proof(
        self,
        application_id: int,
        phase_num: int,
        user_id: int,
        data: PhaseUtilizationProofCreate,
    ) -> PhaseUtilizationProofResponse:
        """Submit citizen self-assessment and photos as utilization proof for a phase."""
        # 1. Verify application exists
        app_stmt = (
            select(Application)
            .where(Application.id == application_id)
            .options(*_APPLICATION_LOAD_OPTIONS)
        )
        app_res = await self.session.execute(app_stmt)
        application = app_res.scalar_one_or_none()
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        # 2. Verify phase exists
        phase_rec = next((p for p in application.phases if p.phase == phase_num), None)
        if not phase_rec:
            raise HTTPException(status_code=404, detail=f"Phase {phase_num} not found")

        # 3. Check existing proof or create
        existing_stmt = select(PhaseUtilizationProof).where(
            PhaseUtilizationProof.application_id == application_id,
            PhaseUtilizationProof.phase == phase_num,
        )
        existing_res = await self.session.execute(existing_stmt)
        proof = existing_res.scalar_one_or_none()

        if proof:
            proof.work_completion_details = data.work_completion_details
            proof.completion_percentage = data.completion_percentage
            proof.declaration_accepted = data.declaration_accepted
            proof.remarks = data.remarks
            proof.photos = data.photos or proof.photos
            proof.submitted_by_id = user_id
            proof.submitted_at = datetime.now()
        else:
            proof = PhaseUtilizationProof(
                application_id=application_id,
                phase=phase_num,
                work_completion_details=data.work_completion_details,
                completion_percentage=data.completion_percentage,
                declaration_accepted=data.declaration_accepted,
                remarks=data.remarks,
                photos=data.photos or [],
                submitted_by_id=user_id,
                submitted_at=datetime.now(),
            )
            self.session.add(proof)

        # Audit log
        self.session.add(
            ApplicationActionLog(
                application_id=application_id,
                action=WorkflowAction.APPROVE,
                from_status=application.status,
                to_status=application.status,
                performed_by=user_id,
                performed_at=datetime.now(),
                remarks=f"Citizen submitted Phase {phase_num} utilization proof ({data.completion_percentage or 100}% progress reported)",
                phase=phase_num,
            )
        )

        await self.session.commit()
        await self.session.refresh(proof)

        # Re-fetch with submitted_by relationship loaded
        stmt = (
            select(PhaseUtilizationProof)
            .where(PhaseUtilizationProof.id == proof.id)
            .options(joinedload(PhaseUtilizationProof.submitted_by))
        )
        res = await self.session.execute(stmt)
        full_proof = res.scalar_one()

        return PhaseUtilizationProofResponse.model_validate(full_proof)

    async def get_phase_utilization_proof(
        self, application_id: int, phase_num: int
    ) -> Optional[PhaseUtilizationProofResponse]:
        stmt = (
            select(PhaseUtilizationProof)
            .where(
                PhaseUtilizationProof.application_id == application_id,
                PhaseUtilizationProof.phase == phase_num,
            )
            .options(joinedload(PhaseUtilizationProof.submitted_by))
        )
        res = await self.session.execute(stmt)
        proof = res.scalar_one_or_none()
        if not proof:
            return None
        return PhaseUtilizationProofResponse.model_validate(proof)


async def get_application_dao(
    session: AsyncSession = Depends(get_db),
) -> ApplicationDAO:
    """..."""
    return ApplicationDAO(session)
