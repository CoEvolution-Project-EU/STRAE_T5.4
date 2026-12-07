# STR Assurance Engine - Architecture

## Architecture

![STRAE Architecture](graphics/strae_arch.png)

## AIMBOM Generation

The AIMBOM generation process is responsible for transforming validated reports into structured AIMBOMs. When a request is made for a specific AI model, STRAE retrieves all relevant reports from the Report Pool and passes them through a report validation stage, where their format, integrity, and completeness are checked. Finally, the engine consolidates these reports, using the AIMBOM Generator, to create the final security report. This process aligns the collected data with trustworthiness, fairness and ethical guidelines (as defined in T1.5 and D1.4 respectively) and ensures that security, robustness, and context-awareness findings are fully represented. The finalized AIMBOM is stored in the Security Assurance Pool and made available to the CoEvolution Hub. This ensures that every assessed AI model is accompanied by a transparent, standardized, and trustworthy record of its development, evaluation, and assurance processes.

### AIMBOM Generation Flow

![AIMBOM Generation Flow](graphics/AIMBOM_Generation.png)

### AIMBOM Deprecation Flow

When a model UUID and version already has an AIMBOM associated with it, STRAE generates a new version of that AIMBOM. Every AIMBOM, new or updated, is built from all the reports with the same generation flow; an update also carries a `previous_aimbom` reference:

1. The previous AIMBOM and all seven reports are downloaded concurrently. The previous AIMBOM must pass [report validation](#report-validation) (schema, model and signature) and be signed by CoEvolution, and so must every report, changed or not.
2. The previous AIMBOM's `metadata.component` must match the AI model info report, so an AIMBOM can't continue another model's lineage.
3. The reports that changed are found by comparing each report's BOM-Link (`urn:cdx:{uuid}/{version}`) with the previous AIMBOM's external reference for its report type. They must be the assessment and risk reports, the gadgets report alone, or all three (`ALLOWED_UPDATED_REPORT_SETS`). An update in which no report changed, or any other report changed, is rejected (`422`).
4. The AIMBOM is built from the reports, like a new AIMBOM, with fresh metadata (`timestamp`, `tools`). It keeps the previous AIMBOM's serial number, with its version + 1, so it is identifiable as an update rather than a new artifact.
5. The AIMBOM is signed, validated and stored, like a new AIMBOM.

Since every report is validated again, an update fails if a report that did not change no longer passes validation, for example after a report model or trust list change.

This allows the CoEvolution Hub to keep a single AIMBOM lineage per model, with each update producing a new version rather than a disconnected artifact.

### Report Validation

Every report used for generation, and the generated AIMBOM itself, is validated by `services/validator.py` in this order:

1. **CycloneDX schema:** the document is validated against the CycloneDX 1.7 JSON schema.
2. **Report model:** the document is validated against the Pydantic model of its report type (or the `AIMBOM` model).
3. **Signature:** the document must have a valid `ES256` signature in the [signature format](#signature-format) STRAE uses. It is verified with the public key of the first certificate in `signature.certificatePath`.

4. **Signer:** the SHA-256 of the signing certificate's public key is looked up in the trust list (`TRUSTED_KEYS_PATH`), which lists every key STRAE signs, or has signed, with. A valid signature from a key that is not in the list is not an error, but the document is not *signed by CoEvolution*. The certificate's validity dates are not checked: documents signed before a certificate expired, or before a key was retired, still verify.

If an input report fails any of these checks, or is not signed by CoEvolution, generation is rejected (`422` from `/api/generate`; the Kafka event is logged and committed). The previous AIMBOM of an update must be signed by CoEvolution too, since the new version continues its serial number and is compared with its external references. If the generated AIMBOM fails these checks, generation fails with an internal error. If the trust list can't be loaded, generation fails like a signing material error (`500`; the Kafka event is dropped for replay).

Before signing, STRAE also checks that the signing certificate is within its validity dates and that its key is in the trust list. Otherwise it refuses to sign (`500` from `/api/sign` and `/api/generate`; the Kafka event is logged as `request dropped` for replay). See [Rotating the signing key/certificate](deployment.md#rotating-the-signing-keycertificate).

## AIMBOM Validation

`GET /api/validation/{uuid}/{version}` checks the AIMBOM of a model version and the reports it references. The AIMBOM and its reports are fetched from the storage backend:

- **Orchestrator:** `GET /models/{uuid}/versions/{version}/aimbom` returns the model version's completed AIMBOM (`aimbom_report`) and the exact signed reports it was generated from, which are then downloaded concurrently. If no completed AIMBOM exists, `aimbom_report` is `null` (with the latest signed reports) and the AIMBOM is reported as not found. This endpoint doesn't need authentication. Reports that are `null`, or whose file does not exist, are left out, and the validator reports them as missing.
- **MinIO:** the first (earliest uploaded) AIMBOM under `<AIMBOMS_BUCKET>/<uuid>/<version>/` and the version 1 reports `<REPORTS_BUCKET>/<uuid>/<version>/<report_type>.json`.

The validator then checks, stopping at the first problem:

1. The AIMBOM passes [report validation](#report-validation) (schema, model and signature).
2. Every report passes report validation.
3. The AIMBOM's external references match the reports. Each reference must have a known report type (from its `comment`, e.g. `Risk Assessment`), appear only once, and point at the BOM-Link of that report (`urn:cdx:<report serial number UUID>/<report version>`). Every report must be referenced.

The response has the same format whether the AIMBOM is valid or not:

```json
{
  "detail": "AIMBOM validation completed",
  "model_uuid": "163723c9-173b-4ce2-abc1-4de2b25a7012",
  "model_version": "v1.0",
  "status": "VALID",
  "signed_by_coevolution": true
}
```

If a check fails, `status` is `INVALID` and `detail` describes the first problem found, e.g. `Report risk_report has an invalid signature: ...`. An invalid AIMBOM still returns `200`, because the validation itself succeeded.

For a `VALID` AIMBOM, `signed_by_coevolution` is `true` only if the AIMBOM and every report are signed with a key in the trust list (see [Report Validation](#report-validation)), and `false` if any of them is signed with another key. It is `null` when `status` is `INVALID`, because validation stops at the first problem. Clients should check `status` first, then `signed_by_coevolution`.

## Signature Format

Reports and AIMBOMs are signed following the [JSON Signature Format (JSF)](https://cyberphone.github.io/doc/security/jsf.html), which CycloneDX uses for its `signature` property (`services/signing.py`):

```json
"signature": {
  "algorithm": "ES256",
  "certificatePath": ["MIICiTCCAi-gAwIBAgIU..."],
  "value": "i_eMUYV8eAtmJ7k6eNacxnn4fM1etnQLlvGAVrSxDvN..."
}
```

- `algorithm` is always `ES256` (ECDSA with P-256 and SHA-256).
- `certificatePath` contains the signing certificate, DER-encoded as unpadded base64url. Only the signing certificate is included, which JSF allows, since the path is not required to be complete.
- `value` is the raw 64-byte `r||s` signature, as JWA (RFC 7518) defines for `ES256`, encoded as unpadded base64url. It is not a DER/ASN.1 signature.

Signing:

1. Remove any existing `signature` and add `{"algorithm", "certificatePath"}`, without `value`.
2. Canonicalize the whole document with RFC 8785 (JCS).
3. Sign the canonical UTF-8 bytes and add the result as `value`.

Verification removes `value`, canonicalizes the document again and verifies the signature over those bytes. Any change to the document after signing, including to `algorithm` or `certificatePath`, invalidates the signature. Key order and whitespace don't, since JCS normalizes them.

Verification only accepts unpadded base64url for `certificatePath` and `value`: standard base64, padding and any other characters are rejected. The optional JSF properties `publicKey`, `keyId`, `extensions` and `excludes` are not supported.

The JSF specification's `ES256` example with a certificate path (`code/data/jsf/p256_es256_certificate_path.json`) is part of the tests, to check that STRAE verifies signatures produced by other JSF implementations.

## Report Signing

Every report uploaded to the CoEvolution Hub must be signed by STRAE before it reaches its final bucket. The Orchestrator first stores an uploaded report in a pending bucket (`<bucket>-pending`) and publishes a signing request on the `strae_sign_requests` Kafka topic. STRAE then signs the report and uploads the signed copy to the final bucket:

```text
report uploaded → <bucket>-pending
        ↓
Orchestrator → strae_sign_requests
        ↓
STRAE: download → sign → upload the signed copy to <bucket> with original_file_id
```

A signing request has the same format on the Kafka topic and on the `/api/sign` endpoint:

```json
{
  "model_uuid": "c83a24fc-75cc-4343-ac88-819ec36d5842",
  "version": "v1.0",
  "target_pool": "RP",
  "target_bucket": "risk-reports",
  "tags": ["assessment", "security"],
  "files": [
    {
      "_id": "6ae735e37ceea4671026265d",
      "bucket": "risk-reports-pending",
      "filename": "risk-report.json",
      "download_url": "https://aegis.coevolution-project.eu/api/v1/files/download/6ae735e37ceea4671026265d"
    }
  ]
}
```

`tags` is optional and is sent with every signed copy as a comma-separated string. The Kafka event also carries fields that signing doesn't use (`event`, `model_name`, `pool`, ...), which are ignored.

For each entry in `files`, the Report Signer (`services/report_signer.py`):

1. Downloads the file from its `download_url`. The file must be a JSON object.
2. Signs it with the configured signing key and certificate (see [Signature Format](#signature-format)).
3. Uploads the signed copy to `target_pool` / `target_bucket` for `model_uuid` / `version`, with `original_file_id` set to the file's `_id`. Each file is uploaded in its own request.

How the outcome of each file is handled:

- **Already signed:** if the Orchestrator answers `409`, the original has already been signed (e.g. by an earlier attempt of the same request). STRAE treats the file as done, so a request can safely be sent again.
- **Rejected:** if the Orchestrator answers `400` (e.g. the original doesn't belong to the given model version or bucket), the upload is rejected.
- **Problems with one file** (missing, not a JSON object, rejected, or a download or upload the Orchestrator refuses with another `4xx`) don't stop the remaining files from being signed. They are reported together once all files have been processed, and the most serious one decides the status code, whatever the order of the files: a file that can't be retrieved or uploaded for another reason (`500`) outranks a rejected upload or an invalid file (`422`), which outranks a missing file (`409`).
- **Storage unavailability** (connection errors, `5xx` responses, authentication failures) **and signing material errors** affect every file, so processing stops at the first one. The error then also states how many files were signed so far and lists any earlier per-file failures.

## System Overview

STRAE is organized as a modular FastAPI application with a clear separation between HTTP entrypoints, background processing, external integrations, and domain services. The API layer accepts generation and signing requests, while a dedicated worker handles the same requests asynchronously from Kafka. Both entrypoints call the same services, which are responsible for validation, generation, signing, authentication, storage access, and orchestration with external systems.

## Core Components

- API layer: Exposes the public HTTP endpoints and coordinates request validation, business logic, and response formatting.
- AIMBOM Generator: Consolidates validated report payloads into the structured AIMBOM schema used by STRAE and ensures the final artifact follows the expected format.
- Report Gathering: Retrieves report payloads from the orchestrator/storage backend, resolves download URLs, and ensures all required source documents are available before generation.
- Signing: Applies digital signing to reports and generated AIMBOMs as needed, and verifies their signatures, ensuring integrity and provenance for downstream consumers.
- Validator: Validates reports and AIMBOMs (schema, model and signature) for generation, and validates stored AIMBOMs and their references for `/api/validation` (see [AIMBOM Validation](#aimbom-validation)).
- Report Signer: Downloads the reports of a signing request, signs them and uploads the signed copies to their final bucket (see [Report Signing](#report-signing)).
- Worker process: Consumes AIMBOM generation and report signing requests from Kafka, decoupling asynchronous execution from the API. The Kafka-specific event handling lives in `app/consumers/`.

## Request and Processing Flow

1. A client submits a generation request through the API with generation metadata: the model UUID and version, references to all the reports and, optionally, a reference to the previous AIMBOM for that model.
2. The application downloads the referenced reports (and the previous AIMBOM, if provided) from the configured storage/orchestrator source.
3. Each report is validated for schema compliance, completeness, and signature integrity before being used in AIMBOM generation (see [Report Validation](#report-validation)).
4. The generator builds the AIMBOM from the validated reports. If a previous AIMBOM was supplied, it first checks that it describes the same model and that the changed reports are an allowed combination, and the new AIMBOM keeps its serial number with its version + 1 (see [AIMBOM Deprecation Flow](#aimbom-deprecation-flow)). The output is signed in both cases.
5. The resulting AIMBOM is stored in the Security Assurance Pool.

## API Endpoints

| Endpoint | Method | Description | Input | Output |
|----------|--------|-------------|-------|--------|
| `/api/status` | GET | Health check endpoint for the STRAE API | - | Health status and version information |
| `/api/sign` | POST | Downloads, signs and uploads the files of a signing request (see [Report Signing](#report-signing)) | `signing_metadata`: `model_uuid`, `version`, `target_pool`, `target_bucket`, `files` | Confirmation message, destination, the files of the request (`original_file_id`, `filename`), and the `signed` and `already_signed` counts |
| `/api/generate` | POST | Generates an AIMBOM for a given model UUID and version by aggregating reports from the configured storage backend, or produces an updated version of an existing AIMBOM when `previous_aimbom` is provided in the `generation_metadata` | `generation_metadata`: `model_uuid`, `version`, `reports` and optionally `previous_aimbom` | Confirmation message, AIMBOM identifier and version |
| `/api/validation/{uuid}/{version}` | GET | Validates the AIMBOM of a model version and the reports it references (see [AIMBOM Validation](#aimbom-validation)) | `uuid`, `version` (path) | `detail`, `model_uuid`, `model_version` and `status` (`VALID` or `INVALID`) |

`/api/sign` and `/api/generate` require a Keycloak access token of the Orchestrator's realm (`Authorization: Bearer <token>`), as the Orchestrator does for its write endpoints. The token is validated locally against the realm's public keys (JWKS): its signature, issuer, expiry and type (an access token, not an ID or refresh token), and its audience when `KEYCLOAK_AUDIENCE` is set. A missing or invalid token returns `401`, and `503` is returned if the public keys can't be fetched from Keycloak. `/api/status` and `/api/validation` are public. The check can be turned off with `AUTH_ENABLED` (it is off in the `api-dev` Docker profile).

`/api/sign` maps errors to status codes as follows: a report that doesn't exist (`404`) returns `409`, an invalid file or a rejected upload (`400`) returns `422`, storage unavailability (connection errors, `5xx` responses, authentication failures) returns `503`, and signing material errors and any other error (including any other `4xx` when downloading or uploading a file) return `500`.

`/api/generate` maps errors to status codes as follows: a report or previous AIMBOM that doesn't exist (`404`) returns `409`, a report or previous AIMBOM that is not valid JSON or fails validation (schema, model or signature), or an AIMBOM upload the Orchestrator rejects (`400`), returns `422`, storage unavailability (connection errors, `5xx` responses, authentication failures) returns `503`, and signing material errors and any other error (including a generated AIMBOM that fails validation, or any other `4xx` when downloading or uploading a file, such as a `403` or an upload `409`) return `500`.

`/api/validation` returns `200` with `status` `INVALID` for an AIMBOM or report that is invalid, not valid JSON, or missing. A model version without an AIMBOM returns `404`. When the files can't be read from the storage backend, the response is not `INVALID`, because nothing is known about the AIMBOM: it is `503` if the backend is unavailable (connection errors, `5xx` responses, authentication failures), and `500` if it refuses the request (any other `4xx`, or a malformed response). Any other error returns `500`.

## Kafka Worker

The Kafka worker (`python -m app.worker`) processes AIMBOM generation and report signing requests asynchronously, decoupled from the API. It runs one consumer per topic, each in its own consumer group, so the two topics are read and committed independently and a slow request on one topic never delays the other:

| Topic (setting) | Consumer group (setting) | `auto_offset_reset` (setting) | Handler |
|---|---|---|---|
| `strae` (`KAFKA_TOPIC`) | `strae` (`KAFKA_GROUP_ID`) | `latest` (`KAFKA_AUTO_OFFSET_RESET`) | `consumers/generation.py` |
| `strae_sign_requests` (`KAFKA_SIGNING_TOPIC`) | `strae-signing` (`KAFKA_SIGNING_GROUP_ID`) | `latest` (`KAFKA_SIGNING_AUTO_OFFSET_RESET`) | `consumers/signing.py` |

`auto_offset_reset` only applies when a consumer group has no committed offset. Otherwise the consumer resumes from its committed offset, so requests sent while the worker is stopped are processed when it starts again. Both consumers use `latest`, so a group without a committed offset skips the requests already in the topic. This happens:

- the first time the group starts, e.g. requests sent before the worker was first deployed,
- when the group ID changes, which creates a new group,
- when the group's offsets expire, after the group has had no members for longer than the broker's `offsets.retention.minutes` (7 days by default).

AIMBOM generation requests must not be processed again, because that would create duplicate AIMBOM versions. A skipped signing request leaves its report in the pending bucket, but signing requests are safe to process again, since already signed files are skipped. They can be replayed by hand (see [Replaying dropped signing requests](deployment.md#replaying-dropped-signing-requests)).

### Commits and Error Handling

Every message is committed once it has been processed, whether it succeeded or not, so a failing message never blocks the queue. Only the message's own partition is committed. Failures are logged and not retried, like in the other CoEvolution components:

- **Invalid payloads** (not JSON, not a JSON object, missing or invalid fields) are logged and skipped.
- **Errors caused by the request** (e.g. a missing report, a report that fails schema validation or has an invalid signature, or an upload the Orchestrator rejects) are logged.
- **Errors not caused by the request** (storage or connection errors, signing material errors, unexpected errors) are logged as `request dropped`, together with the full event, so the request can be sent again. For signing, the request can also be replayed by resetting the consumer group's offset (see [Deployment](deployment.md#replaying-dropped-signing-requests)).

### AIMBOM Generation Events

The generation handler branches on the event's `event` field:

- For a new AIMBOM request, the reports to use are read from the event's `reports` field.
- For a new AIMBOM request, `reports.aimbom_report` must be `null` (or absent).
- For an `updated-aimbom-requested` event, an existing AIMBOM should be deprecated/updated instead. The event's `reports` contains the full report set, like a new AIMBOM request (the latest signed version of each report, whether it changed or not), and `reports.aimbom_report` is the previous AIMBOM: the latest completed AIMBOM of the model version. The handler extracts `aimbom_report` as `previous_aimbom`, and the generator produces a new, incremented version of the AIMBOM (see [AIMBOM Deprecation Flow](#aimbom-deprecation-flow)).

Processing flow:

1. Consume message from the `strae` topic
2. Validate payload (`model_uuid`, `version`)
3. Determine event type and derive `previous_aimbom` (`reports.aimbom_report`, for an AIMBOM update) and the reports from `reports`
4. Retrieve the required reports (and previous AIMBOM, if any) via the orchestrator API
5. Execute AIMBOM generation or update
6. Store the generated/updated AIMBOM in the security assurance pool
7. Commit the Kafka offset

### Report Signing Events

Processing flow:

1. Consume message from the `strae_sign_requests` topic
2. Validate the payload as a signing request (`model_uuid`, `version`, `target_pool`, `target_bucket`, and `_id`, `filename`, `download_url` for each file)
3. Download, sign and upload each file (see [Report Signing](#report-signing))
4. Commit the Kafka offset

## Logging

Each layer (storage clients, services) logs a single line when an error occurs. The full traceback is logged only once, where the error is finally handled: in the API route or the Kafka handler. Since every error is raised from the one underneath it, that traceback shows the whole chain, e.g. from the HTTP connection error up to the signing error.
