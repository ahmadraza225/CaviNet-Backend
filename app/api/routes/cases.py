"""CT upload and cases (M-04, M-08). Doctor role only (section 9.3)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request, Response, status
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from app.api.deps import DbSession, DoctorUser, require_doctor
from app.core.clock import utcnow
from app.core.config import get_settings
from app.models import AuditAction, Case, Patient, User
from app.schemas.cases import (
    CaseComparisonOut,
    CaseOut,
    ComparisonScanOut,
    DoctorAssessmentIn,
    DoctorAssessmentOut,
    ResultOut,
)
from app.services import audit, report, results, storage, uploads
from app.services import cases as cases_service
from app.services import comparisons as comparisons_service
from app.services import patients as patients_service
from app.services.errors import Conflict, NotFound
from app.services.uploads import StagedUpload

router = APIRouter(tags=["cases"], dependencies=[Depends(require_doctor)])


def case_out(db, case: Case) -> CaseOut:
    patient = db.get(Patient, case.patient_id)
    uploader = db.get(User, case.uploaded_by_id) if case.uploaded_by_id else None
    return CaseOut.from_case(case, patient, uploader.full_name if uploader else None)


def _assert_assigned(patient: Patient, doctor: User) -> None:
    if patient.assigned_doctor_id != doctor.id:
        raise NotFound("Patient not found.")


def _case_for_doctor(db, case_id: uuid.UUID, doctor: User) -> Case:
    case = cases_service.get_or_404(db, case_id)
    patient = db.get(Patient, case.patient_id)
    if patient is None or patient.assigned_doctor_id != doctor.id:
        raise NotFound("Case not found.")
    return case


def _create_and_process(db, doctor: User, patient: Patient, staged: StagedUpload) -> CaseOut:
    case = cases_service.create_case(db, doctor, patient, staged)
    cases_service.process_upload(db, case, staged)
    return case_out(db, case)


@router.post(
    "/patients/{patient_id}/cases", response_model=CaseOut, status_code=status.HTTP_201_CREATED
)
async def upload_scan(
    patient_id: uuid.UUID, request: Request, doctor: DoctorUser, db: DbSession
) -> CaseOut:
    """FR-04.1: one .zip, or one or more .dcm files, as multipart/form-data (field "files").

    The files are streamed to a staging folder, checked (FR-04.2, FR-04.3), de-identified
    and stored (FR-04.4, FR-04.5), and the analysis is queued (FR-04.6). The response is the
    new case: status "queued", or "failed" with the reason. The staged originals are deleted
    before the response is sent.
    """
    patient = await run_in_threadpool(patients_service.get_or_404, db, patient_id)
    _assert_assigned(patient, doctor)
    staging = await run_in_threadpool(storage.new_staging_dir)
    try:
        staged = await uploads.receive(request, staging, get_settings().max_upload_bytes)
        return await run_in_threadpool(_create_and_process, db, doctor, patient, staged)
    finally:
        await run_in_threadpool(storage.remove_paths, [staging])


@router.get("/cases/{case_id}", response_model=CaseOut)
def get_case(case_id: uuid.UUID, _: DoctorUser, db: DbSession) -> CaseOut:
    """The case with its status timeline (FR-08.1), scan details and result."""
    return case_out(db, _case_for_doctor(db, case_id, _))


@router.get("/cases/{case_id}/result", response_model=ResultOut)
def get_result(case_id: uuid.UUID, doctor: DoctorUser, db: DbSession) -> ResultOut:
    """FR-06.1 to FR-06.3: class, probability, confidence, band, explanation, validated
    performance, disclaimer and the DEMO banner (FR-05.6). Viewing is audited (FR-09.2)."""
    case = _case_for_doctor(db, case_id, doctor)
    result = results.result_for(case, db.get(Patient, case.patient_id))
    audit.record(
        db, AuditAction.RESULT_VIEWED, actor=doctor, target_type="case", target_id=str(case.id)
    )
    db.commit()
    return result


@router.get("/cases/{case_id}/comparison", response_model=CaseComparisonOut)
def get_case_comparison(case_id: uuid.UUID, doctor: DoctorUser, db: DbSession) -> CaseComparisonOut:
    """Compare this completed scan with the latest earlier completed scan of this patient."""
    current = _case_for_doctor(db, case_id, doctor)
    if current.status != "completed" or current.probability_tb is None or current.result_is_stub:
        raise Conflict("Comparison is available after a real AI analysis has completed.")

    previous = comparisons_service.latest_previous_completed_case(db, current)

    def scan_out(case: Case) -> ComparisonScanOut:
        return ComparisonScanOut(
            case_id=case.id,
            study_date=case.study_date,
            uploaded_at=case.created_at,
            completed_at=case.completed_at,
            predicted_class=case.result_label or "Unknown",
            probability_tb_pct=round(float(case.probability_tb) * 100, 1),
            model_version=case.model_version,
            is_demo=case.model_is_demo,
            doctor_feedback=case.doctor_feedback,
            doctor_name=comparisons_service.doctor_name_for(db, case),
            reviewed_at=case.reviewed_at,
        )

    current_out = scan_out(current)
    previous_out = scan_out(previous) if previous else None
    comparable = bool(
        previous
        and current.model_version
        and previous.model_version == current.model_version
        and previous.model_is_demo == current.model_is_demo
    )
    delta = (
        round(current_out.probability_tb_pct - previous_out.probability_tb_pct, 1)
        if previous_out and comparable
        else None
    )
    note = None
    if previous_out is None:
        note = "No earlier completed CT scan with a valid AI result was found for this patient."
    elif not comparable:
        note = (
            "The scans were analysed with different or unrecorded model versions. "
            "Probabilities are shown, but their change is not calculated."
        )
    audit.record(
        db,
        AuditAction.RESULT_VIEWED,
        actor=doctor,
        target_type="case",
        target_id=str(current.id),
        details={
            "view": "longitudinal_comparison",
            "previous_case_id": str(previous.id) if previous else None,
        },
    )
    db.commit()
    return CaseComparisonOut(
        patient_id=current.patient_id,
        previous=previous_out,
        current=current_out,
        probability_change_points=delta,
        comparable_models=comparable,
        comparison_note=note,
    )


@router.get("/cases/{case_id}/assessment", response_model=DoctorAssessmentOut)
def get_doctor_assessment(
    case_id: uuid.UUID, doctor: DoctorUser, db: DbSession
) -> DoctorAssessmentOut:
    """Return the saved doctor assessment for this case, if one exists."""
    case = _case_for_doctor(db, case_id, doctor)
    reviewer = db.get(User, case.reviewed_by_id) if case.reviewed_by_id else None
    return DoctorAssessmentOut(
        feedback=case.doctor_feedback,
        doctor_name=reviewer.full_name if reviewer else None,
        reviewed_at=case.reviewed_at,
    )


@router.put("/cases/{case_id}/assessment", response_model=DoctorAssessmentOut)
def save_doctor_assessment(
    case_id: uuid.UUID,
    payload: DoctorAssessmentIn,
    doctor: DoctorUser,
    db: DbSession,
) -> DoctorAssessmentOut:
    """Create or update the signed-in doctor's assessment for a case."""
    case = _case_for_doctor(db, case_id, doctor)
    if case.status != "completed":
        raise Conflict("Doctor assessment can only be added to a completed case.")
    case.doctor_feedback = payload.feedback
    case.reviewed_by_id = doctor.id
    case.reviewed_at = utcnow()
    audit.record(
        db,
        AuditAction.DOCTOR_ASSESSMENT_SAVED,
        actor=doctor,
        target_type="case",
        target_id=str(case.id),
        details={"feedback_length": len(payload.feedback)},
    )
    db.commit()
    db.refresh(case)
    return DoctorAssessmentOut(
        feedback=case.doctor_feedback,
        doctor_name=doctor.full_name,
        reviewed_at=case.reviewed_at,
    )


@router.get(
    "/cases/{case_id}/report",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}, "description": "The PDF report."}},
)
def download_report(
    case_id: uuid.UUID,
    doctor: DoctorUser,
    db: DbSession,
    tz: Annotated[
        str | None,
        Query(max_length=64, description="IANA time zone for the report date, e.g. Asia/Karachi"),
    ] = None,
) -> Response:
    """FR-07.1, FR-07.2: the diagnostic PDF report of a completed case. It is generated on
    each download and never stored (NFR-3). Downloads are audited (FR-07.3)."""
    case = _case_for_doctor(db, case_id, doctor)
    patient = db.get(Patient, case.patient_id)
    result = results.result_for(case, patient)
    if case.reviewed_by_id:
        reviewer = db.get(User, case.reviewed_by_id)
        case._reviewer_name = reviewer.full_name if reviewer else None
    previous_case = comparisons_service.latest_previous_completed_case(db, case)
    previous_doctor_name = (
        comparisons_service.doctor_name_for(db, previous_case) if previous_case else None
    )
    pdf, filename = report.report_for(
        case,
        patient,
        result,
        doctor.full_name,
        report.timezone_or_utc(tz),
        previous_case=previous_case,
        previous_doctor_name=previous_doctor_name,
    )
    audit.record(
        db, AuditAction.REPORT_DOWNLOADED, actor=doctor, target_type="case", target_id=str(case.id)
    )
    db.commit()
    return Response(
        pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/cases/{case_id}/heatmaps/{index}", response_class=FileResponse)
def get_heatmap(
    case_id: uuid.UUID,
    doctor: DoctorUser,
    db: DbSession,
    index: int = Path(ge=0, le=999),
) -> FileResponse:
    """FR-11.2: the heatmap overlay (transparent PNG) of preview slice `index`."""
    case = _case_for_doctor(db, case_id, doctor)
    return FileResponse(
        results.heatmap_path(case, index),
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.get("/cases/{case_id}/previews/{index}", response_class=FileResponse)
def get_preview(
    case_id: uuid.UUID,
    doctor: DoctorUser,
    db: DbSession,
    index: int = Path(ge=0, le=999),
) -> FileResponse:
    """FR-06.4: one of the 48 lung-window slices (PNG), 0 = nearest the head."""
    case = _case_for_doctor(db, case_id, doctor)
    return FileResponse(
        results.preview_path(case, index),
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=3600"},
    )
