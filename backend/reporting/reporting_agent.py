"""Reporting Agent for SENTINEL AI.

Collects workflow results and generates a versioned incident report.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from backend.schemas import (
    ApprovalInfo,
    CheckStatus,
    DiagnosisResult,
    IncidentReport,
    RepairResult,
    ReportOutcome,
    TestingResult,
    VerificationInfo,
)


class ReportingAgent:
    """Generates reports using available workflow evidence."""

    @staticmethod
    def _validate_incident_ids(
        incident_id: str,
        results: list[Any],
    ) -> None:
        """Ensure all supplied results belong to the same incident."""

        for result in results:
            if result is not None and result.incident_id != incident_id:
                raise ValueError(
                    "All workflow results must belong to the same incident."
                )

    @staticmethod
    def _validate_and_extract_run_id(
        results: list[Any],
    ) -> str | None:
        """Ensure all non-null run_ids match and return the canonical run_id."""

        run_ids = {
            result.run_id
            for result in results
            if result is not None and getattr(result, "run_id", None) is not None
        }

        if len(run_ids) > 1:
            raise ValueError("All workflow results must belong to the same run_id.")

        return next(iter(run_ids), None)

    @staticmethod
    def _validate_candidate_consistency(
        repair: RepairResult | None,
        testing: TestingResult | None,
        approval: ApprovalInfo | None,
    ) -> None:
        """Reject conflicting candidate IDs or patch hashes."""

        candidate_ids = {
            item.candidate_id
            for item in (repair, testing, approval)
            if item is not None and item.candidate_id is not None
        }

        if len(candidate_ids) > 1:
            raise ValueError("Conflicting candidate_id values across workflow results.")

        patch_hashes = {
            item.patch_hash
            for item in (repair, testing, approval)
            if item is not None and item.patch_hash is not None
        }

        if len(patch_hashes) > 1:
            raise ValueError("Conflicting patch_hash values across workflow results.")

    @staticmethod
    def _validate_verification_consistency(
        incident_id: str,
        run_id: str | None,
        repair: RepairResult | None,
        verification: VerificationInfo | None,
    ) -> None:
        """Ensure verification identity fields match the incident, run, and repair candidate."""
        if verification is None:
            return
        if (
            verification.incident_id is not None
            and verification.incident_id != incident_id
        ):
            raise ValueError(
                "Verification incident_id does not match report incident_id."
            )
        if (
            verification.run_id is not None
            and run_id is not None
            and verification.run_id != run_id
        ):
            raise ValueError("Verification run_id does not match workflow run_id.")
        if repair is not None:
            if (
                verification.candidate_id is not None
                and verification.candidate_id != repair.candidate_id
            ):
                raise ValueError(
                    "Verification candidate_id does not match repair candidate_id."
                )
            if (
                verification.patch_hash is not None
                and verification.patch_hash != repair.patch_hash
            ):
                raise ValueError(
                    "Verification patch_hash does not match repair patch_hash."
                )

    @staticmethod
    def _determine_outcome(
        diagnosis: DiagnosisResult | None,
        repair: RepairResult | None,
        testing: TestingResult | None,
        approval: ApprovalInfo | None,
        verification: VerificationInfo | None,
    ) -> ReportOutcome:
        """Determine the outcome using complete and linked workflow evidence."""

        # An explicit human rejection takes priority.
        if approval is not None and approval.decision == "reject":
            return ReportOutcome.REJECTED

        # Failed verification means resolution cannot be confirmed.
        if verification is not None and verification.status in {
            CheckStatus.FAILED,
            CheckStatus.ERROR,
            CheckStatus.TIMEOUT,
        }:
            return ReportOutcome.VERIFICATION_FAILED

        # Failed testing means the repair is unresolved.
        if testing is not None and testing.status in {
            CheckStatus.FAILED,
            CheckStatus.ERROR,
            CheckStatus.TIMEOUT,
        }:
            return ReportOutcome.UNRESOLVED

        # All workflow stages must be available.
        if (
            repair is None
            or testing is None
            or approval is None
            or verification is None
        ):
            return ReportOutcome.MANUAL_REVIEW

        # A valid repair must have both a candidate ID and patch hash.
        repair_has_identity = bool(
            repair.candidate_id
            and repair.candidate_id.strip()
            and repair.patch_hash
            and repair.patch_hash.strip()
        )

        # Testing must refer to exactly the same repair candidate and patch.
        testing_matches_repair = (
            repair_has_identity
            and testing.status == CheckStatus.PASSED
            and testing.candidate_id == repair.candidate_id
            and testing.patch_hash == repair.patch_hash
        )

        # Human approval must refer to exactly the same repair candidate and include diagnosis approval.
        approval_matches_repair = (
            repair_has_identity
            and approval.decision == "approve"
            and approval.diagnosis_approved is True
            and approval.candidate_id == repair.candidate_id
            and approval.patch_hash == repair.patch_hash
        )

        # Verification must pass, confirm application, and provide traceable evidence.
        verification_is_confirmed = (
            verification.status == CheckStatus.PASSED
            and verification.applied is True
            and bool(
                verification.evidence_reference
                and verification.evidence_reference.strip()
            )
        )

        if (
            diagnosis is not None
            and diagnosis.status == "available"
            and testing_matches_repair
            and approval_matches_repair
            and verification_is_confirmed
        ):
            return ReportOutcome.RESOLVED

        return ReportOutcome.MANUAL_REVIEW

    @staticmethod
    def _create_summary(
        incident_id: str,
        outcome: ReportOutcome,
    ) -> str:
        """Create a human-readable summary."""

        summaries = {
            ReportOutcome.RESOLVED: "The incident passed testing, received approval, "
            "and passed verification.",
            ReportOutcome.REJECTED: "The proposed repair was rejected during human approval.",
            ReportOutcome.UNRESOLVED: "The incident could not be resolved because testing "
            "did not pass successfully.",
            ReportOutcome.VERIFICATION_FAILED: "The repair did not pass the verification stage.",
            ReportOutcome.MANUAL_REVIEW: "The available workflow evidence is incomplete. "
            "Manual review is required.",
        }

        return f"Incident {incident_id}: {summaries[outcome]}"

    def generate_report(
        self,
        incident_id: str,
        report_version: int = 1,
        diagnosis: DiagnosisResult | None = None,
        repair: RepairResult | None = None,
        testing: TestingResult | None = None,
        approval: ApprovalInfo | None = None,
        verification: VerificationInfo | None = None,
        stage_history: list[dict[str, Any]] | None = None,
    ) -> IncidentReport:
        """Generate a structured report from workflow results."""

        if (
            isinstance(report_version, bool)
            or not isinstance(report_version, int)
            or report_version < 1
        ):
            raise ValueError("Report version must be a positive integer.")

        results = [
            diagnosis,
            repair,
            testing,
        ]

        self._validate_incident_ids(incident_id, results)

        run_id = self._validate_and_extract_run_id(results)

        self._validate_candidate_consistency(
            repair=repair,
            testing=testing,
            approval=approval,
        )
        self._validate_verification_consistency(
            incident_id=incident_id,
            run_id=run_id,
            repair=repair,
            verification=verification,
        )

        outcome = self._determine_outcome(
            diagnosis=diagnosis,
            repair=repair,
            testing=testing,
            approval=approval,
            verification=verification,
        )

        limitations: list[str] = []

        if diagnosis is None:
            limitations.append("Diagnosis results are unavailable.")

        if repair is None:
            limitations.append("Repair results are unavailable.")

        if testing is None:
            limitations.append("Testing results are unavailable.")

        if approval is None:
            limitations.append("Human approval information is unavailable.")

        if verification is None:
            limitations.append("Verification evidence is unavailable.")

        # Explain incomplete or mismatched repair/testing evidence.
        if (
            repair is not None
            and testing is not None
            and (
                not repair.candidate_id
                or not repair.patch_hash
                or testing.candidate_id != repair.candidate_id
                or testing.patch_hash != repair.patch_hash
            )
        ):
            limitations.append(
                "Testing and repair evidence are not fully linked "
                "to the same candidate and patch."
            )

        # Explain missing verification evidence references.
        if verification is not None and not (
            verification.evidence_reference and verification.evidence_reference.strip()
        ):
            limitations.append("Verification evidence reference is unavailable.")

        if outcome == ReportOutcome.MANUAL_REVIEW:
            limitations.append(
                "The available evidence is insufficient to confirm resolution."
            )

        if outcome == ReportOutcome.VERIFICATION_FAILED:
            limitations.append(
                "Verification did not pass. Resolution cannot be confirmed."
            )

        if outcome == ReportOutcome.UNRESOLVED:
            limitations.append(
                "Testing did not pass. The repair cannot be considered successful."
            )

        return IncidentReport(
            incident_id=incident_id,
            run_id=run_id,
            report_version=report_version,
            generated_at=datetime.now(UTC),
            summary=self._create_summary(incident_id, outcome),
            stage_history=stage_history or [],
            diagnosis=diagnosis,
            patch=repair,
            testing=testing,
            approval=approval,
            verification=verification,
            final_outcome=outcome,
            limitations=limitations,
        )
