Data Folder

Everything in this folder is ignored by git except this file and data/synthetic. Never commit real invoices or client data.

data/synthetic/shipments holds fake shipment records that the automated tests use.
The local SQLite database is stored here by default when DATABASE_URL is not set.
