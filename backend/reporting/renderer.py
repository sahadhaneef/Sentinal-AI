"""Jinja2 report renderers and safe local artifact writer for Reporting Agent."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Protocol

from jinja2 import (
    Environment,
    FileSystemLoader,
    TemplateError,
    select_autoescape,
)

from backend.monitoring.monitoring_agent import MonitoringAgent
from backend.schemas import IncidentReport

_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
_SAFE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")


class ReportRenderingError(RuntimeError):
    """Raised when a report template is missing or fails to render."""


class ReportRenderer(Protocol):
    """Protocol for rendering an IncidentReport into a string format."""

    def render(self, report: IncidentReport) -> str:
        """Render the validated IncidentReport."""
        ...


def _redact_value(value: Any) -> Any:
    """Recursively redact sensitive text in nested report values."""

    if isinstance(value, str):
        return MonitoringAgent.redact_sensitive_data(value) or ""

    if isinstance(value, list):
        return [_redact_value(item) for item in value]

    if isinstance(value, tuple):
        return tuple(_redact_value(item) for item in value)

    if isinstance(value, dict):
        return {key: _redact_value(item) for key, item in value.items()}

    return value


def _escape_markdown_html(text: str | None) -> str | None:
    """Escape raw HTML angle brackets in untrusted text for safe Markdown rendering."""
    if text is None:
        return None
    return text.replace("<", "&lt;").replace(">", "&gt;")


def _sanitize_report_for_rendering(
    report: IncidentReport,
) -> IncidentReport:
    """Redact sensitive information before rendering a report."""

    sanitized = report.model_copy(deep=True)

    sanitized.summary = _redact_value(sanitized.summary)
    sanitized.limitations = _redact_value(sanitized.limitations)
    sanitized.stage_history = _redact_value(sanitized.stage_history)

    if sanitized.diagnosis is not None:
        sanitized.diagnosis.hypothesis = _redact_value(sanitized.diagnosis.hypothesis)
        sanitized.diagnosis.uncertainty = _redact_value(sanitized.diagnosis.uncertainty)
        sanitized.diagnosis.affected_files = _redact_value(
            sanitized.diagnosis.affected_files
        )
        sanitized.diagnosis.reference = _redact_value(sanitized.diagnosis.reference)
        sanitized.diagnosis.error = _redact_value(sanitized.diagnosis.error)

    if sanitized.patch is not None:
        sanitized.patch.changed_files = _redact_value(sanitized.patch.changed_files)
        sanitized.patch.reference = _redact_value(sanitized.patch.reference)
        sanitized.patch.error = _redact_value(sanitized.patch.error)

    if sanitized.testing is not None:
        sanitized.testing.checks_reference = _redact_value(
            sanitized.testing.checks_reference
        )
        sanitized.testing.error = _redact_value(sanitized.testing.error)

    if sanitized.approval is not None:
        sanitized.approval.comment = _redact_value(sanitized.approval.comment)

    if sanitized.verification is not None:
        sanitized.verification.evidence_reference = _redact_value(
            sanitized.verification.evidence_reference
        )

    return sanitized


class MarkdownReportRenderer:
    """Renders an IncidentReport to Markdown using Jinja2."""

    def __init__(
        self,
        templates_dir: Path | None = None,
    ) -> None:
        target_dir = templates_dir or _TEMPLATES_DIR

        self._env = Environment(
            loader=FileSystemLoader(str(target_dir)),
            autoescape=False,
            trim_blocks=True,
            lstrip_blocks=True,
        )

    def render(self, report: IncidentReport) -> str:
        """Render a validated IncidentReport to Markdown."""

        try:
            template = self._env.get_template("incident_report.md.j2")
            safe_report = _sanitize_report_for_rendering(report)
            safe_report.summary = _escape_markdown_html(safe_report.summary) or ""
            safe_report.limitations = [
                _escape_markdown_html(item) or "" for item in safe_report.limitations
            ]
            if safe_report.diagnosis is not None:
                safe_report.diagnosis.hypothesis = _escape_markdown_html(
                    safe_report.diagnosis.hypothesis
                )
                safe_report.diagnosis.uncertainty = _escape_markdown_html(
                    safe_report.diagnosis.uncertainty
                )
                safe_report.diagnosis.affected_files = [
                    _escape_markdown_html(f) or ""
                    for f in safe_report.diagnosis.affected_files
                ]
            if safe_report.patch is not None:
                safe_report.patch.changed_files = [
                    _escape_markdown_html(f) or ""
                    for f in safe_report.patch.changed_files
                ]
            if safe_report.approval is not None:
                safe_report.approval.comment = _escape_markdown_html(
                    safe_report.approval.comment
                )

            return template.render(report=safe_report)

        except TemplateError as exc:
            raise ReportRenderingError(
                f"Failed to render Markdown report: {exc}"
            ) from exc


class HtmlReportRenderer:
    """Renders an IncidentReport to escaped HTML using Jinja2."""

    def __init__(
        self,
        templates_dir: Path | None = None,
    ) -> None:
        target_dir = templates_dir or _TEMPLATES_DIR

        self._env = Environment(
            loader=FileSystemLoader(str(target_dir)),
            autoescape=select_autoescape(
                enabled_extensions=("html", "j2", "xml"),
                default=True,
            ),
            trim_blocks=True,
            lstrip_blocks=True,
        )

    def render(self, report: IncidentReport) -> str:
        """Render a validated IncidentReport to HTML."""

        try:
            template = self._env.get_template("incident_report.html.j2")
            safe_report = _sanitize_report_for_rendering(report)

            return template.render(report=safe_report)

        except TemplateError as exc:
            raise ReportRenderingError(f"Failed to render HTML report: {exc}") from exc


class ReportArtifactWriter:
    """Safely writes versioned Markdown and HTML report artifacts."""

    def __init__(self, output_dir: Path) -> None:
        self.output_dir = output_dir.resolve()
        self.output_dir.mkdir(parents=True, exist_ok=True)

        self._md_renderer = MarkdownReportRenderer()
        self._html_renderer = HtmlReportRenderer()

    def _safe_filename(
        self,
        incident_id: str,
        version: int,
        ext: str,
    ) -> Path:
        """Validate artifact details and return a safe output path."""

        if not isinstance(incident_id, str) or not _SAFE_ID_PATTERN.fullmatch(
            incident_id
        ):
            raise ValueError(
                f"Unsafe incident_id '{incident_id}' for artifact filename."
            )

        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise ValueError("Report version must be a positive integer.")

        if ext not in {"md", "html"}:
            raise ValueError("Unsupported report artifact extension.")

        filename = f"{incident_id}_v{version}.{ext}"
        target = (self.output_dir / filename).resolve()

        if not target.is_relative_to(self.output_dir):
            raise ValueError(
                "Resolved artifact path escapes configured output directory."
            )

        if target.exists():
            raise FileExistsError(
                f"Artifact '{filename}' already exists; refusing to overwrite."
            )

        return target

    @staticmethod
    def _write_exclusive(
        path: Path,
        content: str,
    ) -> None:
        """Create a new file without overwriting an existing artifact."""

        created = False

        try:
            with path.open(
                "x",
                encoding="utf-8",
                newline="\n",
            ) as file:
                created = True
                file.write(content)

        except Exception:
            # Remove an incomplete file if writing itself failed.
            if created:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

            raise

    def write_artifacts(
        self,
        report: IncidentReport,
    ) -> dict[str, str]:
        """Write Markdown and HTML artifacts with partial-write cleanup."""

        md_path = self._safe_filename(
            report.incident_id,
            report.report_version,
            "md",
        )

        html_path = self._safe_filename(
            report.incident_id,
            report.report_version,
            "html",
        )

        # Render both formats before creating files.
        md_content = self._md_renderer.render(report)
        html_content = self._html_renderer.render(report)

        markdown_written = False

        try:
            self._write_exclusive(md_path, md_content)
            markdown_written = True

            self._write_exclusive(html_path, html_content)

        except Exception:
            # If HTML creation fails, remove the Markdown file created earlier.
            if markdown_written:
                try:
                    md_path.unlink(missing_ok=True)
                except OSError:
                    pass

            raise

        return {
            "markdown": md_path.name,
            "html": html_path.name,
        }
