import asyncio
import logging
import uuid
from typing import Dict, Iterable

from fastapi import Depends
from fastapi.encoders import jsonable_encoder

from app.clients.storage_client import (
    StorageAuthError,
    StorageBadRequestError,
    StorageClient,
    StorageConnectionError,
    StorageError,
    StorageInvalidFileError,
    StorageNotFoundError,
    StorageOperationError,
    get_storage_client,
)
from app.core.config import settings
from app.models.aimbom import (
    AIMBOM,
    Component,
    ExternalReference,
    Metadata,
    Supplier,
    Tool,
)
from app.models.requests import GenerationMetadata
from app.services import signing, validator
from app.utils.utils import (
    ALLOWED_UPDATED_REPORT_SETS,
    COMMENT_TO_REPORT,
    REPORT_TO_COMMENT,
    REPORT_TYPES,
    BOMType,
    ReportModel,
    ReportType,
    bom_link,
    utc_now_datetime,
)

logger = logging.getLogger(__name__)


class GeneratorError(Exception):
    """Base exception for AIMBOM generation errors."""

    pass


class GeneratorMissingReportError(GeneratorError):
    """Raised when a required security report is missing."""

    pass


class GeneratorInvalidReportError(GeneratorError):
    """Raised when a fetched report or the previous AIMBOM fails CycloneDX
    schema or report model validation, has a missing or invalid signature,
    or is not signed by CoEvolution.
    """

    pass


class GeneratorInvalidUpdateError(GeneratorInvalidReportError):
    """Raised when the reports can't update the previous AIMBOM: the previous
    AIMBOM describes another AI model, or the reports that changed since the
    previous AIMBOM are not one of `ALLOWED_UPDATED_REPORT_SETS`.
    """

    pass


class GeneratorUploadRejectedError(GeneratorError):
    """Raised when the storage backend rejects the generated AIMBOM (e.g. the
    model version does not exist there).
    """

    pass


class GeneratorStorageError(GeneratorError):
    """Raised when an operation with MinIO fails."""

    pass


class GeneratorSigningError(GeneratorError):
    """Raised when the signing material can't be used: the signing key and
    certificate don't match, the certificate is expired or not yet valid, the
    key is not in the trust list, or the trust list can't be loaded.
    """

    pass


class GeneratorGenerationError(GeneratorError):
    """Raised when AIMBOM generation fails due to unexpected issues."""

    pass


class AIMBOMGenerator:
    def __init__(self, client: StorageClient):
        """Initialize the AIMBOM generator.

        Args:
            client: A `StorageClient` implementation used to retrieve
                reports and persist generated AIMBOMs.

        Returns:
            None
        """

        self.client = client

    async def generate(
        self,
        generation_metadata: GenerationMetadata,
    ) -> AIMBOM:
        """Run the full AIMBOM generation pipeline.

        This retrieves reports for the given model, constructs an AIMBOM from
        those reports, signs and validates it, and persists the AIMBOM to
        the configured storage backend.

        Args:
            generation_metadata: Metadata describing the unique identifier and
            the version of the AI model and the reports that should be included
            in the generated AIMBOM.

        Returns:
            The generated `AIMBOM` instance.
        """

        logger.debug(
            "Starting generation pipeline model_uuid=%s, model_version=%s",
            generation_metadata.model_uuid,
            generation_metadata.version,
        )

        previous_aimbom: AIMBOM | None = None

        if generation_metadata.previous_aimbom is not None:
            logger.info(
                "Previous AIMBOM exists for model_uuid=%s, model_version=%s. "
                "Generating new version of AIMBOM.",
                generation_metadata.model_uuid,
                generation_metadata.version,
            )

            # Download the previous AIMBOM and the reports. They don't depend
            # on each other, so they are downloaded concurrently. If both
            # fail, the first error raised wins.
            raw_previous_aimbom, raw_reports = await asyncio.gather(
                self._get_previous_aimbom(
                    generation_metadata.previous_aimbom.download_url,
                ),
                self._fetch_raw_reports(generation_metadata),
            )

            # Validate the previous AIMBOM only once the downloads are done:
            # validation blocks the event loop, so doing it inside the download
            # would hold up the report downloads.
            previous_aimbom = self._validate_previous_aimbom(raw_previous_aimbom)

        else:
            logger.info(
                "No previous AIMBOM exists for model_uuid=%s, model_version=%s. "
                "Generating new AIMBOM.",
                generation_metadata.model_uuid,
                generation_metadata.version,
            )

            raw_reports = await self._fetch_raw_reports(generation_metadata)

        # Validate and parse every report, ensuring they are compliant with the
        # CycloneDX schema and our report models. An update validates every
        # report too, so the new AIMBOM never references a report STRAE did
        # not check.
        reports = self._validate_reports(raw_reports, REPORT_TYPES)

        if previous_aimbom is not None:
            self._check_update(previous_aimbom, reports)

        aimbom = self._create_aimbom_from_reports(reports, previous_aimbom)

        # Save the generated AIMBOM to the configured storage backend (MinIO or Orchestrator).
        await self._save_aimbom(
            generation_metadata.model_uuid, generation_metadata.version, aimbom
        )

        logger.debug(
            "Generation completed model_uuid=%s, model_version=%s",
            generation_metadata.model_uuid,
            generation_metadata.version,
        )
        return aimbom

    async def _get_previous_aimbom(
        self,
        download_url: str,
    ) -> Dict:
        """Download the previous AIMBOM for a given model UUID and version.

        The AIMBOM is not validated here; see `_validate_previous_aimbom`.

        Args:
            download_url: The download URL of the previous AIMBOM.

        Returns:
            The previous AIMBOM as parsed JSON.

        Raises:
            GeneratorInvalidReportError: If the previous AIMBOM is not valid
                JSON.
            GeneratorMissingReportError: If the previous AIMBOM does not exist.
            GeneratorStorageError: If storage is unavailable.
            GeneratorGenerationError: If storage refuses to return the previous
                AIMBOM for any other reason (e.g. a 403).
        """

        try:
            return await self.client.get_file_from_url(download_url=download_url)
        except StorageConnectionError as e:
            logger.error(
                "Storage connection error retrieving previous AIMBOM: %s",
                e,
            )
            raise GeneratorStorageError(
                f"Failed to retrieve previous AIMBOM from storage: {str(e)}"
            ) from e
        # Subclass of `StorageOperationError`, so it must come first.
        except StorageInvalidFileError as e:
            logger.warning(
                "Previous AIMBOM is not valid JSON: %s",
                e,
            )
            raise GeneratorInvalidReportError(
                f"Previous AIMBOM is not valid JSON: {str(e)}"
            ) from e
        except StorageNotFoundError as e:
            logger.warning(
                "Previous AIMBOM is missing: %s",
                e,
            )
            raise GeneratorMissingReportError(
                f"Previous AIMBOM is missing: {str(e)}"
            ) from e
        # Another 4xx or an S3 error: the previous AIMBOM may exist but can't
        # be read, and retrying won't fix it.
        except StorageOperationError as e:
            logger.error(
                "Failed to retrieve previous AIMBOM: %s",
                e,
            )
            raise GeneratorGenerationError(
                f"Failed to retrieve previous AIMBOM: {str(e)}"
            ) from e

    def _validate_previous_aimbom(self, raw_previous_aimbom: Dict) -> AIMBOM:
        """Validate the previous AIMBOM and verify its signature.

        The updated AIMBOM continues the previous AIMBOM's serial number and
        version, and which reports changed is taken from its external
        references, so the previous AIMBOM must not have been changed after it
        was signed, and must be signed by CoEvolution.

        Args:
            raw_previous_aimbom: The previous AIMBOM as parsed JSON.

        Returns:
            The validated previous `AIMBOM`.

        Raises:
            GeneratorInvalidReportError: If the previous AIMBOM fails schema
                validation, has a missing or invalid signature, or is not
                signed by CoEvolution.
            GeneratorSigningError: If the trust list can't be loaded.
        """

        try:
            previous_aimbom, signed_by_coevolution = validator.validate_report(
                BOMType.AIMBOM, raw_previous_aimbom
            )
        # Base class of the schema and signature errors.
        except validator.ValidatorInvalidAIMBOMError as e:
            raise GeneratorInvalidReportError(
                f"Previous AIMBOM is invalid: {str(e)}"
            ) from e
        except signing.TrustListError as e:
            raise GeneratorSigningError(
                f"Signing material error while validating previous AIMBOM: {str(e)}"
            ) from e

        if not signed_by_coevolution:
            raise GeneratorInvalidReportError(
                "Previous AIMBOM is not signed by CoEvolution"
            )

        return previous_aimbom

    def _check_update(
        self,
        previous_aimbom: AIMBOM,
        reports: Dict[ReportType, ReportModel],
    ) -> None:
        """Check that the reports can update the previous AIMBOM.

        The previous AIMBOM's `metadata.component` must match the AI model info
        report, so that an AIMBOM can't continue another model's lineage.

        The reports that changed are found by comparing each report's BOM-Link
        with the previous AIMBOM's external reference for that report type. They
        must be one of `ALLOWED_UPDATED_REPORT_SETS`: e.g. an assessment report
        always changes together with a risk report, and an update with no
        changed report is rejected.

        Args:
            previous_aimbom: The validated previous `AIMBOM`.
            reports: Mapping of `ReportType` to validated report model
                instances, for every report type.

        Raises:
            GeneratorInvalidUpdateError: If the previous AIMBOM describes
                another model, or the changed reports are not an allowed
                combination.
            GeneratorGenerationError: If the AI model info report's component
                can't be read.
        """

        component = self._build_component(reports)
        if previous_aimbom.metadata.component != component:
            raise GeneratorInvalidUpdateError(
                "Previous AIMBOM's metadata.component does not match the AI "
                "model info report"
            )

        changed = self._get_changed_report_types(previous_aimbom, reports)
        logger.info(
            "Reports changed since the previous AIMBOM: %s",
            sorted(t.value for t in changed),
        )

        if changed not in ALLOWED_UPDATED_REPORT_SETS:
            allowed = [
                sorted(report_type.value for report_type in allowed_set)
                for allowed_set in ALLOWED_UPDATED_REPORT_SETS
            ]
            raise GeneratorInvalidUpdateError(
                "Reports changed since the previous AIMBOM must be one of "
                f"{allowed}, got: {sorted(t.value for t in changed)}"
            )

    @staticmethod
    def _get_changed_report_types(
        previous_aimbom: AIMBOM,
        reports: Dict[ReportType, ReportModel],
    ) -> frozenset[ReportType]:
        """Return the report types whose report changed since the previous AIMBOM.

        A report changed if its BOM-Link (serial number and version) differs
        from the previous AIMBOM's external reference for its report type, or
        the previous AIMBOM has no external reference for it.

        Args:
            previous_aimbom: The previous `AIMBOM`.
            reports: Mapping of `ReportType` to validated report model instances.

        Returns:
            The report types whose report changed.
        """

        previous_links = {
            COMMENT_TO_REPORT[ref.comment]: ref.url
            for ref in previous_aimbom.external_references
            if ref.comment in COMMENT_TO_REPORT
        }

        return frozenset(
            report_type
            for report_type, report in reports.items()
            if previous_links.get(report_type)
            != bom_link(report.serial_number, report.version)
        )

    async def _fetch_raw_reports(
        self,
        generation_metadata: GenerationMetadata,
    ) -> Dict[ReportType, Dict]:
        """Fetch reports for a given model UUID and version.

        Args:
            generation_metadata: Optional metadata used to fetch reports from an
                external orchestrator.

        Returns:
            A mapping of `ReportType` to json dictionaries.

        Raises:
            GeneratorInvalidReportError: When a report is not valid JSON.
            GeneratorMissingReportError: When a report does not exist.
            GeneratorStorageError: When storage is unavailable.
            GeneratorGenerationError: When storage refuses to return a report
                for any other reason (e.g. a 403).
        """

        try:
            return await self.client.get_reports_for_model(generation_metadata)
        except StorageConnectionError as e:
            logger.error(
                "Storage connection error retrieving reports: %s",
                e,
            )
            raise GeneratorStorageError(
                f"Failed to retrieve reports from MinIO storage: {str(e)}"
            ) from e
        # Subclass of `StorageOperationError`, so it must come first.
        except StorageInvalidFileError as e:
            logger.warning(
                "Report is not valid JSON: %s",
                e,
            )
            raise GeneratorInvalidReportError(
                f"Report is not valid JSON: {str(e)}"
            ) from e
        except StorageNotFoundError as e:
            logger.warning(
                "Missing reports: %s",
                e,
            )
            raise GeneratorMissingReportError(
                f"Required reports are missing: {str(e)}"
            ) from e
        # Another 4xx or an S3 error: the report may exist but can't be read,
        # and retrying won't fix it.
        except StorageOperationError as e:
            logger.error(
                "Failed to retrieve reports: %s",
                e,
            )
            raise GeneratorGenerationError(
                f"Failed to retrieve reports: {str(e)}"
            ) from e

    def _build_component(self, reports: Dict[ReportType, ReportModel]) -> Component:
        """Construct the AIMBOM's `metadata.component` from the AI model info report.

        Args:
            reports: Mapping of `ReportType` to validated report model instances.

        Returns:
            The `Component` describing the AI model.

        Raises:
            GeneratorGenerationError: If the component can't be constructed.
        """

        try:
            model_info_component = reports[ReportType.AI_MODEL_INFO].metadata.component

            return Component(
                bom_ref=model_info_component.bom_ref,
                type=model_info_component.type,
                name=model_info_component.name,
                version=model_info_component.version,
                description=model_info_component.description,
                hashes=model_info_component.hashes,
                licenses=model_info_component.licenses,
            )
        except Exception as e:
            logger.error("Error creating AIMBOM component from reports: %s", e)
            raise GeneratorGenerationError(
                f"Failed to generate AIMBOM component from reports: {str(e)}"
            ) from e

    def _build_metadata(self, reports: Dict[ReportType, ReportModel]) -> Metadata:
        """Construct the `Metadata` section of the AIMBOM from the reports.

        Args:
            reports: Mapping of `ReportType` to validated report model instances.

        Returns:
            A `Metadata` instance populated with information from the reports.

        Raises:
            GeneratorGenerationError: If metadata construction fails.
        """

        component = self._build_component(reports)

        try:
            return Metadata(
                timestamp=utc_now_datetime(),
                component=component,
                supplier=Supplier(name="coevolution-project.eu"),
                tools=[
                    Tool(
                        vendor=settings.PROVIDER_NAME,
                        name=settings.NAME,
                        version=settings.VERSION,
                    )
                ],
            )
        except Exception as e:
            logger.error("Error creating AIMBOM metadata from reports: %s", e)
            raise GeneratorGenerationError(
                f"Failed to generate AIMBOM metadata from reports: {str(e)}"
            ) from e

    def _build_external_references(
        self, reports: Dict[ReportType, ReportModel]
    ) -> list[ExternalReference]:
        """Construct the `ExternalReference` section of the AIMBOM from the reports.

        Args:
            reports: Mapping of `ReportType` to validated report model instances.

        Returns:
            A list of `ExternalReference` instances populated with information from the reports.

        Raises:
            GeneratorGenerationError: If external reference construction fails.
        """

        try:
            # Create external references for each report
            return [
                ExternalReference(
                    type="bom",
                    url=bom_link(r.serial_number, r.version),
                    comment=REPORT_TO_COMMENT.get(o.value),
                )
                for o, r in reports.items()
                if r is not None
            ]
        except Exception as e:
            logger.error(
                "Error creating AIMBOM external references from reports: %s", e
            )
            raise GeneratorGenerationError(
                f"Failed to generate AIMBOM external references from reports: {str(e)}"
            ) from e

    def _validate_reports(
        self,
        raw_reports: Dict[str, Dict],
        report_types: Iterable[ReportType],
    ) -> Dict[ReportType, ReportModel]:
        """Validate the raw reports with `validator.validate_reports`.

        Args:
            raw_reports: A mapping of report type value to raw JSON dictionaries.
            report_types: Which report types to validate.

        Reports must be signed by CoEvolution: partner reports are signed by
        STRAE (`/api/sign` or the signing topic) before generation, so a report
        from any other signer did not come through STRAE, and the generated
        AIMBOM would vouch for it.

        Returns:
            A mapping of `ReportType` to validated `ReportModel` instances.

        Raises:
            GeneratorInvalidReportError: When a report fails schema validation,
                has a missing or invalid signature, or is not signed by
                CoEvolution.
            GeneratorSigningError: If the trust list can't be loaded.
        """

        try:
            reports, signed_by_coevolution = validator.validate_reports(
                raw_reports, report_types
            )
        # Base class of the schema and signature errors.
        except validator.ValidatorInvalidAIMBOMError as e:
            raise GeneratorInvalidReportError(str(e)) from e
        except signing.TrustListError as e:
            raise GeneratorSigningError(str(e)) from e

        not_signed = [
            report_type.value
            for report_type, signed in signed_by_coevolution.items()
            if not signed
        ]
        if not_signed:
            raise GeneratorInvalidReportError(
                f"Reports not signed by CoEvolution: {', '.join(not_signed)}"
            )

        return reports

    def _validate_aimbom(self, aimbom: AIMBOM) -> None:
        """Validate the AIMBOM against the CycloneDX schema and the AIMBOM model.

        Args:
            aimbom: The `AIMBOM` instance to validate.

        Raises:
            GeneratorGenerationError: If schema or signature validation fails,
                or the AIMBOM is not signed by CoEvolution.
            GeneratorSigningError: If the trust list can't be loaded.
        """

        try:
            logger.debug("Validating AIMBOM")
            _, signed_by_coevolution = validator.validate_report(
                BOMType.AIMBOM, jsonable_encoder(aimbom, exclude_none=True)
            )
        # Base class of the schema and signature errors.
        except validator.ValidatorInvalidAIMBOMError as e:
            logger.error("AIMBOM validation failed: %s", str(e))
            raise GeneratorGenerationError(
                f"Generated AIMBOM is invalid: {str(e)}"
            ) from e
        except signing.TrustListError as e:
            logger.error("Signing material error while validating: %s", e)
            raise GeneratorSigningError(
                f"Signing material error while validating AIMBOM: {str(e)}"
            ) from e

        # The signing check guarantees the current key is in the trust list,
        # so this only fails on a misconfiguration.
        if not signed_by_coevolution:
            logger.error("Generated AIMBOM is not signed by CoEvolution")
            raise GeneratorGenerationError(
                "Generated AIMBOM is not signed by CoEvolution"
            )

        logger.debug("AIMBOM validation successful")

    def _sign_aimbom(self, aimbom: AIMBOM) -> AIMBOM:
        """Sign the AIMBOM to ensure its integrity and authenticity.

        Args:
            aimbom: The `AIMBOM` instance to sign.

        Returns:
            A signed `AIMBOM` instance.

        Raises:
            GeneratorSigningError: If the signing material can't be used to
                sign (see `signing.SigningError`).
            GeneratorGenerationError: If signing fails for any other reason.
        """

        try:
            logger.debug("Signing AIMBOM")
            signed_aimbom = signing.sign_report(
                jsonable_encoder(aimbom, exclude_none=True)
            )
            aimbom = AIMBOM(**signed_aimbom)
            logger.debug("AIMBOM signed successfully")

            return aimbom
        except signing.SigningError as e:
            logger.error("Signing material error while signing AIMBOM: %s", e)
            raise GeneratorSigningError(f"Failed to sign AIMBOM: {str(e)}") from e
        except Exception as e:
            logger.error("Error signing AIMBOM: %s", e)
            raise GeneratorGenerationError(f"Failed to sign AIMBOM: {str(e)}") from e

    def _create_aimbom_from_reports(
        self,
        reports: Dict[ReportType, ReportModel],
        previous_aimbom: AIMBOM | None = None,
    ) -> AIMBOM:
        """Construct an `AIMBOM` object from validated reports.

        Args:
            reports: Mapping of `ReportType` to validated report model instances.
            previous_aimbom: For an update, the previous `AIMBOM`: the new
                AIMBOM keeps its serial number, with its version + 1. A new
                AIMBOM gets a fresh serial number, at version 1.

        Returns:
            A signed and validated `AIMBOM` instance.

        Raises:
            GeneratorGenerationError: If AIMBOM generation fails.
        """
        logger.debug("Creating AIMBOM from reports")

        metadata = self._build_metadata(reports)
        external_references = self._build_external_references(reports)

        # Create the AIMBOM. An update keeps the previous AIMBOM's serial
        # number, with its version + 1.
        try:
            aimbom = AIMBOM(
                bom_format="CycloneDX",
                spec_version="1.7",
                serial_number=previous_aimbom.serial_number
                if previous_aimbom
                else f"urn:uuid:{str(uuid.uuid4())}",
                version=previous_aimbom.version + 1 if previous_aimbom else 1,
                metadata=metadata,
                external_references=external_references,
            )
            logger.debug("AIMBOM created with serial_number=%s", aimbom.serial_number)
        except Exception as e:
            logger.error("Error creating AIMBOM from reports: %s", e)
            raise GeneratorGenerationError(
                f"Failed to generate AIMBOM from reports: {str(e)}"
            ) from e

        # Sign the AIMBOM to ensure its integrity and authenticity.
        aimbom = self._sign_aimbom(aimbom)

        # Validate the generated AIMBOM against the CycloneDX schema to ensure it is compliant.
        self._validate_aimbom(aimbom)

        return aimbom

    async def _save_aimbom(
        self,
        model_uuid: str,
        model_version: str,
        aimbom: AIMBOM,
    ):
        """Persist the AIMBOM to the configured storage backend.

        Args:
            model_uuid: Model UUID to associate with the stored AIMBOM.
            model_version: Model version to associate with the stored AIMBOM.
            aimbom: The `AIMBOM` instance to store.

        Returns:
            None

        Raises:
            GeneratorUploadRejectedError: If the storage backend rejects the
                AIMBOM (400).
            GeneratorStorageError: If storage is unavailable or
                authentication fails.
            GeneratorGenerationError: If saving fails for any other reason.
        """

        logger.debug(
            "Saving AIMBOM to bucket for model_uuid=%s, model_version=%s",
            model_uuid,
            model_version,
        )
        try:
            await self.client.save_aimbom(
                model_uuid=model_uuid,
                model_version=model_version,
                aimbom=aimbom,
            )
            logger.debug("AIMBOM saved successfully")
        except StorageBadRequestError as e:
            logger.warning("AIMBOM rejected by storage: %s", e)
            raise GeneratorUploadRejectedError(
                f"Generated AIMBOM was rejected: {e}"
            ) from e
        except (StorageConnectionError, StorageAuthError) as e:
            logger.error("Storage unavailable while saving AIMBOM: %s", e)
            raise GeneratorStorageError(
                f"Storage error while saving AIMBOM: {e}"
            ) from e
        # A 409, another 4xx or an S3 error: retrying won't fix it. A 409 is
        # not "already saved" here, unlike for signed reports: each AIMBOM has
        # a fresh serial number or version, so it was not stored.
        except StorageError as e:
            logger.error("Error saving AIMBOM: %s", e)
            raise GeneratorGenerationError(f"Failed to save AIMBOM: {e}") from e


# AIMBOMGenerator dependency
async def get_generator(
    client: StorageClient = Depends(get_storage_client),
) -> AIMBOMGenerator:
    """FastAPI dependency that constructs an `AIMBOMGenerator`.

    Args:
        client: Injected `StorageClient` dependency.

    Returns:
        An `AIMBOMGenerator` instance ready for use by request handlers.
    """

    return AIMBOMGenerator(client=client)
