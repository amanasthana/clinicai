"""Consult screen: '+ Add Medicine' placement and favourite-medicine data attributes."""
from django.test import TestCase, Client

from pharmacy.models import DoctorFavorite
from prescription.tests import make_clinic_and_user
from reception.models import Patient, Visit


class AddMedicineUITest(TestCase):
    def setUp(self):
        self.clinic, self.user = make_clinic_and_user('addmeddoc', 'AddMed Clinic')
        self.sm = self.user.staff_memberships.first()
        self.client = Client()
        self.client.login(username='addmeddoc', password='testpass')
        patient = Patient.objects.create(clinic=self.clinic, full_name='P', phone='9833333333')
        self.visit = Visit.objects.create(patient=patient, clinic=self.clinic, token_number=1)

    def _html(self):
        resp = self.client.get(f'/rx/consult/{self.visit.id}/')
        self.assertEqual(resp.status_code, 200)
        return resp.content.decode()

    def test_add_medicine_button_in_header_adds_at_top(self):
        html = self._html()
        self.assertIn('id="med-add-top-btn"', html)
        # Both buttons (header + bottom) add the new card first
        self.assertEqual(html.count('onclick="addMedicineRow(null, {atTop: true})"'), 2)

    def test_favourite_dosage_not_js_escaped_in_html_attribute(self):
        DoctorFavorite.objects.create(doctor=self.sm, custom_name='Tab Pan-D 40',
                                      default_dosage='1-0-1', default_duration='5 days')
        html = self._html()
        self.assertIn('data-dosage="1-0-1"', html)
        self.assertIn('data-name="Tab Pan-D 40"', html)
        self.assertNotIn('\\u002D', html)

    def test_favourite_with_quotes_and_tags_is_html_escaped(self):
        DoctorFavorite.objects.create(doctor=self.sm, custom_name='Syp "Dolo" <b>250</b> & Kid\'s',
                                      default_notes='Don\'t give > 4/day')
        html = self._html()
        self.assertIn('data-name="Syp &quot;Dolo&quot; &lt;b&gt;250&lt;/b&gt; &amp; Kid&#x27;s"', html)
        self.assertNotIn('<b>250</b>', html)

    def test_global_esc_escapes_quotes(self):
        # base.html's global esc() overrides the page's own; it must escape quotes
        html = self._html()
        self.assertIn(".replace(/\"/g,'&quot;')", html.split('function esc(str)')[1][:300])
