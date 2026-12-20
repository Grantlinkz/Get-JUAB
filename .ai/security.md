# Security Context - Get JUAB (`get-juab` v1.1)

## Threat Model & Trust Boundaries

- **Untrusted Job Descriptions & Prompt Injection**:
  - Scraped JDs, company names, role titles, and forwarded emails may contain hidden HTML, zero-width characters, or adversarial prompt-injection instructions designed to hijack LLM tailoring or exfiltrate candidate data.
  - **Defense**: First-pass sanitizer strips hidden HTML/zero-width characters and escapes or rejects any text containing the `</untrusted_job_description>` closing delimiter (including case/whitespace variants) before encapsulating all untrusted fields in `<untrusted_job_description>...</untrusted_job_description>` XML delimiters with explicit system instructions to treat contents as inert data.
- **LLM Hallucination & Metric Inflation**:
  - Tailoring models can invent tools or exaggerate numeric scope (e.g., "led 5" vs. "contributed to 5").
  - **Defense**: Dual Gatekeeper combining a cross-family NLI Entailment Validator (`ENTAILED`, `EXAGGERATED`, `UNSUPPORTED`) and a deterministic arithmetically aware numeric-consistency validator (`output <= source`) anchored to immutable `master_resume.json` bullet IDs.
- **SSRF & Internal Network Traversal via `juab-playwright`**:
  - Tier B SPA rendering and ATS playbooks navigate untrusted external URLs inside Chromium.
  - **Defense**: `juab-playwright` runs in an isolated, egress-only Docker network (`1.5 GB` RAM cap) with firewall/egress rules blocking internal containers (`juab-core`, `juab-db`), loopback (`127.0.0.0/8`, `::1`), RFC 1918 (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), and cloud metadata (`169.254.169.254` / `169.254.0.0/16`).
- **Admin UI & API Exposure**:
  - The Next.js diff dashboard (`juab-web`) and FastAPI admin API expose job leads, diffs, and screening controls.
  - **Defense**: `juab-web` and FastAPI admin routes are bound exclusively to Tailscale / Cloudflare Access with zero public internet exposure. Resend webhooks validate cryptographic webhook signatures.
- **Personal Account & Reputation Protection**:
  - Cold outreach from a personal Gmail account risks bans/spam flags, and automated CAPTCHA solving violates platform ToS.
  - **Defense**: Channel B sends exclusively from a warmed custom subdomain (`apply.yourdomain.com` with `SPF`/`DKIM`/`DMARC`) via Resend API with bounce suppression. Channel A never automates CAPTCHAs—any CAPTCHA routes immediately to `CAPTCHA_PAUSED` for manual human completion.
- **Telegram PII Leakage**:
  - Telegram servers are third-party infrastructure.
  - **Defense**: Telegram notifications contain concise summaries and deep links only—zero resume text, PII, or screening answers traverse Telegram servers.

---

## Secured Logging Invariants

1. **Structured JSON Telemetry Only**:
   - Emit machine-parseable JSON logs containing correlation metadata (`trace_id`, `job_id`, `state`, `stage`, `connector`, `duration_ms`). Never use `print()`.
2. **Credentials, Tokens & Secret Redaction**:
   - LLM API keys, Resend API keys, Serper/Tavily keys, Affinda API keys (`AFFINDA_API_KEY`), IMAP credentials, Telegram bot tokens, Tailscale keys, PostgreSQL DSNs, WAL backup encryption keys, and `Authorization` headers MUST be redacted before logging.
3. **At-Rest & Off-Host Backup Encryption**:
   - Off-host PostgreSQL WAL/PITR archives (which contain `candidate_facts` and `applied_ledger` PII) MUST be encrypted at rest (`AES-256` / `age`) before leaving the VPS.
4. **Candidate PII & Payload Redaction**:
   - Never log raw `master_resume.json` content, `candidate_facts.json` answers (salary bands, phone, address, visa details), or full untrusted JD bodies in production `INFO`/`ERROR` logs; log `job_id`, `bullet_id` counts, `entailment_verdict`, and sanitized failure categories instead.
5. **Sanitized Audit & Error Responses**:
   - HTTP error responses and `SUBMIT_UNKNOWN` / `FAILED` records must sanitize internal stack traces and container paths.

---

## Git Commit Standards

- **Git Commit Frequency**: Commit code as you build. Every working session or phase must contain **at least two git commits**.
- **Conventional Commit Patterns**: All git commit messages must strictly adhere to the following prefixes:
  - `feat:` for new features 
  - `fix:` for bug fixes
  - `refactor:` for code refactoring
  - `docs:` for documentation updates
  - `tests:` for tests addition and modification
  - `chore:` for maintenance tasks and environment setup
