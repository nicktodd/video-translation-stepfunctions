"""Backend for the web page.

GET  /api/config   - languages to offer and whether uploads are switched on
GET  /api/videos   - the list of translation jobs, newest first
POST /api/uploads  - returns a one-time link the browser uses to upload a
                     video straight to S3. The upload itself starts the job.

record_failure is a second entry point, called by EventBridge when a
workflow execution fails, so the list shows the failure.
"""
import base64
import hmac
import json
import os
import re
import uuid

import boto3
from botocore.config import Config

# Languages Transcribe can listen to. Add more from
# https://docs.aws.amazon.com/transcribe/latest/dg/supported-languages.html
SOURCE_LANGUAGES = {
    "en-US": "English (US)",
    "en-GB": "English (UK)",
    "en-AU": "English (Australia)",
    "es-ES": "Spanish (Spain)",
    "es-US": "Spanish (US)",
    "fr-FR": "French",
    "de-DE": "German",
    "it-IT": "Italian",
    "pt-BR": "Portuguese (Brazil)",
    "pt-PT": "Portuguese (Portugal)",
    "nl-NL": "Dutch",
    "ja-JP": "Japanese",
    "zh-CN": "Chinese (Mandarin)",
    "ko-KR": "Korean",
    "hi-IN": "Hindi",
    "ru-RU": "Russian",
    "tr-TR": "Turkish",
}

# Must match TARGET_LANGUAGES in functions/prepare_job (a test checks this).
TARGET_LANGUAGES = {
    "de": "German",
    "en": "English",
    "es": "Spanish",
    "fr": "French",
    "it": "Italian",
    "ja": "Japanese",
    "pt": "Portuguese",
    "ru": "Russian",
    "tr": "Turkish",
    "zh": "Chinese",
}

# File types Amazon Transcribe can read.
CONTENT_TYPES = {"mp4": "video/mp4", "webm": "video/webm"}

UPLOAD_LINK_SECONDS = 900
MAX_VIDEOS_LISTED = 50

_resources = {}


class BadRequest(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _s3():
    if "s3" not in _resources:
        region = os.environ["AWS_REGION"]
        _resources["s3"] = boto3.client(
            "s3",
            region_name=region,
            # The regional address works immediately for a brand new bucket.
            endpoint_url=f"https://s3.{region}.amazonaws.com",
            config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
        )
    return _resources["s3"]


def _table():
    if "table" not in _resources:
        _resources["table"] = boto3.resource("dynamodb").Table(os.environ["JOBS_TABLE"])
    return _resources["table"]


def _uploads_enabled():
    return bool(os.environ.get("UPLOAD_ACCESS_CODE"))


def get_config():
    return {
        "uploads_enabled": _uploads_enabled(),
        "max_upload_mb": int(os.environ.get("MAX_UPLOAD_MB", "500")),
        "file_types": sorted(CONTENT_TYPES),
        "source_languages": SOURCE_LANGUAGES,
        "target_languages": TARGET_LANGUAGES,
    }


def list_videos():
    table = _table()
    items = []
    kwargs = {}
    while True:
        page = table.scan(**kwargs)
        items.extend(page.get("Items", []))
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    items.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    return {"videos": items[:MAX_VIDEOS_LISTED]}


def create_upload(request):
    expected = os.environ.get("UPLOAD_ACCESS_CODE", "")
    if not expected:
        raise BadRequest("Uploads are switched off for this site.", 403)
    supplied = str(request.get("access_code", ""))
    if not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise BadRequest("The access code is not correct.", 403)

    source = request.get("source_language")
    target = request.get("target_language")
    if source not in SOURCE_LANGUAGES:
        raise BadRequest("Choose the language spoken in the video.")
    if target not in TARGET_LANGUAGES:
        raise BadRequest("Choose the language to dub into.")

    file_name = str(request.get("file_name", ""))
    stem, _, extension = file_name.rpartition(".")
    extension = extension.lower()
    if not stem or extension not in CONTENT_TYPES:
        raise BadRequest(f"The video must be one of: {', '.join(sorted(CONTENT_TYPES))}.")

    # The workflow reads the languages from the file name, so build a safe
    # name of the form <name>__<source>__<target>.<ext>
    safe_stem = re.sub(r"[^A-Za-z0-9-]+", "-", stem).strip("-")[:60] or "video"
    key = f"input/{uuid.uuid4().hex[:12]}/{safe_stem}__{source}__{target}.{extension}"
    content_type = CONTENT_TYPES[extension]
    max_bytes = int(os.environ.get("MAX_UPLOAD_MB", "500")) * 1024 * 1024

    post = _s3().generate_presigned_post(
        Bucket=os.environ["MEDIA_BUCKET"],
        Key=key,
        Fields={"Content-Type": content_type},
        Conditions=[
            {"Content-Type": content_type},
            ["content-length-range", 1, max_bytes],
        ],
        ExpiresIn=UPLOAD_LINK_SECONDS,
    )
    return {"url": post["url"], "fields": post["fields"], "key": key}


def _response(status, body):
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
        "body": json.dumps(body),
    }


def _json_body(event):
    body = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8")
    try:
        parsed = json.loads(body)
    except ValueError:
        raise BadRequest("The request was not valid JSON.")
    if not isinstance(parsed, dict):
        raise BadRequest("The request was not valid JSON.")
    return parsed


def lambda_handler(event, context):
    route = event.get("routeKey", "")
    try:
        if route == "GET /api/config":
            return _response(200, get_config())
        if route == "GET /api/videos":
            return _response(200, list_videos())
        if route == "POST /api/uploads":
            return _response(200, create_upload(_json_body(event)))
        return _response(404, {"message": "Not found."})
    except BadRequest as error:
        return _response(error.status, {"message": str(error)})


def record_failure(event, context):
    """EventBridge: a workflow execution failed, timed out or was aborted."""
    detail = event["detail"]
    # Same rule the workflow uses to turn an execution name into a job id.
    job_id = re.sub(r"[^0-9a-zA-Z._-]", "-", detail["name"])[:200]
    table = _table()
    try:
        table.update_item(
            Key={"job_id": job_id},
            UpdateExpression="SET job_status = :status",
            ConditionExpression="attribute_exists(job_id)",
            ExpressionAttributeValues={":status": detail["status"]},
        )
        print(f"Marked job {job_id} as {detail['status']}")
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        # The job failed before it was recorded (e.g. an unsupported language).
        print(f"Job {job_id} was never recorded; nothing to update")
