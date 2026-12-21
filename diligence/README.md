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

## Priority for known parties

An informal, internal practice rather than a published program. The aim: a
party staff know, who sends everything and whose submission passes the AI
pre-check, gets a decision within about a day and is pleasantly surprised.

- **Nothing is promised.** The outside party is never told a case is a
  priority and never shown the goal. They see the same standard expectation
  as everyone else, and a priority case simply finishes early.
- **Staff discretion.** Any staff member can mark or unmark a case as a
  priority. As a starting point, a new case for a party with at least
  `fast_track_min_completed` completed cases (default 2, 0 to disable) begins
  as one. A returning party gets a short "welcome back" on their page.
- **Internal goal.** For a priority case a clock starts when every required
  outside item is in and runs for `fast_track_target_hours` (default 24).
  Sending an item back stops it; the corrected item restarts it. Staff see
  the goal on the dashboard and get a nudge when it is close or has passed.
- **AI pre-check on arrival**: documents and written answers are checked as
  they are submitted, for every case. The outside party sees the result
  immediately and can replace a document before a reviewer opens it.
- **One-click confirmation**: a reviewer accepts every pre-verified item in a
  single action. A person always makes the decision; staff verifications and
  manager sign-off are never automated.
- **Scorecard**: the dashboard shows the share of priority decisions made
  inside the goal over the last 90 days.

## Tracking page

The submission link doubles as a tracking page for the outside party:

- **Where things stand**: one headline and the expected decision time: the
  template's `standard_target_days`, or, when that is blank, the median of
  the template's recent decisions once there are at least three. With
  neither, no date is promised. Priority never changes what is shown.
- **Steps**: request opened, everything received, each stage by name, and the
  decision, each marked done, current or upcoming with its time.
- **Full history**: every item received, accepted or sent back, and each step
  completed.

Staff names, internal notes and the individual checks staff perform are never
shown; internal work appears only as a stage.

## Notifications

Staff are notified through `keel.notifications`, so each person's channel
preferences apply: item submitted, submission complete, sign-off needed,
priority goal approaching, priority goal passed, case completed. Managers are found
through `DILIGENCE_STAFF_RESOLVER`.

The outside party is emailed when everything has been received (with the
standard expectation), when an item is sent back, and when the
review is complete.

`python manage.py diligence_tick` pre-checks any submission that arrived
without a check and sends the priority-goal nudges. It is registered
with `keel.scheduling` at every 30 minutes but is **not yet wired into
`.github/workflows/cron.yml`**; until it is, those nudges will not fire on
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
