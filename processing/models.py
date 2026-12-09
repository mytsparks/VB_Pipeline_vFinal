from django.db import models

from extraction.models import Invoice
from intake.models import ProcessingRun


class TmsWrite(models.Model):
    """Every write attempt to a TMS, successful or not. Secrets and file contents are never stored."""

    class Operation(models.TextChoices):
        ATTACH_DOCUMENT = "attach_document", "Attach invoice document with its invoice details"

    class Status(models.TextChoices):
        SUCCESS = "success", "Success"
        FAILED = "failed", "Failed"

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="tms_writes")
    processing_run = models.ForeignKey(ProcessingRun, null=True, blank=True, on_delete=models.SET_NULL)
    operation = models.CharField(max_length=30, choices=Operation.choices)
    idempotency_key = models.CharField(max_length=100)
    mode = models.CharField(max_length=20, help_text="mock for the simulated TMS, sandbox or production for Turvo.")
    shipment_id = models.CharField(max_length=20)
    status = models.CharField(max_length=10, choices=Status.choices)
    http_status = models.IntegerField(null=True, blank=True)
    reference = models.CharField(max_length=100, blank=True, help_text="Document or invoice ID returned by the TMS.")
    request_summary = models.JSONField(default=dict, blank=True)
    response = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True)
    readback_ok = models.BooleanField(null=True, blank=True, help_text="Whether a read after the write showed the change.")
    sent = models.BooleanField(default=True, help_text="False when the document was already in the TMS, so nothing was uploaded.")
    approved_by = models.CharField(max_length=200, blank=True, help_text="Who approved the write, in the supervised phase.")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(
                fields=["idempotency_key", "mode"],
                condition=models.Q(status="success"),
                name="one_successful_write_per_key",
            )
        ]


class WriteControl(models.Model):
    """The kill switch. One row. While paused is true no write is sent to any TMS. Checked before every write."""

    paused = models.BooleanField(default=False)
    reason = models.CharField(max_length=300, blank=True)
    changed_by = models.CharField(max_length=200, blank=True)
    changed_at = models.DateTimeField(null=True, blank=True)

    @classmethod
    def load(cls) -> "WriteControl":
        control, _ = cls.objects.get_or_create(pk=1)
        return control
