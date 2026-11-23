from unittest.mock import patch

from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from .models import Order, Quotation, UserProfile, set_user_role
from .tests import build_quotation_payload


class OrderPrintingTests(APITestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_user('printer-admin', is_staff=True)
        self.client.force_authenticate(self.admin)

    def create_note(self):
        response = self.client.post('/api/orders/', build_quotation_payload(), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def queue(self):
        response = self.client.get('/api/orders/print-queue/')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def test_new_note_requires_printing_and_legacy_notes_are_excluded(self):
        legacy = Order.objects.create(quotation=Quotation.objects.create(client_name='Legacy'))
        note = self.create_note()
        self.assertTrue(note['printVersion'])
        self.assertTrue(note['printRequiredAt'])
        self.assertIsNone(note['printedAt'])
        self.assertEqual([row['orderId'] for row in self.queue()], [note['orderId']])
        legacy.refresh_from_db()
        self.assertIsNone(legacy.print_version)

    def test_confirmation_requires_printing_but_imported_note_does_not(self):
        from .services import create_order_from_imported_note
        from .serializers import QuotationNoteSerializer
        draft = self.client.post('/api/quotations/', build_quotation_payload(), format='json').data
        response = self.client.post(f"/api/quotations/{draft['quotationId']}/confirm/", {}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(response.data['printVersion'])
        serializer = QuotationNoteSerializer(data=build_quotation_payload())
        serializer.is_valid(raise_exception=True)
        imported = create_order_from_imported_note(serializer.validated_data)
        self.assertIsNone(imported.print_version)

    def test_admin_can_postpone_with_reason_without_marking_printed(self):
        note = self.create_note()
        url = f"/api/orders/{note['orderId']}/print-postpone/"
        empty = self.client.post(url, {'printVersion': note['printVersion'], 'reason': '   '}, format='json')
        self.assertEqual(empty.status_code, 400)
        response = self.client.post(url, {'printVersion': note['printVersion'], 'reason': '  Sin papel  '}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(response.data['printedAt'])
        row = self.queue()[0]
        self.assertEqual(row['printPostponedReason'], 'Sin papel')
        self.assertTrue(row['printPostponedAt'])
        self.assertTrue(row['printPostponedBy'])
        order = Order.objects.get(order_id=note['orderId'])
        self.assertEqual(order.print_postponed_by, self.admin)

    def test_sales_can_print_but_cannot_postpone_and_drivers_cannot_access_queue(self):
        note = self.create_note()
        sales = get_user_model().objects.create_user('sales')
        set_user_role(sales, UserProfile.Role.VENTAS)
        self.client.force_authenticate(sales)
        self.assertEqual(len(self.queue()), 1)
        response = self.client.post(f"/api/orders/{note['orderId']}/print-postpone/", {'printVersion': note['printVersion'], 'reason': 'Falla'}, format='json')
        self.assertEqual(response.status_code, 403)
        printed = self.client.post(f"/api/orders/{note['orderId']}/print-status/", {'printVersion': note['printVersion']}, format='json')
        self.assertEqual(printed.status_code, 200, printed.data)
        self.assertEqual(self.queue(), [])
        set_user_role(sales, UserProfile.Role.CHOFER)
        self.client.force_authenticate(get_user_model().objects.get(pk=sales.pk))
        self.assertEqual(self.client.get('/api/orders/print-queue/').status_code, 403)
        self.assertEqual(self.client.post(f"/api/orders/{note['orderId']}/print-status/", {}, format='json').status_code, 403)

    def test_edit_replaces_version_and_rejects_old_or_missing_confirmation(self):
        note = self.create_note()
        url = f"/api/orders/{note['orderId']}/"
        self.client.post(url + 'print-postpone/', {'printVersion': note['printVersion'], 'reason': 'Falla'}, format='json')
        changed = self.client.put(url, build_quotation_payload(), format='json')
        self.assertEqual(changed.status_code, 200, changed.data)
        self.assertNotEqual(changed.data['printVersion'], note['printVersion'])
        self.assertIsNone(changed.data['printPostponedAt'])
        for action in ('print-status/', 'print-postpone/'):
            stale = self.client.post(url + action, {'printVersion': note['printVersion'], 'reason': 'Falla'}, format='json')
            self.assertEqual(stale.status_code, 409, stale.data)
        missing = self.client.post(url + 'print-status/', {}, format='json')
        self.assertEqual(missing.status_code, 409)
        printed = self.client.post(url + 'print-status/', {'printVersion': changed.data['printVersion']}, format='json')
        self.assertEqual(printed.status_code, 200)
        self.assertTrue(printed.data['printedAt'])
        edited = self.client.put(url, build_quotation_payload(), format='json').data
        self.assertIsNone(edited['printedAt'])
        self.assertNotEqual(edited['printVersion'], changed.data['printVersion'])

    def test_cancelled_and_archived_pending_notes_do_not_block(self):
        note = self.create_note()
        order = Order.objects.get(order_id=note['orderId'])
        order.is_cancelled = True
        order.save()
        self.assertEqual(self.queue(), [])
        order.is_cancelled = False
        order.operational_status = Order.OperationalStatus.RECOGIDO
        order.save()
        self.assertEqual(self.queue(), [])

    @patch("api.views.export_order_pdf", return_value=(b"%PDF-test", "note.pdf"))
    def test_stale_pdf_request_is_rejected(self, export_pdf):
        note = self.create_note()
        response = self.client.get(f"/api/orders/{note['orderId']}/export/pdf/?printVersion=outdated")
        self.assertEqual(response.status_code, 409)

    def test_renaming_printed_note_requires_new_print_and_same_folio_does_not(self):
        note = self.create_note()
        self.client.post(f"/api/orders/{note['orderId']}/print-status/", {'printVersion': note['printVersion']}, format='json')
        unchanged = self.client.patch(f"/api/orders/{note['orderId']}/rename/", {'newOrderId': note['orderId']}, format='json')
        self.assertEqual(unchanged.status_code, 200)
        self.assertEqual(unchanged.data['printVersion'], note['printVersion'])
        self.assertTrue(unchanged.data['printedAt'])
        renamed = self.client.patch(f"/api/orders/{note['orderId']}/rename/", {'newOrderId': '9001-26'}, format='json')
        self.assertEqual(renamed.status_code, 200, renamed.data)
        self.assertIsNone(renamed.data['printedAt'])
        self.assertNotEqual(renamed.data['printVersion'], note['printVersion'])
        self.assertEqual(self.queue()[0]['orderId'], '9001-26')
