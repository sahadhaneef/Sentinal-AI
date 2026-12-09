"""Tests for Reporting Agent validation, Jinja2 rendering, and artifact handling."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from backend.reporting import (
    HtmlReportRenderer,
    MarkdownReportRenderer,
    ReportArtifactWriter,
    ReportingAgent,
    ReportRenderingError,
)
from backend.schemas import (
    ApprovalInfo,
    CheckStatus,
    DiagnosisResult,
    RepairResult,
    ReportOutcome,
    TestingResult,
    VerificationInfo,
)


def _full_resolved_report(version: int = 1):
    agent = ReportingAgent()
    return agent.generate_report(
        incident_id="inc_6001",
        report_version=version,
        diagnosis=DiagnosisResult(
            incident_id="inc_6001",
            run_id="run_6001",
            status="available",
            hypothesis="DB pool exhausted with password=secret_pw",
            affected_files=["app/db.py"],
        ),
        repair=RepairResult(
            incident_id="inc_6001",
            run_id="run_6001",
            candidate_id="cand_1",
            patch_hash="hash_1",
            changed_files=["app/db.py"],
        ),
        testing=TestingResult(
            incident_id="inc_6001",
            run_id="run_6001",
            candidate_id="cand_1",
            patch_hash="hash_1",
            status=CheckStatus.PASSED,
            checks_passed=4,
            checks_failed=0,
        ),
        approval=ApprovalInfo(
            decision="approve",
            decision_at=datetime.now(UTC),
            candidate_id="cand_1",
            patch_hash="hash_1",
            comment="Looks good <script>alert(1)</script>",
            diagnosis_approved=True,
        ),
        verification=VerificationInfo(
            status=CheckStatus.PASSED,
            evidence_reference="artifact://verify/6001",
            applied=True,
        ),
    )


def test_outcome_safety_matrix():
    agent = ReportingAgent()
    ts = datetime.now(UTC)

    # Fully verified -> RESOLVED
    assert _full_resolved_report().final_outcome == ReportOutcome.RESOLVED

    # Testing timeout -> UNRESOLVED
    r_timeout = agent.generate_report(
        incident_id="inc_t",
        testing=TestingResult(incident_id="inc_t", status=CheckStatus.TIMEOUT),
    )
    assert r_timeout.final_outcome == ReportOutcome.UNRESOLVED

    # Verification failed -> VERIFICATION_FAILED
    r_vfail = agent.generate_report(
        incident_id="inc_v",
        testing=TestingResult(incident_id="inc_v", status=CheckStatus.PASSED),
        approval=ApprovalInfo(
            decision="approve", decision_at=ts, candidate_id="c1", patch_hash="h1"
        ),
        verification=VerificationInfo(status=CheckStatus.FAILED),
    )
    assert r_vfail.final_outcome == ReportOutcome.VERIFICATION_FAILED

    # Missing verification -> MANUAL_REVIEW
    r_missing_v = agent.generate_report(
        incident_id="inc_mv",
        testing=TestingResult(incident_id="inc_mv", status=CheckStatus.PASSED),
        approval=ApprovalInfo(
            decision="approve", decision_at=ts, candidate_id="c1", patch_hash="h1"
        ),
    )
    assert r_missing_v.final_outcome == ReportOutcome.MANUAL_REVIEW


def test_conflicting_run_id_and_candidate_rejected():
    agent = ReportingAgent()
    with pytest.raises(ValueError, match="run_id"):
        agent.generate_report(
            incident_id="inc_1",
            diagnosis=DiagnosisResult(
                incident_id="inc_1", run_id="run_a", status="available"
            ),
            repair=RepairResult(
                incident_id="inc_1", run_id="run_b", candidate_id="c1", patch_hash="h1"
            ),
        )

    with pytest.raises(ValueError, match="candidate_id"):
        agent.generate_report(
            incident_id="inc_1",
            repair=RepairResult(
                incident_id="inc_1", candidate_id="c1", patch_hash="h1"
            ),
            testing=TestingResult(
                incident_id="inc_1",
                candidate_id="c2",
                patch_hash="h1",
                status=CheckStatus.PASSED,
            ),
        )


def test_markdown_and_html_rendering_redacts_and_escapes():
    report = _full_resolved_report()
    md = MarkdownReportRenderer().render(report)
    html = HtmlReportRenderer().render(report)

    assert "SENTINEL AI" in md
    assert "inc_6001" in md
    assert "secret_pw" not in md
    assert "[REDACTED]" in md

    assert "<html" in html
    assert "secret_pw" not in html
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_missing_template_raises_rendering_error(tmp_path: Path):
    renderer = MarkdownReportRenderer(templates_dir=tmp_path)
    with pytest.raises(ReportRenderingError):
        renderer.render(_full_resolved_report())


def test_artifact_writer_versioning_and_path_traversal_protection(tmp_path: Path):
    writer = ReportArtifactWriter(output_dir=tmp_path)
    r1 = _full_resolved_report(version=1)
    r2 = _full_resolved_report(version=2)

    paths_v1 = writer.write_artifacts(r1)
    assert paths_v1 == {"markdown": "inc_6001_v1.md", "html": "inc_6001_v1.html"}
    assert (
        (tmp_path / "inc_6001_v1.md")
        .read_text(encoding="utf-8")
        .startswith("# SENTINEL AI")
    )

    # Refuses to overwrite existing version
    with pytest.raises(FileExistsError):
        writer.write_artifacts(r1)

    # Subsequent version succeeds
    paths_v2 = writer.write_artifacts(r2)
    assert paths_v2 == {"markdown": "inc_6001_v2.md", "html": "inc_6001_v2.html"}

    # Path traversal in incident_id is rejected
    unsafe_report = r1.model_copy(update={"incident_id": "../escape"})
    with pytest.raises(ValueError, match="Unsafe incident_id"):
        writer.write_artifacts(unsafe_report)


def test_missing_repair_candidate_evidence_requires_manual_review():
    agent = ReportingAgent()
    ts = datetime.now(UTC)

    report = agent.generate_report(
        incident_id="inc_candidate",
        repair=RepairResult(
            incident_id="inc_candidate",
            candidate_id="candidate_1",
            patch_hash="hash_1",
            changed_files=["app/main.py"],
        ),
        testing=TestingResult(
            incident_id="inc_candidate",
            status=CheckStatus.PASSED,
            # Candidate ID and patch hash intentionally missing.
        ),
        approval=ApprovalInfo(
            decision="approve",
            decision_at=ts,
            candidate_id="candidate_1",
            patch_hash="hash_1",
        ),
        verification=VerificationInfo(
            status=CheckStatus.PASSED,
            evidence_reference="artifact://verify/candidate",
        ),
    )

    assert report.final_outcome == ReportOutcome.MANUAL_REVIEW
    assert any("not fully linked" in item for item in report.limitations)


def test_missing_verification_reference_requires_manual_review():
    agent = ReportingAgent()
    ts = datetime.now(UTC)

    report = agent.generate_report(
        incident_id="inc_no_evidence",
        repair=RepairResult(
            incident_id="inc_no_evidence",
            candidate_id="candidate_2",
            patch_hash="hash_2",
        ),
        testing=TestingResult(
            incident_id="inc_no_evidence",
            candidate_id="candidate_2",
            patch_hash="hash_2",
            status=CheckStatus.PASSED,
        ),
        approval=ApprovalInfo(
            decision="approve",
            decision_at=ts,
            candidate_id="candidate_2",
            patch_hash="hash_2",
        ),
        verification=VerificationInfo(
            status=CheckStatus.PASSED,
            evidence_reference=None,
        ),
    )

    assert report.final_outcome == ReportOutcome.MANUAL_REVIEW
    assert any(
        "Verification evidence reference is unavailable" in item
        for item in report.limitations
    )


def test_artifact_writer_cleans_up_partial_write_on_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    writer = ReportArtifactWriter(output_dir=tmp_path)
    report = _full_resolved_report()

    original_write = writer._write_exclusive

    def simulate_html_write_failure(path: Path, content: str) -> None:
        if path.suffix == ".html":
            raise OSError("Simulated HTML write failure")

        original_write(path, content)

    monkeypatch.setattr(
        writer,
        "_write_exclusive",
        simulate_html_write_failure,
    )

    with pytest.raises(OSError, match="Simulated HTML write failure"):
        writer.write_artifacts(report)

    assert not (tmp_path / "inc_6001_v1.md").exists()
    assert not (tmp_path / "inc_6001_v1.html").exists()
