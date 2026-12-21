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
- **Automated checks**: submissions are read, verified against registries and
  screened for tampering as they arrive. See "Automated checks" below.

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
- **Scorecard**: the dashboard shows the share of priority decisions made
  inside the goal over the last 90 days.

## Automated checks

Every document and written answer is checked as it arrives
(`diligence/checks.py`), and the outcome decides who handles it.

1. **Read.** PDFs, including scans, and photos (PNG, JPEG, GIF, WebP) go to
   the model as they are. Word, Excel and text files are read as text. Other
   types (TIFF, legacy .doc/.xls) cannot be read and go to a person.
2. **Verify.** A requirement can name a registry (`diligence/registry.py`).
   The fields read from the submission are confirmed against it.
   - `ct_business_active`: the Secretary of the State business registry on
     data.ct.gov. Public, refreshed nightly.
   - `ct_dmv_license_active`: a placeholder. There is no public DMV lookup,
     so it always reports "unavailable" and a person verifies the license.
   - Add others with `DILIGENCE_VERIFIERS`.
3. **Look for tampering.** File forensics that involve no model: PDFs
   produced by image-editing software, AI-generator metadata, and an
   identical file submitted for a different outside party in the same agency.
   The model also reports concrete signs of alteration it can point to.

**Who reviews** is the template's `review_mode`:

- `exceptions` (default): an item with no issue is accepted automatically and
  recorded as such. Anything else goes to a person with the reasons listed,
  and the case owner is notified.
- `all`: a person confirms every item, in one click for the clean ones.

An item is never accepted automatically when it is marked "always reviewed by
a person", when it has no review guidance to check against, when a registry
is unavailable, or when the model does not answer. Staff verifications and
manager sign-offs are always done by people.

**Limits worth knowing.** "No issues found" is not proof a document is
genuine: a careful forgery with clean metadata can pass a visual read. The
dependable defences are the registry checks, which confirm facts at the
source, and the items kept with a person. Signs of alteration are shown to
staff only, never to the outside party. A document can also contain text
aimed at the model; the prompt treats submissions as untrusted, but that is
a reason to keep high-risk items with a person.

Uploads are sent to the Anthropic API to be read.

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

## External records

A case can carry the record number it has in another system of record, such
as a grants management system: `external_system` ("EUNA") and `external_ref`.
Set `DILIGENCE_EXTERNAL_SYSTEM` to prefill the system name on new cases.
Staff see it on the case, the lists and the dashboard, and can search by it.
The outside party never sees it.

These are plain text fields: nothing is connected yet.
`services.cases_for_external(ref, system)` is the lookup a future integration
would use to find a case from the other side.

## Not yet built

- Rate limiting on the submission link.
- Reminders to the outside party, and expiry follow-up for items with `valid_for_days`.
- A stronger identity for the outside party than a matching email address.
- Harbor's older `ApplicationComplianceItem` checklist still exists alongside this.
