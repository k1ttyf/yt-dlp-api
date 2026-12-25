"""Job status, cancellation, and file download API endpoints.

This module implements requirement 15: Job Status Tracking.
- GET /api/v1/jobs/{job_id}
- GET /api/v1/jobs/{job_id}/file
- POST /api/v1/jobs/{job_id}/cancel
- POST /api/v1/cancel
"""

from pathlib import Path
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse

from app.api.schemas import CancelJobRequest, JobCancelResponse, JobStatusResponse
from app.middleware.auth import require_api_key
from app.models.job import JobStatus
from app.services.download_queue import DownloadQueue
from app.services.download_worker import DownloadWorker
from app.services.job_service import JobNotCancellableError, JobNotFoundError, JobService

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1", tags=["jobs"])


# Dependency placeholders (to be configured in main app)
async def get_job_service() -> JobService:
    """Get job service instance."""
    raise NotImplementedError("Job service dependency not configured")


async def get_download_queue() -> DownloadQueue:
    """Get download queue instance."""
    raise NotImplementedError("Download queue dependency not configured")


async def get_download_worker() -> DownloadWorker:
    """Get download worker instance."""
    raise NotImplementedError("Download worker dependency not configured")


@router.get(
    "/jobs/{job_id}",
    response_model=JobStatusResponse,
    dependencies=[Depends(require_api_key)],
    responses={
        404: {"description": "Job not found"},
        500: {"description": "Server error"},
    },
)
async def get_job_status(
    job_id: str,
    job_service: JobService = Depends(get_job_service),  # noqa: B008
    download_queue: DownloadQueue = Depends(get_download_queue),  # noqa: B008
) -> Any:
    """
    Get job status.

    Returns the current status of a download job including:
    - Status (pending, processing, retrying, completed, failed)
    - Progress percentage (0-100)
    - Queue position (if pending)
    - File path and size (if completed)
    - Error message (if failed)

    Args:
        job_id: Job unique identifier
        job_service: Job service instance
        download_queue: Download queue instance

    Returns:
        Job status information

    Raises:
        HTTPException: If job is not found
    """
    logger.debug("job_status_requested", job_id=job_id)

    try:
        job = job_service.get_job_or_raise(job_id)
    except JobNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "JOB_NOT_FOUND",
                "message": f"Job not found: {job_id}",
            },
        )

    # Get queue position if job is pending
    queue_position = None
    if job.status == JobStatus.PENDING:
        followed_id = job.params.get("followed_job_id")
        lookup_id = followed_id if isinstance(followed_id, str) and followed_id else job_id
        queue_position = download_queue.get_queue_position(lookup_id)

    response = JobStatusResponse(
        job_id=job.job_id,
        status=job.status.value,
        url=job.url,
        progress=job.progress,
        retry_count=job.retry_count,
        error_message=job.error_message,
        file_path=job.file_path,
        file_size=job.file_size,
        duration=job.duration,
        created_at=job.created_at.isoformat(),
        started_at=job.started_at.isoformat() if job.started_at else None,
        completed_at=job.completed_at.isoformat() if job.completed_at else None,
        queue_position=queue_position or job.queue_position,
    )

    logger.debug(
        "job_status_retrieved",
        job_id=job_id,
        status=job.status.value,
    )

    return response


@router.get(
    "/jobs/{job_id}/file",
    dependencies=[Depends(require_api_key)],
    responses={
        200: {"description": "File download"},
        404: {"description": "Job or file not found"},
    },
)
async def download_job_file(
    job_id: str,
    job_service: JobService = Depends(get_job_service),  # noqa: B008
) -> FileResponse:
    """Download the resulting file for a completed job.

    Args:
        job_id: Job unique identifier.
        job_service: Job service instance.

    Returns:
        Streaming file response for the completed download.

    Raises:
        HTTPException: If the job does not exist, is not completed, or the file
            is no longer present on disk.
    """
    try:
        job = job_service.get_job_or_raise(job_id)
    except JobNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "JOB_NOT_FOUND", "message": f"Job not found: {job_id}"},
        )

    if job.status != JobStatus.COMPLETED or not job.file_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error_code": "FILE_NOT_READY",
                "message": "Job is not completed or file is missing",
            },
        )

    resolved_path = Path(job.file_path).resolve()
    if not resolved_path.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "FILE_NOT_FOUND", "message": "File no longer exists on disk"},
        )

    return FileResponse(
        path=str(resolved_path),
        filename=resolved_path.name,
        media_type="application/octet-stream",
    )


async def _execute_job_cancellation(
    job_id: str,
    download_worker: DownloadWorker,
) -> JobCancelResponse:
    """Cancel a queued or running job and map domain errors to HTTP exceptions."""
    try:
        job = await download_worker.cancel_job(job_id)
    except JobNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "JOB_NOT_FOUND", "message": f"Job not found: {job_id}"},
        )
    except JobNotCancellableError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error_code": "JOB_NOT_CANCELLABLE", "message": str(e)},
        )

    return JobCancelResponse(
        job_id=job.job_id,
        status=job.status.value,
        completed_at=job.completed_at.isoformat() if job.completed_at else None,
        message="Download job cancelled",
    )


@router.post(
    "/jobs/{job_id}/cancel",
    response_model=JobCancelResponse,
    dependencies=[Depends(require_api_key)],
    responses={
        200: {"description": "Job cancelled"},
        404: {"description": "Job not found"},
        409: {"description": "Job already completed or failed"},
    },
)
async def cancel_job_by_id(
    job_id: str,
    download_worker: DownloadWorker = Depends(get_download_worker),  # noqa: B008
) -> JobCancelResponse:
    """Cancel a pending, retrying, or running download job by its ID."""
    return await _execute_job_cancellation(job_id, download_worker)


@router.post(
    "/cancel",
    response_model=JobCancelResponse,
    dependencies=[Depends(require_api_key)],
    responses={
        200: {"description": "Job cancelled"},
        404: {"description": "Job not found"},
        409: {"description": "Job already completed or failed"},
    },
)
async def cancel_job_endpoint(
    request: CancelJobRequest,
    download_worker: DownloadWorker = Depends(get_download_worker),  # noqa: B008
) -> JobCancelResponse:
    """Cancel a pending, retrying, or running download job via request body."""
    return await _execute_job_cancellation(request.job_id, download_worker)
