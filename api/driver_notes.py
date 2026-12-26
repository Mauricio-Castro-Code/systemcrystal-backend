from django.db import transaction
from django.db.models import F, Prefetch, Q
from .logistics import driver_pickups
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from .excel_exports import ExcelTemplateExportError, render_order_documents
from .models import Order, SignedOrderNote
from .note_signatures import SignatureSerializer, note_revision, signature_png
from .permissions import LogisticsEnabled, IsChofer
from .services import update_order_statuses
from .throttling import DatabaseRateThrottle


class NoteConflict(APIException):
    status_code = 409
    default_detail = "La nota cambió. Vuelve a abrirla antes de firmar."


def assigned_notes(user):
    return Order.objects.select_related("quotation").filter(
        assigned_driver=user, is_cancelled=False, office_closed=False,
    ).exclude(operational_status=Order.OperationalStatus.RECOGIDO)


def driver_note(order):
    revision = note_revision(order)
    return {
        "orderId": order.order_id,
        "clientName": order.quotation.client_name,
        "neighborhood": order.quotation.neighborhood,
        "revision": revision,
        "signed": any(note.revision == revision for note in order.signed_notes.all()),
    }


class DriverNotesView(APIView):
    permission_classes = [LogisticsEnabled, IsChofer]

    def get(self, request):
        orders = assigned_notes(request.user).prefetch_related(
            Prefetch("signed_notes", queryset=SignedOrderNote.objects.only("order_id", "revision")),
        ).order_by(F("quotation__delivery_date").asc(nulls_last=True), "order_id")
        if request.query_params.get('services') == '1':
            notes = [dict(driver_note(o), deliveryDate=o.quotation.delivery_date,
                          delivered=o.operational_status == 'ENTREGADO') for o in orders]
            notes.extend(driver_pickups(request.user))
            return Response(notes, headers={"Cache-Control": "private, no-store"})
        return Response([driver_note(order) for order in orders],
                        headers={"Cache-Control": "private, no-store"})


def assigned_version(user, order_id, revision, *, lock=False, viewing=False):
    query = assigned_notes(user)
    if viewing:
        query = Order.objects.select_related('quotation').filter(
            Q(assigned_driver=user) | Q(pickup__driver=user),
            is_cancelled=False, office_closed=False,
        ).exclude(operational_status='RECOGIDO')
    if lock:
        query = query.select_for_update()
    order = get_object_or_404(query, order_id=order_id)
    if note_revision(order) != revision:
        raise NoteConflict()
    return order


def render_note(order, signature=None):
    try:
        return render_order_documents(order, signature=signature)
    except (FileNotFoundError, ExcelTemplateExportError) as exc:
        raise ValidationError("No se pudo generar la nota. Intenta nuevamente.") from exc


class DriverNotePdfView(APIView):
    permission_classes = [LogisticsEnabled, IsChofer]
    throttle_classes = [DatabaseRateThrottle]
    throttle_scope = "document_export"

    def get(self, request, order_id):
        revision = request.query_params.get("revision")
        order = assigned_version(request.user, order_id, revision, viewing=True)
        doc = render_note(order)
        assigned_version(request.user, order_id, revision, viewing=True)
        response = HttpResponse(doc.pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = f'inline; filename="{doc.pdf_filename}"'
        response["Cache-Control"] = "private, no-store"
        return response


class DriverSignatureView(APIView):
    permission_classes = [LogisticsEnabled, IsChofer]
    throttle_classes = [DatabaseRateThrottle]
    throttle_scope = "document_export"

    def post(self, request, order_id):
        serializer = SignatureSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        revision = data["revision"]
        order = assigned_version(request.user, order_id, revision)
        if order.signed_notes.filter(revision=revision).exists():
            raise NoteConflict("Esta nota ya fue firmada.")
        # Render outside the transaction. Recheck ownership and version under lock
        # before committing, including when two devices sign concurrently.
        png = signature_png(data["name"], data["strokes"])
        doc = render_note(order, png)
        with transaction.atomic():
            order = assigned_version(request.user, order_id, revision, lock=True)
            if order.signed_notes.filter(revision=revision).exists():
                raise NoteConflict("Esta nota ya fue firmada.")
            SignedOrderNote.objects.create(
                order=order, revision=revision, driver=request.user, received_by=data["name"],
                excel=doc.excel_bytes, pdf=doc.pdf_bytes,
            )
            update_order_statuses(
                order,
                operational_status=Order.OperationalStatus.ENTREGADO,
                changed_by=request.user,
                comment="Entrega confirmada con la firma del cliente.",
            )
        return HttpResponse(doc.pdf_bytes, status=201, content_type="application/pdf",
                            headers={"Cache-Control": "private, no-store"})
