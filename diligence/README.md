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

## Staff dashboard

`/diligence/` is each person's working view. "Needs you now" lists cases with
something to review, check, sign off or complete, soonest decision first.
"Waiting on the outside party" lists the rest. Cases have an owner; anyone on
staff can take one with "Assign to me".

## Fast track

The goal: a known party who sends everything, and whose submission passes the
AI pre-check, gets a decision within 24 hours.

- **Known party**: when a case starts, the outside party's email is matched
  against completed cases in the same agency. With at least
  `fast_track_min_completed` (default 2) the case is fast-tracked. A manager
  can also set or remove fast track by hand.
- **Decision clock**: starts when every required outside item is in, and runs
  for `fast_track_target_hours` (default 24). Sending an item back stops it;
  the corrected item restarts it.
- **AI pre-check on arrival**: documents and written answers are checked as
  they are submitted. The outside party sees the result immediately and can
  replace a document before a reviewer ever opens it.
- **One-click confirmation**: a reviewer accepts every pre-verified item in a
  single action. A person always makes the decision; staff verifications and
  manager sign-off are never automated.
- **Scorecard**: the dashboard shows the share of fast-track decisions made
  inside the target over the last 90 days.

## Tracking page

The submission link doubles as a tracking page for the outside party:

- **Where things stand**: one headline and the expected decision time. On
  fast track that is the decision deadline. Otherwise it is the template's
  `standard_target_days`, or, when that is blank, the median of the
  template's recent decisions once there are at least three. With neither,
  no date is promised.
- **Steps**: request opened, everything received, each stage by name, and the
  decision, each marked done, current or upcoming with its time.
- **Full history**: every item received, accepted or sent back, and each step
  completed.

Staff names, internal notes and the individual checks staff perform are never
shown; internal work appears only as a stage.

## Notifications

Staff are notified through `keel.notifications`, so each person's channel
preferences apply: item submitted, submission complete, sign-off needed,
decision due soon, decision overdue, case completed. Managers are found
through `DILIGENCE_STAFF_RESOLVER`.

The outside party is emailed when everything has been received (with the
expected decision time on fast track), when an item is sent back, and when the
review is complete.

`python manage.py diligence_tick` pre-checks any submission that arrived
without a check and sends the due-soon and overdue alerts. It is registered
with `keel.scheduling` at every 30 minutes but is **not yet wired into
`.github/workflows/cron.yml`**; until it is, clock alerts will not fire on
their own.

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
- Reminders to the outside party, and expiry follow-up for items with `valid_for_days`.
- A stronger identity for the outside party than a matching email address.
- Harbor's older `ApplicationComplianceItem` checklist still exists alongside this.
