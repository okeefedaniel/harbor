"""Keep priority cases moving: pre-check new submissions and watch the clock.

Safe to run as often as you like. Each alert is sent once per case.
"""
from django.core.management.base import BaseCommand
from keel.scheduling import scheduled_job

from diligence import services


@scheduled_job(
    slug='diligence-tick',
    name='Diligence — AI pre-checks and decision-clock alerts',
    cron='*/30 * * * *',
    owner='harbor',
    notes=(
        'Runs the AI pre-check on submissions that arrived without one and sends '
        'goal-approaching / goal-passed nudges for priority cases. Idempotent via '
        'CaseRequirement.ai_review and DiligenceCase.sla_alert_level.'
    ),
)
class Command(BaseCommand):
    help = 'Run pending diligence AI pre-checks and decision-clock alerts.'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=25,
                            help='Maximum submissions to pre-check in one run.')

    def handle(self, *args, **options):
        checked = services.process_ai_queue(limit=options['limit'])
        alerts = services.run_sla_alerts()
        self.stdout.write(
            f"Pre-checked {checked} submission(s); "
            f"{alerts['due_soon']} goal-approaching and {alerts['overdue']} goal-passed nudge(s)."
        )
