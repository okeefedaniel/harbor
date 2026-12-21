"""Checks against authoritative records.

A verifier takes the fields read from a submission and confirms them against a
source of truth. Each returns one of three outcomes:

* ``verified``     the record exists and is in good standing
* ``issue``        the record is missing, inactive or does not match
* ``unavailable``  the source could not be consulted

Anything other than ``verified`` sends the item to a person.

Host products add their own with ``DILIGENCE_VERIFIERS``, a list of dotted
paths to ``Verifier`` subclasses.
"""
import json
import logging
import re
import urllib.parse
import urllib.request

from django.conf import settings
from django.utils.module_loading import import_string
from django.utils.translation import gettext_lazy as _

logger = logging.getLogger(__name__)

VERIFIED, ISSUE, UNAVAILABLE = 'verified', 'issue', 'unavailable'


def result(status, summary, applicant_message='', record=None):
    return {
        'status': status,
        'summary': str(summary),
        # Safe to show the outside party. Leave blank to show them nothing.
        'applicant_message': str(applicant_message),
        'record': record or {},
    }


class Verifier:
    key = ''
    label = ''
    # Fields the reader should pull out of the submission: name -> description.
    fields = {}

    def verify(self, extracted, case):
        raise NotImplementedError


def _normalize_name(name):
    """Compare business names without punctuation, case or entity suffix noise."""
    name = re.sub(r'[^a-z0-9 ]', ' ', (name or '').lower())
    name = re.sub(r'\b(inc|incorporated|llc|l l c|corp|corporation|co|company|ltd|limited|lp|llp)\b', ' ', name)
    return ' '.join(name.split())


class CTBusinessActive(Verifier):
    """Connecticut Secretary of the State business registry, via data.ct.gov.

    The Business Master dataset is public and refreshed nightly, so a
    registration made or lapsed today may not be reflected yet.
    """

    key = 'ct_business_active'
    label = _('CT Secretary of the State: business is active')
    fields = {
        'business_name': 'Exact legal name of the business or organization',
        'business_id': 'Connecticut business ID / ALEI number, if shown',
    }
    endpoint = 'https://data.ct.gov/resource/n7gp-d28j.json'
    columns = 'name,status,sub_status,accountnumber,business_type,annual_report_due_date,dissolution_date'

    def _fetch(self, where):
        query = urllib.parse.urlencode({'$select': self.columns, '$where': where, '$limit': 5})
        request = urllib.request.Request(f'{self.endpoint}?{query}', headers={'Accept': 'application/json'})
        token = getattr(settings, 'SOCRATA_APP_TOKEN', '')
        if token:
            request.add_header('X-App-Token', token)
        with urllib.request.urlopen(request, timeout=8) as response:  # nosec B310 - fixed https host
            return json.loads(response.read().decode('utf-8'))

    @staticmethod
    def _quote(value):
        return "'" + str(value).replace("'", "''") + "'"

    def _lookup(self, business_id, name):
        if business_id:
            rows = self._fetch(f'accountnumber = {self._quote(business_id.strip())}')
            if rows:
                return rows
        if name:
            return self._fetch(f'upper(name) = {self._quote(name.strip().upper())}')
        return []

    def verify(self, extracted, case):
        name = (extracted.get('business_name') or '').strip()
        business_id = (extracted.get('business_id') or '').strip()
        if not (name or business_id):
            return result(
                ISSUE, _('No business name or ID could be read, so the registry was not checked.'),
                _('We could not read a business name or ID from what you sent.'),
            )
        try:
            rows = self._lookup(business_id, name)
        except Exception:
            logger.exception('CT business registry lookup failed')
            return result(UNAVAILABLE, _('The Secretary of the State registry could not be reached.'))

        if not rows:
            return result(
                ISSUE,
                _('No Secretary of the State registration found for "%(q)s".') % {'q': business_id or name},
                _(
                    'We could not find a Connecticut business registration matching "%(q)s". '
                    'Check that the name is exactly as registered, or send your business ID.'
                ) % {'q': business_id or name},
            )
        row = rows[0]
        record = {k: row.get(k, '') for k in ('name', 'status', 'sub_status', 'accountnumber', 'business_type')}
        if name and _normalize_name(row.get('name')) != _normalize_name(name):
            return result(
                ISSUE,
                _('Registry name "%(reg)s" does not match the name submitted, "%(sub)s".') % {
                    'reg': row.get('name', ''), 'sub': name,
                },
                _('The business ID you sent is registered under a different name than the one you gave.'),
                record,
            )
        status = (row.get('status') or '').strip().upper()
        if status != 'ACTIVE':
            return result(
                ISSUE,
                _('Registry status is %(status)s, not active.') % {'status': status or 'UNKNOWN'},
                _(
                    'The Secretary of the State lists this business as %(status)s. '
                    'It needs to be active before we can continue.'
                ) % {'status': status.lower() or 'not active'},
                record,
            )
        return result(
            VERIFIED,
            _('Active with the Secretary of the State as "%(name)s" (%(id)s).') % {
                'name': row.get('name', ''), 'id': row.get('accountnumber', ''),
            },
            record=record,
        )


class CTDriverLicenseActive(Verifier):
    """Placeholder for a DMV license-status check.

    There is no public interface for this: driver records are protected, and
    a real check needs a data-sharing agreement and a connection supplied by
    the DMV. Until one exists this always reports ``unavailable``, so a person
    verifies the license. It never guesses.
    """

    key = 'ct_dmv_license_active'
    label = _('CT DMV: license is active (not connected)')
    fields = {
        'license_number': 'Driver license number',
        'license_state': 'Issuing state',
        'person_name': 'Full name on the license',
        'expiration_date': 'Expiration date, YYYY-MM-DD',
    }

    def verify(self, extracted, case):
        return result(
            UNAVAILABLE,
            _('The DMV license check is not connected. Verify the license by hand.'),
        )


_BUILT_IN = [CTBusinessActive, CTDriverLicenseActive]


def verifiers():
    """Every available verifier, keyed by its ``key``."""
    classes = list(_BUILT_IN)
    for path in getattr(settings, 'DILIGENCE_VERIFIERS', []):
        try:
            classes.append(import_string(path))
        except Exception:
            logger.exception('Could not load diligence verifier %s', path)
    return {cls.key: cls() for cls in classes}


def choices():
    return [('', _('None'))] + [(key, v.label) for key, v in verifiers().items()]


def get(key):
    return verifiers().get(key)
