"""Create the starter diligence templates. Safe to run repeatedly.

A template that already exists (matched by slug) is left exactly as it is, so
edits made in the app are never overwritten.
"""
from django.core.management.base import BaseCommand
from django.db import transaction

from diligence.models import DiligenceTemplate, RequirementDefinition, TemplateStage

DOC, ATTEST, INFO, CHECK = 'document', 'attestation', 'information', 'staff_check'
EXT, INT = 'external', 'internal'

# (label, kind, responsible, required, instructions, file types, valid days, review guidance[, extras])
GRANT_LDF = {
    'slug': 'grant-ldf-pre-award-diligence',
    'name': 'Grant and LDF pre-award diligence',
    'description': (
        'Pre-award diligence for directly managed grants and legislatively directed '
        'funds. Covers recipient documents, staff verification and approval before '
        'any money moves.'
    ),
    'stages': [
        ('Recipient documents', 'Collected from the recipient through the submission link.', False, [
            ('Connecticut business registration', INFO, EXT, True,
             'Enter your business name exactly as registered with the Secretary of the State, '
             'and your business ID (ALEI) if you have it.', '', None,
             'The business is registered and active with the Connecticut Secretary of the State.',
             {'registry_check': 'ct_business_active'}),
            ('IRS Form W-9', DOC, EXT, True,
             'Upload a signed W-9 dated within the last 12 months.', 'pdf', None,
             'Legal name and taxpayer ID match the application; form is signed and dated.'),
            ('SAM.gov registration', DOC, EXT, True,
             'Upload a copy of your active SAM.gov entity registration.', 'pdf', 365,
             'Registration is active, not expired, and in the applicant\'s legal name.'),
            ('Tax-exempt determination letter', DOC, EXT, False,
             'Nonprofits only: upload your IRS determination letter.', 'pdf', None,
             'Letter is issued to this organization and has not been revoked.'),
            ('Certificate of insurance', DOC, EXT, True,
             'Upload a current certificate of insurance.', 'pdf', 365,
             'Policy is in force and coverage meets the program minimums.'),
            ('Most recent audit or financial statements', DOC, EXT, True,
             'Upload your most recent audit. If you are not audited, upload your latest financial statements.',
             'pdf,xlsx', None,
             'No unresolved material findings; fiscal year is the most recent available.'),
            ('Project budget', DOC, EXT, True,
             'Upload the project budget for the funds requested.', 'pdf,xlsx', None,
             'Totals reconcile to the requested amount; costs are allowable for the program.'),
            ('Matching funds commitment', DOC, EXT, False,
             'If the program requires a match, upload the commitment letter.', 'pdf', None,
             'Amount and source of match are stated and signed by an authorized person.'),
            ('Wiring instructions on bank letterhead', DOC, EXT, True,
             'Upload payment instructions on your bank\'s letterhead or a voided check.', 'pdf', None,
             'Account holder name matches the recipient\'s legal name.',
             {'always_human_review': True}),
            ('Conflict of interest disclosure', ATTEST, EXT, True,
             'I attest that no officer, director or employee of this organization has an '
             'undisclosed conflict of interest related to this funding.', '', None, ''),
        ]),
        ('Staff verification', 'Checks performed by agency staff.', False, [
            ('Eligibility confirmed', CHECK, INT, True, '', '', None,
             'Recipient meets the program\'s eligibility rules.'),
            ('Debarment and suspension check', CHECK, INT, True, '', '', None,
             'Recipient and principals are not debarred or suspended.'),
            ('Audit clearance', CHECK, INT, True, '', '', None,
             'Audit reviewed; any findings are resolved or have a corrective plan.'),
            ('Budget review complete', CHECK, INT, True, '', '', None,
             'Budget reviewed line by line against program rules.'),
            ('Narrative review complete', CHECK, INT, True, '', '', None,
             'Scope and outcomes are consistent with the program\'s purpose.'),
            ('Wiring instructions verified by call-back', CHECK, INT, True, '', '', None,
             'Called the recipient at a number already on file (not one from the submitted '
             'document) and confirmed the account details.'),
        ]),
        ('Approval', 'Manager review of the completed file.', True, [
            ('File complete and ready to fund', CHECK, INT, True, '', '', None,
             'All items above are accepted or waived with a documented reason.'),
        ]),
    ],
}

TEMPLATES = [GRANT_LDF]


class Command(BaseCommand):
    help = 'Create the starter diligence templates if they do not exist.'

    @transaction.atomic
    def handle(self, *args, **options):
        for spec in TEMPLATES:
            if DiligenceTemplate.objects.filter(slug=spec['slug']).exists():
                self.stdout.write(f"Exists, left unchanged: {spec['name']}")
                continue
            template = DiligenceTemplate.objects.create(
                slug=spec['slug'], name=spec['name'], description=spec['description'],
                agency_ref='', is_active=True,
            )
            for s_idx, (name, description, signoff, items) in enumerate(spec['stages'], start=1):
                stage = TemplateStage.objects.create(
                    template=template, order=s_idx * 10, name=name,
                    description=description, requires_signoff=signoff,
                )
                for r_idx, item in enumerate(items, start=1):
                    label, kind, who, required, instructions, types, valid_days, guidance = item[:8]
                    extras = item[8] if len(item) > 8 else {}
                    RequirementDefinition.objects.create(
                        **extras,
                        template=template, stage=stage, order=r_idx * 10, label=label,
                        kind=kind, responsible=who, is_required=required,
                        instructions=instructions, accepted_file_types=types,
                        valid_for_days=valid_days, review_guidance=guidance,
                    )
            self.stdout.write(self.style.SUCCESS(f"Created: {spec['name']}"))
