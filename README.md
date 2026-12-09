# Vineyard Brokerage Invoice Pipeline

Automates accounts payable intake for carrier invoices in the production Turvo tenant. Invoices are read from a SharePoint Uploads folder, turned into structured data with the Claude API, compared with the matching Turvo shipment, and attached to that shipment when every check passes. Anything uncertain is held and listed in a manual review report.

The setup and handoff guide in docs/VB-Invoice-Automation-Setup-Guide.docx explains how to host it in Azure step by step. docs/architecture.md describes how the code is organized, and docs/labeling-guide.md explains the accuracy test.

## Setup

1. Create a virtual environment and install the requirements.

   ```
   python -m venv .venv
   .venv/Scripts/python -m pip install -r requirements.txt
   ```

2. Copy .env.example to .env and fill in the values. Never commit .env. The comments in .env.example explain each value, and the setup guide says where to find them.
3. Create the database with `python manage.py migrate`.
4. Check the settings with `python manage.py check_config`.
5. Turn on the secret scan before committing with `git config core.hooksPath .githooks`.

Run the tests with `python manage.py test`. They never touch the network.

## Deployment steps

The pipeline connects to the production Turvo tenant. It is switched on in six steps, and each step only needs credentials placed in .env (or the Azure settings) or one value changed. PIPELINE_PHASE holds the step, as a number (1 to 6) or a name. Each step includes everything before it, and nothing is written to Turvo before step 6. After changing a value, restart the app or wait for the next scheduled run.

| Step | PIPELINE_PHASE | What it does | What you place or flip | Check it with | Move on when |
| --- | --- | --- | --- | --- | --- |
| 1 | 1 or connect | Confirms every connection | Claude key, SharePoint (Graph) values, Turvo URL, credentials and lookup values, `TMS_MODE=production` | `python manage.py check_connections` | All three connections pass |
| 2 | 2 or shipments | Pulls and reads shipments from Turvo | `PIPELINE_PHASE=2` | `python manage.py read_shipments 31xxx-xxxxx ...` (or `--from-file ids.csv`), then compare the CSV in reports/ with the Turvo screen | Carriers, currencies and cost lines read correctly |
| 3 | 3 or fetch | Pulls invoices from the SharePoint Uploads folder | `PIPELINE_PHASE=3` | `python manage.py run_hosted` or Run now on the dashboard | Every file in Uploads is registered |
| 4 | 4 or extract | Reads each invoice with the Claude API | `PIPELINE_PHASE=4` (and `ALLOW_REAL_INVOICES_TO_LLM=true`) | `python manage.py run_hosted`, then `python manage.py show` | The extracted values agree with the invoices |
| 5 | 5 or compare | Compares each invoice with its Turvo shipment and saves the two reports | `PIPELINE_PHASE=5` | The reports in the SharePoint Reports folder | The results agree with what AP would have decided by hand |
| 6 | 6 or attach | Uploads each passing invoice file to its shipment, and logs every mismatch in the manual review report | `PIPELINE_PHASE=6`, later `ATTACH_REQUIRE_APPROVAL=false` and `SHAREPOINT_MOVE_PROCESSED=true` | Each upload in Turvo, or `python manage.py inspect_shipment 31xxx-xxxxx` | Ongoing |

The scheduled run follows the step. In step 3 it stops after fetching, in step 4 after extraction, in step 5 after the comparison, and only in step 6 does it upload.

Step 6 starts supervised. With `ATTACH_REQUIRE_APPROVAL=true` (the default) each passing invoice waits on the dashboard until an administrator approves it, and the next run uploads it. If the shipment or the comparison changes after approval, it needs approving again. Keep TMS_MAX_WRITES_PER_DAY low at first and check each upload in Turvo. When the uploads look right, set `ATTACH_REQUIRE_APPROVAL=false` so passing invoices upload on the schedule, and `SHAREPOINT_MOVE_PROCESSED=true` so finished files move to Processed.

The upload sends the invoice file itself to the shipment, with the invoice number, amount and dates attached to it. Turvo has no undo through this pipeline, so a wrong upload has to be removed by hand in Turvo.

## Commands

All commands run as `python manage.py COMMAND`.

| Command | Purpose |
| --- | --- |
| `migrate` | Creates or updates the database tables |
| `check_config` | Checks settings and safety switches |
| `check_connections`, `check_tms` | Tests the Claude, SharePoint and Turvo connections, or Turvo alone |
| `read_shipments`, `inspect_shipment` | Reads shipments from Turvo and shows what was read (step 2) |
| `fetch_sharepoint` | Registers invoices from the Uploads folder (`--dry-run`, `--check`) |
| `extract`, `match`, `process` | Runs one stage by hand. Only `process` writes to Turvo, and only in step 6 |
| `run_hosted`, `run_scheduled` | The full run, and the once a minute check that starts it when due |
| `show` | Shows extracted values (`--file NAME`, `--raw`) |
| `pause_writes` | Pauses or resumes every Turvo write (`--on`, `--off --reason "..."`) |
| `efficiency_report` | Prints how many invoices passed, were held and were uploaded, and the Claude cost |
| `load_ground_truth`, `evaluate` | Loads the answer key and measures accuracy |
| `test` | Runs the automated tests, which never use the network |

Run limits are set with LLM_MAX_DOCS_PER_RUN, PIPELINE_MAX_DOCS_PER_RUN, TMS_MAX_WRITES_PER_RUN, TMS_MAX_WRITES_PER_DAY and TURVO_MAX_REQUESTS_PER_RUN. Set DATABASE_URL to use PostgreSQL, otherwise a local SQLite file is used.

## Checking accuracy and results

- `python manage.py efficiency_report --days 7` prints how many invoices passed, were held (and why), were uploaded and confirmed, the time from arrival to upload and the Claude cost. Each hosted run also saves today's figures to the Reports folder, and the dashboard shows them.
- Before moving from step 5 to step 6, measure accuracy against a hand-labeled answer key. Follow docs/labeling-guide.md, then run `python manage.py load_ground_truth` and `python manage.py evaluate`. The figure that matters most is zero false passes, meaning no invoice AP would have held was passed.

## Safety controls

- Kill switch. An administrator can pause every write from the dashboard or with `python manage.py pause_writes --on --reason "..."`. Resuming needs a reason (`pause_writes --off --reason "..."`). If the setting cannot be read, writes are treated as paused.
- Caps. TMS_MAX_WRITES_PER_RUN and TMS_MAX_WRITES_PER_DAY limit writes, TURVO_MAX_REQUESTS_PER_RUN limits requests for a whole run, and LLM_MAX_DOCS_PER_RUN and LLM_RUN_COST_CAP_USD limit Claude use.
- One write type. The only Turvo write is uploading the invoice document with its invoice number, amount and dates (POST /documents). Every other write, and every delete, is refused before it is sent.
- No duplicates. Each write has a key built from the file, shipment and invoice number, and the shipment is checked for an earlier upload of the same invoice before sending.
- Re-check before writing. Each invoice is compared again against a fresh read of the shipment just before it is written, and it is not sent if the result changed.
- Read back. After each upload the document is read back from Turvo and its invoice number and amount must match. Files move to Processed only after a confirmed read back.
- Held invoices are compared again on later runs for HELD_RECHECK_DAYS, because shipment costs are often entered after the invoice arrives.

## Production settings

- `TMS_MODE=production` and `TURVO_BASE_URL` (confirm the URL with Turvo). Requests go only to that host, and it must be a Turvo production host.
- `TURVO_API_KEY`, `TURVO_CLIENT_ID`, `TURVO_CLIENT_SECRET`, and the four tenant lookup values `TURVO_DOC_TYPE_KEY`, `TURVO_DOC_TYPE_NAME`, `TURVO_INVOICE_STATUS_KEY` and `TURVO_INVOICE_STATUS_NAME`. The client refuses to start if any is missing.
- In Azure, store these only in the secret settings, and set DATABASE_URL to the production PostgreSQL database.
- `TMS_MODE=sandbox` with `TURVO_SANDBOX_HOST` still works for testing against the Turvo sandbox, and `TMS_MODE=mock` runs offline on the simulated TMS.

## Hosted run and dashboard

`python manage.py run_hosted` fetches from SharePoint, extracts, matches, re-checks held invoices, stops after the stage PIPELINE_PHASE allows, uploads only in step 6, moves finished files to Processed and saves the two reports. Only one run can be active at a time. In Azure, `python manage.py run_scheduled` starts every minute and runs run_hosted when Run now was pressed or the schedule is due.

The dashboard shows the deployment step, writes today, the kill switch, approvals, recent runs, connection checks and the schedule (off, every few hours, once a day or twice a day, in Eastern time). To try it locally, set DASHBOARD_DEV_USER and DASHBOARD_ADMINS to your address and run `python manage.py runserver`. In Azure it runs under gunicorn behind Azure sign in.
