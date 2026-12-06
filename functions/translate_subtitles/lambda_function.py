"""Turns an Amazon Transcribe result into translated segments for dubbing.

A segment is one subtitle: a sentence or phrase with its start and end time.

The translation is done by Claude on Amazon Bedrock, which sees whole
passages rather than isolated fragments and is asked to keep each line short
enough to be spoken in the time available. If Claude cannot be used (it is
switched off, unavailable, or declines), Amazon Translate is used instead.

The function has two modes, chosen by the state machine:

  translate (default)  transcript.json -> segments.json
  shorten              rewrites the lines the dubbing step found too long
                       to speak in their time slot
"""
import json
import os

import boto3

# A gap between words longer than this (in seconds) starts a new segment.
PAUSE_THRESHOLD_SECONDS = 0.2
SENTENCE_ENDINGS = (".", "?", "!")

# Segments sent to Claude in one request. Each request also carries the end
# of the previous batch so the translation stays consistent across batches.
BATCH_SIZE = 50
CONTEXT_SEGMENTS = 3

TRANSLATE_SYSTEM_PROMPT = """\
You are translating the transcript of a video so it can be dubbed: a synthetic \
voice will speak your translation over the original picture, and the same text \
is shown as subtitles.

You receive the transcript as numbered segments, each with the number of \
seconds available to speak it. Translate every segment into the target language.

What matters, in order:
1. Meaning. Say what the speaker said, in natural spoken language a native \
speaker would use. Read the segments together: a sentence is often split \
across several of them, and they come from automatic speech recognition, so \
fix obvious recognition mistakes when the context makes the intended word clear.
2. Timing. Each translation has to be spoken within its segment's seconds, \
or the dub drifts out of step with the picture. When the target language \
naturally runs longer, choose a more concise phrasing rather than a literal \
one. Dropping filler words is fine; dropping information is not.
3. Alignment. Keep each translation attached to its own segment. Do not move \
content between segments or merge them, because each one is timed separately.

Leave names of people, products and companies as they are. Return one \
translation for every segment id you were given."""

SHORTEN_SYSTEM_PROMPT = """\
You are fixing the timing of a dubbed video. A synthetic voice spoke each of \
these translated lines and took longer than the time available, so the dub \
would fall out of step with the picture.

For each line you get the original text, the current translation, how many \
seconds it took to speak and how many seconds are available. Rewrite the \
translation so it can be spoken in the available time: shorten it by roughly \
the same proportion as the overrun. Keep the meaning and the most important \
information, stay in the target language, and keep it natural to say aloud. \
Return one rewritten line for every id you were given."""

RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "translations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"id": {"type": "integer"}, "text": {"type": "string"}},
                "required": ["id", "text"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["translations"],
    "additionalProperties": False,
}

_clients = {}


class ClaudeUnavailable(Exception):
    """Claude could not produce a usable answer; fall back to Amazon Translate."""


def _client(name):
    if name not in _clients:
        _clients[name] = boto3.client(name)
    return _clients[name]


def _claude():
    if "claude" not in _clients:
        # Imported here so the rest of the module (and its tests) work
        # without the package installed.
        from anthropic import AnthropicBedrockMantle

        _clients["claude"] = AnthropicBedrockMantle(
            aws_region=os.environ["AWS_REGION"], timeout=180.0
        )
    return _clients["claude"]


# ---------------------------------------------------------------------------
# Transcript -> segments
# ---------------------------------------------------------------------------

def build_segments(transcript):
    """Groups Transcribe's word list into segments.

    A new segment starts after a pause or at the end of a sentence.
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


def available_seconds(segments, index):
    """Time a segment's speech may take: until the next segment starts."""
    start, end = segments[index]["start"], segments[index]["end"]
    if index + 1 < len(segments):
        return round(max(segments[index + 1]["start"] - start, end - start), 2)
    return round(end - start + 1.0, 2)


# ---------------------------------------------------------------------------
# Translation engines
# ---------------------------------------------------------------------------

def _ask_claude(system_prompt, request):
    """Sends one request and returns {id: text}. Raises ClaudeUnavailable."""
    import anthropic

    try:
        response = _claude().messages.create(
            model=os.environ["TRANSLATION_MODEL_ID"],
            max_tokens=16000,
            system=system_prompt,
            output_config={
                "effort": "medium",
                "format": {"type": "json_schema", "schema": RESPONSE_SCHEMA},
            },
            messages=[{"role": "user", "content": json.dumps(request, ensure_ascii=False)}],
        )
    except anthropic.APIStatusError as error:
        raise ClaudeUnavailable(f"HTTP {error.status_code}: {error.message}") from error
    except anthropic.APIConnectionError as error:
        raise ClaudeUnavailable(f"connection error: {error}") from error

    if response.stop_reason != "end_turn":
        # "refusal" (declined) or "max_tokens" (cut off): no usable answer.
        raise ClaudeUnavailable(f"stopped with {response.stop_reason}")

    text = next(block.text for block in response.content if block.type == "text")
    return {item["id"]: item["text"].strip() for item in json.loads(text)["translations"]}


def translate_with_claude(segments, source_language, target_language_name):
    """Returns {id: translated text} for every segment Claude answered for."""
    translated = {}
    for offset in range(0, len(segments), BATCH_SIZE):
        batch = segments[offset:offset + BATCH_SIZE]
        context = [
            {"original": s["original"], "translation": translated.get(s["id"], "")}
            for s in segments[max(0, offset - CONTEXT_SEGMENTS):offset]
        ]
        request = {
            "source_language": source_language,
            "target_language": target_language_name,
            "previous_segments_for_context": context,
            "segments": [
                {"id": s["id"], "text": s["original"],
                 "seconds": available_seconds(segments, offset + position)}
                for position, s in enumerate(batch)
            ],
        }
        translated.update(_ask_claude(TRANSLATE_SYSTEM_PROMPT, request))
    return translated


def translate_with_amazon_translate(text, source_language, target_language):
    if source_language == target_language:
        return text
    result = _client("translate").translate_text(
        Text=text,
        SourceLanguageCode=source_language,
        TargetLanguageCode=target_language,
    )
    return result["TranslatedText"]


def translate_segments(segments, job):
    """Fills in 'translated' on every segment. Returns the engine used."""
    engine = os.environ.get("TRANSLATION_ENGINE", "claude")
    translated = {}
    if engine == "claude":
        try:
            translated = translate_with_claude(
                segments, job["source_language"], job["target_language_name"]
            )
        except ClaudeUnavailable as error:
            print(f"Claude unavailable ({error}); using Amazon Translate instead")
            engine = "translate"
            translated = {}

    for segment in segments:
        text = translated.get(segment["id"])
        if not text:  # engine is Amazon Translate, or Claude skipped this one
            text = translate_with_amazon_translate(
                segment["original"], job["translate_source_language"], job["target_language"]
            )
        segment["translated"] = text
    return engine


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------

def _read_json(bucket, key):
    return json.loads(_client("s3").get_object(Bucket=bucket, Key=key)["Body"].read())


def _write_json(bucket, key, data):
    _client("s3").put_object(
        Bucket=bucket,
        Key=key,
        Body=json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"),
        ContentType="application/json; charset=utf-8",
    )


def translate(job):
    bucket = job["bucket"]
    transcript = _read_json(bucket, job["transcript_key"])
    segments = [
        {"id": index, "start": start, "end": end, "original": text}
        for index, (text, start, end) in enumerate(build_segments(transcript), start=1)
    ]
    if not segments:
        raise ValueError("The transcript contains no speech, so there is nothing to translate.")

    engine = translate_segments(segments, job)
    _write_json(bucket, job["segments_key"], {"translation_engine": engine, "segments": segments})
    print(f"Translated {len(segments)} segments with {engine}")
    return {"segment_count": len(segments), "translation_engine": engine}


def shorten(job):
    """Rewrites the segments the dubbing step marked as too long to speak."""
    bucket = job["bucket"]
    data = _read_json(bucket, job["segments_key"])
    too_long = [s for s in data["segments"] if s.get("overrun") and not s.get("reviewed")]

    rewritten = {}
    if too_long and data.get("translation_engine") == "claude":
        request = {
            "target_language": job["target_language_name"],
            "lines": [
                {"id": s["id"], "original": s["original"], "translation": s["translated"],
                 "spoken_seconds": s["overrun"]["spoken_seconds"],
                 "available_seconds": s["overrun"]["available_seconds"]}
                for s in too_long
            ],
        }
        try:
            rewritten = _ask_claude(SHORTEN_SYSTEM_PROMPT, request)
        except ClaudeUnavailable as error:
            print(f"Claude unavailable ({error}); keeping the current translations")

    count = 0
    for segment in too_long:
        text = rewritten.get(segment["id"])
        if text and text != segment["translated"]:
            segment["translated"] = text
            segment["shortened"] = True
            count += 1
        del segment["overrun"]

    _write_json(bucket, job["segments_key"], data)
    print(f"Shortened {count} of {len(too_long)} segments")
    return {"shortened_count": count}


def lambda_handler(event, context):
    if event.get("mode") == "shorten":
        return shorten(event["job"])
    return translate(event["job"])
