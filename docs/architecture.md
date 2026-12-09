Architecture

This describes how the application is organized. It is built on Python and Django, with PostgreSQL in Azure and SQLite for local use.

Pipeline

1. Intake registers files from the local inbox folder or the SharePoint Uploads folder, records a content hash and skips exact duplicates.
2. Extraction sends each document to the Claude API with a versioned prompt and a typed output schema, and stores raw output and normalized values separately.
3. Matching finds the shipment using the printed shipment ID and loads the shipment record through the TMS client.
4. Validation applies versioned tolerance rules, raises the ten flags and sets an outcome of ready or needs review.
5. Reporting writes the daily processing summary and a review list as CSV files.

6. Processing sends invoices marked ready to the configured TMS (simulated, Turvo sandbox or Turvo production). It compares the invoice again against a fresh read of the shipment, attaches the invoice document with POST /documents carrying the invoice number, amount and dates, then reads the document back to confirm Turvo kept them. Every write is recorded.
7. The hosted run (run_hosted) does all of the above with one TMS client, moves fully attached files to Processed and saves two CSV reports to SharePoint. Held invoices are compared again on later runs for HELD_RECHECK_DAYS.

PIPELINE_PHASE holds the deployment step (1 connect, 2 shipments, 3 fetch, 4 extract, 5 compare, 6 attach), and run_hosted stops after the stage the step allows. In step 6 with ATTACH_REQUIRE_APPROVAL=true an administrator approves each invoice on the dashboard, and the approval is tied to a fingerprint of the comparison, so any change needs a new approval. A kill switch (WriteControl) pauses every write, and a daily write cap applies.

Django Layout

One Django project with a few small apps. Management commands are the command line interface.

- intake covers file registration and document records.
- extraction covers the extraction adapter, the Claude implementation, the prompt library loader and result storage.
- matching covers shipment resolution, tolerance rules, flags and outcomes.
- reporting covers the efficiency figures (efficiency_report, the daily summary CSV and the dashboard card), the hand-labeled answer key (load_ground_truth) and evaluate.
- tms is a plain Python package with the client interface, the simulated implementation and the guarded Turvo implementation (sandbox or production), plus an in-memory fake Turvo for tests.
- processing covers the write path, the write ledger (TmsWrite) and the kill switch (WriteControl).
- sharepoint and pipeline cover the Microsoft Graph client, the hosted run, its run lock and schedule.
- dashboard is the status page with Run now, the schedule, the kill switch and the approval list.
- config holds the settings module, secret handling and guardrail checks.

Prompts live in a versioned prompts folder at the repository root.

Data Model Outline

- Document for the stored file, content hash, source and status.
- ExtractionRun for the model, prompt version, raw output, token usage and estimated cost.
- Invoice and InvoiceLine for normalized extracted values and confidence.
- ShipmentRecord for shipment data loaded from the TMS client.
- MatchResult and Flag for the decision, the rule that fired and the compared values.
- Carrier and CarrierAlias for canonical names and known spellings.
- ToleranceRule for versioned rules with per-carrier overrides.
- ProcessingRun for each batch, TmsWrite for each write with its idempotency key and read back result, and WriteControl for the kill switch.
- PipelineRun, RunRequest and ScheduleSetting for hosted runs.
- GroundTruthLabel tables kept separate from operational data.

Design Notes

- Every pipeline stage records a status so it can be rerun safely.
- Extraction results are cached by content hash, prompt version and model.
- The TMS client is an interface, so the simulated and sandbox implementations are interchangeable.
- Every TMS write is recorded with an idempotency key built from the file hash, shipment and invoice number, so extracting a file again or rerunning never writes it twice. The uploaded document also carries a marker in its description, and the shipment is checked for that marker before each upload.
- Secrets stay in environment settings, are masked in logs, and real client invoices are sent to the Claude API only when ALLOW_REAL_INVOICES_TO_LLM is true.
