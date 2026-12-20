"""Resolve folder membership against import receipts and the live workspace media catalog."""

from sqlalchemy import func, select

from video_studio.config import get_settings
from video_studio.db import Job
from video_studio.descript_drive_model import DriveFolder, DriveImportItem
from video_studio.media_library import catalog_file_changes


def folder_files(db, tenant_id, folder_ids):
    """A file becomes visible after its import commits and stays visible until it is deleted."""
    rows = (
        select(DriveImportItem.id, DriveImportItem.folder_id)
        .join(Job, Job.id == DriveImportItem.job_id)
        .where(
            Job.tenant_id == tenant_id, DriveImportItem.folder_id.in_(folder_ids), DriveImportItem.state == "success"
        )
        .execution_options(yield_per=256)
    )
    for batch in db.execute(rows).partitions():
        locations = dict((row.id, row.folder_id) for row in batch)
        for asset_id, name, status, stamp in catalog_file_changes(get_settings().data_dir, tenant_id, list(locations)):
            yield locations[asset_id], asset_id, name, status, stamp


def folder_contents(db, folder):
    prefix = folder.path + "/"
    children = db.execute(
        select(DriveFolder.id, DriveFolder.path)
        .where(
            DriveFolder.tenant_id == folder.tenant_id,
            DriveFolder.path.startswith(prefix, autoescape=True),
            func.strpos(func.substr(DriveFolder.path, len(prefix) + 1), "/") == 0,
        )
        .order_by(DriveFolder.path, DriveFolder.id)
    )
    folders = [{"id": row.id, "name": row.path[len(prefix) :]} for row in children]
    files = [
        {"id": asset_id, "name": name}
        for _, asset_id, name, status, _ in folder_files(db, folder.tenant_id, [folder.id])
        if status == "ready"
    ]
    files.sort(key=lambda item: (item["name"].lower(), item["name"], item["id"]))
    return {"id": folder.id, "path": folder.path, "folders": folders, "files": files}
