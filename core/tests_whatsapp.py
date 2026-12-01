"""Send OPD fee receipts and medicine bills on WhatsApp via signed share links."""
from decimal import Decimal
from urllib.parse import unquote

from django.test import TestCase, Client
from django.utils import timezone

from core.whatsapp import (
    display_number, make_share_token, read_share_token, whatsapp_link, whatsapp_number,
)
from pharmacy.models import PharmacyBill
from prescription.tests import make_clinic_and_user
from reception.models import Patient, Visit


class WhatsappNumberTest(TestCase):
    def test_valid_formats(self):
        for raw in ['9876543210', '+91 98765 43210', '919876543210', '09876543210', '98765-43210']:
            self.assertEqual(whatsapp_number(raw), '919876543210', raw)

    def test_invalid_numbers_give_empty(self):
        for raw in ['', None, '12345', '0000000000', '5876543210', '98765432101234', 'abc', '022 2345 6789']:
            self.assertEqual(whatsapp_number(raw), '', raw)

    def test_display_number(self):
        self.assertEqual(display_number('9876543210'), '98765 43210')
        self.assertEqual(display_number('123'), '')

    def test_link_has_number_and_encoded_text(self):
        url = whatsapp_link('9876543210', 'Hi & bye\nLine 2 ₹300')
        self.assertTrue(url.startswith('https://wa.me/919876543210?text='))
        self.assertEqual(unquote(url.split('text=')[1]), 'Hi & bye\nLine 2 ₹300')
        self.assertEqual(whatsapp_link('123', 'x'), '')


class ShareTokenTest(TestCase):
    def test_round_trip(self):
        self.assertEqual(read_share_token('opd_receipt', make_share_token('opd_receipt', 'abc')), 'abc')

    def test_tampered_or_wrong_kind_rejected(self):
        t = make_share_token('pharmacy_bill', 5)
        self.assertIsNone(read_share_token('pharmacy_bill', t.replace('5:', '6:', 1)))
        self.assertIsNone(read_share_token('opd_receipt', t))   # bill token can't open a receipt
        self.assertIsNone(read_share_token('pharmacy_bill', 'garbage'))
        self.assertIsNone(read_share_token('pharmacy_bill', ''))


class _Base(TestCase):
    def setUp(self):
        self.clinic, self.user = make_clinic_and_user('wadoc', 'WA Clinic')
        self.client = Client()
        self.client.login(username='wadoc', password='testpass')
        self.patient = Patient.objects.create(clinic=self.clinic, full_name='Sunita Devi', phone='9876543210')
        self.visit = Visit.objects.create(
            patient=self.patient, clinic=self.clinic, token_number=3, status='done',
            consultation_fee=Decimal('300'), fee_receipt_number='OPD-0142',
            fee_paid_at=timezone.now(), payment_mode='upi',
        )


class OpdReceiptWhatsappTest(_Base):
    def _page(self):
        resp = self.client.get(f'/visit/{self.visit.id}/opd-receipt/')
        self.assertEqual(resp.status_code, 200)
        return resp

    def test_button_opens_patient_chat_with_message_and_link(self):
        resp = self._page()
        url = resp.context['wa_url']
        self.assertTrue(url.startswith('https://wa.me/919876543210?text='))
        text = unquote(url.split('text=')[1])
        for part in ['Dear Sunita Devi', '*WA Clinic*', '*OPD-0142*', '*₹300*', '(UPI)', '/share/receipt/']:
            self.assertIn(part, text)
        self.assertContains(resp, 'Send on WhatsApp')
        self.assertContains(resp, '98765 43210')

    def test_waived_fee_message(self):
        Visit.objects.filter(pk=self.visit.pk).update(payment_mode='waived', consultation_fee=0)
        text = unquote(self._page().context['wa_url'].split('text=')[1])
        self.assertIn('Consultation fee: *Waived*', text)
        self.assertNotIn('₹', text)

    def test_no_valid_phone_shows_add_number_hint(self):
        Patient.objects.filter(pk=self.patient.pk).update(phone='12345')
        resp = self._page()
        self.assertEqual(resp.context['wa_url'], '')
        self.assertNotContains(resp, 'id="wa-send-btn"')
        self.assertContains(resp, 'Add mobile number')

    def test_public_link_opens_without_login_and_hides_staff_buttons(self):
        link = unquote(self._page().context['wa_url'].split('text=')[1]).split('\n')[-3]
        path = link.split('testserver')[1]
        resp = Client().get(path)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'OPD-0142')
        self.assertContains(resp, 'Sunita Devi')
        self.assertContains(resp, 'Print / Save PDF')
        for staff_only in ['Edit Fee', 'Dashboard', 'Send on WhatsApp', 'Add mobile number']:
            self.assertNotContains(resp, staff_only)
        self.assertEqual(resp['X-Robots-Tag'], 'noindex, nofollow')

    def test_public_link_tampered_or_unknown_is_404(self):
        token = make_share_token('opd_receipt', self.visit.pk)
        self.assertEqual(Client().get(f'/share/receipt/{token[:-2]}xx/').status_code, 404)
        self.assertEqual(Client().get('/share/receipt/not-a-token/').status_code, 404)
        fake = make_share_token('opd_receipt', '00000000-0000-0000-0000-000000000000')
        self.assertEqual(Client().get(f'/share/receipt/{fake}/').status_code, 404)
        bad_uuid = make_share_token('opd_receipt', 'not-a-uuid')
        self.assertEqual(Client().get(f'/share/receipt/{bad_uuid}/').status_code, 404)

    def test_public_link_404_when_fee_not_collected(self):
        Visit.objects.filter(pk=self.visit.pk).update(fee_receipt_number='')
        token = make_share_token('opd_receipt', self.visit.pk)
        self.assertEqual(Client().get(f'/share/receipt/{token}/').status_code, 404)

    def test_staff_receipt_page_still_needs_login(self):
        resp = Client().get(f'/visit/{self.visit.id}/opd-receipt/')
        self.assertEqual(resp.status_code, 302)


class BillWhatsappTest(_Base):
    def setUp(self):
        super().setUp()
        self.bill = PharmacyBill.objects.create(
            visit=self.visit, clinic=self.clinic, bill_number='BILL-20261201-0007',
            subtotal=Decimal('450'), final_amount=Decimal('427.50'),
        )

    def _page(self):
        resp = self.client.get(f'/pharmacy/bill/{self.bill.pk}/')
        self.assertEqual(resp.status_code, 200)
        return resp

    def test_button_opens_patient_chat_with_message_and_link(self):
        resp = self._page()
        text = unquote(resp.context['wa_url'].split('text=')[1])
        self.assertTrue(resp.context['wa_url'].startswith('https://wa.me/919876543210?text='))
        for part in ['Dear Sunita Devi', '*WA Clinic*', '*BILL-20261201-0007*', '*₹427.50*', '/pharmacy/share/bill/']:
            self.assertIn(part, text)
        self.assertContains(resp, 'Send on WhatsApp')
        self.assertNotContains(resp, 'Attach the PDF from your Downloads')   # old flow gone

    def test_no_valid_phone_hint(self):
        Patient.objects.filter(pk=self.patient.pk).update(phone='0000000000')
        resp = self._page()
        self.assertNotContains(resp, 'id="wa-send-btn"')
        self.assertContains(resp, 'Add mobile number')

    def test_public_bill_link_read_only(self):
        token = make_share_token('pharmacy_bill', self.bill.pk)
        resp = Client().get(f'/pharmacy/share/bill/{token}/')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'BILL-20261201-0007')
        self.assertContains(resp, 'Save as PDF')
        for staff_only in ['Return Medicines', 'Edit / Re-dispense', '← Pharmacy', 'Send on WhatsApp']:
            self.assertNotContains(resp, staff_only)

    def test_public_bill_link_tampered_or_deleted_is_404(self):
        token = make_share_token('pharmacy_bill', self.bill.pk)
        self.assertEqual(Client().get(f'/pharmacy/share/bill/{token}x/').status_code, 404)
        receipt_token = make_share_token('opd_receipt', self.bill.pk)
        self.assertEqual(Client().get(f'/pharmacy/share/bill/{receipt_token}/').status_code, 404)
        self.bill.delete()
        self.assertEqual(Client().get(f'/pharmacy/share/bill/{token}/').status_code, 404)

    def test_other_clinic_staff_cannot_open_bill_page(self):
        make_clinic_and_user('wadoc2', 'Other Clinic')
        c = Client()
        c.login(username='wadoc2', password='testpass')
        self.assertEqual(c.get(f'/pharmacy/bill/{self.bill.pk}/').status_code, 404)
