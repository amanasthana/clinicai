"""Tests for Repeat Rx ("Clone OPD"): repeating a past prescription into today's visit."""
import json
from datetime import date, timedelta

from django.test import TestCase, Client

from prescription.models import Prescription, PrescriptionMedicine
from django.contrib.auth.models import User
from accounts.models import StaffMember
from accounts.permissions import set_permissions_from_role
from prescription.tests import make_clinic_and_user
from reception.models import Patient, Visit


class RepeatRxTest(TestCase):
    def setUp(self):
        self.clinic, self.user = make_clinic_and_user('repeatdoc', 'Repeat Clinic')
        self.client = Client()
        self.client.login(username='repeatdoc', password='testpass')
        self.patient = Patient.objects.create(
            clinic=self.clinic, full_name='Ramesh Kumar', phone='9800000001', age=55, gender='M'
        )
        # Old visit with a saved prescription (visit_date is auto_now_add, so backdate via update)
        self.old_visit = Visit.objects.create(
            patient=self.patient, clinic=self.clinic, token_number=1,
            chief_complaint='Routine sugar check', status='done',
        )
        old_date = date.today() - timedelta(days=30)
        Visit.objects.filter(pk=self.old_visit.pk).update(visit_date=old_date)
        self.old_visit.refresh_from_db()
        self.old_rx = Prescription.objects.create(
            visit=self.old_visit, doctor=self.user.staff_memberships.first(),
            raw_clinical_note='Ramesh, FBS 160, feeling tired',
            soap_note='S: tired. O: FBS 160.',
            diagnosis='Type 2 Diabetes Mellitus',
            advice='Walk 30 minutes daily',
            comorbidities='Hypertension',
            drug_allergies='Sulfa',
            follow_up_date=old_date + timedelta(days=30),
            validity_days=60,
        )
        PrescriptionMedicine.objects.create(
            prescription=self.old_rx, drug_name='Tab Metformin 500mg',
            dosage='1-0-1', frequency='Twice daily', duration='30 days', order=0,
        )
        PrescriptionMedicine.objects.create(
            prescription=self.old_rx, drug_name='Tab Telmisartan 40mg',
            dosage='1-0-0', frequency='Once daily', duration='30 days', order=1,
        )
        self.today_visit = Visit.objects.create(
            patient=self.patient, clinic=self.clinic, token_number=2, status='waiting',
        )

    def _consult(self, visit=None):
        return self.client.get(f'/rx/consult/{(visit or self.today_visit).id}/')

    def _repeat_data(self, resp):
        return resp.context['repeat_rx_list']

    def test_repeat_card_shown_for_follow_up(self):
        resp = self._consult()
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'id="repeat-card"')
        self.assertContains(resp, 'Tab Metformin 500mg')
        self.assertContains(resp, 'id="repeat-rx-data"')

    def test_repeat_data_copies_carry_over_fields(self):
        item = self._repeat_data(self._consult())[0]
        rx = item['prescription']
        self.assertEqual(item['visit_id'], str(self.old_visit.id))
        self.assertEqual(item['days_ago'], 30)
        self.assertEqual(rx['diagnosis'], 'Type 2 Diabetes Mellitus')
        self.assertEqual(rx['advice'], 'Walk 30 minutes daily')
        self.assertEqual(rx['validity_days'], 60)
        self.assertEqual(rx['follow_up_days'], 30)
        self.assertEqual([m['drug_name'] for m in rx['medicines']],
                         ['Tab Metformin 500mg', 'Tab Telmisartan 40mg'])
        self.assertEqual(rx['medicines'][0]['dosage'], '1-0-1')
        self.assertEqual(item['comorbidities'], 'Hypertension')
        self.assertEqual(item['drug_allergies'], 'Sulfa')

    def test_repeat_data_leaves_out_visit_specific_fields(self):
        item = self._repeat_data(self._consult())[0]
        flat = json.dumps(item)
        self.assertNotIn('soap_note', item['prescription'])
        self.assertNotIn('FBS 160', flat)          # old clinical note / SOAP
        self.assertNotIn('Ramesh', flat)           # nothing patient-identifying in the payload
        self.assertNotIn('follow_up_date', flat)   # dates recomputed from today

    def test_no_repeat_card_on_first_visit(self):
        other = Patient.objects.create(clinic=self.clinic, full_name='New Patient', phone='9800000002')
        visit = Visit.objects.create(patient=other, clinic=self.clinic, token_number=3)
        resp = self._consult(visit)
        self.assertEqual(self._repeat_data(resp), [])
        self.assertNotContains(resp, 'id="repeat-card"')

    def test_empty_past_prescription_not_offered(self):
        self.old_rx.medicines.all().delete()
        Prescription.objects.filter(pk=self.old_rx.pk).update(diagnosis='')
        resp = self._consult()
        self.assertEqual(self._repeat_data(resp), [])
        self.assertNotContains(resp, 'id="repeat-card"')

    def test_top_card_hidden_when_today_already_has_rx(self):
        Prescription.objects.create(
            visit=self.today_visit, doctor=self.user.staff_memberships.first(),
            raw_clinical_note='x', diagnosis='Viral fever',
        )
        resp = self._consult()
        self.assertNotContains(resp, 'id="repeat-card"')
        # Past-visit "Repeat Rx" button is still available
        self.assertEqual(len(self._repeat_data(resp)), 1)

    def test_most_recent_prescription_offered_first(self):
        mid_visit = Visit.objects.create(
            patient=self.patient, clinic=self.clinic, token_number=4, status='done',
        )
        Visit.objects.filter(pk=mid_visit.pk).update(visit_date=date.today() - timedelta(days=7))
        Prescription.objects.create(
            visit=mid_visit, doctor=self.user.staff_memberships.first(), raw_clinical_note='x',
            diagnosis='Acute gastritis',
        )
        resp = self._consult()
        data = self._repeat_data(resp)
        self.assertEqual(data[0]['prescription']['diagnosis'], 'Acute gastritis')
        self.assertEqual(resp.context['last_repeat_rx']['visit_id'], str(mid_visit.id))

    def test_saving_repeated_rx_leaves_original_untouched(self):
        item = self._repeat_data(self._consult())[0]
        rx = item['prescription']
        rx['medicines'][0]['dosage'] = '1-1-1'   # doctor edits one dose
        resp = self.client.post(
            f'/rx/save/{self.today_visit.id}/',
            data=json.dumps({'raw_clinical_note': 'Follow-up', 'prescription': rx}),
            content_type='application/json',
        )
        self.assertTrue(resp.json()['ok'])
        new_rx = Prescription.objects.get(visit=self.today_visit)
        self.assertNotEqual(new_rx.pk, self.old_rx.pk)
        self.assertEqual(new_rx.medicines.first().dosage, '1-1-1')
        self.assertEqual(new_rx.follow_up_date, date.today() + timedelta(days=30))
        self.assertEqual(self.old_rx.medicines.first().dosage, '1-0-1')
        self.assertEqual(self.old_rx.medicines.count(), 2)

    def test_other_clinic_cannot_see_history(self):
        _, _ = make_clinic_and_user('otherdoc', 'Other Clinic')
        c = Client()
        c.login(username='otherdoc', password='testpass')
        resp = c.get(f'/rx/consult/{self.today_visit.id}/')
        self.assertEqual(resp.status_code, 404)


class RepeatRxEdgeCaseTest(TestCase):
    """Negative and edge cases for Repeat Rx."""

    def setUp(self):
        self.clinic, self.user = make_clinic_and_user('edgedoc', 'Edge Clinic')
        self.sm = self.user.staff_memberships.first()
        self.client = Client()
        self.client.login(username='edgedoc', password='testpass')
        self.patient = Patient.objects.create(
            clinic=self.clinic, full_name='Edge Patient', phone='9811111111', age=40, gender='F'
        )
        self.token = 1
        self.today_visit = self._visit(days_ago=0, status='waiting')

    def _visit(self, days_ago, status='done', patient=None):
        self.token += 1
        v = Visit.objects.create(
            patient=patient or self.patient, clinic=self.clinic,
            token_number=self.token, status=status,
        )
        if days_ago:
            Visit.objects.filter(pk=v.pk).update(visit_date=date.today() - timedelta(days=days_ago))
            v.refresh_from_db()
        return v

    def _rx(self, visit, diagnosis='Dx', meds=(), **kw):
        rx = Prescription.objects.create(
            visit=visit, doctor=self.sm, raw_clinical_note='note', diagnosis=diagnosis, **kw
        )
        for i, name in enumerate(meds):
            PrescriptionMedicine.objects.create(
                prescription=rx, drug_name=name, dosage='1-0-1',
                frequency='Twice daily', duration='5 days', order=i,
            )
        return rx

    def _data(self):
        resp = self.client.get(f'/rx/consult/{self.today_visit.id}/')
        self.assertEqual(resp.status_code, 200)
        return resp, resp.context['repeat_rx_list']

    # ── Access control ──────────────────────────────────────────
    def test_logged_out_user_redirected_to_login(self):
        resp = Client().get(f'/rx/consult/{self.today_visit.id}/')
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/accounts/login/', resp['Location'])

    def test_receptionist_without_prescribe_permission_blocked(self):
        u = User.objects.create_user(username='edgerecep', password='testpass')
        sm = StaffMember.objects.create(clinic=self.clinic, user=u, role='receptionist', display_name='R')
        set_permissions_from_role(sm)
        sm.save()
        self.assertFalse(sm.can_prescribe)
        c = Client()
        c.login(username='edgerecep', password='testpass')
        resp = c.get(f'/rx/consult/{self.today_visit.id}/')
        self.assertNotEqual(resp.status_code, 200)
        self.assertNotIn(b'repeat-rx-data', resp.content)

    def test_other_patients_prescriptions_never_offered(self):
        other = Patient.objects.create(clinic=self.clinic, full_name='Someone Else', phone='9822222222')
        self._rx(self._visit(10, patient=other), diagnosis='Other patient Dx', meds=['Tab Secret 10mg'])
        resp, data = self._data()
        self.assertEqual(data, [])
        self.assertNotContains(resp, 'Tab Secret 10mg')

    def test_current_visit_never_offered_as_its_own_source(self):
        self._rx(self.today_visit, meds=['Tab Today 1mg'])
        _, data = self._data()
        self.assertEqual(data, [])

    # ── Which past visits qualify ───────────────────────────────
    def test_visits_without_prescription_skipped(self):
        self._visit(20, status='no_show')
        self._visit(15, status='cancelled')
        self._visit(12, status='done')
        rx_visit = self._visit(30)
        self._rx(rx_visit, meds=['Tab A'])
        _, data = self._data()
        self.assertEqual([d['visit_id'] for d in data], [str(rx_visit.id)])

    def test_diagnosis_only_prescription_offered(self):
        self._rx(self._visit(5), diagnosis='Viral fever', meds=[])
        _, data = self._data()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]['prescription']['medicines'], [])

    def test_medicines_only_prescription_offered(self):
        self._rx(self._visit(5), diagnosis='', meds=['Tab B'])
        _, data = self._data()
        self.assertEqual(len(data), 1)

    def test_only_last_five_visits_considered(self):
        for d in range(1, 8):
            self._rx(self._visit(d), diagnosis=f'Dx {d}', meds=['Tab X'])
        _, data = self._data()
        self.assertEqual([x['prescription']['diagnosis'] for x in data],
                         ['Dx 1', 'Dx 2', 'Dx 3', 'Dx 4', 'Dx 5'])

    def test_medicine_order_preserved(self):
        self._rx(self._visit(3), meds=['Zeta', 'Alpha', 'Mid'])
        _, data = self._data()
        self.assertEqual([m['drug_name'] for m in data[0]['prescription']['medicines']],
                         ['Zeta', 'Alpha', 'Mid'])

    # ── Follow-up interval ──────────────────────────────────────
    def test_no_follow_up_date_gives_none(self):
        self._rx(self._visit(10), meds=['Tab A'], follow_up_date=None)
        _, data = self._data()
        self.assertIsNone(data[0]['prescription']['follow_up_days'])

    def test_follow_up_date_before_visit_ignored(self):
        v = self._visit(10)
        self._rx(v, meds=['Tab A'], follow_up_date=v.visit_date - timedelta(days=2))
        _, data = self._data()
        self.assertIsNone(data[0]['prescription']['follow_up_days'])

    def test_follow_up_same_day_ignored(self):
        v = self._visit(10)
        self._rx(v, meds=['Tab A'], follow_up_date=v.visit_date)
        _, data = self._data()
        self.assertIsNone(data[0]['prescription']['follow_up_days'])

    # ── Rendering safety ────────────────────────────────────────
    def test_script_in_drug_name_is_escaped(self):
        evil = '</script><script>alert(1)</script>'
        self._rx(self._visit(4), diagnosis='<img src=x onerror=alert(2)>', meds=[evil])
        resp, data = self._data()
        html = resp.content.decode()
        self.assertNotIn('<script>alert(1)</script>', html)
        self.assertNotIn('<img src=x onerror=alert(2)>', html)
        self.assertEqual(data[0]['prescription']['medicines'][0]['drug_name'], evil)  # data intact

    def test_hindi_and_unicode_text_round_trips(self):
        self._rx(self._visit(4), diagnosis='बुखार', meds=['Syp Crocin 250mg/5ml – ½ चम्मच'],
                 advice='गुनगुना पानी पिएं')
        resp, data = self._data()
        rx = data[0]['prescription']
        self.assertEqual(rx['diagnosis'], 'बुखार')
        self.assertEqual(rx['advice'], 'गुनगुना पानी पिएं')
        self.assertContains(resp, 'बुखार')

    def test_more_than_three_medicines_shows_more_chip(self):
        self._rx(self._visit(4), meds=['M1', 'M2', 'M3', 'M4', 'M5'])
        resp, _ = self._data()
        self.assertContains(resp, '+2 more')

    def test_three_or_fewer_medicines_no_more_chip(self):
        self._rx(self._visit(4), meds=['M1', 'M2', 'M3'])
        resp, _ = self._data()
        self.assertNotContains(resp, 'more</span>')

    def test_days_ago_label(self):
        self._rx(self._visit(1), meds=['Tab A'])
        resp, data = self._data()
        self.assertEqual(data[0]['days_ago'], 1)
        self.assertContains(resp, '· yesterday')

    # ── Save ────────────────────────────────────────────────────
    def _save(self, rx):
        return self.client.post(
            f'/rx/save/{self.today_visit.id}/',
            data=json.dumps({'raw_clinical_note': '', 'prescription': rx}),
            content_type='application/json',
        )

    def test_repeat_then_remove_and_add_medicines(self):
        self._rx(self._visit(30), meds=['Tab Old A', 'Tab Old B'])
        _, data = self._data()
        rx = data[0]['prescription']
        rx['medicines'] = [rx['medicines'][1], {'drug_name': 'Tab New C', 'dosage': '0-0-1',
                           'frequency': 'At night', 'duration': '10 days', 'route': '', 'notes': ''}]
        self.assertTrue(self._save(rx).json()['ok'])
        saved = Prescription.objects.get(visit=self.today_visit)
        self.assertEqual(list(saved.medicines.values_list('drug_name', flat=True)),
                         ['Tab Old B', 'Tab New C'])

    def test_repeat_saved_twice_does_not_duplicate(self):
        self._rx(self._visit(30), meds=['Tab A', 'Tab B'])
        _, data = self._data()
        rx = data[0]['prescription']
        self._save(rx)
        self._save(rx)
        self.assertEqual(Prescription.objects.filter(visit=self.today_visit).count(), 1)
        self.assertEqual(Prescription.objects.get(visit=self.today_visit).medicines.count(), 2)

    def test_repeat_with_no_follow_up_saves_without_date(self):
        self._rx(self._visit(30), meds=['Tab A'], follow_up_date=None)
        _, data = self._data()
        self.assertTrue(self._save(data[0]['prescription']).json()['ok'])
        self.assertIsNone(Prescription.objects.get(visit=self.today_visit).follow_up_date)

    def test_repeated_rx_counts_toward_daily_usage(self):
        from prescription.views import _get_daily_rx_count
        self._rx(self._visit(30), meds=['Tab A'])
        _, data = self._data()
        before = _get_daily_rx_count(self.clinic)
        self._save(data[0]['prescription'])
        self.assertEqual(_get_daily_rx_count(self.clinic), before + 1)

    def test_old_visit_status_and_rx_unchanged_after_repeat(self):
        old_v = self._visit(30)
        old_rx = self._rx(old_v, diagnosis='Original', meds=['Tab A'])
        _, data = self._data()
        rx = data[0]['prescription']
        rx['diagnosis'] = 'Changed today'
        self._save(rx)
        old_rx.refresh_from_db()
        old_v.refresh_from_db()
        self.assertEqual(old_rx.diagnosis, 'Original')
        self.assertEqual(old_v.status, 'done')
        self.assertEqual(old_rx.visit_id, old_v.id)
