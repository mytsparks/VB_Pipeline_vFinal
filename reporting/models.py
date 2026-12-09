"""Ground truth labels, kept apart from operational data so evaluation never leaks into the pipeline.

A person reads each invoice and records what is printed on it, plus (optionally) what AP decided. The rows are
loaded from data/ground_truth/invoices.csv and lines.csv by load_ground_truth, and compared with the pipeline by
evaluate. The pipeline itself never reads these tables.
"""
from django.db import models


class GroundTruthInvoice(models.Model):
    class Outcome(models.TextChoices):
        UNKNOWN = "", "Not labeled"
        PASS = "pass", "Should pass"
        HOLD = "hold", "Should be held"

    file_name = models.CharField(max_length=255)
    invoice_in_file = models.IntegerField(default=1, help_text="1 for the first invoice in the file, 2 for the second, and so on.")
    shipment_id = models.CharField(max_length=20, blank=True)
    carrier_name = models.CharField(max_length=200, blank=True)
    invoice_number = models.CharField(max_length=100, blank=True)
    invoice_date = models.DateField(null=True, blank=True)
    currency = models.CharField(max_length=3, blank=True)
    total_amount = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True)
    expected_outcome = models.CharField(max_length=10, choices=Outcome.choices, blank=True)
    expected_reasons = models.JSONField(default=list, blank=True, help_text="Flag codes AP would hold it for.")
    labeled_by = models.CharField(max_length=200, blank=True)
    notes = models.TextField(blank=True)
    loaded_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["file_name", "invoice_in_file"], name="one_label_per_invoice")]
        ordering = ["file_name", "invoice_in_file"]

    def __str__(self):
        return f"{self.file_name} #{self.invoice_in_file}"


class GroundTruthLine(models.Model):
    invoice = models.ForeignKey(GroundTruthInvoice, on_delete=models.CASCADE, related_name="lines")
    position = models.IntegerField(default=1)
    charge_type = models.CharField(max_length=200, blank=True)
    amount = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True)

    class Meta:
        ordering = ["invoice", "position"]
