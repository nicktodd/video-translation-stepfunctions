# C4 Model Diagrams for Video Translation Application

This document contains C1, C2, and C3 diagrams for the automated video translation and transcoding pipeline using the C4 model architecture.

## C1 - System Context Diagram

This diagram shows the high-level view of the video translation system and how users and external systems interact with it.

```mermaid
graph TB
    User[Video Content Creator<br/>Person]
    VideoSystem[Automated Video Translation System<br/>Software System<br/>Translates videos into different languages with AI-generated voice and subtitles]
    
    %% External Systems
    AWS[Amazon Web Services<br/>Software System<br/>Cloud platform providing AI/ML services]
    WebBrowser[Web Browser<br/>Software System<br/>Views translated video content]
    
    %% Relationships
    User -->|Uploads original video| VideoSystem
    User -->|Views translated content| WebBrowser
    VideoSystem -->|Uses AI/ML services| AWS
    VideoSystem -->|Serves translated videos| WebBrowser
    WebBrowser -->|Displays content from| VideoSystem
    
    %% Styling
    classDef person fill:#08427b,stroke:#052e56,stroke-width:2px,color:#fff
    classDef system fill:#1168bd,stroke:#0b4884,stroke-width:2px,color:#fff
    classDef external fill:#999999,stroke:#6b6b6b,stroke-width:2px,color:#fff
    
    class User person
    class VideoSystem system
    class AWS,WebBrowser external
```

## C2 - Container Diagram

This diagram shows the high-level technology choices and how responsibilities are distributed across containers within the video translation system.

```mermaid
graph TB
    User[Video Content Creator<br/>Person]

    subgraph "Video Translation System"
        MediaBucket[Media Bucket<br/>Container: Amazon S3<br/>Uploaded videos and per-job working files]

        Trigger[Upload Trigger<br/>Container: Amazon EventBridge<br/>Starts a job when a video is uploaded]

        StepFunc[Workflow<br/>Container: AWS Step Functions<br/>Runs the job, calls AWS services directly and waits for them]

        PrepareLambda[Prepare Job<br/>Container: AWS Lambda + Python<br/>Validates the request and plans the job]

        TranslateLambda[Translate Subtitles<br/>Container: AWS Lambda + Python<br/>Translates text and creates subtitles]

        SSMLLambda[Create SSML<br/>Container: AWS Lambda + Python<br/>Converts subtitles to speech markup]

        SpeechLambda[Start Speech<br/>Container: AWS Lambda + Python<br/>Starts the AI voice synthesis]

        OutputBucket[Output Bucket<br/>Container: Amazon S3<br/>Finished HLS streams and player page]

        CDN[Delivery<br/>Container: Amazon CloudFront<br/>Serves the web page, API and streams]

        WebPage[Web Page<br/>Container: HTML/JavaScript<br/>Upload form, list of videos and player]

        WebApi[Web API<br/>Container: API Gateway + Lambda + Python<br/>Lists jobs and issues upload links]

        JobsTable[Jobs Table<br/>Container: Amazon DynamoDB<br/>Status and playback link of every job]

        Alerts[Failure Alerts<br/>Container: EventBridge + SNS<br/>Notifies when a job fails]
    end

    %% External Systems
    Transcribe[Amazon Transcribe<br/>Software System]
    Translate[Amazon Translate<br/>Software System]
    Polly[Amazon Polly<br/>Software System]
    MediaConvert[AWS MediaConvert<br/>Software System]

    %% User interactions
    User -->|Uploads and watches| WebPage
    WebPage -->|Loaded from, calls API through| CDN
    CDN -->|/api/| WebApi
    WebApi -->|Reads jobs| JobsTable
    WebApi -.->|Signs upload link for| MediaBucket
    WebPage -->|Uploads video with link| MediaBucket
    StepFunc -->|Records job status| JobsTable

    %% Workflow
    MediaBucket -.->|Object created| Trigger
    Trigger -->|Starts| StepFunc
    StepFunc -->|Invokes| PrepareLambda
    StepFunc -->|Starts and polls job| Transcribe
    StepFunc -->|Invokes| TranslateLambda
    StepFunc -->|Invokes| SSMLLambda
    StepFunc -->|Invokes| SpeechLambda
    StepFunc -->|Polls task| Polly
    StepFunc -->|Runs job and waits| MediaConvert
    StepFunc -.->|Failure events| Alerts
    Alerts -.->|Email| User

    %% Storage
    Transcribe <-->|Reads video, writes transcript| MediaBucket
    TranslateLambda <-->|Reads/Writes| MediaBucket
    SSMLLambda <-->|Reads/Writes| MediaBucket
    SpeechLambda -->|Reads SSML| MediaBucket
    Polly -->|Writes audio| MediaBucket
    MediaConvert -->|Reads video, audio, subtitles| MediaBucket
    MediaConvert -->|Writes HLS stream| OutputBucket
    CDN -->|Reads| OutputBucket

    %% External service calls
    TranslateLambda -->|Uses| Translate
    SpeechLambda -->|Uses| Polly

    %% Styling
    classDef person fill:#08427b,stroke:#052e56,stroke-width:2px,color:#fff
    classDef container fill:#1168bd,stroke:#0b4884,stroke-width:2px,color:#fff
    classDef external fill:#999999,stroke:#6b6b6b,stroke-width:2px,color:#fff

    class User person
    class MediaBucket,Trigger,StepFunc,PrepareLambda,TranslateLambda,SSMLLambda,SpeechLambda,OutputBucket,CDN,Alerts,WebPage,WebApi,JobsTable container
    class Transcribe,Translate,Polly,MediaConvert external
```

## C3 - Component Diagram (Translate Subtitles)

This diagram shows the internal components of the Translate Subtitles Lambda function ([functions/translate_subtitles](functions/translate_subtitles/lambda_function.py)), which handles text translation and subtitle generation.

```mermaid
graph TB
    subgraph "Translate Subtitles Container (Lambda)"
        LambdaHandler[lambda_handler<br/>Component: Python Function<br/>Reads the transcript, writes both subtitle files]

        SegmentBuilder[build_segments<br/>Component: Python Function<br/>Groups transcribed words into subtitles by sentence and pause]

        Translator[translate_text<br/>Component: Python Function<br/>Translates one subtitle]

        SrtWriter[to_srt<br/>Component: Python Function<br/>Renders subtitles in SRT format]

        TimeFormatter[format_time<br/>Component: Python Function<br/>Formats timestamps for SRT]
    end

    %% External dependencies
    S3Client[Amazon S3 Client<br/>Component: Boto3]
    TranslateClient[Amazon Translate Client<br/>Component: Boto3]

    %% Data stores
    WorkFolder[Media Bucket work/job id/<br/>Data Store: S3 Prefix<br/>transcript.json, original.srt, translated.srt]

    %% Component interactions
    LambdaHandler -->|Builds subtitles| SegmentBuilder
    LambdaHandler -->|Translates each subtitle| Translator
    LambdaHandler -->|Renders both files| SrtWriter
    LambdaHandler -->|Reads transcript, writes SRT files| S3Client
    SrtWriter -->|Formats timestamps| TimeFormatter
    Translator -->|Calls translation API| TranslateClient

    %% External connections
    S3Client <-->|Read/Write| WorkFolder
    TranslateClient -->|API calls| TranslateService[Amazon Translate Service]

    %% Styling
    classDef component fill:#85bbf0,stroke:#5d82a8,stroke-width:2px,color:#000
    classDef external fill:#999999,stroke:#6b6b6b,stroke-width:2px,color:#fff
    classDef datastore fill:#f0ad4e,stroke:#d58512,stroke-width:2px,color:#000

    class LambdaHandler,SegmentBuilder,Translator,SrtWriter,TimeFormatter component
    class S3Client,TranslateClient,TranslateService external
    class WorkFolder datastore
```

## Architecture Flow Summary

The system follows this high-level flow:

1. **User uploads video** (from the web page or directly to S3) → EventBridge starts the Step Functions workflow
2. **Prepare job** → Validates the request and decides languages, voice and file locations
3. **Transcription** → Step Functions runs an Amazon Transcribe job and waits for it
4. **Translation & Subtitles** → Translates text and creates SRT files
5. **SSML Generation** → Converts subtitles to speech markup language
6. **Speech Synthesis** → Amazon Polly generates the AI voice; Step Functions waits for it
7. **Media Processing** → Step Functions runs a MediaConvert job that combines the original video with the new audio and subtitles
8. **Delivery** → The job is marked ready in the jobs table, and the web page lists it with a link to the stream served through CloudFront

Step Functions orchestrates the whole workflow and talks to Transcribe, Polly and MediaConvert directly. Lambda functions are used only where there is real logic to run, and S3 holds all intermediate and final outputs.
