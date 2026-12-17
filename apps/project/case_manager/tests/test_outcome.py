"""
El resultado del asunto (ganado / no ganado) y su efecto en el dinero.

Las propiedades de `CaseFinanceModel` y las consultas del panel dicen lo mismo
dos veces (una en Python, otra en SQL); aqui se comprueba que no se separan.
"""

import itertools

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from io import StringIO

from ..choices import Mandate, Outcome, Service, Stage
from ..dashboard_boxes import build_boxes
from ..models import CaseFinanceModel, CaseModel, ClientModel
from .test_access import login_as, make_user
from .test_dashboard_boxes import make_case
from .test_gestor import CaseCrudTests

P, C = Mandate.PAYMENT, Mandate.CONTINGENCY


def finance_of(mandate, outcome, **finance):
    case = make_case('Cliente ' + str(outcome), mandate, **finance)
    case.outcome = outcome
    case.save()
    return CaseFinanceModel.objects.select_related('case').get(case=case)


class FinancePropertiesTests(TestCase):
    def check(self, finance, agreed, paid, balance, expectation):
        self.assertEqual(
            (finance.agreed, finance.paid, finance.balance, finance.expectation),
            (agreed, paid, balance, expectation))

    def test_contingency_with_percentage_by_outcome(self):
        kwargs = dict(contingency_percentage=30, contingency_value=10_000_000)
        pending = finance_of(C, Outcome.PENDING, **kwargs)
        self.check(pending, 0, 0, 0, 10_000_000)
        self.assertTrue(pending.is_contingency_expectation)

        lost = finance_of(C, Outcome.LOST, **kwargs)
        self.check(lost, 0, 0, 0, 0)
        self.assertEqual(lost.contingency_value, 10_000_000)  # se conserva

        won = finance_of(C, Outcome.WON, paid_amount=4_000_000, **kwargs)
        self.check(won, 10_000_000, 4_000_000, 6_000_000, 0)

    def test_won_balance_never_negative(self):
        won = finance_of(C, Outcome.WON, contingency_percentage=30,
                         contingency_value=1_000, paid_amount=5_000)
        self.assertEqual(won.balance, 0)

    def test_fixed_contingency_ignores_outcome(self):
        for outcome in Outcome.values:
            with self.subTest(outcome=outcome):
                finance = finance_of(
                    C, outcome, contingency_percentage=0,
                    contingency_value=3_000_000, paid_amount=1_000_000)
                self.check(finance, 3_000_000, 1_000_000, 2_000_000, 0)

    def test_payment_mandate_ignores_outcome(self):
        for outcome in Outcome.values:
            with self.subTest(outcome=outcome):
                finance = finance_of(P, outcome, agreed_fee=5_000_000,
                                     paid_amount=2_000_000)
                self.check(finance, 5_000_000, 2_000_000, 3_000_000, 0)

    def test_free_mandates_have_no_money(self):
        for mandate in (Mandate.PRO_BONO, Mandate.GUARDIANSHIP):
            for outcome in Outcome.values:
                finance = finance_of(mandate, outcome)
                self.check(finance, 0, 0, 0, 0)

    def test_contingency_kind_label(self):
        kwargs = dict(contingency_percentage=30, contingency_value=100)
        labels = {outcome: str(finance_of(C, outcome, **kwargs).contingency_kind)
                  for outcome in Outcome.values}
        self.assertEqual(len(set(labels.values())), 3)


class AggregatesTests(TestCase):
    """Dashboard totals, listas y cuadros dicen lo mismo que las propiedades."""

    def totals(self):
        return CaseFinanceModel.objects.totals()

    def test_lost_expectation_leaves_every_sum(self):
        finance = finance_of(C, Outcome.PENDING, contingency_percentage=20,
                             contingency_value=8_000_000)
        self.assertEqual(self.totals()['expectation'], 8_000_000)
        self.assertEqual(self.totals()['projected_total'], 8_000_000)
        self.assertEqual(CaseFinanceModel.objects.expectations().count(), 1)

        finance.case.outcome = Outcome.LOST
        finance.case.save()
        totals = self.totals()
        self.assertEqual(totals['expectation'], 0)
        self.assertEqual(totals['potential_pending'], 0)
        self.assertEqual(totals['projected_total'], 0)
        self.assertEqual(CaseFinanceModel.objects.expectations().count(), 0)
        self.assertEqual(CaseFinanceModel.objects.debtors().count(), 0)
        # No cae en «sin rellenar»: esta resuelto, con el valor guardado.
        self.assertEqual(CaseFinanceModel.objects.unclassified().count(), 0)

    def test_won_expectation_becomes_receivable(self):
        finance = finance_of(C, Outcome.WON, contingency_percentage=20,
                             contingency_value=8_000_000, paid_amount=3_000_000)
        totals = self.totals()
        self.assertEqual(totals['expectation'], 0)
        self.assertEqual(totals['agreed'], 8_000_000)
        self.assertEqual(totals['paid'], 3_000_000)
        self.assertEqual(totals['balance'], 5_000_000)
        self.assertEqual(list(CaseFinanceModel.objects.debtors()), [finance])
        self.assertEqual(CaseFinanceModel.objects.expectations().count(), 0)
        self.assertEqual(totals['balance'], finance.balance)

    def test_won_paid_in_full_is_not_a_debtor(self):
        finance = finance_of(C, Outcome.WON, contingency_percentage=20,
                             contingency_value=8_000_000, paid_amount=8_000_000)
        self.assertEqual(CaseFinanceModel.objects.debtors().count(), 0)
        self.assertEqual(list(CaseFinanceModel.objects.paid_in_full()), [finance])
        self.assertEqual(CaseFinanceModel.objects.unclassified().count(), 0)

    def test_fixed_fees_still_owed_when_lost(self):
        finance_of(P, Outcome.LOST, agreed_fee=5_000_000, paid_amount=1_000_000)
        finance_of(C, Outcome.LOST, contingency_percentage=0,
                   contingency_value=2_000_000)
        totals = self.totals()
        self.assertEqual(totals['balance'], 6_000_000)
        self.assertEqual(CaseFinanceModel.objects.debtors().count(), 2)

    def test_totals_match_property_sums(self):
        rows = [
            finance_of(C, Outcome.PENDING, contingency_percentage=10, contingency_value=1_000),
            finance_of(C, Outcome.WON, contingency_percentage=10, contingency_value=2_000, paid_amount=500),
            finance_of(C, Outcome.LOST, contingency_percentage=10, contingency_value=4_000),
            finance_of(C, Outcome.LOST, contingency_percentage=0, contingency_value=8_000, paid_amount=1_000),
            finance_of(P, Outcome.WON, agreed_fee=16_000, paid_amount=2_000),
        ]
        totals = self.totals()
        self.assertEqual(totals['agreed'], sum(f.agreed for f in rows))
        self.assertEqual(totals['paid'], sum(f.paid for f in rows))
        self.assertEqual(totals['balance'], sum(f.balance for f in rows))
        self.assertEqual(totals['expectation'], sum(f.expectation for f in rows))

    def test_by_area_follows_outcome(self):
        finance_of(C, Outcome.LOST, contingency_percentage=10, contingency_value=4_000)
        self.assertEqual(CaseFinanceModel.objects.by_area(), [])

    def test_boxes_do_not_lose_cases(self):
        finance_of(C, Outcome.LOST, contingency_percentage=10, contingency_value=4_000)
        finance_of(C, Outcome.WON, contingency_percentage=10, contingency_value=4_000,
                   paid_amount=4_000)
        box = {b.key: b for b in build_boxes()}
        self.assertEqual(len(box['unclassified'].rows), 0)
        self.assertEqual(len(box['paid_in_full'].rows), 1)


class OutcomeFormTests(TestCase):
    """El formulario del gestor, con los datos de `CaseCrudTests`."""

    datos = CaseCrudTests.datos

    @classmethod
    def setUpTestData(cls):
        call_command('setup_case_manager_group', stdout=StringIO())
        cls.cliente = ClientModel.objects.create(
            identification='16484186', full_name='Carlos Giraldo',
            email='cliente16484186@example.test')

    def setUp(self):
        make_user('abogada', gestor=True)
        login_as(self.client, 'abogada')

    def test_outcome_is_saved_with_timestamp(self):
        self.client.post(reverse('case_manager:gestor_case_create'), self.datos())
        case = CaseModel.objects.get()
        self.assertEqual(case.outcome, Outcome.PENDING)
        self.assertIsNone(case.outcome_at)

        response = self.client.post(
            reverse('case_manager:gestor_case_update', args=[case.pk]),
            self.datos(outcome=Outcome.WON, **{
                'finance-INITIAL_FORMS': '1', 'finance-0-id': str(case.finance.pk),
                'finance-0-case': str(case.pk)}))
        self.assertEqual(response.status_code, 302)
        case.refresh_from_db()
        self.assertEqual(case.outcome, Outcome.WON)
        self.assertIsNotNone(case.outcome_at)

    def test_omitted_outcome_is_kept(self):
        self.client.post(reverse('case_manager:gestor_case_create'),
                         self.datos(outcome=Outcome.LOST))
        case = CaseModel.objects.get()
        self.assertEqual(case.outcome, Outcome.LOST)
        stamp = case.outcome_at
        self.assertIsNotNone(stamp)
        self.client.post(
            reverse('case_manager:gestor_case_update', args=[case.pk]),
            self.datos(**{'finance-INITIAL_FORMS': '1',
                          'finance-0-id': str(case.finance.pk),
                          'finance-0-case': str(case.pk)}))
        case.refresh_from_db()
        self.assertEqual((case.outcome, case.outcome_at), (Outcome.LOST, stamp))

    def test_back_to_pending_clears_timestamp(self):
        case = CaseModel.objects.create(
            client=self.cliente, service=Service.JUDICIAL, outcome=Outcome.LOST)
        case = CaseModel.objects.get(pk=case.pk)
        self.assertIsNotNone(case.outcome_at)
        case.outcome = Outcome.PENDING
        case.save()
        self.assertIsNone(case.outcome_at)

    def test_finance_editable_after_outcome_and_won_accepts_payments(self):
        """Ganado: la expectativa admite abonos; en pendiente se rechazan."""
        datos = self.datos(outcome=Outcome.PENDING, **{
            'finance-0-mandate': Mandate.CONTINGENCY,
            'finance-0-contingency_percentage': '30',
            'finance-0-contingency_value': '10000000',
            'finance-0-agreed_fee': '0',
            'finance-0-paid_amount': '0'})
        self.client.post(reverse('case_manager:gestor_case_create'), datos)
        case = CaseModel.objects.get()
        update = reverse('case_manager:gestor_case_update', args=[case.pk])
        edit = {'finance-INITIAL_FORMS': '1', 'finance-0-id': str(case.finance.pk),
                'finance-0-case': str(case.pk), 'finance-0-paid_amount': '4000000'}

        rejected = self.client.post(update, {**datos, **edit})
        self.assertEqual(rejected.status_code, 200)

        accepted = self.client.post(update, {**datos, **edit, 'outcome': Outcome.WON})
        self.assertEqual(accepted.status_code, 302)
        case = CaseModel.objects.get(pk=case.pk)
        self.assertEqual(case.finance.paid_amount, 4_000_000)
        self.assertEqual(case.finance.balance, 6_000_000)

        # Perdido despues: los valores no se pisan, la expectativa cuenta 0.
        lost = self.client.post(update, {**datos, **edit, 'outcome': Outcome.LOST})
        self.assertEqual(lost.status_code, 302)
        case = CaseModel.objects.get(pk=case.pk)
        self.assertEqual(case.finance.contingency_value, 10_000_000)
        self.assertEqual(case.finance.expectation, 0)

    def test_form_shows_selector_and_note(self):
        response = self.client.get(reverse('case_manager:gestor_case_create'))
        self.assertContains(response, 'name="outcome"')
        self.assertContains(response, 'data-outcome-lost-note')

    def test_badges_in_lists(self):
        won = CaseModel.objects.create(
            client=self.cliente, service=Service.JUDICIAL, outcome=Outcome.WON)
        lost = CaseModel.objects.create(
            client=self.cliente, service=Service.CONCILIATION
            if hasattr(Service, 'CONCILIATION') else Service.JUDICIAL,
            outcome=Outcome.LOST)
        for name in ('gestor_case_list', ):
            response = self.client.get(reverse('case_manager:' + name))
            self.assertContains(response, 'data-outcome="WON"')
            self.assertContains(response, 'data-outcome="LOST"')
        detail = self.client.get(
            reverse('case_manager:gestor_client_detail', args=[self.cliente.pk]))
        self.assertContains(detail, 'data-outcome="WON"')
        self.assertContains(detail, 'data-outcome="LOST"')
