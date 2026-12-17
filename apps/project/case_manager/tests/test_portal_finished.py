"""
El portal cuando el asunto esta finalizado: en verde si hay paz y salvo.
"""

from django.core.cache import cache
from django.test import TestCase

from ..choices import Service, Stage
from ..models import CaseModel, ClientModel
from .test_public_access import identificarse


class FinishedCaseTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.person = ClientModel.objects.create(
            identification='16484186', full_name='Carlos Prueba',
            email='cliente16484186@example.test')

    def setUp(self):
        cache.clear()

    def case(self, **kwargs):
        defaults = dict(client=self.person, service=Service.JUDICIAL,
                        stage=Stage.FINISHED)
        defaults.update(kwargs)
        return CaseModel.objects.create(**defaults)

    def test_progress_ultimo_paso_hecho_con_paz_y_salvo(self):
        case = self.case(paz_y_salvo_authorized=True)
        last = case.progress[-1]
        self.assertEqual((last['state'], last['done']), ('done', True))
        self.assertTrue(all(step['state'] == 'done' for step in case.progress))

    def test_progress_ultimo_paso_actual_sin_paz_y_salvo(self):
        case = self.case()
        last = case.progress[-1]
        self.assertEqual((last['state'], last['done']), ('current', False))

    def test_otra_etapa_con_paz_y_salvo_no_cambia(self):
        case = self.case(stage=Stage.FINAL_STAGE, paz_y_salvo_authorized=True)
        self.assertEqual(case.progress[4]['state'], 'current')
        self.assertEqual(case.progress[5]['state'], '')

    def test_portal_finalizado_con_paz_y_salvo_en_verde(self):
        self.case(paz_y_salvo_authorized=True)
        response = identificarse(self.client)
        self.assertContains(response, 'text-success">')
        self.assertContains(response, 'bi-check-circle-fill me-1')
        self.assertNotContains(response, 'aria-current="step"')

    def test_portal_finalizado_sin_paz_y_salvo_como_hoy(self):
        self.case()
        response = identificarse(self.client)
        self.assertNotContains(response, 'bi-check-circle-fill me-1')
        self.assertContains(response, 'aria-current="step"')
