"""Persistent printing requirements, independent of operational order status."""
import uuid

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import APIException
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Order
from .permissions import IsAdminOrVentas


class PrintVersionConflict(APIException):
    status_code = 409
    default_detail = "La nota cambió. Actualiza y vuelve a imprimir la versión vigente."


def require_order_printing(order):
    order.print_version = uuid.uuid4()
    order.print_required_at = timezone.now()
    order.printed_at = None
    order.print_postponed_at = None
    order.print_postponed_reason = ""
    order.print_postponed_by = None
    order.save(update_fields=[
        "print_version", "print_required_at", "printed_at", "print_postponed_at",
        "print_postponed_reason", "print_postponed_by",
    ])


def validate_print_version(order, version):
    if order.print_version and str(order.print_version) != str(version):
        raise PrintVersionConflict()


def print_status_payload(order):
    return {
        'printedAt': order.printed_at.isoformat() if order.printed_at else None,
        'printVersion': str(order.print_version) if order.print_version else None,
        'printRequiredAt': order.print_required_at.isoformat() if order.print_required_at else None,
        'printPostponedAt': order.print_postponed_at.isoformat() if order.print_postponed_at else None,
        'printPostponedReason': order.print_postponed_reason,
        'printPostponedBy': str(order.print_postponed_by_id) if order.print_postponed_by_id else None,
    }


class PrintPostponeSerializer(serializers.Serializer):
    printVersion = serializers.UUIDField()
    reason = serializers.CharField(max_length=500, allow_blank=False, trim_whitespace=True)


class OrderPrintQueueView(APIView):
    permission_classes = [IsAdminOrVentas]

    def get(self, request):
        orders = Order.objects.filter(
            print_version__isnull=False, printed_at__isnull=True, is_cancelled=False,
        ).exclude(operational_status=Order.OperationalStatus.RECOGIDO).select_related('quotation').order_by('print_required_at', 'pk')
        return Response([
            {'orderId': order.order_id, 'clientName': order.quotation.client_name, **print_status_payload(order)}
            for order in orders
        ])


class OrderPrintPostponeView(APIView):
    permission_classes = [IsAdminUser]

    @transaction.atomic
    def post(self, request, order_id):
        serializer = PrintPostponeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        order = get_object_or_404(Order.objects.select_for_update(), order_id=order_id)
        validate_print_version(order, serializer.validated_data['printVersion'])
        if not order.print_version or order.printed_at or order.is_cancelled or order.operational_status == Order.OperationalStatus.RECOGIDO:
            raise PrintVersionConflict('Esta nota ya no tiene una impresión pendiente.')
        order.print_postponed_at = timezone.now()
        order.print_postponed_reason = serializer.validated_data['reason']
        order.print_postponed_by = request.user
        order.save(update_fields=['print_postponed_at', 'print_postponed_reason', 'print_postponed_by'])
        return Response(print_status_payload(order))
