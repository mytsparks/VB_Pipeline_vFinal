"""The deployment step, set with PIPELINE_PHASE (by name or by number). Each step allows everything before it.

1 connect    Connection checks only. No pipeline work and no invoices are read.
2 shipments  Shipments can be read from Turvo (read_shipments, inspect_shipment).
3 fetch      Invoices are downloaded from the SharePoint Uploads folder and registered.
4 extract    Registered invoices are read by the Claude API.
5 compare    Extracted invoices are compared with their Turvo shipments and both reports are saved.
6 attach     Invoices that pass are uploaded to their shipment in Turvo, and mismatches go to the review report.

Nothing is written to Turvo before step 6. The commands, run_hosted and the guarded Turvo session all check the
step. In step 6, ATTACH_REQUIRE_APPROVAL (default true) means an administrator approves each invoice before it is
sent. The default step is connect, so a new installation does nothing until someone moves it on.
"""
from django.core.management.base import CommandError

from config.env import PHASES

DESCRIPTIONS = {
    "connect": "Step 1, connection checks only",
    "shipments": "Step 2, reading shipments from Turvo",
    "fetch": "Step 3, pulling invoices from SharePoint",
    "extract": "Step 4, extracting invoices with Claude",
    "compare": "Step 5, comparing invoices with shipments, no Turvo writes",
    "attach": "Step 6, uploading invoices to Turvo and logging mismatches",
}


class PhaseError(CommandError):
    pass


def current(config) -> str:
    return config.pipeline_phase


def is_valid(config) -> bool:
    return config.pipeline_phase in PHASES


def number(name: str) -> int:
    return PHASES.index(name) + 1


def at_least(config, phase: str) -> bool:
    """True when the configured step is the given one or later. An unknown value allows nothing."""
    if not is_valid(config):
        return False
    return PHASES.index(config.pipeline_phase) >= PHASES.index(phase)


def writes_allowed(config) -> bool:
    return at_least(config, "attach")


def needs_approval(config) -> bool:
    return writes_allowed(config) and config.attach_require_approval


def require(config, phase: str, what: str) -> None:
    """Stop a command that the current step does not allow."""
    if not is_valid(config):
        raise PhaseError(f"PIPELINE_PHASE={config.pipeline_phase} is not valid. Use 1 to 6 or one of {', '.join(PHASES)}.")
    if not at_least(config, phase):
        raise PhaseError(
            f"{what} needs PIPELINE_PHASE={number(phase)} ({phase}) or later. The current setting is "
            f"{describe(config)}."
        )


def describe(config) -> str:
    if not is_valid(config):
        return f"{config.pipeline_phase} (not valid)"
    text = f"{config.pipeline_phase} ({DESCRIPTIONS[config.pipeline_phase].lower()}"
    if config.pipeline_phase == "attach":
        text += ", each invoice approved by a person" if config.attach_require_approval else ", automatic"
    return text + ")"
