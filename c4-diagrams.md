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
        WebPage[Web Pages<br/>Container: HTML/JavaScript<br/>Upload form, video list, review page and player]

        CDN[Delivery<br/>Container: Amazon CloudFront<br/>Serves the web pages, API and streams]

        WebApi[Web API<br/>Container: API Gateway + Lambda + Python<br/>Lists jobs, issues upload links, accepts reviews]

        JobsTable[Jobs Table<br/>Container: Amazon DynamoDB<br/>Status, playback link and review token of every job]

        MediaBucket[Media Bucket<br/>Container: Amazon S3<br/>Uploaded videos and per-job working files]

        Trigger[Upload Trigger<br/>Container: Amazon EventBridge<br/>Starts a job when a video is uploaded]

        StepFunc[Workflow<br/>Container: AWS Step Functions<br/>Runs the job, calls AWS services directly, waits for jobs and reviews]

        PrepareLambda[Prepare Job<br/>Container: AWS Lambda + Python<br/>Validates the request and plans the job]

        TranslateLambda[Translate Subtitles<br/>Container: AWS Lambda + Python<br/>Translates segments and rewords lines that are too long]

        DubLambda[Create Dub<br/>Container: AWS Lambda + Python<br/>Speaks each line, fits it to its time slot, builds the audio track]

        OutputBucket[Output Bucket<br/>Container: Amazon S3<br/>Finished HLS streams and web pages]

        Alerts[Failure Alerts<br/>Container: EventBridge + SNS<br/>Notifies when a job fails]
    end

    %% External Systems
    Transcribe[Amazon Transcribe<br/>Software System]
    Bedrock[Claude on Amazon Bedrock<br/>Software System]
    Translate[Amazon Translate<br/>Software System<br/>Fallback]
    Polly[Amazon Polly<br/>Software System]
    MediaConvert[AWS MediaConvert<br/>Software System]

    %% User interactions
    User -->|Uploads, reviews and watches| WebPage
    WebPage -->|Loaded from, calls API through| CDN
    CDN -->|/api/| WebApi
    WebApi -->|Reads jobs, takes review token| JobsTable
    WebApi -.->|Signs upload link for| MediaBucket
    WebApi -->|Saves corrections| MediaBucket
    WebApi -->|Resumes after review| StepFunc
    WebPage -->|Uploads video with link| MediaBucket

    %% Workflow
    MediaBucket -.->|Object created| Trigger
    Trigger -->|Starts| StepFunc
    StepFunc -->|Invokes| PrepareLambda
    StepFunc -->|Starts and polls job| Transcribe
    StepFunc -->|Invokes| TranslateLambda
    StepFunc -->|Records status, stores review token| JobsTable
    StepFunc -->|Invokes, repeats if lines are too long| DubLambda
    StepFunc -->|Runs job and waits| MediaConvert
    StepFunc -.->|Failure events| Alerts
    Alerts -.->|Email| User

    %% Storage
    Transcribe <-->|Reads video, writes transcript| MediaBucket
    TranslateLambda <-->|Reads/Writes| MediaBucket
    DubLambda <-->|Reads/Writes| MediaBucket
    MediaConvert -->|Reads video, audio, subtitles| MediaBucket
    MediaConvert -->|Writes HLS stream| OutputBucket
    CDN -->|Reads| OutputBucket

    %% External service calls
    TranslateLambda -->|Translates and shortens with| Bedrock
    TranslateLambda -.->|Falls back to| Translate
    DubLambda -->|Speaks each line with| Polly

    %% Styling
    classDef person fill:#08427b,stroke:#052e56,stroke-width:2px,color:#fff
    classDef container fill:#1168bd,stroke:#0b4884,stroke-width:2px,color:#fff
    classDef external fill:#999999,stroke:#6b6b6b,stroke-width:2px,color:#fff

    class User person
    class WebPage,CDN,WebApi,JobsTable,MediaBucket,Trigger,StepFunc,PrepareLambda,TranslateLambda,DubLambda,OutputBucket,Alerts container
    class Transcribe,Bedrock,Translate,Polly,MediaConvert external
```

## C3 - Component Diagram (Translate Subtitles)

This diagram shows the internal components of the Translate Subtitles Lambda function ([functions/translate_subtitles](functions/translate_subtitles/lambda_function.py)).

```mermaid
graph TB
    subgraph "Translate Subtitles Container (Lambda)"
        LambdaHandler[lambda_handler<br/>Component: Python Function<br/>Chooses translate or shorten mode]

        TranslateMode[translate<br/>Component: Python Function<br/>Transcript to translated segments]

        ShortenMode[shorten<br/>Component: Python Function<br/>Rewords segments marked too long]

        SegmentBuilder[build_segments<br/>Component: Python Function<br/>Groups transcribed words by sentence and pause]

        EngineChooser[translate_segments<br/>Component: Python Function<br/>Uses Claude, falls back to Amazon Translate]

        ClaudeCaller[_ask_claude<br/>Component: Python Function<br/>One structured request to Claude]
    end

    %% External dependencies
    S3Client[Amazon S3 Client<br/>Component: Boto3]
    ClaudeClient[Claude Client<br/>Component: Anthropic SDK for Bedrock]
    TranslateClient[Amazon Translate Client<br/>Component: Boto3]

    %% Data stores
    WorkFolder[Media Bucket work/job id/<br/>Data Store: S3 Prefix<br/>transcript.json, segments.json]

    %% Component interactions
    LambdaHandler --> TranslateMode
    LambdaHandler --> ShortenMode
    TranslateMode -->|Builds segments| SegmentBuilder
    TranslateMode -->|Translates| EngineChooser
    EngineChooser -->|Batches with context and timing| ClaudeCaller
    EngineChooser -.->|Fallback, line by line| TranslateClient
    ShortenMode -->|Lines with measured and available time| ClaudeCaller
    ClaudeCaller --> ClaudeClient
    TranslateMode -->|Reads transcript, writes segments| S3Client
    ShortenMode -->|Reads and writes segments| S3Client

    %% External connections
    S3Client <-->|Read/Write| WorkFolder
    ClaudeClient -->|Messages API| BedrockService[Claude on Amazon Bedrock]
    TranslateClient -->|API calls| TranslateService[Amazon Translate Service]

    %% Styling
    classDef component fill:#85bbf0,stroke:#5d82a8,stroke-width:2px,color:#000
    classDef external fill:#999999,stroke:#6b6b6b,stroke-width:2px,color:#fff
    classDef datastore fill:#f0ad4e,stroke:#d58512,stroke-width:2px,color:#000

    class LambdaHandler,TranslateMode,ShortenMode,SegmentBuilder,EngineChooser,ClaudeCaller component
    class S3Client,ClaudeClient,TranslateClient,BedrockService,TranslateService external
    class WorkFolder datastore
```

## Architecture Flow Summary

The system follows this high-level flow:

1. **User uploads video** (from the web page or directly to S3) → EventBridge starts the Step Functions workflow
2. **Prepare job** → Validates the request and decides languages, voices and file locations
3. **Transcription** → Step Functions runs an Amazon Transcribe job and waits for it
4. **Translation** → Claude on Amazon Bedrock translates the segments, with Amazon Translate as a fallback
5. **Review (optional)** → The workflow pauses until a person approves or corrects the translation on the web page
6. **Dubbing** → Amazon Polly speaks each segment; lines that do not fit their time slot are sped up or sent back to Claude for a shorter wording
7. **Media Processing** → Step Functions runs a MediaConvert job that combines the original video with the new audio and subtitles
8. **Delivery** → The job is marked ready in the jobs table, and the web page lists it with a link to the stream served through CloudFront

Step Functions orchestrates the whole workflow and talks to Transcribe, DynamoDB and MediaConvert directly. Lambda functions are used only where there is real logic to run, and S3 holds all intermediate and final outputs.
