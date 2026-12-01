# Scribeval Data Flow

This document describes exactly what data Scribeval sends where during evaluation. Clinical data governance is a first-class concern — every evaluation report includes a data flow disclosure section.

## What Data is Sent to the Anthropic API

For standard scoring dimensions, the default LLM judge sends the following inputs to its configured Anthropic SDK host. The optional medication extraction prompt has a different input scope, described below.

| Data | Sent? | Purpose |
|------|-------|---------|
| Consultation transcript (full text) | Yes | Compared against the candidate final note |
| Candidate final note (full text) | Yes | The document being evaluated |
| Reference note (full text) | If provided | Optional adjudication context, not a scored submission |
| Evaluation rubric (YAML content) | Yes | Scoring criteria and instructions |
| Your Anthropic API key | Yes | Authentication only |

## What is NOT Sent

| Data | Sent? | Notes |
|------|-------|-------|
| Patient identifiers | Not by Scribeval | But may be present in your input files |
| File paths or system information | No | |
| Prior evaluations | No | A JSON-format retry can include the current judge response and prompt. |
| Your configuration settings | No | Only the model name is used in API calls |

## Optional: FHIR Terminology Server (medication_terminology dimension)

The `medication_terminology` dimension is **opt-in** and introduces a **second external service**: a FHIR R4 terminology server used to validate medication names against the Australian Medicines Terminology (AMT). It is not enabled by default.

### When this service is used

- Only when you explicitly request the `medication_terminology` dimension via `--dimensions medication_terminology`
- No default endpoint is configured
- Set `SCRIBEVAL_FHIR_TERMINOLOGY_URL` to your own Ontoserver, or explicitly to `https://r4.ontoserver.csiro.au/fhir` after reviewing privacy implications

### What is sent to the FHIR server

| Data | Sent? | Purpose |
|------|-------|---------|
| Extracted medication name strings | Yes | AMT lookup (e.g., `"amoxicillin"`) |
| Consultation transcript | **NO** | Never transmitted to FHIR endpoint |
| Full candidate note | **NO** | Never transmitted to FHIR endpoint |
| Patient identifiers | No dedicated identifier field | A model can misclassify identifying text as a name. De-identify inputs before evaluation. |
| Reference note | **NO** | Never transmitted to FHIR endpoint |

The two phases use separate prompts and requests:

1. **Phase 1 (configured judge):** the judge extracts medication mentions from the candidate final note
2. **Phase 2 (FHIR server):** each extracted medication name is validated via `ValueSet/$expand` against AMT

The evaluator checks every extracted name against its length and character rules before performing any lookup. These checks do not establish that a string is a medication or remove personal information. Strength, form and context fields are excluded from the FHIR request.

### Production guidance

- The CSIRO public Ontoserver sandbox is **not appropriate for sensitive clinical data**
- For production use, **run your own Ontoserver** or use a contracted NCTS-licensed terminology service and set `SCRIBEVAL_FHIR_TERMINOLOGY_URL` accordingly
- Some Australian sites cannot send any clinical data outside their network — the entire dimension can be left disabled in those environments
- The terminology server's data handling policy is its operator's responsibility, not Scribeval's

### Extraction support and lookup counts

The judge must return a medication list for extraction. The built-in ensemble merges scoring fields and the interactive human questionnaire collects scores. Neither supplies a medication list in normal operation. Use an extraction-capable judge for this dimension. An incompatible response yields a zero-confidence degraded result, and no lookup is made.

The report records the number of names the evaluator submitted for lookup across its runs. A submitted request can fail before reaching the configured host. The report identifies the FHIR service by origin, excluding credentials, path and query.

### Graceful degradation

Each extracted name is searched separately. A paged search can request up to five pages of five candidates for that same name. Incomplete, malformed or unavailable results leave that name unassessed. Completed lookups for other names retain their results. Under rubric 1.1.0, an unassessed name contributes zero to the score and reduces confidence. If every lookup fails, both score and confidence are zero.

## Anthropic's Data Handling

- API inputs are **not used for model training** by default
- See Anthropic's data retention policy: https://www.anthropic.com/policies
- Anthropic may retain API logs for safety and abuse monitoring purposes
- Contact Anthropic for enterprise data processing agreements if required

## Local Data

Scribeval stores the following locally:

- **Evaluation reports** (JSON and/or Markdown) in the output directory you specify
- **No caching** of clinical data between runs
- **No telemetry** — Scribeval does not phone home or collect usage data

## Your Responsibilities

1. **De-identify clinical data** before running evaluations. Scribeval does not perform de-identification. Remove or replace:
   - Patient names and identifiers
   - Dates of birth
   - Medicare numbers
   - Address and contact details
   - Any other identifying information

2. **Ensure appropriate authority** to process the clinical data through an external API. This may require:
   - Patient consent
   - Organisational data governance approval
   - Ethics committee approval (if used for research)

3. **Comply with the Privacy Act 1988** (Cth) and relevant state/territory health records legislation (e.g., Health Records Act 2001 (Vic), Health Records and Information Privacy Act 2002 (NSW)).

4. **Review Anthropic's data retention policy** to ensure it meets your organisation's requirements.

## Alternative: Local Evaluation

The built-in `HumanJudge` supports local scoring. To keep the complete evaluation local,
use the default dimensions with the standard terminal input and output. Enabling
medication terminology with a configured FHIR endpoint allows external name lookups.

An `EnsembleJudge` passes its prompt to **every** member, including members of nested
ensembles. An Anthropic member therefore receives the prompt even if another member is
a local human judge. Reports identify the built-in judge routes. For custom judges,
check the implementation to establish where it processes inputs.

## Data Flow Diagram

```
┌─────────────────────┐
│   Your Input Files   │
│  (De-identified!)    │
│                      │
│  - transcript.txt    │
│  - final_note.txt    │
│  - reference.txt     │
└──────────┬──────────┘
           │
           ▼
┌─────────────────────┐
│     Scribeval CLI    │
│                      │
│  Loads rubrics       │
│  Builds prompts      │
│  Parses responses    │
└──────────┬──────────┘
           │
           ▼
┌─────────────────────┐     ┌─────────────────────┐
│   Anthropic API      │────▶│   Claude Model       │
│                      │◀────│                      │
│  Receives:           │     │  Returns:            │
│  - Transcript text   │     │  - JSON scores       │
│  - Candidate note    │     │  - Findings          │
│  - Reference text    │     │  - Reasoning         │
│  - Rubric criteria   │     │                      │
└─────────────────────┘     └─────────────────────┘
           │
           ▼
┌─────────────────────┐
│   Local Output       │
│                      │
│  - report.json       │
│  - report.md         │
│  (Your machine only) │
└─────────────────────┘
```

### With `medication_terminology` enabled (opt-in)

```
┌─────────────────────┐
│   Anthropic API      │
│                      │
│  Phase 1: LLM        │
│  extracts medication │
│  names from note     │
└──────────┬──────────┘
           │ medication strings only
           ▼
┌─────────────────────┐
│   FHIR Terminology   │
│   Server (Ontoserver)│
│                      │
│  Receives:           │
│  - "amoxicillin"     │
│  - "paracetamol"     │
│                      │
│  Does NOT receive:   │
│  - Transcript        │
│  - Candidate note    │
│  - Patient context   │
└─────────────────────┘
```

## Questions?

If you have questions about Scribeval's data handling, please open an issue on the repository.
