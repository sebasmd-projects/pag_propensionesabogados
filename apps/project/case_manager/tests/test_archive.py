"""
Archivar asuntos: pestana propia, portal intacto y paz y salvo protegido.

gea es `FakeGea` (como en `test_paz_y_salvo_certified`): nunca se llama de
verdad. Los `on_commit` se ejecutan con `captureOnCommitCallbacks`.
"""

import logging
from datetime import timedelta
from io import StringIO
from unittest import mock

from auditlog.context import disable_auditlog
from django.contrib import admin
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .. import paz_y_salvo
from ..admin import CaseAdmin
from ..choices import Mandate, Outcome, Service, Stage
from ..models import (CaseFinanceModel, CaseModel, ClientModel,
                      PazYSalvoDocumentModel)
from .test_access import login_as, make_user
from .test_paz_y_salvo_certified import CertifiedBase, Status
from .test_public_access import identificarse

DAY = timedelta(days=1)


class ArchiveBase(CertifiedBase):
    def setUp(self):
        super().setUp()
        self.archive_url = reverse(
            'case_manager:gestor_case_archive', args=[self.case.pk])
        self.unarchive_url = reverse(
            'case_manager:gestor_case_unarchive', args=[self.case.pk])

    def archive(self, browser=None):
        with self.captureOnCommitCallbacks(execute=True):
            return (browser or self.gestor).post(self.archive_url)


class ArchiveViewTests(ArchiveBase):
    def test_archive_sets_fields_and_keeps_is_active(self):
        response = self.archive()
        self.assertRedirects(
            response, reverse('case_manager:gestor_case_list'),
            fetch_redirect_response=False)
        case = CaseModel.objects.get(pk=self.case.pk)
        self.assertTrue(case.is_archived)
        self.assertEqual(case.archived_by.username, 'abogada')
        self.assertTrue(case.is_active)

    def test_unarchive(self):
        self.archive()
        response = self.gestor.post(self.unarchive_url)
        self.assertRedirects(
            response, reverse('case_manager:gestor_archived_list'),
            fetch_redirect_response=False)
        case = CaseModel.objects.get(pk=self.case.pk)
        self.assertFalse(case.is_archived)
        self.assertIsNone(case.archived_by)

    def test_only_post(self):
        for url in (self.archive_url, self.unarchive_url):
            self.assertEqual(self.gestor.get(url).status_code, 405)

    def test_csrf_is_enforced(self):
        browser = Client(enforce_csrf_checks=True)
        login_as(browser, 'abogada')
        for url in (self.archive_url, self.unarchive_url):
            self.assertEqual(browser.post(url).status_code, 403)
        self.assertFalse(CaseModel.objects.get(pk=self.case.pk).is_archived)

    def test_non_gestor_gets_404_and_anonymous_is_sent_to_login(self):
        make_user('intrusa')
        other = Client()
        login_as(other, 'intrusa')
        for url in (self.archive_url, self.unarchive_url,
                    reverse('case_manager:gestor_archived_list')):
            self.assertIn(other.post(url).status_code, (404, 405))
        self.assertEqual(other.get(
            reverse('case_manager:gestor_archived_list')).status_code, 404)
        self.assertEqual(other.post(self.archive_url).status_code, 404)
        anonymous = Client()
        response = anonymous.post(self.archive_url)
        self.assertEqual(response.status_code, 302)
        self.assertFalse(CaseModel.objects.get(pk=self.case.pk).is_archived)

    def test_unknown_case_is_404(self):
        url = reverse('case_manager:gestor_case_archive',
                      args=['00000000-0000-0000-0000-000000000000'])
        self.assertEqual(self.gestor.post(url).status_code, 404)


class ListMembershipTests(ArchiveBase):
    def test_lists(self):
        list_url = reverse('case_manager:gestor_case_list')
        archived_url = reverse('case_manager:gestor_archived_list')
        detail_url = reverse(
            'case_manager:gestor_client_detail', args=[self.client_record.pk])

        self.assertIn(self.case, self.gestor.get(list_url).context['cases'])
        self.assertEqual(
            list(self.gestor.get(archived_url).context['cases']), [])

        self.archive()

        self.assertNotIn(self.case, self.gestor.get(list_url).context['cases'])
        self.assertIn(self.otro_case, self.gestor.get(list_url).context['cases'])
        archived = self.gestor.get(archived_url)
        self.assertEqual(list(archived.context['cases']), [self.case])
        self.assertContains(archived, 'tablaArchivados')
        self.assertContains(archived, 'data-datatable')
        self.assertContains(archived, self.unarchive_url)
        detail = self.gestor.get(detail_url)
        self.assertIn(self.case, detail.context['cases'])
        self.assertContains(detail, 'data-archived')

    def test_nav_tab(self):
        response = self.gestor.get(reverse('case_manager:gestor_archived_list'))
        self.assertContains(
            response, f'href="{reverse("case_manager:gestor_archived_list")}"')

    def test_dashboard_counts_exclude_archived_but_money_counts(self):
        CaseFinanceModel.objects.create(
            case=self.case, mandate=Mandate.PAYMENT, agreed_fee=1_000_000,
            paid_amount=250_000)
        dashboard = reverse('case_manager:gestor_dashboard')
        before = self.gestor.get(dashboard).context
        self.assertEqual(before['cases']['total'], 2)

        self.archive()
        after = self.gestor.get(dashboard).context
        self.assertEqual(after['cases']['total'], 1)
        self.assertEqual(after['cases']['active'], 1)
        self.assertEqual(after['totals']['balance'], 750_000)
        self.assertEqual(after['totals']['agreed'], 1_000_000)
        self.assertEqual(len(list(after['debtors'])), 1)

    def test_archived_list_shows_paz_y_salvo_state(self):
        self.gestor.post(self.toggle_url)  # sin on_commit: PENDING
        self.archive()
        response = self.gestor.get(reverse('case_manager:gestor_archived_list'))
        self.assertContains(response, 'Valid until')


class PortalTests(ArchiveBase):
    def test_archived_case_stays_in_portal_with_paz_y_salvo(self):
        self.toggle()
        self.archive()
        response = identificarse(Client(), '16484186')
        self.assertContains(response, 'data-portal-archived')
        self.assertContains(response, 'Settlement letter available')

        browser = self.logged_in_client()
        page = browser.get(reverse('case_manager:paz_y_salvo', args=[self.case.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Válido hasta')
        download = browser.get(
            reverse('case_manager:paz_y_salvo_download', args=[self.case.pk]))
        self.assertEqual(download.status_code, 200)

    def test_verification_page_shows_valid_until(self):
        self.toggle()
        self.archive()
        page = Client().get(
            reverse('case_manager:paz_y_salvo', args=[self.case.pk]))
        self.assertContains(page, 'Válido hasta')


class CertificationOnArchiveTests(ArchiveBase):
    def test_archive_certifies_pending_document_right_away(self):
        self.gea.mode = 'down'
        self.toggle()
        self.assertNotEqual(self.document().status, Status.CERTIFIED)

        self.gea.mode = 'ok'
        self.archive()
        self.assertEqual(self.document().status, Status.CERTIFIED)

    def test_archive_ignores_attempt_limit(self):
        self.gea.mode = 'down'
        self.toggle()
        PazYSalvoDocumentModel.objects.update(attempts=99)
        self.gea.mode = 'ok'
        self.archive()
        self.assertEqual(self.document().status, Status.CERTIFIED)

    def test_already_certified_is_not_reissued(self):
        self.toggle()
        calls = len(self.gea.issue_calls())
        self.archive()
        self.assertEqual(len(self.gea.issue_calls()), calls)

    def test_without_paz_y_salvo_gea_is_not_called(self):
        self.archive()
        self.assertEqual(self.gea.calls, [])

    def test_nothing_runs_if_transaction_does_not_commit(self):
        self.gea.mode = 'down'
        self.toggle()
        self.gea.mode = 'ok'
        self.gea.calls.clear()
        self.gestor.post(self.archive_url)  # sin ejecutar los on_commit
        self.assertEqual(self.gea.calls, [])

    def test_authorized_without_document_gets_one(self):
        CaseModel.objects.filter(pk=self.case.pk).update(
            paz_y_salvo_authorized=True)
        self.archive()
        self.assertEqual(self.document().status, Status.CERTIFIED)


class ValidityTests(ArchiveBase):
    def test_valid_until_from_certification(self):
        self.toggle()
        doc = self.document()
        self.assertEqual(doc.valid_until, doc.certified_at + 730 * DAY)

    def test_valid_until_from_authorization_when_not_certified(self):
        self.gea.mode = 'down'
        self.toggle()
        doc = self.document()
        self.assertEqual(doc.valid_until, doc.authorized_at + 730 * DAY)

    def test_archive_extends_validity(self):
        self.toggle()
        doc = self.document()
        old = timezone.now() - 600 * DAY
        PazYSalvoDocumentModel.objects.filter(pk=doc.pk).update(
            authorized_at=old, certified_at=old)
        self.archive()
        doc = PazYSalvoDocumentModel.objects.get(pk=doc.pk)
        self.assertGreater(doc.valid_until, old + 730 * DAY)
        self.assertEqual(doc.valid_until, doc.case.archived_at + 730 * DAY)

    @override_settings(PAZ_Y_SALVO_MIN_VALIDITY_DAYS=10)
    def test_setting_is_respected(self):
        self.toggle()
        doc = self.document()
        self.assertEqual(doc.valid_until, doc.certified_at + 10 * DAY)

    def test_gestor_card_shows_valid_until(self):
        self.toggle()
        page = self.gestor.get(
            reverse('case_manager:gestor_case_update', args=[self.case.pk]))
        self.assertContains(page, 'Válido hasta')


class RevocationBlockedTests(ArchiveBase):
    def authorized_and_archived(self):
        self.toggle()
        self.archive()

    def test_toggle_is_blocked_within_validity(self):
        self.authorized_and_archived()
        response = self.gestor.post(self.toggle_url, follow=True)
        case = CaseModel.objects.get(pk=self.case.pk)
        self.assertTrue(case.paz_y_salvo_authorized)
        self.assertEqual(self.document().status, Status.CERTIFIED)
        self.assertEqual(self.gea.revoked, [])
        self.assertContains(response, 'cannot be withdrawn')

    def test_case_form_checkbox_is_blocked(self):
        self.authorized_and_archived()
        url = reverse('case_manager:gestor_case_update', args=[self.case.pk])
        page = self.gestor.get(url)
        data = {
            name: ('' if value is None else value)
            for name, value in page.context['form'].initial.items()
            if value not in (None, False)
        }
        data.update({
            'client': str(self.client_record.pk), 'service': Service.JUDICIAL,
            'stage': str(Stage.FINISHED), 'is_active': 'on',
            'finance-TOTAL_FORMS': '1', 'finance-INITIAL_FORMS': '0',
            'finance-MIN_NUM_FORMS': '0', 'finance-MAX_NUM_FORMS': '1',
            'finance-0-mandate': Mandate.PRO_BONO,
        })
        data.pop('paz_y_salvo_authorized', None)
        response = self.gestor.post(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertIn('paz_y_salvo_authorized', response.context['form'].errors)
        self.assertTrue(CaseModel.objects.get(
            pk=self.case.pk).paz_y_salvo_authorized)

    def test_allowed_after_validity(self):
        self.authorized_and_archived()
        old = timezone.now() - 800 * DAY
        PazYSalvoDocumentModel.objects.update(authorized_at=old, certified_at=old)
        CaseModel.objects.filter(pk=self.case.pk).update(archived_at=old)
        self.gestor.post(self.toggle_url)
        self.assertFalse(CaseModel.objects.get(
            pk=self.case.pk).paz_y_salvo_authorized)

    def test_not_archived_can_still_be_withdrawn(self):
        self.toggle()
        self.toggle()
        self.assertFalse(CaseModel.objects.get(
            pk=self.case.pk).paz_y_salvo_authorized)

    def test_unarchived_can_be_withdrawn_again(self):
        self.authorized_and_archived()
        self.gestor.post(self.unarchive_url)
        self.toggle()
        self.assertFalse(CaseModel.objects.get(
            pk=self.case.pk).paz_y_salvo_authorized)

    def test_revoke_function_raises_unless_forced(self):
        self.authorized_and_archived()
        case = CaseModel.objects.get(pk=self.case.pk)
        with self.assertRaises(paz_y_salvo.RevocationBlocked):
            paz_y_salvo.revoke(case)
        with self.assertLogs(paz_y_salvo.logger, 'WARNING'):
            paz_y_salvo.revoke(case, force=True)
        self.assertFalse(case.paz_y_salvo_authorized)

    def test_admin_superuser_may_revoke_with_warning_others_may_not(self):
        self.authorized_and_archived()
        model_admin = CaseAdmin(CaseModel, admin.site)

        def save(user):
            case = CaseModel.objects.get(pk=self.case.pk)
            case.paz_y_salvo_authorized = False
            request = mock.Mock(user=user)
            with mock.patch('apps.project.case_manager.admin.messages'):
                model_admin.save_model(request, case, None, True)
            return CaseModel.objects.get(pk=self.case.pk)

        self.assertTrue(save(make_user('gestora', gestor=True, staff=True)
                             ).paz_y_salvo_authorized)
        with self.assertLogs(paz_y_salvo.logger, 'WARNING'):
            case = save(make_user('root', superuser=True))
        self.assertFalse(case.paz_y_salvo_authorized)


@override_settings(SOFT_DELETE_RETENTION_DAYS=90)
class PurgeArchivedTests(TestCase):
    def setUp(self):
        self.actor = make_user('purger', gestor=True, staff=True)
        self.old = timezone.now() - 100 * DAY
        person = ClientModel.objects.create(
            identification='88776655', full_name='Persona Privada')
        self.case = CaseModel.objects.create(
            client=person, service=Service.JUDICIAL, paz_y_salvo_authorized=True)
        self.document = PazYSalvoDocumentModel.objects.create(
            case=self.case, authorized_at=self.old, idempotency_key='k-purge')

    def purge(self):
        output = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command('purge_deleted', '--apply', '--yes', stdout=output)
        return output.getvalue()

    def test_archived_within_validity_is_skipped(self):
        self.case.archive(self.actor, at=self.old)
        self.case.soft_delete(self.actor, at=self.old)
        output = self.purge()
        self.assertIn('BLOQUEADO', output)
        self.assertIn('archivado', output)
        self.assertTrue(CaseModel.all_objects.filter(pk=self.case.pk).exists())

    def test_archived_after_validity_is_purged(self):
        long_ago = timezone.now() - 800 * DAY
        PazYSalvoDocumentModel.objects.update(authorized_at=long_ago)
        self.case.archive(self.actor, at=long_ago)
        self.case.soft_delete(self.actor, at=self.old)
        self.purge()
        self.assertFalse(CaseModel.all_objects.filter(pk=self.case.pk).exists())

    def test_not_archived_is_purged_as_before(self):
        self.case.soft_delete(self.actor, at=self.old)
        self.purge()
        self.assertFalse(CaseModel.all_objects.filter(pk=self.case.pk).exists())
