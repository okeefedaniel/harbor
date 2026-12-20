# Diligence

A configurable diligence and document-collection engine.

- **Templates** define a flow: ordered stages, and the documents, attestations,
  written answers and staff verifications required at each stage. They are
  data, edited in the app at `/diligence/templates/`.
- **Cases** apply a template to one subject. Starting a case copies the
  template's stages and items into it, so template edits never rewrite a case
  already under way, and one case can be given extra items of its own.
- **Submission link**: each case has a private link where an outside party
  submits without an account. Managers can reissue it; it expires after 30 days.
- **Review**: staff accept or reject each submission (a rejection needs a
  note), managers can waive, and stages can require a manager sign-off. A case
  cannot be completed until every required item is accepted or waived and
  every required sign-off is given.
- **AI pre-check** (optional): when an Anthropic key is configured, a reviewer
  can ask whether a submission appears to meet the requirement. The result is
  advisory and never changes an item's status.

## Setup

    python manage.py migrate
    python manage.py seed_diligence_templates   # starter grant / LDF template

The seed command skips any template that already exists, so it never
overwrites edits.

## Boundaries

The app imports only Django and Keel. Nothing in it references grants,
applications or awards:

- the subject of a case is a generic relation;
- tenancy is a string key (`agency_ref`);
- roles come from `user.role` and are configurable with
  `DILIGENCE_STAFF_ROLES` and `DILIGENCE_MANAGER_ROLES`.

A host product connects it with two settings and one template tag:

    DILIGENCE_SUBJECT_MODELS = ['applications.application', 'awards.award']
    DILIGENCE_SUBJECT_ACCESS = 'harbor.diligence_hooks.can_access_subject'

    {% load diligence_tags %}{% diligence_panel application %}

To offer it on its own, install this app in a separate Keel-based project
with its own `base.html`; no Harbor app is required. That project needs its
own product code registered in Keel.

## Not yet built

- Rate limiting on the submission link.
- Notifying staff when something is submitted.
- Reminders and expiry follow-up for items with `valid_for_days`.
- Harbor's older `ApplicationComplianceItem` checklist still exists alongside this.
