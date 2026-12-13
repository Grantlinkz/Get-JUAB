"""Unit tests for structured JSON logging and secret/PII redaction."""

import io
import json
from contextlib import redirect_stdout
from pathlib import Path

from src.core.logging import REDACTED, bind_log_context, configure_logging, get_logger


def test_structured_json_logging_redacts_secrets_and_pii() -> None:
    """Logger must emit JSON with correlation IDs and redact secrets, DSNs, and PII."""
    buf = io.StringIO()
    with redirect_stdout(buf):
        configure_logging("INFO")
        bind_log_context(
            trace_id="trace-abc",
            job_id="job-123",
            state="GEO_APPROVED",
            stage="geo_gate",
        )
        logger = get_logger("juab.test")
        logger.info(
            "pipeline_event",
            db_uri="postgresql+asyncpg://juab:supersecret@juab-db:5432/juab",
            auth_header="Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",
            key_sample="sk-1234567890abcdef",
            candidate_email="user@example.com",
            phone_number="+234-800-123-4567",
            secret_payload="top-secret-value",
        )

    output = buf.getvalue().strip()
    assert output, "Expected JSON log output"
    record = json.loads(output.splitlines()[-1])

    assert record["event"] == "pipeline_event"
    assert record["trace_id"] == "trace-abc"
    assert record["job_id"] == "job-123"
    assert record["state"] == "GEO_APPROVED"
    assert record["stage"] == "geo_gate"

    assert "supersecret" not in output
    assert "eyJhbGciOiJIUzI1NiJ9" not in output
    assert "sk-1234567890abcdef" not in output
    assert "user@example.com" not in output
    assert "+234-800-123-4567" not in output
    assert "top-secret-value" not in output
    assert record["phone_number"] == REDACTED
    assert record["secret_payload"] == REDACTED


def test_no_print_statements_in_src() -> None:
    """Ensure production code in src/ contains zero print() calls."""
    src_files = list(Path("src").rglob("*.py"))
    assert src_files, "Expected Python files under src/"
    for path in src_files:
        for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if line.lstrip().startswith("#"):
                continue
            assert "print(" not in line, f"Forbidden print() in {path}:{idx}"
