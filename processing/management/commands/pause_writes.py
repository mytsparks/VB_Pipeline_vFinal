from django.core.management.base import BaseCommand, CommandError

from processing.management.commands.process import operator
from processing.services import set_paused, writes_paused


class Command(BaseCommand):
    help = "The kill switch. --on stops every TMS write straight away, --off allows writes again. No option shows the state."

    def add_arguments(self, parser):
        group = parser.add_mutually_exclusive_group()
        group.add_argument("--on", action="store_true", help="Pause all TMS writes.")
        group.add_argument("--off", action="store_true", help="Allow TMS writes again (the pipeline phase still applies).")
        parser.add_argument("--reason", default="", help="Why, shown on the dashboard and in the run log.")

    def handle(self, *args, **options):
        if options["on"]:
            set_paused(True, operator(), options["reason"])
        elif options["off"]:
            if not options["reason"]:
                raise CommandError("Give a --reason when allowing writes again.")
            set_paused(False, operator(), options["reason"])
        paused, why = writes_paused()
        self.stdout.write(self.style.WARNING(why) if paused else self.style.SUCCESS("Writes are allowed (the pipeline phase still applies)."))
