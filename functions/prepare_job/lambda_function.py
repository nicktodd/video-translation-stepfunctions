"""Works out everything the rest of the workflow needs to know about a job.

The state machine can be started in two ways:

1. By EventBridge, when a video is uploaded under the input/ prefix of the
   media bucket. The languages come from the file name, which must look like
   ``myvideo__en-US__es.mp4`` (source language, then target language).

2. Directly, with an input such as::

       {"video_file": "input/myvideo.mp4",
        "source_language": "en-US",
        "target_language": "es"}

   The two language fields are optional if the file name follows the
   convention above.

Every S3 location used later in the workflow is decided here, so no other
step has to parse a file name.
"""
import os
import re

# Target languages we can dub. The voice must be a Polly *standard* voice,
# because the SSML max-duration feature used for timing is not available on
# other engines. iso3 is the ISO 639-2 code MediaConvert expects.
TARGET_LANGUAGES = {
    "en": {"name": "English", "iso3": "ENG", "voice": "Joanna"},
    "fr": {"name": "French", "iso3": "FRA", "voice": "Mathieu"},
    "es": {"name": "Spanish", "iso3": "SPA", "voice": "Miguel"},
    "ru": {"name": "Russian", "iso3": "RUS", "voice": "Maxim"},
    "zh": {"name": "Chinese", "iso3": "ZHO", "voice": "Zhiyu"},
    "ja": {"name": "Japanese", "iso3": "JPN", "voice": "Mizuki"},
    "pt": {"name": "Portuguese", "iso3": "POR", "voice": "Ricardo"},
    "de": {"name": "German", "iso3": "DEU", "voice": "Hans"},
    "it": {"name": "Italian", "iso3": "ITA", "voice": "Giorgio"},
    "tr": {"name": "Turkish", "iso3": "TUR", "voice": "Filiz"},
}

WORK_PREFIX = "work"


class InvalidJobError(Exception):
    """The input cannot be turned into a job. Retrying will not help."""


def _video_key(job_input):
    """Returns (bucket or None, key) from either kind of input."""
    detail = job_input.get("detail")
    if detail:  # EventBridge "Object Created" event from S3
        return detail["bucket"]["name"], detail["object"]["key"]
    if job_input.get("video_file"):
        return job_input.get("bucket"), job_input["video_file"]
    raise InvalidJobError(
        "Input must be an S3 Object Created event or contain 'video_file'."
    )


def build_job(execution_name, job_input, media_bucket, output_bucket, cdn_domain):
    bucket, key = _video_key(job_input)
    bucket = bucket or media_bucket

    file_name = key.rsplit("/", 1)[-1]
    base_name = file_name.rsplit(".", 1)[0]

    source_language = job_input.get("source_language")
    target_language = job_input.get("target_language")
    parts = base_name.rsplit("__", 2)
    # Name shown in the web page: the file name without the language codes.
    title = parts[0] if len(parts) == 3 else base_name
    if not (source_language and target_language):
        if len(parts) != 3:
            raise InvalidJobError(
                f"Cannot tell the languages for '{file_name}'. Name the file like "
                "'myvideo__en-US__es.mp4' or pass source_language and target_language."
            )
        source_language = source_language or parts[1]
        target_language = target_language or parts[2]

    target_code = target_language.split("-")[0].lower()
    if target_code not in TARGET_LANGUAGES:
        raise InvalidJobError(
            f"Target language '{target_language}' is not supported. "
            f"Supported: {', '.join(sorted(TARGET_LANGUAGES))}."
        )
    target = TARGET_LANGUAGES[target_code]

    # Used as the Transcribe job name and as the folder for this job's files.
    job_id = re.sub(r"[^0-9a-zA-Z._-]", "-", execution_name)[:200]
    work = f"{WORK_PREFIX}/{job_id}"
    iso3_lower = target["iso3"].lower()

    return {
        "job_id": job_id,
        "base_name": base_name,
        "title": title,
        "bucket": media_bucket,
        "source_uri": f"s3://{bucket}/{key}",
        # Transcribe wants the full code (en-GB); Translate wants the short one (en).
        "source_language": source_language,
        "translate_source_language": source_language.split("-")[0].lower(),
        "target_language": target_code,
        "target_language_name": target["name"],
        "target_language_iso3": target["iso3"],
        "voice_id": target["voice"],
        "transcript_key": f"{work}/transcript.json",
        "original_subtitles_key": f"{work}/original.srt",
        "translated_subtitles_key": f"{work}/translated.srt",
        "translated_subtitles_uri": f"s3://{media_bucket}/{work}/translated.srt",
        "ssml_key": f"{work}/translated.ssml",
        "audio_key_prefix": f"{work}/audio",
        "audio_stream_name": f"{target['name']} Polly",
        "audio_name_modifier": f"_audio_{iso3_lower}",
        "captions_name_modifier": f"_captions_{iso3_lower}",
        "output_destination": f"s3://{output_bucket}/{job_id}/",
        "manifest_url": f"https://{cdn_domain}/{job_id}/{base_name}.m3u8",
        "playback_url": f"https://{cdn_domain}/player.html?video={job_id}/{base_name}",
    }


def lambda_handler(event, context):
    job = build_job(
        execution_name=event["execution_name"],
        job_input=event["input"],
        media_bucket=os.environ["MEDIA_BUCKET"],
        output_bucket=os.environ["OUTPUT_BUCKET"],
        cdn_domain=os.environ["CDN_DOMAIN"],
    )
    print(f"Prepared job {job['job_id']} for {job['source_uri']}")
    return job
