"""
El portal con varios asuntos: tarjetas y tabla, y el detalle con `?caso=`.

Con un solo asunto la pantalla no cambia. El `?caso=` nunca se cree: se busca
entre los asuntos vigentes de la propia sesion.
"""

from pathlib import Path

from django.conf import settings
from django.core.cache import cache
from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse

from ..choices import Outcome, Service, Stage
from ..models import CaseModel, ClientModel
from .test_public_access import identificarse

URL = reverse('case_manager:public_query')


class OverviewBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.person = ClientModel.objects.create(
            identification='16484186', full_name='Carlos Prueba',
            email='cliente16484186@example.test')

    def setUp(self):
        cache.clear()

    def make(self, **kwargs):
        defaults = dict(client=self.person, service=Service.JUDICIAL,
                        stage=Stage.IN_PROGRESS)
        defaults.update(kwargs)
        return CaseModel.objects.create(**defaults)

    def enter(self):
        return identificarse(self.client)


class SingleCaseTests(OverviewBase):
    def test_no_switcher_no_datatables_same_detail_markup(self):
        case = self.make(case_number='2026-00001')
        response = self.enter()
        self.assertEqual(response.context['view_mode'], 'single')
        for text in ('data-view-switcher', 'data-case-card', 'data-datatable',
                     'cdn.datatables.net', 'consultar_proceso_vistas.js'):
            self.assertNotContains(response, text)
        detail = render_to_string(
            'case_manager/partials/case_detail.html',
            {'case': response.context['cases'][0], 'position': 1, 'total': 1})
        self.assertContains(response, detail.strip())
        self.assertContains(response, 'id="asunto-1"')
        self.assertContains(response, case.public_reference)

    def test_caso_param_is_harmless_with_a_single_case(self):
        case = self.make()
        self.enter()
        response = self.client.get(URL, {'caso': case.pk})
        self.assertEqual(response.context['view_mode'], 'single')
        self.assertNotContains(response, 'Back to my cases')


class SeveralCasesTests(OverviewBase):
    def setUp(self):
        super().setUp()
        self.first = self.make(case_number='A-001', subtype='Alimentos')
        self.second = self.make(case_number='B-002', stage=Stage.FINISHED,
                                paz_y_salvo_authorized=True,
                                outcome=Outcome.WON)
        self.third = self.make(case_number='C-003', stage=Stage.FINISHED,
                               outcome=Outcome.LOST)

    def test_switcher_cards_table_and_assets(self):
        response = self.enter()
        self.assertEqual(response.context['view_mode'], 'overview')
        self.assertContains(response, 'data-view-switcher')
        html = response.content.decode()
        switcher = html[html.index('data-view-switcher'):
                        html.index('data-view-panel="cards"')]
        self.assertEqual(switcher.count('aria-pressed="true"'), 1)
        self.assertEqual(switcher.count('aria-pressed="false"'), 1)
        self.assertIn('data-view-btn="cards" aria-pressed="true"', switcher)
        self.assertContains(response, 'data-case-card', count=3)
        self.assertContains(response, 'col-12 col-lg-6', count=3)
        self.assertContains(response, 'row g-3')
        # La tabla, con el estandar de DataTables del proyecto.
        self.assertContains(response, 'data-datatable data-dt-no-buttons')
        self.assertContains(response, 'data-dt-order="4 desc"')
        self.assertContains(response, 'data-dt-empty=')
        self.assertContains(response, 'data-dt-no-sort')
        self.assertContains(response, 'id="dt-i18n"')
        body = html[html.index('id="tablaMisCasos"'):]
        self.assertEqual(body.split('</table>')[0].count('<tr>'), 3)
        # Assets solo con 2 o mas asuntos, con SRI y sin exportar.
        self.assertContains(response, 'cdn.datatables.net')
        self.assertContains(response, 'integrity="sha384-')
        self.assertContains(response, 'gestor_tables.js')
        self.assertContains(response, 'consultar_proceso_vistas.js')
        self.assertNotContains(response, 'pdfmake')

    def test_gestor_still_loads_pdfmake_and_js_handles_no_buttons(self):
        self.assertIn('pdfmake', render_to_string(
            'case_manager/gestor/partials/datatables_js.html'))
        js = Path(settings.BASE_DIR, 'public/staticfiles/assets/custom/js/'
                  'gestor_tables.js').read_text()
        self.assertIn('data-dt-no-buttons', js)

    def test_cards_show_summary_and_badges(self):
        response = self.enter()
        self.assertContains(response, 'Stage 3 of 6', count=2)  # tarjeta + tabla
        self.assertContains(response, 'A-001')
        self.assertContains(response, 'progress-bar')
        self.assertContains(response, f'href="?caso={self.first.pk}"', count=2)
        # Paz y salvo en verde, solo el autorizado.
        self.assertContains(response, 'Settlement letter available', count=1)

    def test_outcome_only_for_finished_cases(self):
        in_progress = self.make(case_number='D-004', outcome=Outcome.WON)
        response = self.enter()
        self.assertContains(response, 'data-portal-outcome="WON"', count=2)
        self.assertContains(response, 'data-portal-outcome="LOST"', count=2)
        self.assertContains(response, '<th scope="col">Result</th>', html=False)
        self.assertEqual(in_progress.public_outcome, '')

    def test_detail_with_caso(self):
        self.enter()
        response = self.client.get(URL, {'caso': self.second.pk})
        self.assertEqual(response.context['view_mode'], 'detail')
        self.assertContains(response, 'B-002')
        self.assertNotContains(response, 'A-001')
        self.assertContains(response, 'Back to my cases')
        self.assertNotContains(response, 'data-view-switcher')
        self.assertNotContains(response, 'cdn.datatables.net')
        detail = render_to_string(
            'case_manager/partials/case_detail.html',
            {'case': response.context['selected_case'], 'position': 1,
             'total': 1})
        self.assertContains(response, detail.strip())
        self.assertContains(response, reverse(
            'case_manager:paz_y_salvo', args=[self.second.pk]))

    def test_foreign_or_bad_caso_is_ignored(self):
        other = ClientModel.objects.create(
            identification='99887766', full_name='Otra Persona',
            email='otra@example.test')
        foreign = CaseModel.objects.create(
            client=other, service=Service.JUDICIAL, stage=Stage.IN_PROGRESS,
            case_number='AJENO-999')
        self.enter()
        for value in (str(foreign.pk), 'no-es-uuid', '', str(foreign.pk)[:8],
                      '00000000-0000-0000-0000-000000000000'):
            with self.subTest(value=value):
                response = self.client.get(URL, {'caso': value})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context['view_mode'], 'overview')
                self.assertNotContains(response, 'AJENO-999')

    def test_inactive_case_is_not_reachable_by_param(self):
        CaseModel.objects.filter(pk=self.first.pk).update(is_active=False)
        self.enter()
        response = self.client.get(URL, {'caso': self.first.pk})
        self.assertNotContains(response, 'A-001')

    def test_caso_without_session_shows_nothing(self):
        response = self.client.get(URL, {'caso': self.first.pk})
        self.assertNotContains(response, 'A-001')
        self.assertFalse(response.context.get('cases'))

    def test_archived_case_appears_with_label(self):
        CaseModel.objects.filter(pk=self.first.pk).update(
            archived_at=self.first.updated)
        response = self.enter()
        self.assertContains(response, 'data-portal-archived', count=1)
        self.assertContains(response, 'A-001')
        detail = self.client.get(URL, {'caso': self.first.pk})
        self.assertContains(detail, 'data-portal-archived')

    def test_two_cases_is_overview_one_after_deactivation_is_single(self):
        CaseModel.objects.filter(pk__in=[self.first.pk, self.second.pk]).update(
            is_active=False)
        response = self.enter()
        self.assertEqual(response.context['view_mode'], 'single')
