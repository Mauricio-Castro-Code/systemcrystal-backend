from django.test import override_settings
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase
from .models import Order, Pickup, set_user_role, UserProfile
from .tests import build_quotation_payload


@override_settings(LOGISTICS_ENABLED=True)
class LogisticsTests(APITestCase):
    def setUp(self):
        users = get_user_model().objects
        self.office = users.create_user('ventas')
        self.a = users.create_user('Armando')
        self.b = users.create_user('Luis')
        for driver in (self.a, self.b):
            set_user_role(driver, UserProfile.Role.CHOFER)
        self.client.force_authenticate(users.create_user('admin', is_staff=True))
        response = self.client.post(reverse('order-list'), build_quotation_payload(), format='json')
        self.order = Order.objects.get(order_id=response.data['orderId'])
        self.board = reverse('logistics')
        self.url = reverse('pickup', args=[self.order.order_id])
        self.notes = reverse('driver-notes') + '?services=1'
        for kind, user in [('delivery', self.a), ('pickup', self.b)]:
            self.client.force_authenticate(self.office)
            response = self.client.post(self.board, dict(kind=kind, orders=[self.order.order_id],
                                                         driver=user.pk), format='json')
            self.assertEqual(response.status_code, 204)
        self.client.force_authenticate(self.b)
        self.row = self.client.get(self.notes).data[0]
        self.item = self.row['items'][0]

    def change(self, user, action, status=204, **kwargs):
        self.client.force_authenticate(user)
        body = dict(revision=self.row['revision'], version=self.row['version'], action=action, **kwargs)
        response = self.client.post(self.url, body, format='json')
        self.assertEqual(response.status_code, status, response.data)
        if status == 204:
            self.row['version'] += 1

    def deliver(self):
        self.order.refresh_from_db()
        self.order.operational_status = 'ENTREGADO'
        self.order.save()

    def test_independent_assignment_and_failed_pickup(self):
        self.assertEqual(self.client.get(self.board).status_code, 403)
        self.assertTrue(self.row['pickup'])
        self.assertEqual(self.client.post(reverse('driver-signature', args=[self.order.order_id]),
            dict(revision=self.row['revision'], name='Ana', strokes=[[[10,10],[150,150],[300,80]]]),
            format='json').status_code, 404)
        self.change(self.b, 'complete', 400)
        self.deliver()
        self.assertEqual(self.order.assigned_driver, self.a)
        self.change(self.a, 'complete', 403)
        self.change(self.b, 'failed', comment='No abrieron')
        self.change(self.b, 'complete', 400)
        self.change(self.office, 'reschedule', date=timezone.localdate().isoformat())
        self.change(self.b, 'complete')
        self.order.refresh_from_db()
        self.assertEqual(self.order.operational_status, 'RECOGIDO')
        self.assertTrue(self.order.pickup.resolved)

    def test_agenda_revision_changes_and_collected_note_leaves_active_panel(self):
        self.client.force_authenticate(self.office)
        url = self.board + '?since='
        first = self.client.get(url).data
        self.assertEqual(self.client.get(url + first['stamp']).status_code, 204)
        self.deliver()
        self.assertTrue(self.client.get(url + first['stamp']).data['rows'][0]['delivered'])
        self.change(self.b, 'complete')
        self.client.force_authenticate(self.office)
        self.assertNotIn(self.order.order_id, self.client.get(reverse('order-deliveries') + '?sync=1').data)

    def test_incident_payments_and_permissions(self):
        self.deliver()
        issue = dict(id=self.item['id'], reason='Daño', quantity=1)
        self.change(self.b, 'report', 400, issues=[dict(issue, quantity=999)])
        self.change(self.b, 'report', issues=[issue])
        self.change(self.b, 'authorize', 403, amount='50')
        self.change(self.b, 'pay', 400, amount='50')
        self.change(self.office, 'authorize', amount='850')
        self.change(self.b, 'pay', amount='500')
        self.change(self.b, 'pay', 400, amount='5')
        self.change(self.office, 'resolve', 400)
        self.change(self.office, 'pay', 400, amount='351')
        self.change(self.office, 'pay', amount='350')
        self.row['version'] -= 1
        self.change(self.office, 'pay', 409, amount='350')
        self.row['version'] += 1
        self.change(self.office, 'resolve')
        row = self.client.get(self.board).data[0]
        self.assertEqual(row['balance'], '0.00')
        self.assertTrue(row['resolved'])
        self.assertEqual(len([e for e in row['history'] if e['action']=='Cobro']), 2)
