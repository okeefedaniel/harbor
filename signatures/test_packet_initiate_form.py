"""Regression: PacketInitiateForm must build for role-assigned steps.

``KeelUser.role`` is a property, not a column. The form used to call
``qs.filter(role=...)`` and raised FieldError, so GET
/packets/initiate/<flow>/ returned 500 for every role-based flow.
"""
from django.contrib.auth import get_user_model
from django.test import TestCase

from keel.accounts.models import ProductAccess
from keel.core.utils import get_product_code

from .forms import PacketInitiateForm
from .models import SignatureFlow, SignatureFlowStep


class PacketInitiateFormRoleStepTest(TestCase):
    def setUp(self):
        User = get_user_model()
        self.officer = User.objects.create_user(username='officer', email='officer@example.com')
        self.other = User.objects.create_user(username='other', email='other@example.com')
        product = get_product_code()
        ProductAccess.objects.create(user=self.officer, product=product, role='program_officer', is_active=True)
        ProductAccess.objects.create(user=self.other, product=product, role='signer', is_active=True)
        self.flow = SignatureFlow.objects.create(name='Flow', is_active=True, created_by=self.officer)
        self.step = SignatureFlowStep.objects.create(
            flow=self.flow, order=1, label='Approve',
            assignment_type=SignatureFlowStep.AssignmentType.ROLE,
            assigned_role='program_officer', is_required=True,
        )

    def test_form_builds_and_filters_signers_by_product_role(self):
        form = PacketInitiateForm(flow=self.flow)
        qs = form.fields[f'signer_{self.step.pk}'].queryset
        self.assertEqual(list(qs), [self.officer])

    def test_inactive_access_is_excluded(self):
        ProductAccess.objects.filter(user=self.officer).update(is_active=False)
        form = PacketInitiateForm(flow=self.flow)
        self.assertEqual(form.fields[f'signer_{self.step.pk}'].queryset.count(), 0)
