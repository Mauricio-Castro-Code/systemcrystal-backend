from io import BytesIO
from unittest.mock import patch
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework.test import APITestCase

from .excel_exports import export_order_excel, export_order_pdf
from .models import Order, SignedOrderNote, UserProfile, set_user_role
from .tests import build_quotation_payload


class DriverNotesTests(APITestCase):
    def setUp(self):
        accounts = get_user_model().objects
        self.admin = accounts.create_user(username="admin", is_staff=True)
        self.driver = accounts.create_user(username="driver")
        self.other = accounts.create_user(username="other")
        for driver in (self.driver, self.other):
            set_user_role(driver, UserProfile.Role.CHOFER)
        self.client.force_authenticate(self.admin)
        response = self.client.post(reverse("order-list"), build_quotation_payload(), format="json")
        self.order = Order.objects.get(order_id=response.data["orderId"])
        self.order.assigned_driver = self.driver
        self.order.save()
        self.client.force_authenticate(self.driver)
        self.list_url = reverse("driver-notes")
        self.pdf = reverse("driver-note-pdf", args=[self.order.order_id])
        self.sign = reverse("driver-signature", args=[self.order.order_id])
        self.note = self.client.get(self.list_url).data[0]
        self.payload = {"name": "Laura Pérez", "revision": self.note["revision"],
                        "strokes": [[[91, 281], [226, 42], [152, 345], [871, 162]]]}

    def test_scope_and_reassignment(self):
        self.assertEqual(set(self.note), {"orderId", "clientName", "neighborhood", "revision", "signed"})
        self.assertFalse(self.note["signed"])
        for route in ("order-export-excel", "order-export-pdf", "order-detail"):
            self.assertEqual(self.client.get(reverse(route, args=[self.order.order_id])).status_code, 403)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get(self.list_url).status_code, 403)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(self.list_url).data, [])
        self.assertEqual(self.client.get(self.pdf, {"revision": self.note["revision"]}).status_code, 404)
        self.assertEqual(self.client.post(self.sign, self.payload, format="json").status_code, 404)
        self.client.force_authenticate(self.driver)
        for change in ({"is_cancelled": True}, {"office_closed": True}, {"operational_status": "RECOGIDO"},
                       {"assigned_driver": self.other}):
            Order.objects.filter(pk=self.order.pk).update(**change)
            self.assertEqual(self.client.get(self.list_url).data, [])
            self.assertEqual(self.client.post(self.sign, self.payload, format="json").status_code, 404)
            self.order.save()

    def test_invalid_or_stale_signatures(self):
        for invalid in ([], [[]], [[[1, 1]]], [[[0, 1], [9999, 0]]], 'png', [[[1.2, 5]]]):
            request = dict(self.payload, strokes=invalid)
            self.assertEqual(self.client.post(self.sign, request, format="json").status_code, 400)
        self.order.quotation.save()
        self.assertEqual(self.client.post(self.sign, self.payload, format="json").status_code, 409)
        self.assertFalse(SignedOrderNote.objects.exists())

    @patch("api.excel_exports._generate_pdf")
    def test_signature_in_excel_and_pdf_is_bound_to_revision(self, generate):
        def convert(workbook, pdf, **kwargs):
            with ZipFile(workbook) as archive:
                self.assertIn("xl/media/firma.png", archive.namelist())
            self.assertIsNone(kwargs["cell_writes"])
            pdf.write_bytes(b"%PDF-signed")
        generate.side_effect = convert
        saved = self.client.post(self.sign, self.payload, format="json")
        self.assertEqual(saved.status_code, 201)
        self.assertTrue(self.client.get(self.list_url).data[0]["signed"])
        self.assertEqual(self.client.post(self.sign, self.payload, format="json").status_code, 409)
        self.assertEqual(self.client.get(self.pdf, {"revision": self.note["revision"]}).content, saved.content)
        self.assertEqual(export_order_pdf(self.order)[0], saved.content)
        with ZipFile(BytesIO(export_order_excel(self.order)[0])) as z:
            self.assertIn(b"rIdFirma", z.read("xl/drawings/drawing1.xml"))
            self.assertIn(b"firma.png", z.read("xl/drawings/_rels/drawing1.xml.rels"))
        self.client.force_authenticate(self.admin)
        archive = self.client.get(reverse("active-orders-export-excel"))
        with ZipFile(BytesIO(b"".join(archive.streaming_content))) as bundle:
            self.assertEqual(bundle.read(bundle.namelist()[0]), export_order_excel(self.order)[0])
        self.client.force_authenticate(self.driver)
        self.assertEqual(generate.call_count, 1)
        self.order.quotation.freight = 300
        self.order.quotation.save()
        self.assertFalse(self.client.get(self.list_url).data[0]["signed"])
        self.assertEqual(SignedOrderNote.objects.count(), 1)
