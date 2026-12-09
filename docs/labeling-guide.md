Labeling Guide

The labels are an answer key. A person reads each invoice and records what is printed on it, so the pipeline's reading can be checked. Where AP's decision on the invoice is known, it is recorded too, so the pass or hold decision can be checked against Turvo as well.

Choosing invoices

- Aim for at least 15 invoices that AP has already processed, with their shipments in production Turvo. Check the shipment IDs first with python manage.py read_shipments.
- Mix carriers and layouts, and include a poor scan, a multi-page invoice, a CAD invoice if there is one, and several invoices AP held or disputed. A set of clean invoices only cannot show whether the pipeline holds what it should.
- The files must go through the pipeline (SharePoint Uploads, or data/inbox locally) so Claude reads the same documents.

Getting the files

Run python manage.py load_ground_truth --template once the invoices have been registered. It creates data/ground_truth/invoices.csv with one row per registered file, and an empty data/ground_truth/lines.csv. Blank copies of both are also in reporting/label_templates. The data folder is never committed, so the labels stay local.

invoices.csv, one row per invoice

- file_name. The file name exactly as registered. Filled in by the template.
- invoice_in_file. 1 for a normal file. A statement holding several invoices gets one row per invoice, numbered 1, 2, 3 in the order they appear.
- shipment_id. As printed, in the form 31xxx-xxxxx. Leave it blank if no shipment ID is printed.
- carrier_name. The carrier name as printed. Suffixes such as Inc or LLC do not matter.
- invoice_number. As printed.
- invoice_date. YYYY-MM-DD or MM/DD/YYYY.
- currency. USD or CAD. Leave it blank if the invoice does not show one.
- total_amount. The invoice total, for example 1587.50. Dollar signs and commas are fine.
- expected_outcome. pass if AP accepted the invoice as billed, hold if AP held, disputed or corrected it. Leave it blank if unknown.
- expected_reasons. For held invoices only, the reasons separated by semicolons. Use any of these codes or names. duplicate_invoice (Duplicate invoice), no_matching_shipment (No matching shipment found), low_confidence (Low extraction confidence), amount_over_tolerance (Amount over tolerance), unknown_accessorial (Unknown or unbilled accessorial), currency_mismatch (Currency mismatch), carrier_mismatch (Carrier mismatch), missing_required_field (Missing required field), math_mismatch (Math does not reconcile).
- labeled_by and notes. Who labeled it, and anything worth knowing.

lines.csv, one row per charge line (optional but useful)

- file_name and invoice_in_file. The same values as the invoice row.
- line. 1, 2, 3 in the order printed.
- charge_type. The charge name as printed, for example Linehaul, Fuel surcharge, Detention.
- amount. The line amount.

Rules

- Record what is printed on the document, not what Turvo shows. Leave a cell blank when the value is not printed, so the check can catch values Claude makes up.
- AP has already entered these invoices in Turvo by hand, so the pipeline may hold some as duplicates or as already invoiced. If so, record that as the expected reason.

Loading and evaluating

1. python manage.py load_ground_truth --check reads both files and lists every problem with its row number. Nothing is loaded.
2. python manage.py load_ground_truth loads them, replacing any labels loaded before. The CSV files are the master copy.
3. Run the pipeline to step 5 so the invoices are extracted and compared.
4. python manage.py evaluate prints field accuracy, charge line accuracy and decision agreement, lists any false pass, and saves reports/evaluation-*.csv with one row per labeled invoice.
