"""Backend for the web page.

GET  /api/config   - languages to offer and whether uploads are switched on
GET  /api/videos   - the list of translation jobs, newest first
POST /api/uploads  - returns a one-time link the browser uses to upload a
                     video straight to S3. The upload itself starts the job.
GET  /api/reviews/{job_id}  - the original and translated text of a job
                              that is waiting for someone to check it
POST /api/reviews/{job_id}  - approve (with any corrections) or reject the
                              translation, which lets the workflow carry on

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
MAX_TRANSLATION_LENGTH = 2000
JOB_ID_PATTERN = re.compile(r"^[0-9A-Za-z._-]{1,200}$")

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


def _stepfunctions():
    if "stepfunctions" not in _resources:
        _resources["stepfunctions"] = boto3.client("stepfunctions")
    return _resources["stepfunctions"]


def _check_access_code(request):
    """Uploading and reviewing change things and cost money, so need the code."""
    expected = os.environ.get("UPLOAD_ACCESS_CODE", "")
    if not expected:
        raise BadRequest("Uploads and reviews are switched off for this site.", 403)
    supplied = str(request.get("access_code", ""))
    if not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise BadRequest("The access code is not correct.", 403)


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
    for item in items:
        # The token lets its holder resume the workflow; never send it out.
        item.pop("review_token", None)
    items.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    return {"videos": items[:MAX_VIDEOS_LISTED]}


def create_upload(request):
    _check_access_code(request)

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
    # Videos under input/review/ pause for a person to check the translation.
    folder = "input/review" if request.get("review") else "input"
    key = f"{folder}/{uuid.uuid4().hex[:12]}/{safe_stem}__{source}__{target}.{extension}"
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


def _segments_key(job_id):
    return f"work/{job_id}/segments.json"


def _read_segments(job_id):
    s3 = _s3()
    try:
        body = s3.get_object(Bucket=os.environ["MEDIA_BUCKET"], Key=_segments_key(job_id))["Body"].read()
    except s3.exceptions.ClientError:
        raise BadRequest("That job has no translation to review.", 404)
    return json.loads(body)


def get_review(job_id):
    job = _table().get_item(Key={"job_id": job_id}).get("Item")
    if not job:
        raise BadRequest("That job does not exist.", 404)
    data = _read_segments(job_id)
    return {
        "job": {
            "job_id": job_id,
            "title": job.get("title"),
            "source_language": job.get("source_language"),
            "target_language_name": job.get("target_language_name"),
            "job_status": job.get("job_status"),
        },
        "segments": [
            {key: segment.get(key) for key in ("id", "start", "end", "original", "translated")}
            for segment in data["segments"]
        ],
    }


def submit_review(job_id, request):
    _check_access_code(request)
    action = request.get("action")
    if action not in ("approve", "reject"):
        raise BadRequest("Choose approve or reject.")

    edited = 0
    if action == "approve":
        corrections = request.get("translations") or {}
        if not isinstance(corrections, dict):
            raise BadRequest("The corrections were not in the expected form.")
        data = _read_segments(job_id)
        for segment in data["segments"]:
            text = corrections.get(str(segment["id"]))
            if text is None:
                continue
            text = str(text).strip()
            if len(text) > MAX_TRANSLATION_LENGTH:
                raise BadRequest(f"Line {segment['id']} is too long.")
            if text != segment["translated"]:
                segment["translated"] = text
                segment["reviewed"] = True
                edited += 1
        if edited:
            _s3().put_object(
                Bucket=os.environ["MEDIA_BUCKET"],
                Key=_segments_key(job_id),
                Body=json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"),
                ContentType="application/json; charset=utf-8",
            )

    # Taking the token off the job is what stops a review being sent twice.
    table = _table()
    try:
        previous = table.update_item(
            Key={"job_id": job_id},
            UpdateExpression="SET job_status = :status REMOVE review_token",
            ConditionExpression="attribute_exists(review_token)",
            ExpressionAttributeValues={":status": "PROCESSING" if action == "approve" else "REJECTED"},
            ReturnValues="ALL_OLD",
        )["Attributes"]
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        raise BadRequest("That job is not waiting for a review.", 409)

    if action == "approve":
        _stepfunctions().send_task_success(
            taskToken=previous["review_token"],
            output=json.dumps({"decision": "approved", "edited_count": edited}),
        )
    else:
        _stepfunctions().send_task_failure(
            taskToken=previous["review_token"],
            error="TranslationRejected",
            cause="The translation was rejected by the reviewer.",
        )
    return {"decision": action, "edited_count": edited}


def _job_id(event):
    job_id = (event.get("pathParameters") or {}).get("job_id", "")
    if not JOB_ID_PATTERN.match(job_id):
        raise BadRequest("That job does not exist.", 404)
    return job_id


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
        if route == "GET /api/reviews/{job_id}":
            return _response(200, get_review(_job_id(event)))
        if route == "POST /api/reviews/{job_id}":
            return _response(200, submit_review(_job_id(event), _json_body(event)))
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
            UpdateExpression="SET job_status = :status REMOVE review_token",
            # Leave a job the reviewer rejected showing as rejected.
            ConditionExpression="attribute_exists(job_id) AND job_status <> :rejected",
            ExpressionAttributeValues={":status": detail["status"], ":rejected": "REJECTED"},
        )
        print(f"Marked job {job_id} as {detail['status']}")
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        # Never recorded (e.g. an unsupported language), or already marked rejected.
        print(f"Job {job_id} not updated")
