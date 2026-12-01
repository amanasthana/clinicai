"""Multiple advice points on the prescription, and the 'OPD fee valid for' label."""
import json
from unittest import mock

from django.test import TestCase, Client

from prescription.models import Prescription, split_advice
from prescription.tests import make_clinic_and_user
from prescription.tests_hindi import make_rx, card_text
from reception.models import Patient, Visit


class SplitAdviceTest(TestCase):
    def test_one_point_per_line(self):
        self.assertEqual(split_advice('Drink water\nTake rest\nAvoid oily food'),
                         ['Drink water', 'Take rest', 'Avoid oily food'])

    def test_blank_lines_and_spaces_dropped(self):
        self.assertEqual(split_advice('\n  Drink water  \n\n\n Take rest \n'), ['Drink water', 'Take rest'])

    def test_typed_bullets_and_numbers_removed(self):
        self.assertEqual(split_advice('- Drink water\n• Take rest\n1. Walk daily\n2) Sleep early\n* No sugar'),
                         ['Drink water', 'Take rest', 'Walk daily', 'Sleep early', 'No sugar'])

    def test_single_paragraph_stays_one_point(self):
        self.assertEqual(split_advice('Drink plenty of fluids and rest.'), ['Drink plenty of fluids and rest.'])

    def test_empty_and_none(self):
        self.assertEqual(split_advice(''), [])
        self.assertEqual(split_advice(None), [])
        self.assertEqual(split_advice('\n \n'), [])

    def test_numbers_inside_text_not_stripped(self):
        self.assertEqual(split_advice('500 ml water after each loose stool'),
                         ['500 ml water after each loose stool'])

    def test_windows_line_endings(self):
        self.assertEqual(split_advice('A\r\nB'), ['A', 'B'])


class PrintAdviceAndValidityTest(TestCase):
    def setUp(self):
        self.clinic, self.user = make_clinic_and_user('advdoc', 'Advice Clinic')
        self.sm = self.user.staff_memberships.first()
        self.client = Client()
        self.client.login(username='advdoc', password='testpass')
        patient = Patient.objects.create(clinic=self.clinic, full_name='Advice Patient', phone='9844444444')
        self.visit = Visit.objects.create(patient=patient, clinic=self.clinic, token_number=1)

    def _rx(self, advice, validity=14):
        return Prescription.objects.create(visit=self.visit, doctor=self.sm, raw_clinical_note='x',
                                           diagnosis='Dx', advice=advice, validity_days=validity)

    def _print(self, rx):
        resp = self.client.get(f'/rx/print/{rx.id}/')
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    def test_multiple_advice_points_print_as_separate_lines(self):
        html = self._print(self._rx('Drink 3 litres water\nAvoid spicy food\nWalk 30 minutes'))
        self.assertEqual(html.count('class="rx-advice-point"'), 3)
        for p in ['Drink 3 litres water', 'Avoid spicy food', 'Walk 30 minutes']:
            self.assertIn(f'<span>{p}</span>', html)

    def test_single_advice_prints_as_plain_text(self):
        html = self._print(self._rx('Drink plenty of fluids and rest.'))
        self.assertNotIn('class="rx-advice-point"', html)
        self.assertIn('Drink plenty of fluids and rest.', html)

    def test_no_advice_no_section(self):
        html = self._print(self._rx(''))
        self.assertNotIn('rx-advice-wrap"', html)

    def test_advice_point_html_is_escaped(self):
        html = self._print(self._rx('<script>alert(1)</script>\nTake rest'))
        self.assertNotIn('<script>alert(1)</script>', html)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', html)

    def test_print_says_opd_fee_valid_for(self):
        html = self._print(self._rx('x', validity=14))
        self.assertIn('OPD fee valid for 14 days', html)
        self.assertNotIn('&ensp; Valid for', html)

    def test_consult_screen_label_and_advice_controls(self):
        resp = self.client.get(f'/rx/consult/{self.visit.id}/')
        html = resp.content.decode()
        self.assertIn('OPD FEE VALID FOR', html)
        self.assertNotIn('>VALID FOR<', html)
        self.assertIn('id="advice-list"', html)
        self.assertIn('+ Add Advice', html)
        self.assertNotIn('id="edit-advice"', html)

    def test_saving_multiple_points_round_trips(self):
        rx = {'diagnosis': 'Dx', 'advice': 'Drink water\nTake rest', 'medicines': []}
        resp = self.client.post(f'/rx/save/{self.visit.id}/', data=json.dumps(
            {'raw_clinical_note': 'x', 'prescription': rx}), content_type='application/json')
        self.assertTrue(resp.json()['ok'])
        saved = Prescription.objects.get(visit=self.visit)
        self.assertEqual(saved.advice_points, ['Drink water', 'Take rest'])
        # reopening the visit sends the same text back to the screen
        consult = self.client.get(f'/rx/consult/{self.visit.id}/').content.decode()
        self.assertIn('"advice": "Drink water\\nTake rest"', consult)


def fake_claude_multi_advice(payload):
    from prescription.tests_hindi import fake_claude
    out = fake_claude(payload)
    out['advice'] = 'खूब पानी पिएँ।\nआराम करें।\nतला खाना न खाएँ।'
    return out


class HindiAdviceAndValidityTest(TestCase):
    def setUp(self):
        self.rx, _ = make_rx(advice='Drink plenty of water.\nTake rest.\nAvoid fried food.')
        self.client = Client()
        self.client.login(username='hindidoc', password='testpass')

    def test_hindi_card_prints_advice_points_and_opd_fee_label(self):
        with mock.patch('prescription.hindi._call_claude', side_effect=fake_claude_multi_advice):
            html = self.client.get(f'/rx/print/{self.rx.id}/').content.decode()
        text = card_text(html)
        self.assertEqual(html.count('class="rx-advice-point"'), 3)
        self.assertIn('आराम करें।', text)
        self.assertIn('ओपीडी शुल्क 30 दिनों के लिए मान्य', text)
