from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.clients.storage_client import (
    StorageAuthError,
    StorageBadRequestError,
    StorageClient,
    StorageConflictError,
    StorageConnectionError,
    StorageInvalidFileError,
    StorageNotFoundError,
    StorageOperationError,
)
from app.core.config import settings
from app.models.aimbom import AIMBOM
from app.models.requests import GenerationMetadata
from app.services.generator import (
    AIMBOMGenerator,
    GeneratorGenerationError,
    GeneratorInvalidReportError,
    GeneratorInvalidUpdateError,
    GeneratorMissingReportError,
    GeneratorSigningError,
    GeneratorStorageError,
    GeneratorUploadRejectedError,
)
from app.services.signing import (
    SigningError,
    TrustListError,
    sign_report,
    verify_report,
)
from app.utils.utils import REPORT_TO_COMMENT, ReportComment, ReportType
from fastapi.encoders import jsonable_encoder

from tests.signing_utils import sign_with_foreign_key
from tests.utils import (
    AIMBOMS_DIR,
    MODEL_UUID,
    MODEL_VERSION,
    REPORTS_DIR,
    Rendezvous,
    create_empty_mock_storage,
    create_new_mock_storage,
    get_generation_metadata,
    get_generation_metadata_deprecation,
    get_generation_metadata_deprecation_gadgets_only,
    get_generation_metadata_deprecation_unchanged,
    get_generation_metadata_deprecation_with_gadgets,
    load_json,
)

# The report behind each external reference of an AIMBOM, for a new generation.
REPORT_FILES = {
    ReportComment.AI_MODEL_INFO: "aimodelinfo_report.json",
    ReportComment.ASSESSMENTS: "assessment_report.json",
    ReportComment.DATASETS: "datasets_report.json",
    ReportComment.DEFENCES: "defence_report.json",
    ReportComment.EU_AI_ACT: "euaiact_report.json",
    ReportComment.GADGETS: "gadgets_report.json",
    ReportComment.RISK_REPORT: "risk_report.json",
}


def report_link(filename: str) -> str:
    """The BOM-Link an AIMBOM should use to reference a report fixture."""

    report = load_json(REPORTS_DIR / filename)
    report_uuid = report["serialNumber"].removeprefix("urn:uuid:")
    # CycloneDX documents without a version are at version 1.
    return f"urn:cdx:{report_uuid}/{report.get('version', 1)}"


@pytest.mark.anyio
async def test_generate_success():
    model_uuid = MODEL_UUID
    model_version = MODEL_VERSION

    storage = create_new_mock_storage()
    generator = AIMBOMGenerator(storage)

    aimbom = await generator.generate(
        GenerationMetadata(**get_generation_metadata(model_uuid, model_version)),
    )

    # Check that the serial numbers are valid URNs
    assert aimbom.serial_number.startswith("urn:uuid:")

    # Check that the external references urls are as expected
    references = {ref.comment: ref for ref in aimbom.external_references}

    for comment, filename in REPORT_FILES.items():
        assert references[comment].url == report_link(filename)

    # Check that the generated AIMBOM signature is valid and can be verified
    verify_report(jsonable_encoder(aimbom, exclude_none=True))

    # Check that the generated AIMBOM reached storage
    assert storage.data[
        f"aimboms/{model_uuid}/{model_version}/aimbom.json"
    ] == jsonable_encoder(aimbom, exclude_none=True)


@pytest.mark.anyio
async def test_generate_missing_reports():
    model_uuid = MODEL_UUID
    model_version = MODEL_VERSION

    storage = create_empty_mock_storage()
    generator = AIMBOMGenerator(storage)

    with pytest.raises(GeneratorMissingReportError):
        await generator.generate(
            GenerationMetadata(**get_generation_metadata(model_uuid, model_version)),
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error, expected",
    [
        (StorageConnectionError("orchestrator down"), GeneratorStorageError),
        (StorageInvalidFileError("not JSON"), GeneratorInvalidReportError),
        (StorageOperationError("orchestrator returned 403"), GeneratorGenerationError),
    ],
)
async def test_report_storage_errors(error, expected):
    storage = MagicMock(spec=StorageClient)
    storage.get_reports_for_model.side_effect = error
    generator = AIMBOMGenerator(storage)

    with pytest.raises(expected):
        await generator.generate(
            GenerationMetadata(**get_generation_metadata(MODEL_UUID, MODEL_VERSION)),
        )


@pytest.mark.anyio
async def test_invalid_report_data():
    model_uuid = MODEL_UUID
    model_version = MODEL_VERSION

    storage = MagicMock(spec=StorageClient)

    storage.get_reports_for_model = AsyncMock(
        return_value={ReportType.AI_MODEL_INFO: {"invalid": "schema"}}
    )

    generator = AIMBOMGenerator(storage)

    with pytest.raises(GeneratorInvalidReportError):
        await generator.generate(
            GenerationMetadata(**get_generation_metadata(model_uuid, model_version)),
        )


@pytest.mark.anyio
async def test_tampered_report_signature_is_rejected():
    storage = create_new_mock_storage()
    risk_report_url = f"reports/{MODEL_UUID}/{MODEL_VERSION}/risk_report.json"
    storage.data[risk_report_url]["metadata"]["timestamp"] = "2000-01-01T00:00:00Z"

    generator = AIMBOMGenerator(storage)

    with pytest.raises(GeneratorInvalidReportError):
        await generator.generate(
            GenerationMetadata(**get_generation_metadata(MODEL_UUID, MODEL_VERSION)),
        )


def tamper_reference(aimbom):
    aimbom["externalReferences"][0]["url"] = (
        "urn:cdx:00000000-0000-4000-8000-000000000000/9"
    )


def remove_signature(aimbom):
    del aimbom["signature"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "tamper",
    [
        # Any edit breaks the signature; a redirected reference is the one
        # that matters most.
        tamper_reference,
        # Without a signature there is nothing to verify, so this must not
        # be treated as valid.
        remove_signature,
    ],
)
async def test_invalid_previous_aimbom_is_rejected_and_not_re_signed(tamper):
    storage = create_new_mock_storage()
    storage.save_aimbom = AsyncMock()
    metadata = get_generation_metadata_deprecation(MODEL_UUID, MODEL_VERSION)
    tamper(storage.data[metadata["previous_aimbom"]["download_url"]])

    generator = AIMBOMGenerator(storage)

    with pytest.raises(GeneratorInvalidReportError):
        await generator.generate(GenerationMetadata(**metadata))

    storage.save_aimbom.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error, expected",
    [
        (StorageNotFoundError("not found"), GeneratorMissingReportError),
        (
            StorageOperationError("orchestrator returned 403"),
            GeneratorGenerationError,
        ),
        (StorageInvalidFileError("not JSON"), GeneratorInvalidReportError),
        (StorageConnectionError("orchestrator down"), GeneratorStorageError),
    ],
)
async def test_previous_aimbom_storage_errors(error, expected):
    storage = create_new_mock_storage()
    storage.save_aimbom = AsyncMock()
    metadata = get_generation_metadata_deprecation(MODEL_UUID, MODEL_VERSION)
    previous_url = metadata["previous_aimbom"]["download_url"]

    # Only the previous AIMBOM fails; the reports download normally.
    get_file = storage.get_file_from_url

    async def get_file_from_url(download_url):
        if download_url == previous_url:
            raise error
        return await get_file(download_url)

    storage.get_file_from_url = get_file_from_url
    generator = AIMBOMGenerator(storage)

    with pytest.raises(expected):
        await generator.generate(GenerationMetadata(**metadata))

    storage.save_aimbom.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error, expected",
    [
        (StorageBadRequestError("400"), GeneratorUploadRejectedError),
        (StorageConnectionError("orchestrator down"), GeneratorStorageError),
        (StorageAuthError("login failed"), GeneratorStorageError),
        (StorageConflictError("409"), GeneratorGenerationError),
        (StorageOperationError("orchestrator returned 403"), GeneratorGenerationError),
    ],
)
async def test_save_aimbom_storage_errors(error, expected):
    storage = create_new_mock_storage()
    storage.save_aimbom = AsyncMock(side_effect=error)
    generator = AIMBOMGenerator(storage)

    with pytest.raises(expected):
        await generator.generate(
            GenerationMetadata(**get_generation_metadata(MODEL_UUID, MODEL_VERSION)),
        )


def test_validate_aimbom_raises_generation_error_on_invalid_signature():
    generator = AIMBOMGenerator(create_empty_mock_storage())

    aimbom = AIMBOM(**load_json(AIMBOMS_DIR / "aimbom.json"))
    aimbom.version = 2  # No longer matches its signature

    with pytest.raises(GeneratorGenerationError):
        generator._validate_aimbom(aimbom)


@pytest.mark.anyio
async def test_signing_material_mismatch_raises_signing_error():
    """A signing key/certificate mismatch (e.g. caught mid-rotation) is a
    distinct failure from a malformed report: it reflects the state of the
    signing material, not the input, so it must surface as
    GeneratorSigningError rather than GeneratorGenerationError."""

    model_uuid = MODEL_UUID
    model_version = MODEL_VERSION

    storage = create_new_mock_storage()
    generator = AIMBOMGenerator(storage)

    with patch(
        "app.services.signing.sign_report",
        side_effect=SigningError("Signing key and certificate do not match"),
    ):
        with pytest.raises(GeneratorSigningError):
            await generator.generate(
                GenerationMetadata(
                    **get_generation_metadata(model_uuid, model_version)
                ),
            )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "metadata", [get_generation_metadata, get_generation_metadata_deprecation]
)
async def test_trust_list_error_raises_signing_error(metadata):
    # A broken trust list is a problem with the signing material, not with
    # the reports, so the request is dropped for replay.
    generator = AIMBOMGenerator(create_new_mock_storage())

    with patch(
        "app.services.signing.get_trusted_keys",
        side_effect=TrustListError("Trust list x can't be read"),
    ):
        with pytest.raises(GeneratorSigningError, match="can't be read"):
            await generator.generate(
                GenerationMetadata(**metadata(MODEL_UUID, MODEL_VERSION))
            )


@pytest.mark.anyio
async def test_report_from_unknown_signer_is_rejected():
    storage = create_new_mock_storage()
    url = f"reports/{MODEL_UUID}/{MODEL_VERSION}/datasets_report.json"
    storage.data[url] = sign_with_foreign_key(storage.data[url])
    generator = AIMBOMGenerator(storage)

    with pytest.raises(GeneratorInvalidReportError, match="datasets_report"):
        await generator.generate(
            GenerationMetadata(**get_generation_metadata(MODEL_UUID, MODEL_VERSION))
        )


@pytest.mark.anyio
async def test_previous_aimbom_from_unknown_signer_is_rejected():
    storage = create_new_mock_storage()
    url = f"aimboms/{MODEL_UUID}/{MODEL_VERSION}/aimbom.json"
    storage.data[url] = sign_with_foreign_key(storage.data[url])
    generator = AIMBOMGenerator(storage)

    with pytest.raises(
        GeneratorInvalidReportError, match="Previous AIMBOM is not signed"
    ):
        await generator.generate(
            GenerationMetadata(
                **get_generation_metadata_deprecation(MODEL_UUID, MODEL_VERSION)
            )
        )


def test_validate_aimbom_rejects_generated_aimbom_from_unknown_signer():
    generator = AIMBOMGenerator(create_empty_mock_storage())
    aimbom = AIMBOM(**sign_with_foreign_key(load_json(AIMBOMS_DIR / "aimbom.json")))

    with pytest.raises(GeneratorGenerationError, match="not signed by CoEvolution"):
        generator._validate_aimbom(aimbom)


@pytest.mark.anyio
async def test_deprecate_invalid_new_report_data_is_rejected():
    # The update path must validate new reports through the same
    # _validate_reports used for new generations -- it used to skip the
    # generic CycloneDX check and only run the report-specific Pydantic
    # model.
    model_uuid = MODEL_UUID
    model_version = MODEL_VERSION

    storage = create_new_mock_storage()
    storage.data[f"reports/{model_uuid}/{model_version}/risk_report_updated.json"] = {
        "invalid": "schema"
    }

    generator = AIMBOMGenerator(storage)

    with pytest.raises(GeneratorInvalidReportError):
        await generator.generate(
            GenerationMetadata(
                **get_generation_metadata_deprecation(model_uuid, model_version)
            ),
        )


@pytest.mark.anyio
async def test_deprecate_success():
    model_uuid = MODEL_UUID
    model_version = MODEL_VERSION

    storage = create_new_mock_storage()
    generator = AIMBOMGenerator(storage)

    aimbom = await generator.generate(
        GenerationMetadata(
            **get_generation_metadata_deprecation(model_uuid, model_version)
        ),
    )

    # Check that the serial numbers are valid URNs
    assert aimbom.serial_number.startswith("urn:uuid:")

    # Check that the version of the generated AIMBOM is incremented
    assert aimbom.version == 2

    # Check that the external references urls are as expected
    references = {ref.comment: ref for ref in aimbom.external_references}

    updated_files = {
        **REPORT_FILES,
        ReportComment.ASSESSMENTS: "assessment_report_updated.json",
        ReportComment.RISK_REPORT: "risk_report_updated.json",
    }
    for comment, filename in updated_files.items():
        assert references[comment].url == report_link(filename)

    # Check that the generated AIMBOM signature is valid and can be verified
    verify_report(jsonable_encoder(aimbom, exclude_none=True))


@pytest.mark.anyio
async def test_deprecate_with_gadgets_report_success():
    model_uuid = MODEL_UUID
    model_version = MODEL_VERSION

    storage = create_new_mock_storage()
    generator = AIMBOMGenerator(storage)

    previous_aimbom = AIMBOM(**load_json(AIMBOMS_DIR / "aimbom.json"))
    original_references = {
        ref.comment: ref for ref in previous_aimbom.external_references
    }

    aimbom = await generator.generate(
        GenerationMetadata(
            **get_generation_metadata_deprecation_with_gadgets(
                model_uuid, model_version
            )
        ),
    )

    # The version is incremented, but the serial number stays the same.
    assert aimbom.version == previous_aimbom.version + 1
    assert aimbom.serial_number == previous_aimbom.serial_number

    references = {ref.comment: ref for ref in aimbom.external_references}

    # Changed report types point at their new report's serial number/version.
    assert references[ReportComment.ASSESSMENTS].url == report_link(
        "assessment_report_updated.json"
    )
    assert references[ReportComment.RISK_REPORT].url == report_link(
        "risk_report_updated.json"
    )
    assert references[ReportComment.GADGETS].url == report_link(
        "gadgets_report_updated.json"
    )

    # Unchanged report types keep their original external reference untouched.
    unchanged_comments = [
        ReportComment.AI_MODEL_INFO,
        ReportComment.DATASETS,
        ReportComment.DEFENCES,
        ReportComment.EU_AI_ACT,
    ]
    for comment in unchanged_comments:
        assert references[comment].url == original_references[comment].url

    # Each report type still has exactly one external reference.
    assert len(aimbom.external_references) == len(previous_aimbom.external_references)

    # Check that the re-signed AIMBOM's signature is valid and can be verified
    verify_report(jsonable_encoder(aimbom, exclude_none=True))


@pytest.mark.anyio
async def test_deprecate_with_only_gadgets_report_success():
    storage = create_new_mock_storage()
    generator = AIMBOMGenerator(storage)

    previous_aimbom = AIMBOM(**load_json(AIMBOMS_DIR / "aimbom.json"))
    original_references = {
        ref.comment: ref for ref in previous_aimbom.external_references
    }

    aimbom = await generator.generate(
        GenerationMetadata(
            **get_generation_metadata_deprecation_gadgets_only(
                MODEL_UUID, MODEL_VERSION
            )
        ),
    )

    assert aimbom.version == previous_aimbom.version + 1
    assert aimbom.serial_number == previous_aimbom.serial_number

    references = {ref.comment: ref for ref in aimbom.external_references}

    # Only the gadgets report's external reference changes.
    assert references[ReportComment.GADGETS].url == report_link(
        "gadgets_report_updated.json"
    )
    for comment, reference in original_references.items():
        if comment != ReportComment.GADGETS:
            assert references[comment].url == reference.url

    assert len(aimbom.external_references) == len(previous_aimbom.external_references)

    verify_report(jsonable_encoder(aimbom, exclude_none=True))


@pytest.mark.anyio
async def test_update_downloads_previous_aimbom_and_reports_concurrently():
    storage = create_new_mock_storage()
    metadata = get_generation_metadata_deprecation(MODEL_UUID, MODEL_VERSION)
    previous_aimbom_url = metadata["previous_aimbom"]["download_url"]
    # Neither download finishes until both have started.
    rendezvous = Rendezvous(2)

    get_file_from_url = storage.get_file_from_url
    get_reports_for_model = storage.get_reports_for_model

    async def get_previous_aimbom(download_url):
        if download_url == previous_aimbom_url:
            await rendezvous.arrive()
        return await get_file_from_url(download_url)

    async def get_reports(generation_metadata):
        await rendezvous.arrive()
        return await get_reports_for_model(generation_metadata)

    storage.get_file_from_url = get_previous_aimbom
    storage.get_reports_for_model = get_reports

    aimbom = await AIMBOMGenerator(storage).generate(GenerationMetadata(**metadata))

    assert isinstance(aimbom, AIMBOM)


@pytest.mark.anyio
async def test_update_rebuilds_metadata():
    previous_aimbom = AIMBOM(**load_json(AIMBOMS_DIR / "aimbom.json"))

    aimbom = await AIMBOMGenerator(create_new_mock_storage()).generate(
        GenerationMetadata(
            **get_generation_metadata_deprecation(MODEL_UUID, MODEL_VERSION)
        ),
    )

    # The metadata is built for this version, not copied from the previous one.
    assert aimbom.metadata.timestamp > previous_aimbom.metadata.timestamp
    assert [tool.version for tool in aimbom.metadata.tools] == [settings.VERSION]
    assert aimbom.metadata.component == previous_aimbom.metadata.component


@pytest.mark.anyio
async def test_update_validates_unchanged_reports():
    # Unchanged reports are downloaded and validated too, so the updated
    # AIMBOM never vouches for a report STRAE didn't check.
    storage = create_new_mock_storage()
    storage.save_aimbom = AsyncMock()
    storage.data[f"reports/{MODEL_UUID}/{MODEL_VERSION}/datasets_report.json"] = {
        "invalid": "schema"
    }

    with pytest.raises(GeneratorInvalidReportError):
        await AIMBOMGenerator(storage).generate(
            GenerationMetadata(
                **get_generation_metadata_deprecation(MODEL_UUID, MODEL_VERSION)
            ),
        )

    storage.save_aimbom.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "updated",
    [
        # Nothing changed since the previous AIMBOM.
        (),
        # An assessment report always changes together with a risk report.
        ("assessment_report",),
        ("risk_report",),
        ("assessment_report", "gadgets_report"),
    ],
)
async def test_update_with_disallowed_changed_reports_is_rejected(updated):
    storage = create_new_mock_storage()
    storage.save_aimbom = AsyncMock()
    metadata = get_generation_metadata_deprecation_unchanged(MODEL_UUID, MODEL_VERSION)
    for report_type in updated:
        metadata["reports"][report_type] = {
            "filename": f"{report_type}_updated.json",
            "download_url": f"reports/{MODEL_UUID}/{MODEL_VERSION}/{report_type}_updated.json",
        }

    with pytest.raises(GeneratorInvalidUpdateError, match="must be one of"):
        await AIMBOMGenerator(storage).generate(GenerationMetadata(**metadata))

    storage.save_aimbom.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "report_type",
    [
        report_type
        for report_type in ReportType
        if report_type
        not in (ReportType.ASSESSMENTS, ReportType.RISK_REPORT, ReportType.GADGETS)
    ],
)
async def test_update_with_changed_non_updatable_report_is_rejected(report_type):
    # A report the previous AIMBOM doesn't reference counts as changed.
    storage = create_new_mock_storage()
    previous_url = f"aimboms/{MODEL_UUID}/{MODEL_VERSION}/aimbom.json"
    previous = load_json(AIMBOMS_DIR / "aimbom.json")
    del previous["signature"]
    previous["externalReferences"] = [
        ref
        for ref in previous["externalReferences"]
        if ref["comment"] != REPORT_TO_COMMENT[report_type]
    ]
    storage.data[previous_url] = sign_report(previous)

    with pytest.raises(GeneratorInvalidUpdateError, match=report_type.value):
        await AIMBOMGenerator(storage).generate(
            GenerationMetadata(
                **get_generation_metadata_deprecation(MODEL_UUID, MODEL_VERSION)
            ),
        )


@pytest.mark.anyio
async def test_update_of_another_models_aimbom_is_rejected():
    # The previous AIMBOM must describe the model of the AI model info report,
    # so an AIMBOM can't continue another model's lineage.
    storage = create_new_mock_storage()
    storage.save_aimbom = AsyncMock()
    previous_url = f"aimboms/{MODEL_UUID}/{MODEL_VERSION}/aimbom.json"
    previous = load_json(AIMBOMS_DIR / "aimbom.json")
    del previous["signature"]
    previous["metadata"]["component"]["name"] = "AnotherModel"
    storage.data[previous_url] = sign_report(previous)

    with pytest.raises(GeneratorInvalidUpdateError, match="metadata.component"):
        await AIMBOMGenerator(storage).generate(
            GenerationMetadata(
                **get_generation_metadata_deprecation(MODEL_UUID, MODEL_VERSION)
            ),
        )

    storage.save_aimbom.assert_not_awaited()
