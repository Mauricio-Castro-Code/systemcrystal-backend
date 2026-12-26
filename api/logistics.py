from decimal import Decimal
from hashlib import sha256

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Max, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Order, Pickup, UserProfile, get_user_role
from .note_signatures import note_revision
from .permissions import LogisticsEnabled, IsAdminOrVentas, IsChofer
from .services import assign_order_driver, update_order_statuses


def label(user):
    return (user.get_full_name() or user.username) if user else ''


def task(order, *, office=False):
    q = order.quotation
    pickup = getattr(order, 'pickup', None)
    row = dict(orderId=order.order_id, clientName=q.client_name, neighborhood=q.neighborhood,
               revision=note_revision(order), version=pickup.version if pickup else 0,
               delivered=order.operational_status in ('ENTREGADO', 'RECOGIDO'),
               collected=order.operational_status == 'RECOGIDO', deliveryDate=q.delivery_date,
               pickupDate=(pickup and pickup.scheduled_for) or q.collection_date,
               signed=False, failed=False, issues=[], comment='', authorized=None,
               paid='0.00', balance=None, payAtOffice=False, resolved=False, history=[])
    if office:
        row.update(deliveryDriver=label(order.assigned_driver),
                   pickupDriver=label(pickup.driver) if pickup else '',
                   deliveryDriverId=order.assigned_driver_id,
                   pickupDriverId=pickup.driver_id if pickup else None)
    if pickup:
        fee = pickup.authorized
        row.update(failed=pickup.failed, issues=pickup.issues, comment=pickup.comment,
                   authorized=str(fee) if fee is not None else None,
                   paid=str(pickup.paid), balance=str(fee - pickup.paid) if fee is not None else None,
                   payAtOffice=pickup.pay_at_office, resolved=pickup.resolved,
                   history=pickup.history if office else [])
    if not office and not row['collected']:
        row['items'] = [dict(id=i.pk, name=i.equipment, quantity=i.quantity)
                        for i in q.equipment_items.all() if i.quantity]
    return row


def driver_pickups(user):
    rows = Order.objects.filter(pickup__driver=user, is_cancelled=False).filter(
        Q(office_closed=False, pickup__collected_at=None) & ~Q(operational_status='RECOGIDO')
        | Q(pickup__collected_at__date=timezone.localdate())
        | Q(pickup__resolved=False, pickup__collected_at__isnull=False)
    ).select_related('pickup', 'quotation').prefetch_related('quotation__equipment_items')
    return [dict(task(order), pickup=True) for order in rows]


class Assignment(serializers.Serializer):
    kind = serializers.ChoiceField(choices=['delivery', 'pickup'])
    orders = serializers.ListField(child=serializers.CharField(max_length=20), min_length=1, max_length=200)
    driver = serializers.IntegerField(allow_null=True, min_value=1)


class LogisticsView(APIView):
    permission_classes = [LogisticsEnabled, IsAdminOrVentas]

    def get(self, request):
        rows = Order.objects.filter(
            Q(is_cancelled=False, office_closed=False) & ~Q(operational_status='RECOGIDO')
            | Q(pickup__collected_at__isnull=False)
        ).select_related('pickup__driver', 'assigned_driver', 'quotation').order_by('order_id')
        headers = {'Cache-Control': 'private, no-store'}
        if 'since' in request.query_params:
            # Check for changes before fetching equipment, customer data or payment history.
            stamp = rows.aggregate(Count('pk'), Max('updated_at'), Max('pickup__updated_at'),
                                   Max('quotation__updated_at'), Max('pk'))
            revision = sha256(repr(stamp).encode()).hexdigest()
            if request.query_params['since'] == revision:
                return Response(status=204, headers=headers)
            return Response({'stamp': revision, 'rows': [task(o, office=True) for o in rows]}, headers=headers)
        return Response([task(o, office=True) for o in rows], headers=headers)

    @transaction.atomic
    def post(self, request):
        form = Assignment(data=request.data)
        form.is_valid(raise_exception=True)
        data = form.validated_data
        driver = None
        if data['driver']:
            driver = get_object_or_404(get_user_model(), pk=data['driver'], is_active=True,
                                       profile__role=UserProfile.Role.CHOFER)
        orders = list(Order.objects.select_for_update().filter(
            order_id__in=data['orders'], is_cancelled=False, office_closed=False
        ).exclude(operational_status='RECOGIDO').order_by('pk'))
        if len(orders) != len(data['orders']):
            raise ValidationError('Alguna nota ya no está activa. Actualiza la lista.')
        for order in orders:
            if data['kind'] == 'delivery':
                if order.operational_status == 'ENTREGADO':
                    raise ValidationError('La entrega ya se realizó.')
                assign_order_driver(order, driver=driver, changed_by=request.user)
            else:
                pickup, _ = Pickup.objects.get_or_create(order=order)
                if pickup.collected_at:
                    raise ValidationError('La recolección ya se realizó.')
                pickup.driver = driver
                record(pickup, request.user, 'Asignación', driver=label(driver))
        return Response(status=204)


def record(pickup, user, action, **details):
    pickup.history.append(dict(action=action, by=label(user), user=user.pk,
                               at=timezone.now().isoformat(), **details))
    pickup.version += 1
    pickup.save()


class Issue(serializers.Serializer):
    id = serializers.IntegerField(min_value=1)
    reason = serializers.ChoiceField(choices=['Faltante', 'Daño'])
    quantity = serializers.IntegerField(min_value=1)


class Change(serializers.Serializer):
    action = serializers.ChoiceField(choices=['complete', 'report', 'failed', 'reschedule',
                                              'authorize', 'pay', 'defer', 'resolve'])
    version = serializers.IntegerField(min_value=0)
    revision = serializers.CharField(max_length=64)
    comment = serializers.CharField(max_length=600, allow_blank=True, default='')
    issues = Issue(many=True, required=False, allow_empty=False)
    date = serializers.DateField(required=False)
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal('0'), required=False)


def collect(order, pickup, user, data):
    if pickup.collected_at or pickup.failed or order.operational_status != 'ENTREGADO' or order.office_closed:
        raise ValidationError('La nota debe estar entregada y pendiente de recolección.')
    pickup.comment = data['comment']
    if data['action'] == 'failed':
        if not pickup.comment:
            raise ValidationError('Indica por qué no se pudo recoger.')
        pickup.failed = True
        record(pickup, user, 'No se pudo recoger', comment=pickup.comment)
        return
    if data['action'] == 'report':
        if not data.get('issues'):
            raise ValidationError('Selecciona los artículos afectados.')
        items = {i.pk: i for i in order.quotation.equipment_items.all()}
        remaining = {pk: i.quantity for pk, i in items.items()}
        for item in data['issues']:
            pk = item['id']
            if remaining.get(pk, 0) < item['quantity']:
                raise ValidationError('Verifica los artículos y las cantidades de la nota.')
            remaining[pk] -= item['quantity']
            pickup.issues.append(dict(item, name=items[pk].equipment))
    pickup.collected_at = timezone.now()
    pickup.resolved = not pickup.issues
    update_order_statuses(order, operational_status='RECOGIDO', changed_by=user,
                          comment='Recolección con incidencia' if pickup.issues else 'Recolección completa')
    record(pickup, user, 'Recogido con incidencia' if pickup.issues else 'Recogido')


def settle(pickup, user, data, driver):
    if not pickup.issues or pickup.resolved:
        raise ValidationError('No hay una incidencia abierta.')
    action = data['action']
    amount = data.get('amount')
    if action == 'authorize':
        if amount is None or amount < pickup.paid:
            raise ValidationError('El importe no puede ser menor a lo cobrado.')
        pickup.authorized = amount
        record(pickup, user, 'Autorización', amount=str(amount))
        return
    if pickup.authorized is None:
        raise ValidationError('Oficina debe autorizar el importe.')
    due = pickup.authorized - pickup.paid
    if action == 'resolve':
        if due:
            raise ValidationError('Queda saldo pendiente.')
        pickup.resolved = True
        record(pickup, user, 'Resuelta')
        return
    if not due or (driver and pickup.pay_at_office):
        raise ValidationError('No hay saldo disponible para ese cobro.')
    if action == 'defer':
        pickup.pay_at_office = True
        record(pickup, user, 'Pago pendiente en oficina')
    elif action == 'pay':
        if not amount or amount > due:
            raise ValidationError('El pago debe ser positivo y no superar el saldo.')
        pickup.paid += amount
        pickup.pay_at_office = pickup.paid < pickup.authorized
        record(pickup, user, 'Cobro', amount=str(amount), driver=driver)


class PickupView(APIView):
    permission_classes = [LogisticsEnabled, IsAdminOrVentas | IsChofer]

    @transaction.atomic
    def post(self, request, order_id):
        form = Change(data=request.data)
        form.is_valid(raise_exception=True)
        data = form.validated_data
        action = data['action']
        driver = get_user_role(request.user) == UserProfile.Role.CHOFER
        driver_actions = ('complete', 'report', 'failed', 'defer', 'pay')
        if action not in (driver_actions if driver else ('authorize', 'resolve', 'reschedule', 'pay')):
            raise PermissionDenied()
        order = get_object_or_404(Order.objects.select_for_update().select_related('quotation'), order_id=order_id)
        pickup = Pickup.objects.select_for_update().filter(order=order).first()
        if driver and (not pickup or pickup.driver_id != request.user.pk or order.is_cancelled):
            raise PermissionDenied()
        if not pickup:
            if action != 'reschedule':
                raise ValidationError('No hay recolección.')
            pickup = Pickup(order=order)
        if pickup.version != data['version'] or note_revision(order) != data['revision']:
            return Response({'detail': 'La nota cambió. Revisa el saldo y vuelve a intentar.'}, status=409)
        if action == 'reschedule':
            date = data.get('date')
            if (pickup.collected_at or order.operational_status == 'RECOGIDO' or order.office_closed
                    or order.is_cancelled or not date or date < timezone.localdate()
                    or (order.quotation.delivery_date and date < order.quotation.delivery_date)):
                raise ValidationError('Revisa la fecha y el estado de la nota.')
            pickup.scheduled_for = date
            pickup.failed = False
            pickup.comment = ''
            record(pickup, request.user, 'Reprogramación', date=date.isoformat())
        elif action in ('complete', 'report', 'failed'):
            collect(order, pickup, request.user, data)
        else:
            settle(pickup, request.user, data, driver)
        return Response(status=204)
