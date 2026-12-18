from pathlib import Path
from typing import Any
import posixpath

import mimetypes
from urllib.parse import quote
from email.utils import formatdate
import smtplib
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from loguru import logger
from pydantic import BaseModel
from sqlalchemy import orm

from opengsync_db import models, SyncSession, queries as Q, categories as C, actions

from opengsync_db.core.blueprints import pd_transforms as T
from opengsync_db.transitions import run_operation, release as release_ops

from ...core import dependencies, exceptions as exc, config, responses, templates, redis as rds
from ...core.mailer import Mailer
from ...utils import parsing
from ...utils.io import is_browser_friendly
from ...utils import share_fs_cache, share_readable, share_threads, share_zip
from ...utils.shared_file_browser import SharedFileBrowser

router = APIRouter(prefix="/shares", tags=["api", "shares"])
# folder the download commands copy the share into
DOWNLOAD_DIR = "BSF_DATA"
# most unreadable files an error names; the rest are counted
MAX_LISTED_FILES = 20
# set by nginx (proxy_set_header) when it can stream zips with mod_zip; a client-sent value is overwritten
ZIP_SUPPORT_HEADER = "X-Archive-Support"
access_router = APIRouter(
    dependencies=[
        Depends(dependencies.rate_limit("20/minute", exempt=dependencies.share_token_recently_valid)),
        Depends(dependencies.audit_share_access),
    ],
)


def _share_path_mapping() -> dict[str, str]:
    mapping = config.settings.app_config.share_path_mapping
    if mapping is None:
        raise exc.BadRequestException("Share path mapping is not configured.")
    return mapping


def get_share_path(real_path: str) -> Path | None:
    key_value = list(_share_path_mapping().items())
    key_value.sort(key=lambda x: len(x[1]), reverse=True)

    # not resolved: a host path, which may not exist here (resolve_share_path)
    rp = Path(real_path)

    for key, prefix in key_value:
        if rp.is_relative_to(prefix):
            if not real_path.replace(prefix, "", 1):
                raise exc.BadRequestException(
                    f"Path '{real_path}' is the root of share path mapping '{key}' and is not allowed."
                )
            return Path(key) / real_path.replace(prefix, "", 1).lstrip("/")
    return None


def get_real_path(share_path: str) -> str | None:
    mapping = config.settings.app_config.share_path_mapping
    if mapping is None:
        return None
    key_value = list(mapping.items())
    key_value.sort(key=lambda x: len(x[0]), reverse=True)
    sp = Path(share_path)

    for key, prefix in key_value:
        key_path = Path(key)
        if sp.is_relative_to(key_path):
            real_path = Path(prefix) / sp.relative_to(key_path)
            return real_path.as_posix() if real_path.is_absolute() else None
    return None


def resolve_share_path(path: str, path_type: C.DataPathType) -> tuple[str, C.DataPathType]:
    """The share-root relative path stored for `path`, a host path under a `share_path_mapping` prefix. Symlinks are
    kept, not followed: a linked file or folder is stored under the link's path (its real path must be inside the share)."""
    # normalized, not resolved: the host's symlinks can't be followed here, and those on the share are kept
    path = posixpath.normpath(path)

    if not Path(path).is_absolute():
        raise exc.BadRequestException(f"Path '{path}' is not an absolute path.")

    if (share_path := get_share_path(path)) is None:
        prefixes = ", ".join(_share_path_mapping().values())
        raise exc.BadRequestException(f"Invalid share path '{path}'. Path must start with one of: {prefixes}")

    share_root = Path(config.settings.app_config.share_root)
    if not (p := share_root / share_path).exists():
        raise exc.NotFoundException(
            f"Share path '{share_path}' ({path} -> {p.as_posix()}) does not exist on server."
        )

    try:
        real_relative = p.resolve().relative_to(share_root.resolve())
    except ValueError:
        raise exc.BadRequestException(f"Path '{path}' is outside of share root.")
    # a link to the share root would share all of it
    if not real_relative.parts:
        raise exc.BadRequestException(f"Path '{path}' points to the share root, which cannot be shared.")

    if p.is_dir() and path_type != C.DataPathType.DIRECTORY:
        raise exc.BadRequestException(f"Path '{path}' is a directory, but path type is not DIRECTORY.")

    if not p.is_dir() and path_type == C.DataPathType.DIRECTORY:
        raise exc.BadRequestException(f"Path '{path}' is not a directory, but path type is DIRECTORY.")

    return p.relative_to(share_root).as_posix(), path_type


def _infer_path_type(path: str) -> C.DataPathType:
    p = Path(path)
    if p.is_dir():
        return C.DataPathType.DIRECTORY
    match p.suffix.lower().lstrip("."):
        case "pdf":
            return C.DataPathType.PDF
        case "tsv" | "csv":
            return C.DataPathType.TABLE
        case "xlsx" | "xls":
            return C.DataPathType.EXCEL
        case "png" | "jpg" | "jpeg":
            return C.DataPathType.IMAGE
        case "html":
            return C.DataPathType.HTML
        case _:
            return C.DataPathType.CUSTOM


def _attach_data_path(
    session: SyncSession,
    share_path: str,
    path_type: C.DataPathType,
    *,
    project: models.Project | None = None,
    seq_request: models.SeqRequest | None = None,
    experiment: models.Experiment | None = None,
    library: models.Library | None = None,
) -> None:
    create_kwargs: dict[str, Any] = {"path": share_path, "type": path_type}
    stmt = Q.data_path.select(path=share_path)

    if project is not None:
        stmt = Q.data_path.select(project_id=project.id, statement=stmt)
        create_kwargs["project"] = project
    if seq_request is not None:
        stmt = Q.data_path.select(seq_request_id=seq_request.id, statement=stmt)
        create_kwargs["seq_request"] = seq_request
    if experiment is not None:
        stmt = Q.data_path.select(experiment_id=experiment.id, statement=stmt)
        create_kwargs["experiment"] = experiment
    if library is not None:
        stmt = Q.data_path.select(library_id=library.id, statement=stmt)
        create_kwargs["library"] = library

    if (data_path := session.first(stmt)) is not None:
        data_path.type = path_type
        session.save(data_path)
    else:
        session.save(Q.data_path.create(**create_kwargs))


def _collect_deleted_paths(session: SyncSession, data_paths: list[models.DataPath]) -> list[tuple[str, str | None, bool]]:
    share_root = Path(config.settings.app_config.share_root)
    paths: list[tuple[str, str | None, bool]] = []
    for data_path in data_paths:
        session.delete(data_path)
        exists = (share_root / data_path.path).exists()
        paths.append((data_path.path, get_real_path(data_path.path), exists))
    return paths


class AddDataPathRequest(BaseModel):
    path: str
    seq_request_id: int | None = None
    project_id: int | None = None
    experiment_id: int | None = None
    library_id: int | None = None
    path_type_id: int | None = None


class RemoveDataPathsRequest(BaseModel):
    project_id: int | None = None
    seq_request_id: int | None = None
    experiment_id: int | None = None
    library_id: int | None = None


class ReleaseProjectDataRequest(BaseModel):
    project_id: int
    internal_access: bool
    time_valid_min: int
    anonymous_send: bool = False
    recipients: list[str] | None = None
    mark_project_delivered: bool | None = None
    comment: str | None = None
    # release even if some files may not be read by the download service (utils/share_readable.py)
    allow_unreadable: bool = False


@router.post("/add-data_path", dependencies=[Depends(dependencies.require_data_assigner)])
def add_data_path(
    body: AddDataPathRequest,
    session: SyncSession = Depends(dependencies.db_session),
) -> dict[str, Any]:
    if body.path_type_id is not None:
        try:
            path_type = C.DataPathType.get(body.path_type_id)
        except ValueError:
            raise exc.BadRequestException(f"Invalid path type ID '{body.path_type_id}'.")
    else:
        path_type = _infer_path_type(body.path)

    share_path, path_type = resolve_share_path(body.path, path_type)

    if body.project_id is not None:
        if (project := session.first(Q.project.select(id=body.project_id))) is None:
            raise exc.NotFoundException(f"Project with ID '{body.project_id}' not found.")
        _attach_data_path(session, share_path, path_type, project=project)

    if body.seq_request_id is not None:
        if (seq_request := session.first(Q.seq_request.select(id=body.seq_request_id))) is None:
            raise exc.NotFoundException(f"Seq Request with ID '{body.seq_request_id}' not found.")
        _attach_data_path(session, share_path, path_type, seq_request=seq_request)

    if body.experiment_id is not None:
        if (experiment := session.first(Q.experiment.select(id=body.experiment_id))) is None:
            raise exc.NotFoundException(f"Experiment with ID '{body.experiment_id}' not found.")
        _attach_data_path(session, share_path, path_type, experiment=experiment)

    if body.library_id is not None:
        if (library := session.first(Q.library.select(id=body.library_id))) is None:
            raise exc.NotFoundException(f"Library with ID '{body.library_id}' not found.")
        _attach_data_path(session, share_path, path_type, library=library)

    return {"result": "success", "share_path": share_path, "path": body.path, "type": path_type.name}


@router.delete("/remove-data_paths", dependencies=[Depends(dependencies.require_data_assigner)])
def remove_data_paths(
    body: RemoveDataPathsRequest,
    session: SyncSession = Depends(dependencies.db_session),
) -> dict[str, Any]:
    paths: list[tuple[str, str | None, bool]] = []
    if body.project_id is not None:
        if (project := session.first(
            Q.project.select(id=body.project_id),
            options=[orm.selectinload(models.Project.data_paths)],
        )) is None:
            raise exc.NotFoundException(f"Project with ID '{body.project_id}' not found.")
        paths.extend(_collect_deleted_paths(session, project.data_paths))

    if body.seq_request_id is not None:
        if (seq_request := session.first(
            Q.seq_request.select(id=body.seq_request_id),
            options=[orm.selectinload(models.SeqRequest.data_paths)],
        )) is None:
            raise exc.NotFoundException(f"Seq Request with ID '{body.seq_request_id}' not found.")
        paths.extend(_collect_deleted_paths(session, seq_request.data_paths))

    if body.experiment_id is not None:
        if (experiment := session.first(
            Q.experiment.select(id=body.experiment_id),
            options=[orm.selectinload(models.Experiment.data_paths)],
        )) is None:
            raise exc.NotFoundException(f"Experiment with ID '{body.experiment_id}' not found.")
        paths.extend(_collect_deleted_paths(session, experiment.data_paths))

    if body.library_id is not None:
        if (library := session.first(
            Q.library.select(id=body.library_id),
            options=[orm.selectinload(models.Library.data_paths)],
        )) is None:
            raise exc.NotFoundException(f"Library with ID '{body.library_id}' not found.")
        paths.extend(_collect_deleted_paths(session, library.data_paths))

    return {"result": "success", "paths": paths}


@router.post("/release-project_data")
def release_project_data(
    body: ReleaseProjectDataRequest,
    session: SyncSession = Depends(dependencies.db_session),
    mailer: Mailer = Depends(dependencies.mail_client),
    redis: rds.RedisClient = Depends(dependencies.redis),
    current_user: models.User = Depends(dependencies.require_data_assigner),
) -> dict[str, Any]:

    project = session.first(
        Q.project.select(id=body.project_id),
        options=[
            orm.selectinload(models.Project.data_paths),
            orm.selectinload(models.Project.share_token),
            orm.selectinload(models.Project.libraries),
        ],
    )
    if project is None:
        raise exc.NotFoundException(f"Project with ID '{body.project_id}' not found.")

    paths = parsing.filter_subpaths([data_path.path for data_path in project.data_paths])
    if len(paths) == 0:
        raise exc.BadRequestException("No data paths associated with project to share.")

    check = share_readable.check_data_paths(Path(config.settings.app_config.share_root), paths)
    if check.unreadable:
        logger.warning(f"Release of project {project.id}: {len(check.unreadable)} path(s) not readable by the service account: {check.unreadable[:20]}")
        if not body.allow_unreadable:
            listed = ", ".join(check.unreadable[:MAX_LISTED_FILES])
            more = f" and {len(check.unreadable) - MAX_LISTED_FILES} more" if len(check.unreadable) > MAX_LISTED_FILES else ""
            raise exc.BadRequestException(
                f"{len(check.unreadable)} shared path(s) cannot be downloaded through a share link: the download "
                f"service may not read them. Give them group read (chmod g+r on files, g+rx on folders) and release "
                f"again, or pass allow_unreadable=True. Not readable: {listed}{more}"
            )

    if (share_token := project.share_token) is not None and not share_token._expired:
        share_token._expired = True
        session.save(share_token)
        share_fs_cache.invalidate(redis, share_token.uuid)

    share_token = session.save(Q.share_token.create(
        owner=current_user,
        time_valid_min=body.time_valid_min,
        paths=paths,
    ), flush=True)

    recipients = body.recipients
    if recipients is None:
        recipients = T.project_latest_request_share_emails(
            session.get_pandas(
                Q.pd.project_latest_request_share_emails(project.id),
                limit=None,
            )
        )["email"].unique().tolist()

    recipients = list(set(recipients))
    if len(recipients) == 0:
        raise exc.BadRequestException(
            "No recipients specified and no emails found in latest sequencing request share-tab."
        )

    project.share_token = share_token
    session.save(project)

    if config.settings.ENVIRONMENT == "prod":
        try:
            mailer.send_share_project_data(
                recipients=recipients,
                share_token=share_token,
                current_user=current_user,
                project=project,
                internal_share=body.internal_access,
                anonymous=body.anonymous_send,
                comment=body.comment,
            )
        except smtplib.SMTPException as e:
            logger.error(f"Failed to send email to {recipients}: {e}")
            raise
    else:
        logger.info(f"Email would be sent to: {recipients}")

    seq_requests = session.get_all(
        Q.seq_request.select(project_id=project.id),
        options=[
            orm.selectinload(models.SeqRequest.delivery_email_links),
            orm.selectinload(models.SeqRequest.libraries),
        ],
        limit=None,
    )

    with run_operation(session, release_ops.RELEASE, subject=project):
        actions.release_project_data(
            session, project=project, seq_requests=seq_requests, recipients=recipients,
            mark_project_delivered=body.mark_project_delivered,
        )

    return {"result": "success", "recipients": recipients, "unreadable": check.unreadable, "missing": check.missing}


def _head_response(file: Path, mimetype: str) -> Response:
    """Headers of a file download without its body: its real size, which rclone checks against the download."""
    try:
        st = file.stat()
    except OSError:
        raise exc.NotFoundException(f"Not found: {file.name}")
    return Response(
        content=b"",
        media_type=mimetype,
        headers={
            "Content-Length": str(st.st_size),
            "Last-Modified": formatdate(st.st_mtime, usegmt=True),
        },
    )


def _subpath(subpath: str) -> Path:
    if not subpath or subpath in (".", "/"):
        return Path()
    return Path(subpath)


def _require_empty_dir(browser: SharedFileBrowser, current_path: Path) -> None:
    """Nothing listed and no file: 404 unless it is an empty shared folder (loops, dangling links, missing paths)."""
    if current_path == Path():
        return
    if not browser.is_safe(current_path) or not (browser.root_dir / current_path).is_dir():
        raise exc.NotFoundException(f"Not found: {current_path}")


@access_router.get("/validate/{token}", name="file_share.validate")
def validate(
    token: str,
    share_token: models.ShareToken = Depends(dependencies.load_share_token),
):
    return PlainTextResponse("OK")


# HEAD too: `rclone copy --http-url` asks for every file's size and modification time with a HEAD first, and
# skips the files that refuse it
@access_router.api_route("/rclone/{token}", methods=["GET", "HEAD"], name="file_share.rclone", operation_id="file_share_rclone")
@access_router.api_route("/rclone/{token}/{subpath:path}", methods=["GET", "HEAD"], name="file_share.rclone", operation_id="file_share_rclone_path")
async def rclone(
    request: Request,
    token: str,
    subpath: str = "",
    share_token: models.ShareToken = Depends(dependencies.load_share_token),
    redis: rds.RedisClient = Depends(dependencies.redis),
):
    return await share_threads.run(_rclone, request, token, subpath, share_token, redis)


def _rclone(
    request: Request,
    token: str,
    subpath: str,
    share_token: models.ShareToken,
    redis: rds.RedisClient,
):
    current_path = _subpath(subpath)
    SHARE_ROOT = Path(config.settings.app_config.share_root)
    browser = SharedFileBrowser.for_share_token(SHARE_ROOT, share_token, redis=redis)

    if len(paths := browser.list_contents(current_path)) == 0 and (file := browser.get_file(current_path)) is not None:
        mimetype = mimetypes.guess_type(file)[0] or "application/octet-stream"
        if request.method == "HEAD":
            return _head_response(file, mimetype)
        return responses.file_response(
            path=file,
            filename=file.name,
            content_type=mimetype,
            disposition="attachment" if config.settings.ENVIRONMENT != "prod" else None,
        )
    if not paths:
        _require_empty_dir(browser, current_path)

    return responses.html_response(
        template="share/rclone.html",
        current_path=current_path,
        parent_dir=current_path.parent if current_path != Path() else None,
        paths=paths,
        token=token,
    )


@access_router.get("/browse/{token}", name="file_share.browse", operation_id="file_share_browse")
@access_router.get("/browse/{token}/{subpath:path}", name="file_share.browse", operation_id="file_share_browse_path")
async def browse(
    request: Request,
    token: str,
    subpath: str = "",
    share_token: models.ShareToken = Depends(dependencies.load_share_token),
    redis: rds.RedisClient = Depends(dependencies.redis),
):
    return await share_threads.run(_browse, request, token, subpath, share_token, redis)


def _browse(
    request: Request,
    token: str,
    subpath: str,
    share_token: models.ShareToken,
    redis: rds.RedisClient,
):
    current_path = _subpath(subpath)
    SHARE_ROOT = Path(config.settings.app_config.share_root)
    browser = SharedFileBrowser.for_share_token(SHARE_ROOT, share_token, redis=redis)

    if len(paths := browser.list_contents(current_path)) == 0 and (file := browser.get_file(current_path)) is not None:
        mimetype = mimetypes.guess_type(file)[0] or "application/octet-stream"
        try:
            return responses.file_response(
                path=file,
                filename=file.name,
                content_type=mimetype,
                disposition="inline" if is_browser_friendly(mimetype) else "attachment",
            )
        except exc.FileNotReadableException as e:
            logger.warning(f"Share {share_token.uuid}: '{e.path}' is not readable by the service account; its owner should give it group read (chmod g+r)")
            return _download_error(request, token, current_path.parent, e.detail)
    if not paths:
        _require_empty_dir(browser, current_path)

    paths = sorted(paths, key=lambda p: p.path.name.lower())

    return responses.html_response(
        template="share/browse.html",
        current_path=current_path,
        parent_dir=current_path.parent if current_path != Path() else None,
        paths=paths,
        token=token,
        webdav_url=str(responses.external_url_for("webdav.share", token=share_token.uuid)),
        commands=_download_commands(share_token.uuid),
        download_dir=DOWNLOAD_DIR,
        zip_available=_zip_available(request),
    )


def _download_error(
    request: Request,
    token: str,
    folder: Path,
    message: str,
    files: list[str] | None = None,
) -> Response:
    """Files the service may not read (core/file_access.py): a page for browsers, with a link back to `folder`,
    JSON for other clients."""
    files = files or []
    if "text/html" not in request.headers.get("accept", ""):
        content: dict[str, Any] = {"detail": message}
        if files:
            content["files"] = files
        return JSONResponse(content=content, status_code=403)
    back = {"subpath": quote(folder.as_posix())} if folder != Path() else {}
    return responses.html_response(
        template="share/error.html",
        status=403,
        message=message,
        files=files[:MAX_LISTED_FILES],
        more_files=max(0, len(files) - MAX_LISTED_FILES),
        back_url=responses.url_for("file_share.browse", token=token, **back),
    )


def _zip_available(request: Request) -> bool:
    return request.headers.get(ZIP_SUPPORT_HEADER) == "zip"


@access_router.api_route("/zip/{token}", methods=["GET", "HEAD"], name="file_share.zip", operation_id="file_share_zip")
@access_router.api_route("/zip/{token}/{subpath:path}", methods=["GET", "HEAD"], name="file_share.zip", operation_id="file_share_zip_path")
async def zip_download(
    request: Request,
    token: str,
    subpath: str = "",
    share_token: models.ShareToken = Depends(dependencies.load_share_token),
    redis: rds.RedisClient = Depends(dependencies.redis),
):
    """The share, or one of its folders, as one zip: answers with a file list that nginx's mod_zip turns into a
    stored zip (utils/share_zip.py). Without mod_zip in front, the list would reach the client, so it is refused."""
    if not _zip_available(request):
        raise exc.NotFoundException("Zip downloads need the nginx proxy.")
    return await share_threads.run(_zip_download, request, subpath, share_token, redis)


def _zip_download(
    request: Request,
    subpath: str,
    share_token: models.ShareToken,
    redis: rds.RedisClient,
):
    current_path = _subpath(subpath)
    browser = SharedFileBrowser.for_share_token(Path(config.settings.app_config.share_root), share_token, redis=redis)
    try:
        manifest = share_zip.build_manifest(browser, current_path if current_path != Path() else None)
    except share_zip.UnreadableFilesError as e:
        logger.warning(f"Share zip {share_token.uuid} '{current_path}': {e}; their owners should give them group read (chmod g+r)")
        message = (
            f"The .zip cannot be created: the file permissions of {len(e.rels)} shared path(s) in it do not let the "
            f"download service read them. {exc.FIX_PERMISSIONS_HINT}"
        )
        return _download_error(request, share_token.uuid, current_path, message, files=[rel.as_posix() for rel in e.rels])
    if manifest is None:
        raise exc.NotFoundException(f"Nothing to download: {current_path}")

    filename = f"{DOWNLOAD_DIR}.zip" if current_path == Path() else f"{current_path.name}.zip"
    headers = {
        "X-Archive-Files": "zip",
        "Content-Disposition": responses.content_disposition("attachment", filename),
        "ETag": manifest.etag,
    }
    if manifest.last_modified is not None:
        headers["Last-Modified"] = manifest.last_modified
    return Response(content=manifest.body, media_type="text/plain", headers=headers)


def _download_commands(token: str, outdir: str = DOWNLOAD_DIR) -> dict[str, str]:
    """Shell commands that copy the whole share, shown in the download dialogs of the share browser."""
    return {
        name: templates.render_template(f"snippets/{snippet}", token=token, outdir=outdir).strip()
        for name, snippet in {
            "rclone_copy": "rclone-copy.sh.j2",
            "rclone_http": "rclone-http.sh.j2",
            "wget": "wget.sh.j2",
        }.items()
    }


@access_router.get("/rclone_script/{token}", name="file_share.rclone_script")
def rclone_script(
    share_token: models.ShareToken = Depends(dependencies.load_share_token),
):
    sync_command = templates.render_template("snippets/rclone-copy.sh.j2", token=share_token.uuid, outdir=DOWNLOAD_DIR)
    return Response(content=sync_command, media_type="text/plain")


router.include_router(access_router)

