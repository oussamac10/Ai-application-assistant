# Project TODO — AI Form Assistant (B2B Relocation & Expat Intake SaaS)

## Current Vision & Operating Model
Production-ready, multilingual SaaS platform for **B2B relocation agencies, international HR teams, and immigration consultants** (with public-sector / municipal readiness as an enterprise tier).

- **Primary Buyer & Pricing Model** (implemented in `backend/app/billing/services.py`):
  - **Agency Sandbox (`agency_sandbox`)**: Free — `3` active candidate cases/month, watermarked PDF preview.
  - **Agency Pro (`agency_pro`)**: `€149/mo` — `50` active candidate cases/month, full invite links, unwatermarked official PDFs, Profile Vault, Dual-Pane Verification Studio.
  - **Enterprise & Public Sector (`enterprise`)**: `€499/mo` — `200` active candidate cases/month, custom form digitization SLA, DPA/GDPR, on-premise option.
- **Citizen / Candidate Experience**: Candidates access assigned forms via magic invite links for **100% free**, in 8 UI languages (`de`, `en`, `ar`, `fr`, `tr`, `uk`, `es`, `ru`) including full RTL support.
- **Unit Economics Guardrail**: Hard `€0.25/case` AI cost circuit breaker (`backend/app/ai/guardrails.py`) protecting `>85%` gross margins.

---

## Completed Foundation (Verified Green)

- **Core Engine (Phases 1–18)** & **SaaS Hardening (`S0`–`S3`)**:
  - 3-language model (`sourceLanguage`, `userLanguage`, `outputLanguage`), deterministic validators (incl. MOD-97 IBAN), 6-tier `QuestionResolver`, hybrid OCR/layout field detection, AcroForm + PyMuPDF Unicode/RTL PDF export, Fernet-encrypted Profile Vault, GDPR Art. 17/20 export & erasure, Dual-Pane Verification Studio.
- **Multi-Tenant Organizations & Public Portals (`G1`–`G4`)**:
  - Organization workspaces, RBAC, Visual Schema Review Studio, Category Taxonomy, Public Organization Portals (`/organizations/[slug]`), `/f/[slug]` short links, SVG/PNG QR codes, printable A4 counter posters.
- **Semantic Intelligence & Auto-Mapping (`G5-AI` Core)**:
  - `EmbeddingProvider` (`MockEmbeddingProvider`, `GeminiEmbeddingProvider`), `SchemaAutoMapperService`, and `MultilingualSemanticSearchService` (`auto-map`, `auto-map/apply`, `semantic-search` in `backend/app/organizations/api/routes.py`).
- **B2B Subscription Billing & AI Cost Firewall (`S4`)**:
  - `OrganizationSubscription` & `AIUsageEvent` models, `€0.25/case` circuit breaker (`app/ai/guardrails.py`), Stripe Checkout / Customer Portal / Webhook endpoints (`/api/billing/*`), case quota enforcement (`402 Payment Required`), and `/pricing` + `PortalDashboard.tsx` upgrade UI.
- **Quality Gates (Verified)**:
  - **Dual-Theme System (Aikido Obsidian Dark + Daylight Light Mode)**: Added flash-free `ThemeProvider` (`formflow-theme`), `ThemeToggle` (`Sun`/`Moon` icon & segmented pill in `Navbar`, `Sidebar`, and `AppShell` mobile bar), `html.light` WCAG 2.2 AA CSS variable + `[data-theme-locked="dark"]` surface/contrast engine, and 8-locale `nav.*` translation parity (`ThemeProvider.test.tsx` 4 tests passing).
  - **Aikido-Inspired Obsidian & Emerald Frontend Overhaul**: Unified dark obsidian (`#0A0E17` / `#0F1522`) & emerald (`#10B981`) design system with `prefers-reduced-motion`-safe scan/reveal animations, rebuilt obsidian error/loading/not-found boundaries, and international worldwide copy/defaults across all portals, modals, auth/account, and guided session pages.
  - **Plain-Language UI Overhaul**: Removed version badges, internal keys/slugs, raw coordinates, and developer jargon across all routes/components with 100% key + `{placeholder}` parity across all 8 locale files.
  - **Table-Per-Row Validation Fix, Choice-in-Row Grouping & Zero-PII Continual Schema Learning**: Fixed row validation errors (`fieldId`, multilingual countries/choices/numbers/dates), added atomic `table-rows/submit` & `table-rows/skip`, per-row PDF table & intra-row checkbox extraction with `option_boxes` export, Review Studio multi-select grouping & row sync, and Zero-PII `learned_form_patterns` (migration `i0d1e2f3a4b5`; verified: `1111 passed, 1 skipped`, `318 passed`).
  - **Adaptive Set-of-Mark (SoM) Grounding, Raster Grid/Checkbox Anchors, Roo Multi-Model Routing & Unified Schema Learning (`feature/som-adaptive-pdf-detection` — Phase P1 Verified)**:
    - **Raster & Shaded Vector Anchors**: Added raster 2D table grid cell (`RuledRegion(kind="cell")`), raster square checkbox (`[_]`), and light-shaded vector input box extraction in `backend/app/field_detection/extraction.py` (`test_raster_extraction.py`: `3 passed`).
    - **Set-of-Mark (SoM) Grounding & CodeRabbit Hardening**: Built `SetOfMarkGroundingEngine` (`backend/app/field_detection/som_grounding.py`) wired into `HybridFieldDetectionProvider` (`backend/app/field_detection/providers/hybrid.py`) with strict opt-in `HYBRID_SOM_GROUNDING_ENABLED`, dense-page anchor-proximity token selection (`_select_tokens_for_vision_prompt`), and coverage-improvement adoption before Azure escalation (`test_som_grounding.py`: `9 passed`).
    - **Unified PDF Extractor, Hybrid AcroForm+Flat Pages & Tenant Field Security**: Unified `extract_fields_from_pdf_layout` (`backend/app/forms/pdf_field_extractor.py`) with in-memory `extract_native_document_input(doc=doc)` + `LocalFieldDetectionProvider`, added per-page flat layout fallback on hybrid PDFs, fixed generic `/TU` tooltips (`"ja"`/`"nein"`) + 2-line wrapped option labels + contiguous multi-row table filtering in `pdf_structure_detector.py`, fixed `multiline_text` rendering in `dynamic_overlay.py`, closed the Zero-PII Continual Schema Learning loop (`FormPatternLearningService.record_confirmed_detection_curations` in `learning_service.py` & `question_bridge.py`), and enforced strict cross-tenant `field_id` ownership (`_get_org_field`) + immutable `FormVersion` forking in `organization_service.py` (`test_unified_extraction_learning.py`: `4 passed`).
    - **Roo Code Multi-Model Routing & Deterministic AI Bypass**: Extended `AnswerService.submit_answer` (`backend/app/answers/services.py`) to deterministically normalize & validate `email`, `phone`, `iban`, `date`, `integer`, `decimal`, and `number` with **0 LLM calls** (`<1ms` latency), routed `_get_translated_field` through batched `AzureTranslatorProvider`, upgraded `GeminiEmbeddingProvider.get_embeddings` (`backend/app/ai/embedding/gemini.py`) to `:batchEmbedContents` with `gemini-embedding-001` (`1` request instead of `60`), and added `usageMetadata` token tracking in `GeminiAIProvider` (`test_deterministic_ai_bypass.py`: `16 passed`; full suite: `837 passed, 1 skipped`).
  - **System-Panel Scoped Brand Color Engine, WCAG Contrast & Studio Modal Polish**: Runtime `--brand-*` CSS variables & Tailwind `emerald-*` token bindings scoped strictly to `[data-system-panel="true"]` (`AppShell.tsx`, `theme.ts`, `tailwind.config.ts`, `globals.css`, `layout.tsx`, `OrganizationContext.tsx`, `OrganizationSettings.tsx`, `Sidebar.tsx`, workspace views) with warm amber-gold Light Mode darkening (`targetH = 35`), removal of inline custom admin colors on public `CandidateIntakeLanding.tsx` (keeping public invite pages 100% unified Aikido Emerald) and hardcoded emerald shadows in `complete/page.tsx`, studio redesign of `InviteSuccessModal.tsx` (summary rows, integrated invite bar, Send by Email & Open Preview actions), accessible dialog & sentence-case harmonization across `NewCaseModal.tsx`, `ShareFormModal.tsx`, and `FormUploadModal.tsx`, plus a **View Link** action in `PortalDashboard.tsx` (`brandThemeEngine.test.tsx`: `3 passed`, `inviteSuccessModal.test.tsx`: `5 passed`, `portal.test.tsx`: `7 passed`, `vitest run`: `49 files, 326 tests passed`, `next build`, Playwright `2 passed`).
  - Single Alembic head (`i0d1e2f3a4b5`), `ruff check/format`, `mypy app` (242 files), `pytest` on `ai_form_assistant_test` (`837 passed, 1 skipped`), `tsc --noEmit`, `next lint`, `vitest run`, `next build`, Playwright E2E `user-accounts-persistent-sessions-flow.spec.ts` (2 passed).

---

## Current Task: Phase P1 — CodeRabbit Fixes, Roo Multi-Model Routing, Deterministic AI Bypass & Tenant Hardening (Completed)

- **Goal**:
  - Eliminate the "Fix It Every Time" PDF detection trap, fix all CodeRabbit pre-merge audit findings, implement Roo Code multi-model routing (deterministic answer bypass, `:batchEmbedContents`, batched Azure translation), and pass the 5-stage Ralph Loop verification harness.
- **Acceptance Criteria**:
  - `backend/app/field_detection/extraction.py` supports in-memory `fitz.Document` extraction and detects raster 2D table cells, raster square checkboxes, and light-shaded vector boxes.
  - `backend/app/field_detection/som_grounding.py` & `hybrid.py` enforce strict opt-in `HYBRID_SOM_GROUNDING_ENABLED`, prioritize anchor-proximity tokens on dense pages, and adopt SoM recovery whenever coverage improves.
  - `backend/app/forms/pdf_field_extractor.py`, `pdf_structure_detector.py`, `dynamic_overlay.py`, and `organization_service.py` extract hybrid AcroForm + flat pages, ignore generic `'ja'` widget tooltips, reconstruct 2-line wrapped option labels, filter contiguous table runs, enforce cross-tenant `_get_org_field` ownership, and fork a new `FormVersion` when re-scanning versions with sessions.
  - `backend/app/answers/services.py`, `backend/app/ai/embedding/gemini.py`, and `backend/app/ai/gemini_provider.py` deterministically bypass LLM calls for valid/invalid `email`, `phone`, `iban`, `date`, `integer`, `decimal`, and `number`, batch embeddings via `:batchEmbedContents` (`gemini-embedding-001`), batch translations via `AzureTranslatorProvider`, and record `usageMetadata`.
- **Planned Steps**:
  - [x] Upgrade `extraction.py` with raster 2D grid cells, raster checkbox markers, light-shaded vector boxes, and in-memory `fitz.Document` support (`test_raster_extraction.py`: `3 passed`).
  - [x] Implement `som_grounding.py` and `hybrid.py` with strict opt-in vision gate, dense-page anchor-proximity tokens, and coverage-improvement adoption (`test_som_grounding.py`: `9 passed`).
  - [x] Unify `pdf_field_extractor.py` & `pdf_structure_detector.py` (hybrid pages, `'ja'` tooltip bypass, 2-line wrapped options, contiguous table runs), close Continual Schema Learning loop, and enforce `_get_org_field` tenant ownership in `organization_service.py` (`test_unified_extraction_learning.py`: `4 passed`).
  - [x] Implement Deterministic AI Bypass in `AnswerService.submit_answer`, `:batchEmbedContents` in `GeminiEmbeddingProvider`, batched Azure translation in `_get_translated_field`, and `usageMetadata` tracking in `GeminiAIProvider` (`test_deterministic_ai_bypass.py`: `16 passed`).
  - [x] Pass all 5 stages of the **Ralph Loop Verification Harness** (`ruff check`, `ruff format --check`, `mypy app`, isolated `pytest`: `837 passed, 1 skipped`, and CodeRabbit diff invariant check).
- **Files Changed**:
  - `backend/app/core/config.py`, `backend/app/field_detection/extraction.py`, `backend/app/field_detection/som_grounding.py`, `backend/app/field_detection/providers/hybrid.py`, `backend/app/field_detection/question_bridge.py`
  - `backend/app/forms/pdf_field_extractor.py`, `backend/app/forms/pdf_structure_detector.py`, `backend/app/forms/learning_service.py`, `backend/app/forms/organization_service.py`, `backend/app/pdf/dynamic_overlay.py`
  - `backend/app/answers/services.py`, `backend/app/ai/embedding/gemini.py`, `backend/app/ai/gemini_provider.py`
  - `backend/tests/field_detection/test_raster_extraction.py`, `backend/tests/field_detection/test_som_grounding.py`, `backend/tests/forms/test_unified_extraction_learning.py`, `backend/tests/answers/test_deterministic_ai_bypass.py`
  - `docs/AI_PIPELINE.md`, `TODO.md`
- **Decisions and Assumptions**:
  - Kept `HYBRID_SOM_GROUNDING_ENABLED = False` by default so multimodal vision calls are strictly opt-in while deterministic SoM structural recovery runs automatically inside `HybridFieldDetectionProvider`.
- **Blockers**: None.
- **Verification**:
  - `docker compose exec backend ruff check .` (All checks passed)
  - `docker compose exec backend ruff format --check .` (349 files already formatted)
  - `docker compose exec backend mypy app` (Success: no issues found in 242 source files)
  - `docker compose exec -e PYTHONPATH=. -e POSTGRES_DB=ai_form_assistant_test -e DATABASE_URL=postgresql://postgres:postgres_local_dev_pass@postgres:5432/ai_form_assistant_test -e AI_PROVIDER=mock -e TRANSLATION_PROVIDER=mock -e TRANSLATION_FALLBACK_PROVIDER=none backend pytest tests/field_detection tests/forms tests/answers tests/ai tests/pdf tests/ocr` (`837 passed, 1 skipped in 102.00s`)

---

## Master Execution Roadmap (4-Framework GSD + Roo + Ralph + CodeRabbit Plan)

### Phase P1 — CodeRabbit Fixes, Roo Multi-Model Routing & Tenant Hardening (Completed)
- [x] **P1.1 SoM & Hybrid Coverage Hardening**: Strict `HYBRID_SOM_GROUNDING_ENABLED` opt-in, dense-page anchor-proximity tokens, and coverage-improvement adoption.
- [x] **P1.2 Unified Hybrid PDF Extractor & Tenant Ownership**: In-memory `fitz.Document` extraction, per-page flat layout fallback, generic `'ja'` tooltip bypass, 2-line wrapped options, and cross-tenant `_get_org_field` guard.
- [x] **P1.3 Roo Multi-Model Routing & Deterministic Bypass**: 0-LLM-call deterministic bypass on `email/phone/iban/date/integer/decimal/number`, `:batchEmbedContents` (`gemini-embedding-001`), and batched Azure translation in `_get_translated_field`.

### Phase P2 — Close the B2B Case-Manager Loop (Next Up)
- [ ] **P2.1 Case-Manager PDF Export & Answers Inspection**: Allow authenticated organization members (`owner`, `admin`, `case_manager`) to call `GET /api/cases/{public_id}/answers`, `POST /api/cases/{public_id}/export-pdf`, and `GET /api/cases/{public_id}/download-pdf` for candidate cases belonging to their organization.
- [ ] **P2.2 `agency_sandbox` Watermark Gate & Completion Email**: Apply watermarked preview exports on free `agency_sandbox` plans (`is_paid == False`) vs. official unwatermarked PDFs on `agency_pro` (`€149/mo`) / `enterprise`, and send `send_case_completed_notification` when a candidate finishes.
- [ ] **P2.3 `PortalDashboard.tsx` Case Actions**: Add **"Download Completed PDF"** and **"Inspect Answers"** actions on `awaiting_review` / `completed` case rows.

### Phase P3 — German B2B Stripe Tax-Invoice Readiness & Live AI Cost Firewall (`S4`)
- [ ] **P3.1 German B2B VAT Checkout & Webhook Sync**: Enable `tax_id_collection` (`USt-IdNr.`) and `billing_address_collection="required"` in `BillingService.create_checkout_session`, and keep `Organization.billing_plan` synchronized on subscription update/delete webhooks.
- [ ] **P3.2 Live Session Spend Circuit Breaker**: Persist `GeminiAIProvider.last_usage` into `record_ai_usage` (`ai_usage_events`) and fall back to deterministic normalization if a session reaches `€0.25`.

### Phase P4 — EU Production Container Hardening & Hetzner Deploy (`S6-01`)
- [ ] **P4.1 Non-Root Multi-Stage Production Dockerfiles**: `output: "standalone"` in `frontend/next.config.js`, non-root `USER appuser` in `backend/Dockerfile` (`gunicorn/uvicorn` workers) and `frontend/Dockerfile`.
- [ ] **P4.2 Hetzner EU Stack & Encrypted DB Backups**: `docker-compose.prod.yml`, `deploy/Caddyfile`, and `deploy/backup-db.sh` (`pg_dump -Fc | age`), followed by founder outreach (`EXP-03`) to convert the first 5 paying `Agency Pro` (`€149/mo`) customers.

### Anti-Scope / Frozen Distractions (Do NOT Build Until `>= 5` Paying B2B Agencies)
- Frozen: Dual B2C micro-credit ledger (`€4.99` / `€16.99`), `pgvector` HNSW C-extension migration, multi-form client packets (`Step 4.1`), supporting-document uploads (`Step 4.2`), complex BI charts (`G7`), super-admin queues (`G9`), public REST API, and programmatic SEO pages.

---

## Archive
Completed phase histories (`G2`–`G4`, `G5-AI`, `S0`–`S4`) are preserved in `docs/progress/` and git history.
