"""Turns an Amazon Transcribe result into two subtitle (SRT) files:
one in the original language and one translated with Amazon Translate.
"""
import json

import boto3

# A gap between words longer than this (in seconds) starts a new subtitle.
PAUSE_THRESHOLD_SECONDS = 0.2
SENTENCE_ENDINGS = (".", "?", "!")

_clients = {}


def _client(name):
    if name not in _clients:
        _clients[name] = boto3.client(name)
    return _clients[name]


def format_time(seconds):
    """73.045 -> '00:01:13,045' (SRT timestamp format)."""
    total_ms = round(seconds * 1000)
    hours, rest = divmod(total_ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, ms = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def build_segments(transcript):
    """Groups Transcribe's word list into subtitles.

    A new subtitle starts after a pause or at the end of a sentence.
    Returns a list of [text, start_seconds, end_seconds].
    """
    segments = []
    for item in transcript["results"]["items"]:
        content = str(item["alternatives"][0]["content"])

        if item["type"] == "punctuation":
            if segments:  # punctuation has no timing; attach it to the last word
                segments[-1][0] += content
            continue

        start = float(item["start_time"])
        end = float(item["end_time"])
        if segments:
            last = segments[-1]
            paused = (start - last[2]) > PAUSE_THRESHOLD_SECONDS
            if not paused and not last[0].endswith(SENTENCE_ENDINGS):
                last[0] += " " + content
                last[2] = end
                continue
        segments.append([content, start, end])
    return segments


def to_srt(segments):
    blocks = []
    for index, (text, start, end) in enumerate(segments, start=1):
        blocks.append(f"{index}\n{format_time(start)} --> {format_time(end)}\n{text}\n")
    return "\n".join(blocks)


def translate_text(text, source_language, target_language):
    if source_language == target_language:
        return text
    result = _client("translate").translate_text(
        Text=text,
        SourceLanguageCode=source_language,
        TargetLanguageCode=target_language,
    )
    return result["TranslatedText"]


def lambda_handler(event, context):
    job = event["job"]
    bucket = job["bucket"]
    s3 = _client("s3")

    body = s3.get_object(Bucket=bucket, Key=job["transcript_key"])["Body"].read()
    segments = build_segments(json.loads(body))
    if not segments:
        raise ValueError("The transcript contains no speech, so there is nothing to translate.")

    translated = [
        [translate_text(text, job["translate_source_language"], job["target_language"]), start, end]
        for text, start, end in segments
    ]

    for key, content in (
        (job["original_subtitles_key"], to_srt(segments)),
        (job["translated_subtitles_key"], to_srt(translated)),
    ):
        s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=content.encode("utf-8"),
            ContentType="application/x-subrip; charset=utf-8",
        )
        print(f"Wrote s3://{bucket}/{key}")

    return {"subtitle_count": len(segments)}
