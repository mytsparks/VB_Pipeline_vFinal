from config import phase
from tms.simulated import SimulatedTms

TMS_MODES = ("mock", "sandbox", "production")


def _ledger(shipment_id: str) -> list[dict]:
    """Successful simulated writes recorded by earlier processing runs."""
    from processing.models import TmsWrite

    return list(
        TmsWrite.objects.filter(shipment_id=shipment_id, mode="mock", status=TmsWrite.Status.SUCCESS, sent=True)
        .order_by("id")
        .values("operation", "reference", "request_summary")
    )


def get_tms_client(config):
    """Return the client for the configured TMS_MODE. Writes are switched on only in step 6 (attach)."""
    allow_writes = phase.writes_allowed(config)
    if config.tms_mode == "mock":
        return SimulatedTms(list(config.tms_fixture_dirs), ledger=_ledger, allow_writes=allow_writes)
    if config.tms_mode in ("sandbox", "production"):
        from tms.turvo import TurvoClient

        return TurvoClient(config.turvo, allow_writes=allow_writes)
    raise ValueError(f"TMS_MODE={config.tms_mode} is not valid. Use one of {', '.join(TMS_MODES)}.")
