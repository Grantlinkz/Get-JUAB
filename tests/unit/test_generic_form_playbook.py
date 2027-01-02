"""Unit tests for Stage 3 `workable` & split-boundary `generic_form` playbooks."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest

from playwright_runner.playbooks.workable import run_workable_playbook
from playwright_runner.server import create_playwright_app
from src.core.config import Settings
from src.core.schemas.fixtures import CandidateFacts, MasterResume
from src.execution.ats_rpc_client import AtsRpcClient, ExtractedFormField
from src.execution.generic_form_mapper import GenericFormMapper


class _FakeElement:
    def __init__(self, *, attrs: dict[str, str] | None = None, text: str = "") -> None:
        self._attrs = attrs or {}
        self._text = text
        self.filled: list[str] = []
        self.files: list[str] = []
        self.clicked = False

    async def fill(self, value: str) -> None:
        self.filled.append(value)

    async def set_input_files(self, path: str) -> None:
        self.files.append(path)

    async def click(self) -> None:
        self.clicked = True

    async def get_attribute(self, name: str) -> str | None:
        return self._attrs.get(name)

    async def inner_text(self) -> str:
        return self._text


class _FakePage:
    def __init__(
        self,
        *,
        html: str,
        url: str = "https://acme.example.com/apply",
        selectors: dict[str, _FakeElement] | None = None,
        eval_result: Any = None,
    ) -> None:
        self._html = html
        self.url = url
        self._selectors = selectors or {}
        self._eval_result = eval_result

    async def goto(self, url: str, **kwargs: Any) -> Any:
        self.url = url
        return type("Resp", (), {"status": 200})()

    async def content(self) -> str:
        return self._html

    async def query_selector(self, selector: str) -> _FakeElement | None:
        for key, el in self._selectors.items():
            if key in selector or selector in key:
                return el
        return None

    async def evaluate(self, script: str, *args: Any) -> Any:
        if "checkValidity" in script:
            return True
        if "detect_missing" in script or (
            "required" in script and isinstance(self._eval_result, str)
        ):
            return self._eval_result
        return self._eval_result

    async def screenshot(self, *, path: str) -> None:
        Path(path).write_bytes(b"png")


class _FakeContext:
    def __init__(self, page: _FakePage) -> None:
        self._page = page

    async def route(self, pattern: str, handler: Any) -> None:
        return None

    async def new_page(self) -> _FakePage:
        return self._page

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_workable_playbook_ready_to_submit_and_paused_question() -> None:
    form_el = _FakeElement()
    email_el = _FakeElement()
    file_el = _FakeElement()
    page = _FakePage(
        html='<form data-ui="application-form"><input name="email"></form>',
        selectors={
            'form[data-ui="application-form"]': form_el,
            'input[name="email"]': email_el,
            'input[type="file"]': file_el,
        },
        eval_result=None,
    )
    res = await run_workable_playbook(
        page,
        pdf_path="resume.pdf",
        screening_answers={"email": "dev@example.com"},
        auto_submit=False,
    )
    assert res.status == "READY_TO_SUBMIT"
    assert email_el.filled == ["dev@example.com"]
    assert file_el.files == ["resume.pdf"]

    # Missing required question -> PAUSED_QUESTION
    page_missing = _FakePage(
        html='<form data-ui="application-form"><input name="years_python" required></form>',
        selectors={'form[data-ui="application-form"]': form_el},
        eval_result="years_python",
    )
    res_missing = await run_workable_playbook(
        page_missing,
        pdf_path="resume.pdf",
        screening_answers={},
        auto_submit=False,
    )
    assert res_missing.status == "PAUSED_QUESTION"
    assert res_missing.missing_question == "years_python"


@pytest.mark.asyncio
async def test_generic_form_extract_and_submit_rpc_boundary(tmp_path: Path) -> None:
    artifacts_dir = tmp_path / "artifacts"
    artifacts_dir.mkdir()
    pdf = artifacts_dir / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")

    form_el = _FakeElement()
    email_el = _FakeElement()
    extracted_fields = [
        {
            "field_key": "email",
            "label": "Email",
            "name": "email",
            "id": "email",
            "type": "email",
            "required": True,
            "options": [],
            "is_file_upload": False,
        }
    ]
    page = _FakePage(
        html="<form><input type='email' name='email' required></form>",
        selectors={"form": form_el, 'input[type="email"]': email_el},
        eval_result=extracted_fields,
    )

    async def ctx_factory() -> _FakeContext:
        return _FakeContext(page)

    app = create_playwright_app(
        browser_context_factory=ctx_factory,
        dns_resolver=lambda host: ["93.184.216.34"],
        artifacts_dir=artifacts_dir,
        rpc_secret="test-secret",
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        rpc_client = AtsRpcClient(
            base_url="http://testserver",
            client=client,
            rpc_secret="test-secret",
        )
        # 1. /rpc/extract-form returns schema
        ext = await rpc_client.extract_form("https://acme.example.com/apply")
        assert ext.status == "OK"
        assert ext.fields[0].field_key == "email"

        # 2. /rpc/extract-form blocks SSRF
        ssrf = await rpc_client.extract_form("http://169.254.169.254/latest/meta-data")
        assert ssrf.status == "SSRF_BLOCKED"

        # 3. /rpc/submit rejects auto_submit=True for generic_form
        rejected_resp = await rpc_client._post_json(
            "/rpc/submit",
            {
                "job_id": str(uuid4()),
                "ats_platform": "generic_form",
                "target_url": "https://acme.example.com/apply",
                "pdf_path": "resume.pdf",
                "screening_answers": {"email": "dev@example.com"},
                "auto_submit": True,
            },
        )
        assert rejected_resp.json()["status"] == "FAILED"

        # 4. /rpc/submit with auto_submit=False returns READY_TO_SUBMIT + handoff_url
        page._eval_result = None
        job_id = str(uuid4())
        ok_resp = await rpc_client._post_json(
            "/rpc/submit",
            {
                "job_id": job_id,
                "ats_platform": "generic_form",
                "target_url": "https://acme.example.com/apply",
                "pdf_path": "resume.pdf",
                "screening_answers": {"email": "dev@example.com"},
                "auto_submit": False,
            },
        )
        assert ok_resp.json()["status"] == "READY_TO_SUBMIT"
        assert f"/leads/{job_id}/handoff" in ok_resp.json()["handoff_url"]


@pytest.mark.asyncio
async def test_generic_form_mapper_deterministic_and_missing_required() -> None:
    resume = MasterResume.model_validate_json(
        Path("seed/master_resume.json").read_text(encoding="utf-8")
    )
    facts = CandidateFacts.model_validate_json(
        Path("seed/candidate_facts.json").read_text(encoding="utf-8")
    )
    mapper = GenericFormMapper(settings=Settings(GENERIC_FORM_LLM_MAPPING=False))

    fields = [
        ExtractedFormField(
            field_key="candidate_email", label="Email Address", type="email", required=True
        ),
        ExtractedFormField(field_key="full_name", label="Full Name", type="text", required=True),
        ExtractedFormField(
            field_key="years_elixir", label="Years of Elixir?", type="text", required=True
        ),
    ]
    res = await mapper.map_fields(
        None,  # type: ignore[arg-type]
        job_id=uuid4(),
        trace_id="t-map",
        fields=fields,
        facts=facts,
        resume=resume,
    )
    assert res.answers["candidate_email"] == resume.profile.email
    assert res.answers["full_name"] == facts.low_stakes_autofill.full_name
    assert res.missing_required_question == "years_elixir"
