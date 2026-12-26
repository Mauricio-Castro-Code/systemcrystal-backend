from __future__ import annotations

from .order_printing import print_status_payload, validate_print_version, require_order_printing

import re
from collections import defaultdict
from datetime import date as calendar_date
from datetime import datetime, time, timedelta
from decimal import Decimal

from .authentication import ExpiringTokenAuthentication, get_login_token
from .inventory_analytics import InventoryAnalyticsResolver

from django.conf import settings
from django.contrib.auth import authenticate, get_user_model
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import prefetch_related_objects
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.utils.dateparse import parse_date
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import (
    AuthenticationFailed,
    NotFound,
    PermissionDenied,
    ValidationError,
)
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from .throttling import DatabaseRateThrottle
from rest_framework.views import APIView

from .client_directory import (
    build_client_directory_entries,
    build_client_profile,
    resolve_client_group_by_code,
    select_primary_client,
)
from .excel_exports import (
    ExcelTemplateExportError,
    export_order_excel,
    export_order_pdf,
    export_quotation_excel,
    export_quotation_pdf,
)
from .models import (
    Client,
    ClientAddress,
    FolioUnavailableError,
    FreightZone,
    InventoryProduct,
    Order,
    OrderExtraCost,
    Quotation,
    RouteOptimizationRun,
    UserProfile,
    get_user_role,
    order_folio_options,
    set_user_role,
)
from .note_import import NoteImportError, read_note_excel
from .permissions import IsAdminOrVentas, IsChofer
from .presenters import (
    build_dashboard_overview,
    build_driver_route,
    build_driver_route_stop,
    build_order_record,
    build_quotation_record,
    build_team_member,
    build_user_session,
)
from .route_optimization import RouteEngineError
from .serializers import (
    ClientAddressSerializer,
    ClientCreateSerializer,
    ClientUpdateSerializer,
    DriverRouteAddOrderSerializer,
    InventoryItemSerializer,
    LoginSerializer,
    OrderAssignmentSerializer,
    OrderExtraCostSerializer,
    RetainedDepositSerializer,
    ExpenseCategorySerializer,
    OrderRouteConstraintSerializer,
    OrderStatusUpdateSerializer,
    QuotationNoteSerializer,
    RegisterSerializer,
    TeamMemberCreateSerializer,
    TeamMemberUpdateSerializer,
)
from .services import (
    assign_order_driver,
    clear_order_route_constraint,
    confirm_quotation_as_order,
    create_order_from_imported_note,
    create_order_from_note,
    create_quotation_from_note,
    delete_order_and_quotation,
    run_route_optimization,
    set_order_route_constraint,
    update_order_from_note,
    update_order_statuses,
    update_quotation_from_note,
)

User = get_user_model()
def get_order_base_queryset():
    from django.db.models.expressions import OrderBy, RawSQL

    # Sort: year suffix desc (26 > 25), then folio number desc (1977 > 0001).
    # REGEXP_REPLACE strips non-digits before casting so malformed folios
    # (0578*-25, 0496--25, 0340-26-1, etc.) are handled without errors.
    # NULLIF('','') → NULL → NULLS LAST keeps them at the bottom.
    # La columna va calificada con la tabla: otras tablas unidas por select_related
    # (p. ej. api_orderrouteconstraint) también tienen order_id y sin calificar
    # Postgres falla con "column reference order_id is ambiguous".
    _year_sql = (
        'CAST(NULLIF(REGEXP_REPLACE(SPLIT_PART("api_order"."order_id",\'-\',2),'
        "'[^0-9]','','g'),'') AS INTEGER)"
    )
    _num_sql = (
        'CAST(NULLIF(REGEXP_REPLACE(SPLIT_PART("api_order"."order_id",\'-\',1),'
        "'[^0-9]','','g'),'') AS INTEGER)"
    )

    if connection.vendor == "sqlite":
        # SQLite interpreta el prefijo numérico de los folios heredados al convertir.
        _year_sql = "CAST(substr(api_order.order_id, instr(api_order.order_id, '-') + 1) AS INTEGER)"
        _num_sql = 'CAST("api_order"."order_id" AS INTEGER)'

    return (
        Order.objects.select_related("quotation")
        .prefetch_related("quotation__equipment_items", "workflow_events__changed_by", "extra_costs")
        .order_by(
            OrderBy(RawSQL(_year_sql, []), descending=True, nulls_last=True),
            OrderBy(RawSQL(_num_sql,  []), descending=True, nulls_last=True),
        )
    )


def request_folder_key(request):
    return (request.query_params.get("folder") or "").strip().lower()


def request_folio_strategy(request):
    value = str(request.data.get("folioStrategy") or "").strip().lower()
    return "sequential" if value == "sequential" else "fill"


def request_folio_value(request):
    """Folio explícito (hueco) elegido por el usuario; None si no aplica."""
    raw = request.data.get("folioValue")

    if raw in (None, ""):
        return None

    try:
        value = int(raw)
    except (TypeError, ValueError) as error:
        raise ValidationError({"folioValue": "Folio inválido."}) from error

    if value < 1:
        raise ValidationError({"folioValue": "Folio inválido."})

    return value


def filter_orders_by_folder(order_list, folder_key: str):
    if not folder_key or folder_key == "all":
        return order_list

    if folder_key == "por-cobrar":
        return [
            order
            for order in order_list
            if order.billing_status == Order.BillingStatus.POR_COBRAR
        ]

    if folder_key == "pagado":
        return [
            order
            for order in order_list
            if order.billing_status == Order.BillingStatus.COBRADO
        ]

    operational_folder_map = {
        "programada": Order.OperationalStatus.PROGRAMADA,
        "programadas": Order.OperationalStatus.PROGRAMADA,
        "entregado": Order.OperationalStatus.ENTREGADO,
        "entregados": Order.OperationalStatus.ENTREGADO,
        "por-recoger": Order.OperationalStatus.POR_RECOGER,
        "cliente-entrega": Order.OperationalStatus.CLIENTE_ENTREGA,
        "recogido": Order.OperationalStatus.RECOGIDO,
    }

    operational_status = operational_folder_map.get(folder_key)

    if not operational_status:
        return order_list

    return [
        order
        for order in order_list
        if order.operational_status == operational_status
    ]


def parse_iso_date_param(raw_value: str, field_name: str):
    try:
        return calendar_date.fromisoformat(raw_value)
    except ValueError as error:
        raise ValidationError(
            {field_name: "Usa el formato YYYY-MM-DD para la fecha."},
        ) from error


def resolve_dashboard_delivery_range(request):
    today = timezone.localdate()
    raw_start = (request.query_params.get("deliveryDateFrom") or "").strip()
    raw_end = (request.query_params.get("deliveryDateTo") or "").strip()

    if raw_start:
        delivery_start = parse_iso_date_param(raw_start, "deliveryDateFrom")
    elif raw_end:
        delivery_start = parse_iso_date_param(raw_end, "deliveryDateFrom")
    else:
        delivery_start = today

    if raw_end:
        delivery_end = parse_iso_date_param(raw_end, "deliveryDateTo")
    elif raw_start:
        delivery_end = delivery_start
    else:
        delivery_end = today + timedelta(days=5)

    if delivery_start > delivery_end:
        raise ValidationError(
            {
                "deliveryDateTo": (
                    "La fecha final no puede ser anterior a la fecha inicial."
                )
            },
        )

    return delivery_start, delivery_end


def resolve_user_from_identifier(identifier: str):
    normalized_identifier = identifier.strip()

    if "@" in normalized_identifier:
        return User.objects.filter(email__iexact=normalized_identifier).first()

    return User.objects.filter(username__iexact=normalized_identifier).first()


def build_name_from_email(email: str) -> str:
    local_part = email.split("@", 1)[0]
    name_parts = [part for part in re.split(r"[._-]+", local_part) if part]

    if not name_parts:
        return email

    return " ".join(part.capitalize() for part in name_parts)


def build_excel_download_response(file_bytes: bytes, filename: str) -> HttpResponse:
    response = HttpResponse(
        file_bytes,
        content_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def build_pdf_download_response(
    file_bytes: bytes,
    filename: str,
    *,
    inline: bool = False,
) -> HttpResponse:
    response = HttpResponse(file_bytes, content_type="application/pdf")
    disposition = "inline" if inline else "attachment"
    response["Content-Disposition"] = f'{disposition}; filename="{filename}"'
    return response


class HealthCheckView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        return Response({"status": "ok"})


class LoginView(APIView):
    throttle_classes = [DatabaseRateThrottle]
    throttle_scope = "login"
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        identifier = serializer.validated_data["identifier"]
        password = serializer.validated_data["password"]
        candidate = resolve_user_from_identifier(identifier)

        user = authenticate(
            request=request,
            username=candidate.username if candidate else identifier,
            password=password,
        )

        if not user:
            raise AuthenticationFailed("Credenciales invalidas.")

        token = get_login_token(user)
        return Response(build_user_session(user, token.key))


class RegisterView(APIView):
    throttle_classes = [DatabaseRateThrottle]
    throttle_scope = "register"
    permission_classes = [AllowAny]
    authentication_classes = []

    @transaction.atomic
    def post(self, request):
        serializer = RegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data["email"].strip().lower()
        password = serializer.validated_data["password"]
        registration_key = serializer.validated_data["registrationKey"].strip()

        if not settings.REGISTRATION_ACCESS_KEY or not constant_time_compare(
            registration_key, settings.REGISTRATION_ACCESS_KEY,
        ):
            raise ValidationError(
                {"registrationKey": "La clave de registro no es valida."},
            )

        if User.objects.filter(email__iexact=email).exists():
            raise ValidationError({"email": "Ya existe una cuenta con este correo."})

        if User.objects.filter(username__iexact=email).exists():
            raise ValidationError({"email": "Ya existe una cuenta con este correo."})

        user = User.objects.create_user(
            username=email,
            email=email,
            password=password,
            first_name=build_name_from_email(email),
            is_staff=True,
        )
        set_user_role(user, UserProfile.Role.ADMIN)
        token = Token.objects.create(user=user)

        return Response(
            build_user_session(user, token.key),
            status=status.HTTP_201_CREATED,
        )


class CurrentSessionView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        token_key = (
            request.auth.key
            if request.auth
            else Token.objects.get_or_create(user=request.user)[0].key
        )
        return Response(build_user_session(request.user, token_key))


class LogoutView(APIView):
    permission_classes = [IsAuthenticated]

    authentication_classes = [ExpiringTokenAuthentication]

    def post(self, request):
        if request.auth:
            request.auth.delete()

        return Response(status=status.HTTP_204_NO_CONTENT)


class TeamMemberListCreateView(APIView):
    def get_permissions(self):
        if self.request.method == "POST":
            return [IsAdminUser()]
        return [IsAdminOrVentas()]

    def get(self, request):
        users = User.objects.select_related("profile").order_by(
            "-is_staff", "first_name", "username",
        )
        return Response([build_team_member(user) for user in users])

    @transaction.atomic
    def post(self, request):
        serializer = TeamMemberCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data["email"].strip().lower()
        password = serializer.validated_data["password"]
        role = serializer.validated_data.get("role", UserProfile.Role.VENTAS)
        display_name = str(
            serializer.validated_data.get("displayName", ""),
        ).strip() or build_name_from_email(email)

        if User.objects.filter(email__iexact=email).exists() or User.objects.filter(
            username__iexact=email,
        ).exists():
            raise ValidationError({"email": "Ya existe una cuenta con este correo."})

        user = User.objects.create_user(
            username=email,
            email=email,
            password=password,
            first_name=display_name,
        )
        set_user_role(user, role)
        user.refresh_from_db()

        return Response(build_team_member(user), status=status.HTTP_201_CREATED)


class TeamMemberDetailView(APIView):
    permission_classes = [IsAdminUser]

    @transaction.atomic
    def patch(self, request, user_id: int):
        user = get_object_or_404(User, pk=user_id)
        serializer = TeamMemberUpdateSerializer(instance=user, data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        # Regla: entre administradores no se puede tocar el acceso de otro.
        target_is_other_admin = (
            user.pk != request.user.pk
            and get_user_role(user) == UserProfile.Role.ADMIN
        )

        if "displayName" in data:
            user.first_name = str(data["displayName"]).strip()

        if "isActive" in data:
            if user.pk == request.user.pk and not data["isActive"]:
                raise ValidationError(
                    {"isActive": "No puedes desactivar tu propia cuenta."},
                )
            if target_is_other_admin and not data["isActive"]:
                raise ValidationError(
                    {"isActive": "No puedes desactivar a otro administrador."},
                )
            user.is_active = bool(data["isActive"])
            if not user.is_active:
                Token.objects.filter(user=user).delete()

        user.save()

        if data.get("password"):
            if target_is_other_admin:
                raise PermissionDenied("No puedes cambiar la contraseña de otro administrador.")
            user.set_password(data["password"])
            user.save(update_fields=["password"])
            Token.objects.filter(user=user).delete()

        if "role" in data:
            if user.pk == request.user.pk and data["role"] != UserProfile.Role.ADMIN:
                raise ValidationError(
                    {"role": "No puedes quitarte a ti mismo el rol de administrador."},
                )
            if target_is_other_admin and data["role"] != UserProfile.Role.ADMIN:
                raise ValidationError(
                    {"role": "No puedes quitarle el rol de administrador a otro administrador."},
                )
            set_user_role(user, data["role"])

        user.refresh_from_db()
        return Response(build_team_member(user))

    def delete(self, request, user_id: int):
        user = get_object_or_404(User, pk=user_id)

        if user.pk == request.user.pk:
            raise ValidationError("No puedes eliminar tu propia cuenta.")

        if get_user_role(user) == UserProfile.Role.ADMIN:
            raise ValidationError("No puedes eliminar a otro administrador.")

        user.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class ClientListView(APIView):
    def get_permissions(self):
        if self.request.method == "POST":
            return [IsAdminUser()]
        return super().get_permissions()

    def get(self, request):
        return Response(build_client_directory_entries(Client.objects.all()))

    def post(self, request):
        serializer = ClientCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        client = Client.objects.create(
            client_name=data["clientName"],
            contact_person=data["clientName"],
            phone_number=data.get("phoneNumber", ""),
            email=data.get("email", ""),
        )

        return Response(
            {
                "id": client.code,
                "clientName": client.client_name,
                "phoneNumber": client.phone_number,
                "email": client.email,
                "address": client.address,
                "mergedRecords": 1,
            },
            status=status.HTTP_201_CREATED,
        )


class ClientDetailView(APIView):
    def _get_group_or_404(self, client_id: str):
        group = resolve_client_group_by_code(Client.objects.all(), client_id)
        if not group:
            raise NotFound("Cliente no encontrado.")
        return group

    def _build_response(self, group):
        client_ids = [c.pk for c in group]
        quotations = Quotation.objects.filter(client_id__in=client_ids)
        orders = Order.objects.select_related("quotation").filter(
            quotation__client_id__in=client_ids
        )
        saved = ClientAddress.objects.filter(client__in=client_ids)
        return Response(build_client_profile(group, quotations, orders, saved))

    def get(self, request, client_id: str):
        return self._build_response(self._get_group_or_404(client_id))

    def patch(self, request, client_id: str):
        if not request.user.is_staff:
            return Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)

        serializer = ClientUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        group = self._get_group_or_404(client_id)
        primary = select_primary_client(group)

        if "clientName" in data:
            primary.client_name = data["clientName"]
            primary.contact_person = data["clientName"]
        if "phoneNumber" in data:
            primary.phone_number = data["phoneNumber"]
        if "email" in data:
            primary.email = data["email"]

        primary.save()
        return self._build_response(self._get_group_or_404(client_id))


class ClientAddressListCreateView(APIView):
    permission_classes = [IsAdminUser]

    def _get_primary_or_404(self, client_id: str):
        group = resolve_client_group_by_code(Client.objects.all(), client_id)
        if not group:
            raise NotFound("Cliente no encontrado.")
        return group, select_primary_client(group)

    def _build_response(self, group):
        client_ids = [c.pk for c in group]
        quotations = Quotation.objects.filter(client_id__in=client_ids)
        orders = Order.objects.select_related("quotation").filter(
            quotation__client_id__in=client_ids
        )
        saved = ClientAddress.objects.filter(client__in=client_ids)
        return Response(build_client_profile(group, quotations, orders, saved))

    def post(self, request, client_id: str):
        serializer = ClientAddressSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        group, primary = self._get_primary_or_404(client_id)
        ClientAddress.objects.create(
            client=primary,
            address_line=data["addressLine"],
            neighborhood=data.get("neighborhood", ""),
            reference=data.get("reference", ""),
        )
        return self._build_response(group)


class ClientAddressDetailView(APIView):
    permission_classes = [IsAdminUser]

    def _get_address_or_404(self, client_id: str, addr_id: int):
        group = resolve_client_group_by_code(Client.objects.all(), client_id)
        if not group:
            raise NotFound("Cliente no encontrado.")
        client_ids = [c.pk for c in group]
        try:
            addr = ClientAddress.objects.get(pk=addr_id, client__in=client_ids)
        except ClientAddress.DoesNotExist:
            raise NotFound("Dirección no encontrada.")
        return group, addr

    def _build_response(self, group):
        client_ids = [c.pk for c in group]
        quotations = Quotation.objects.filter(client_id__in=client_ids)
        orders = Order.objects.select_related("quotation").filter(
            quotation__client_id__in=client_ids
        )
        saved = ClientAddress.objects.filter(client__in=client_ids)
        return Response(build_client_profile(group, quotations, orders, saved))

    def patch(self, request, client_id: str, addr_id: int):
        serializer = ClientAddressSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        group, addr = self._get_address_or_404(client_id, addr_id)
        addr.address_line = data["addressLine"]
        addr.neighborhood = data.get("neighborhood", "")
        addr.reference = data.get("reference", "")
        addr.save()
        return self._build_response(group)

    def delete(self, request, client_id: str, addr_id: int):
        group, addr = self._get_address_or_404(client_id, addr_id)
        addr.delete()
        return self._build_response(group)


class InventoryListCreateView(APIView):
    def get_permissions(self):
        if self.request.method == "POST":
            return [IsAdminUser()]
        return super().get_permissions()

    def get(self, request):
        serializer = InventoryItemSerializer(self.get_queryset(), many=True)
        return Response(serializer.data)

    def post(self, request):
        serializer = InventoryItemSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        inventory_item = serializer.save()

        return Response(
            InventoryItemSerializer(inventory_item).data,
            status=status.HTTP_201_CREATED,
        )

    def get_queryset(self):
        return InventoryProduct.objects.filter(is_active=True).prefetch_related("colors")


class InventoryDetailView(APIView):
    permission_classes = [IsAdminUser]

    @transaction.atomic
    def put(self, request, product_id: int):
        inventory_item = get_object_or_404(InventoryProduct.objects.select_for_update(), pk=product_id)
        if inventory_item.canonical_product_id:
            raise ValidationError({"errors": ["Este producto fue agrupado. Edita el producto principal; el alias histórico se conserva."]})
        if not inventory_item.is_active:
            raise NotFound("Este producto está inactivo.")
        serializer = InventoryItemSerializer(inventory_item, data=request.data)
        serializer.is_valid(raise_exception=True)
        updated_item = serializer.save()

        return Response(InventoryItemSerializer(updated_item).data)

    @transaction.atomic
    def delete(self, request, product_id: int):
        inventory_item = get_object_or_404(InventoryProduct.objects.select_for_update(), pk=product_id, is_active=True)
        inventory_item.is_active = False
        inventory_item.save(update_fields=["is_active", "updated_at"])
        return Response(status=status.HTTP_204_NO_CONTENT)

    def get_object(self, product_id: int) -> InventoryProduct:
        return get_object_or_404(InventoryProduct, pk=product_id, is_active=True)


class QuotationListCreateView(APIView):
    def get(self, request):
        queryset = self.get_queryset()
        resolver = InventoryAnalyticsResolver(load_colors=False)
        payload = [build_quotation_record(quotation, resolver=resolver) for quotation in queryset]
        return Response(payload)

    def post(self, request):
        serializer = QuotationNoteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        quotation = create_quotation_from_note(serializer.validated_data)

        return Response(
            build_quotation_record(quotation),
            status=status.HTTP_201_CREATED,
        )

    def get_queryset(self):
        return Quotation.objects.filter(status=Quotation.Status.DRAFT).prefetch_related(
            "equipment_items",
        )


class QuotationDetailView(APIView):
    def get_permissions(self):
        if self.request.method == "DELETE":
            return [IsAdminUser()]
        return super().get_permissions()

    def get(self, request, quotation_id: str):
        quotation = self.get_object(quotation_id)
        return Response(build_quotation_record(quotation))

    def put(self, request, quotation_id: str):
        quotation = self.get_object(quotation_id)
        serializer = QuotationNoteSerializer(data=request.data, context={"quotation": quotation})
        serializer.is_valid(raise_exception=True)
        updated_quotation = update_quotation_from_note(quotation, serializer.validated_data)

        return Response(build_quotation_record(updated_quotation))

    def delete(self, request, quotation_id: str):
        quotation = self.get_object(quotation_id)
        quotation.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def get_object(self, quotation_id: str) -> Quotation:
        queryset = Quotation.objects.filter(status=Quotation.Status.DRAFT).prefetch_related(
            "equipment_items",
        )
        return get_object_or_404(queryset, quotation_id=quotation_id)


class QuotationExcelExportView(APIView):
    throttle_classes = [DatabaseRateThrottle]
    throttle_scope = "document_export"

    def get(self, request, quotation_id: str):
        quotation = get_object_or_404(
            Quotation.objects.filter(status=Quotation.Status.DRAFT).prefetch_related(
                "equipment_items",
            ),
            quotation_id=quotation_id,
        )

        try:
            file_bytes, filename = export_quotation_excel(quotation)
        except FileNotFoundError as error:
            raise NotFound("No se encontró la plantilla del documento.") from error
        except ExcelTemplateExportError as error:
            raise ValidationError("No fue posible generar el documento.") from error

        return build_excel_download_response(file_bytes, filename)


class QuotationPdfExportView(APIView):
    throttle_classes = [DatabaseRateThrottle]
    throttle_scope = "document_export"

    def get(self, request, quotation_id: str):
        quotation = get_object_or_404(
            Quotation.objects.filter(status=Quotation.Status.DRAFT).prefetch_related(
                "equipment_items",
            ),
            quotation_id=quotation_id,
        )

        try:
            file_bytes, filename = export_quotation_pdf(quotation)
        except FileNotFoundError as error:
            raise NotFound("No se encontró la plantilla del documento.") from error
        except ExcelTemplateExportError as error:
            raise ValidationError("No fue posible generar el documento.") from error

        return build_pdf_download_response(file_bytes, filename)


class QuotationConfirmView(APIView):
    def post(self, request, quotation_id: str):
        quotation = get_object_or_404(
            Quotation.objects.prefetch_related("equipment_items"),
            quotation_id=quotation_id,
            status=Quotation.Status.DRAFT,
        )
        try:
            order = confirm_quotation_as_order(
                quotation,
                changed_by=request.user,
                folio_strategy=request_folio_strategy(request),
                folio_value=request_folio_value(request),
            )
        except FolioUnavailableError as error:
            raise ValidationError({"folioValue": str(error)}) from error

        return Response(
            build_order_record(order),
            status=status.HTTP_201_CREATED,
        )


class OrderFolioOptionsView(APIView):
    def get(self, request):
        return Response(order_folio_options())


class OrderImportView(APIView):
    throttle_classes = [DatabaseRateThrottle]
    throttle_scope = "document_import"

    """Importa una nota desde un archivo Excel (.xlsx) con la plantilla de Crystal."""

    permission_classes = [IsAdminUser]

    def post(self, request):
        upload = request.FILES.get("file")

        if upload is None:
            raise ValidationError({"file": "Adjunta un archivo de Excel (.xlsx)."})

        if not upload.name.lower().endswith(".xlsx"):
            raise ValidationError(
                {"file": "El archivo debe ser .xlsx (la plantilla de nota de Crystal)."},
            )

        if upload.size > 5 * 1024 * 1024:
            raise ValidationError({"file": "El Excel no debe superar 5 MB."})

        try:
            parsed = read_note_excel(upload)
        except NoteImportError as error:
            raise ValidationError({"file": str(error)}) from error

        note = parsed["note"]

        if not note["clientInfo"]["fullName"]:
            raise ValidationError(
                {"file": "El Excel no tiene nombre de cliente (celda B9). Revisa la nota."},
            )

        folio = parsed["folio"]

        if folio and Order.objects.filter(order_id=folio).exists():
            raise ValidationError(
                {"file": f"Ya existe una nota con el folio {folio} en el sistema."},
            )

        confirmed_at = None
        note_date = parsed["noteDate"]
        if note_date:
            confirmed_at = timezone.make_aware(
                datetime.combine(note_date, time.min),
            )

        order = create_order_from_imported_note(
            note,
            order_id=folio,
            changed_by=request.user,
            confirmed_at=confirmed_at,
        )

        refreshed_order = get_object_or_404(get_order_base_queryset(), pk=order.pk)
        return Response(
            build_order_record(refreshed_order),
            status=status.HTTP_201_CREATED,
        )


class OrderListCreateView(APIView):
    def get(self, request):
        resolver = InventoryAnalyticsResolver(load_colors=False)
        payload = [build_order_record(order, resolver=resolver) for order in self.get_queryset()]
        return Response(payload)

    def post(self, request):
        serializer = QuotationNoteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            order = create_order_from_note(
                serializer.validated_data,
                changed_by=request.user,
                folio_strategy=request_folio_strategy(request),
                folio_value=request_folio_value(request),
            )
        except FolioUnavailableError as error:
            raise ValidationError({"folioValue": str(error)}) from error

        return Response(
            build_order_record(order),
            status=status.HTTP_201_CREATED,
        )

    def get_queryset(self):
        # Excluir RECOGIDO en la BD (no en Python) evita traer y prefetchear
        # miles de notas ya archivadas solo para descartarlas despues.
        orders = list(
            get_order_base_queryset().exclude(
                operational_status=Order.OperationalStatus.RECOGIDO,
            )
        )
        folder_key = request_folder_key(self.request)
        return filter_orders_by_folder(orders, folder_key)


class OrderArchiveListView(APIView):
    def get(self, request):
        resolver = InventoryAnalyticsResolver(load_colors=False)
        payload = [build_order_record(order, resolver=resolver) for order in self.get_queryset()]
        return Response(payload)

    def get_queryset(self):
        orders = list(get_order_base_queryset().filter(
            operational_status=Order.OperationalStatus.RECOGIDO,
        ))
        folder_key = request_folder_key(self.request)
        return filter_orders_by_folder(orders, folder_key)


class OrderDetailView(APIView):
    def get_permissions(self):
        if self.request.method == "DELETE":
            return [IsAdminUser()]
        return super().get_permissions()

    def get(self, request, order_id: str):
        order = self.get_object(order_id)
        return Response(build_order_record(order))

    def put(self, request, order_id: str):
        order = self.get_object(order_id)
        serializer = QuotationNoteSerializer(data=request.data, context={"quotation": order.quotation})
        serializer.is_valid(raise_exception=True)
        updated_order = update_order_from_note(order, serializer.validated_data)

        return Response(build_order_record(updated_order))

    def delete(self, request, order_id: str):
        order = self.get_object(order_id)

        with transaction.atomic():
            delete_order_and_quotation(order)

        return Response(status=status.HTTP_204_NO_CONTENT)

    def get_object(self, order_id: str) -> Order:
        queryset = get_order_base_queryset()
        return get_object_or_404(queryset, order_id=order_id)


class OrderCancelView(APIView):
    permission_classes = [IsAdminUser]

    def post(self, request, order_id: str):
        order = get_object_or_404(get_order_base_queryset(), order_id=order_id)
        order.is_cancelled = True
        order.save(update_fields=["is_cancelled"])
        return Response({"isCancelled": True})

    def delete(self, request, order_id: str):
        order = get_object_or_404(get_order_base_queryset(), order_id=order_id)
        order.is_cancelled = False
        order.save(update_fields=["is_cancelled"])
        return Response({"isCancelled": False})


class OrderPrintStatusView(APIView):
    permission_classes = [IsAdminOrVentas]

    @transaction.atomic
    def post(self, request, order_id: str):
        order = get_object_or_404(Order.objects.select_for_update(), order_id=order_id)
        validate_print_version(order, request.data.get("printVersion"))
        order.printed_at = timezone.now()
        order.save(update_fields=["printed_at"])
        return Response(print_status_payload(order))

    @transaction.atomic
    def delete(self, request, order_id: str):
        order = get_object_or_404(Order.objects.select_for_update(), order_id=order_id)
        validate_print_version(order, request.data.get("printVersion"))
        require_order_printing(order)
        return Response(print_status_payload(order))


class OrderRenameView(APIView):
    permission_classes = [IsAdminUser]

    @transaction.atomic
    def patch(self, request, order_id: str):
        order = get_object_or_404(Order.objects.select_for_update(), order_id=order_id)
        new_order_id = str(request.data.get("newOrderId", "")).strip()

        if not new_order_id:
            raise ValidationError({"newOrderId": "El nuevo folio no puede estar vacío."})

        if len(new_order_id) > 20:
            raise ValidationError({"newOrderId": "El folio no puede tener más de 20 caracteres."})

        if new_order_id == order_id:
            return Response(build_order_record(order))

        if Order.objects.filter(order_id=new_order_id).exists():
            raise ValidationError({"newOrderId": f"Ya existe una nota con el folio {new_order_id}."})

        Order.objects.filter(pk=order.pk).update(order_id=new_order_id)
        order.refresh_from_db()
        require_order_printing(order)
        return Response(build_order_record(order))


class OrderExcelExportView(APIView):
    throttle_classes = [DatabaseRateThrottle]
    throttle_scope = "document_export"

    def get(self, request, order_id: str):
        order = get_object_or_404(get_order_base_queryset(), order_id=order_id)

        try:
            file_bytes, filename = export_order_excel(order)
        except FileNotFoundError as error:
            raise NotFound("No se encontró la plantilla del documento.") from error
        except ExcelTemplateExportError as error:
            raise ValidationError("No fue posible generar el documento.") from error

        return build_excel_download_response(file_bytes, filename)


class OrderPdfExportView(APIView):
    throttle_classes = [DatabaseRateThrottle]
    throttle_scope = "document_export"

    def get(self, request, order_id: str):
        order = get_object_or_404(get_order_base_queryset(), order_id=order_id)

        if "printVersion" in request.query_params:
            validate_print_version(order, request.query_params["printVersion"])

        try:
            file_bytes, filename = export_order_pdf(order)
        except FileNotFoundError as error:
            raise NotFound("No se encontró la plantilla del documento.") from error
        except ExcelTemplateExportError as error:
            raise ValidationError("No fue posible generar el documento.") from error

        return build_pdf_download_response(file_bytes, filename)


class OrderStatusUpdateView(APIView):
    permission_classes = [IsAuthenticated]

    # Estados operativos que un chofer puede fijar desde la calle.
    CHOFER_ALLOWED_STATUSES = {
        Order.OperationalStatus.EN_CAMINO,
        Order.OperationalStatus.ENTREGADO,
        Order.OperationalStatus.POR_RECOGER,
        Order.OperationalStatus.RECOGIDO,
    }

    def post(self, request, order_id: str):
        order = get_object_or_404(get_order_base_queryset(), order_id=order_id)
        serializer = OrderStatusUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        operational_status = serializer.validated_data.get("operationalStatus")
        billing_status = serializer.validated_data.get("billingStatus")

        # Un chofer solo puede mover el estado operativo de SUS órdenes, nunca el cobro.
        if get_user_role(request.user) == UserProfile.Role.CHOFER:
            if order.assigned_driver_id != request.user.id:
                raise PermissionDenied("Esta nota no está asignada a ti.")
            if billing_status:
                raise PermissionDenied("Un chofer no puede cambiar el estado de cobro.")
            if operational_status and operational_status not in self.CHOFER_ALLOWED_STATUSES:
                raise PermissionDenied("Estado operativo no permitido para chofer.")

        updated_order = update_order_statuses(
            order,
            operational_status=operational_status,
            billing_status=billing_status,
            changed_by=request.user,
            comment=serializer.validated_data.get("comment", ""),
        )

        refreshed_order = get_object_or_404(get_order_base_queryset(), pk=updated_order.pk)
        return Response(build_order_record(refreshed_order))


class OrderAssignmentView(APIView):
    """Admin o ventas asigna/desasigna chofer y/o ubicación de Maps a una nota."""

    permission_classes = [IsAdminOrVentas]

    def post(self, request, order_id: str):
        order = get_object_or_404(get_order_base_queryset(), order_id=order_id)
        serializer = OrderAssignmentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        assign_kwargs = {"changed_by": request.user}

        if "driverId" in data:
            driver_id = data["driverId"]
            if driver_id is None:
                assign_kwargs["driver"] = None
            else:
                driver = get_object_or_404(User, pk=driver_id)
                if get_user_role(driver) != UserProfile.Role.CHOFER:
                    raise ValidationError({"driverId": "El usuario no es un chofer."})
                assign_kwargs["driver"] = driver

        if "mapsUrl" in data:
            assign_kwargs["maps_url"] = data["mapsUrl"]

        updated_order = assign_order_driver(order, **assign_kwargs)
        refreshed_order = get_object_or_404(get_order_base_queryset(), pk=updated_order.pk)
        return Response(build_order_record(refreshed_order))


def accounting_cache_key(year, today):
    catalog_version = InventoryProduct.objects.order_by("-updated_at").values_list("updated_at", flat=True).first()
    return f"accounting_overview:v4:{year}:{today.isoformat()}:{catalog_version}"


def invalidate_order_accounting(order):
    today = timezone.localdate()
    year = (order.quotation.event_date or order.confirmed_at.date()).year
    cache.delete_many([accounting_cache_key(value, today) for value in (year, year + 1)])


class OrderExtraCostsView(APIView):
    """Lista los costos externos de una nota y permite agregar uno nuevo."""

    permission_classes = [IsAdminOrVentas]

    def get(self, request, order_id: str):
        order = get_object_or_404(get_order_base_queryset(), order_id=order_id)
        return Response(build_order_record(order))

    def post(self, request, order_id: str):
        order = get_object_or_404(Order, order_id=order_id)
        serializer = OrderExtraCostSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        OrderExtraCost.objects.create(
            order=order,
            categoria=serializer.validated_data["categoria"],
            concepto=serializer.validated_data["concepto"],
            monto=serializer.validated_data["monto"],
        )
        refreshed_order = get_object_or_404(get_order_base_queryset(), pk=order.pk)
        invalidate_order_accounting(refreshed_order)
        return Response(build_order_record(refreshed_order), status=status.HTTP_201_CREATED)

    def patch(self, request, order_id: str):
        order = get_object_or_404(get_order_base_queryset(), order_id=order_id)
        serializer = RetainedDepositSerializer(data=request.data, context={"order": order})
        serializer.is_valid(raise_exception=True)
        order.retained_deposit = serializer.validated_data["retainedDeposit"]
        order.save(update_fields=["retained_deposit"])
        invalidate_order_accounting(order)
        return Response(build_order_record(order))


class OrderExtraCostDeleteView(APIView):
    """Elimina un costo externo individual."""

    permission_classes = [IsAdminOrVentas]

    def patch(self, request, order_id: str, cost_id: int):
        order = get_object_or_404(Order, order_id=order_id)
        cost = get_object_or_404(OrderExtraCost, pk=cost_id, order=order)
        serializer = ExpenseCategorySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        cost.categoria = serializer.validated_data["categoria"]
        cost.save(update_fields=["categoria"])
        invalidate_order_accounting(order)
        refreshed = get_object_or_404(get_order_base_queryset(), pk=order.pk)
        return Response(build_order_record(refreshed))

    def delete(self, request, order_id: str, cost_id: int):
        order = get_object_or_404(Order, order_id=order_id)
        cost = get_object_or_404(OrderExtraCost, pk=cost_id, order=order)
        cost.delete()
        invalidate_order_accounting(order)
        refreshed_order = get_object_or_404(get_order_base_queryset(), pk=order.pk)
        return Response(build_order_record(refreshed_order))


class OrderCloseRegistroView(APIView):
    """Marca o desmarca una nota como 'registro de oficina completo'."""

    permission_classes = [IsAdminUser]

    def post(self, request, order_id: str):
        order = get_object_or_404(Order, order_id=order_id)
        order.office_closed = not order.office_closed
        order.save(update_fields=["office_closed"])
        refreshed_order = get_object_or_404(get_order_base_queryset(), pk=order.pk)
        return Response(build_order_record(refreshed_order))


class DriverRouteView(APIView):
    """Vista 'Mi Ruta' del chofer autenticado para una fecha (default hoy)."""

    permission_classes = [IsChofer]

    def get(self, request):
        raw_date = (request.query_params.get("date") or "").strip()
        date_filter = None
        if raw_date:
            date_filter = parse_date(raw_date)
            if date_filter is None:
                raise ValidationError({"date": "Formato de fecha inválido (YYYY-MM-DD)."})

        base = get_order_base_queryset().select_related("route_constraint").filter(
            assigned_driver_id=request.user.id,
            is_cancelled=False,
        )

        if date_filter is not None:
            # Vista de un día específico: solo las notas a entregar ese día.
            orders = [o for o in base if o.quotation.delivery_date == date_filter]
            route_date = date_filter
        else:
            # Vista por defecto: toda la carga pendiente del chofer (sin las recogidas).
            orders = [
                o for o in base if o.operational_status != Order.OperationalStatus.RECOGIDO
            ]
            route_date = timezone.localdate()

        # Ordenamos por fecha de entrega (las sin fecha al final) para armar la ruta.
        orders.sort(
            key=lambda o: (o.quotation.delivery_date is None, o.quotation.delivery_date or route_date)
        )

        # Si ya se optimizó la ruta de este día, respetamos ese orden; los pedidos
        # agregados después de la última optimización quedan al final (sin ETA todavía).
        run = RouteOptimizationRun.objects.filter(
            driver_id=request.user.id, route_date=route_date
        ).first()
        if run is not None:
            sequence_by_order_id = {stop["orderId"]: stop["sequence"] for stop in run.stops}
            unsequenced_rank = len(sequence_by_order_id) + 1
            orders.sort(key=lambda o: sequence_by_order_id.get(o.order_id, unsequenced_rank))

        return Response(build_driver_route(orders, route_date, run))


class DriverRouteOptimizeView(APIView):
    throttle_classes = [DatabaseRateThrottle]
    throttle_scope = "route_optimize"

    """Recalcula el orden de la ruta del chofer autenticado usando Google Maps + IA."""

    permission_classes = [IsChofer]

    def post(self, request):
        route_date = timezone.localdate()
        orders = list(
            get_order_base_queryset()
            .select_related("route_constraint")
            .filter(
                assigned_driver_id=request.user.id,
                is_cancelled=False,
            )
            .exclude(operational_status=Order.OperationalStatus.RECOGIDO)
        )

        if not orders:
            return Response(
                {"detail": "No tienes pedidos pendientes para optimizar hoy."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        origin_lat, origin_lng = self._parse_origin(request.data)

        try:
            run = run_route_optimization(
                request.user, route_date, orders, origin_lat=origin_lat, origin_lng=origin_lng
            )
        except RouteEngineError as error:
            return Response({"detail": str(error)}, status=status.HTTP_400_BAD_REQUEST)

        sequence_by_order_id = {stop["orderId"]: stop["sequence"] for stop in run.stops}
        unsequenced_rank = len(sequence_by_order_id) + 1
        orders.sort(key=lambda o: sequence_by_order_id.get(o.order_id, unsequenced_rank))

        return Response(build_driver_route(orders, route_date, run))

    @staticmethod
    def _parse_origin(data) -> tuple[float | None, float | None]:
        """Ubicación GPS opcional del chofer (capturada por el navegador).

        Si falta o no es válida, se retorna (None, None) y el servicio cae de
        vuelta a la dirección fija de la bodega -- nunca bloquea la optimización.
        """
        try:
            raw_lat = data.get("originLat")
            raw_lng = data.get("originLng")
            if raw_lat is None or raw_lng is None:
                return None, None
            return float(raw_lat), float(raw_lng)
        except (TypeError, ValueError):
            return None, None


class OrderRouteConstraintView(APIView):
    throttle_classes = [DatabaseRateThrottle]
    throttle_scope = "route_constraint"

    """Restricción operativa que el chofer agrega a una de sus paradas."""

    permission_classes = [IsChofer]

    def _get_owned_order(self, request, order_id):
        order = get_object_or_404(Order.objects.select_related("quotation"), order_id=order_id)
        if order.assigned_driver_id != request.user.id:
            raise PermissionDenied("Este pedido no está asignado a tu ruta.")
        return order

    def post(self, request, order_id):
        order = self._get_owned_order(request, order_id)
        serializer = OrderRouteConstraintSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        set_order_route_constraint(
            order,
            time_window_start=serializer.validated_data.get("timeWindowStart"),
            time_window_end=serializer.validated_data.get("timeWindowEnd"),
            priority=serializer.validated_data.get("priority"),
            raw_note=serializer.validated_data.get("note", ""),
            changed_by=request.user,
        )

        return Response(build_driver_route_stop(order))

    def delete(self, request, order_id):
        order = self._get_owned_order(request, order_id)
        clear_order_route_constraint(order)
        return Response(build_driver_route_stop(order))


class DriverRouteAddOrderView(APIView):
    throttle_classes = [DatabaseRateThrottle]
    throttle_scope = "route_add"

    """Permite al chofer agregar un pedido puntual (por folio exacto) a su jornada."""

    permission_classes = [IsChofer]

    @transaction.atomic
    def post(self, request):
        serializer = DriverRouteAddOrderSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        order_id = serializer.validated_data["orderId"]

        order = get_object_or_404(Order.objects.select_for_update().select_related("quotation"), order_id=order_id)
        if order.is_cancelled or order.operational_status == Order.OperationalStatus.RECOGIDO:
            raise ValidationError("Ese pedido ya no está activo.")

        if order.assigned_driver_id not in (None, request.user.pk):
            raise PermissionDenied("Esta nota pertenece a otro chofer. Solicita la reasignación a oficina.")

        assign_order_driver(order, driver=request.user, changed_by=request.user)
        return Response(build_driver_route_stop(order))


class OrderBulkStatusUpdateView(APIView):
    def post(self, request):
        order_ids = request.data.get("orderIds", [])
        if not isinstance(order_ids, list) or not order_ids:
            raise ValidationError("orderIds debe ser una lista no vacía.")

        # Solo incluimos los estados realmente enviados; pasar None explicito
        # haria fallar el ChoiceField con "Este campo no puede ser nulo".
        status_data = {"comment": request.data.get("comment", "")}
        if request.data.get("operationalStatus") is not None:
            status_data["operationalStatus"] = request.data.get("operationalStatus")
        if request.data.get("billingStatus") is not None:
            status_data["billingStatus"] = request.data.get("billingStatus")

        serializer = OrderStatusUpdateSerializer(data=status_data)
        serializer.is_valid(raise_exception=True)

        orders = get_order_base_queryset().filter(order_id__in=order_ids)
        if not orders.exists():
            raise NotFound("No se encontraron órdenes con los IDs proporcionados.")

        for order in orders:
            update_order_statuses(
                order,
                operational_status=serializer.validated_data.get("operationalStatus"),
                billing_status=serializer.validated_data.get("billingStatus"),
                changed_by=request.user,
                comment=serializer.validated_data.get("comment", ""),
            )

        return Response({"success": True, "updated_count": orders.count()})


class DashboardOverviewView(APIView):
    def get(self, request):
        orders = (
            Order.objects.select_related("quotation")
            .prefetch_related("quotation__equipment_items")
            .all()
        )
        quotations = Quotation.objects.filter(status=Quotation.Status.DRAFT).all()
        delivery_range = resolve_dashboard_delivery_range(request)
        return Response(build_dashboard_overview(orders, quotations, delivery_range))


class AccountingOverviewView(APIView):
    permission_classes = [IsAdminUser]

    MONTH_NAMES = ["Ene", "Feb", "Mar", "Abr", "May", "Jun",
                   "Jul", "Ago", "Sep", "Oct", "Nov", "Dic"]

    # El calculo recorre el historico completo de ordenes (matching de
    # productos/colores por texto libre, no se puede resolver con un
    # agregado de SQL), por lo que se cachea por año seleccionado en vez
    # de recalcularlo en cada carga de la pestaña de contabilidad.
    CACHE_TTL_SECONDS = 300

    def get(self, request):
        today = timezone.localdate()

        raw_year = (request.query_params.get("year") or "").strip()
        try:
            selected_year = int(raw_year)
        except ValueError:
            selected_year = today.year

        cache_key = accounting_cache_key(selected_year, today)
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        # equipment_items solo se necesita para el año seleccionado (top
        # productos/colores/clientes); prefetchearlo para el historico
        # completo es caro y no se usa fuera de ese subconjunto.
        orders = list(
            Order.objects.select_related("quotation", "quotation__client")
            .prefetch_related("extra_costs")
            .filter(quotation__total_estimated__gt=0, is_cancelled=False)
        )

        year_orders = [o for o in orders if self._order_date(o).year == selected_year]
        prefetch_related_objects(year_orders, "quotation__equipment_items")

        monthly_sales = self._build_monthly_sales(orders, selected_year)
        top_products = self._build_top_products(year_orders)
        top_colors = self._build_top_colors(year_orders)
        top_clients = self._build_top_clients(year_orders)
        summary = self._build_summary(orders, today, selected_year)
        available_years = self._available_years(orders, today)

        payload = {
            "generatedAt": timezone.localtime().isoformat(),
            "selectedYear": selected_year,
            "availableYears": available_years,
            "summary": summary,
            "monthlySales": monthly_sales,
            "expensesByCategory": self._expenses_by_category(year_orders),
            "topProducts": top_products,
            "topColors": top_colors,
            "topClients": top_clients,
        }
        cache.set(cache_key, payload, self.CACHE_TTL_SECONDS)
        return Response(payload)

    def _order_date(self, order) -> "calendar_date":
        return order.quotation.event_date or order.confirmed_at.date()

    def _expenses_by_category(self, orders):
        totals = {key: Decimal("0") for key, _ in OrderExtraCost.Category.choices}
        for order in orders:
            for cost in order.extra_costs.all():
                totals[cost.categoria] += cost.monto
        return [{"category": key, "label": label, "total": float(totals[key])}
                for key, label in OrderExtraCost.Category.choices]

    def _order_costs(self, order) -> float:
        return sum(float(c.monto) for c in order.extra_costs.all())

    def _build_monthly_sales(self, orders, year: int):
        revenue_buckets = {month: 0.0 for month in range(1, 13)}
        cost_buckets = {month: 0.0 for month in range(1, 13)}

        for order in orders:
            d = self._order_date(order)
            if d.year == year:
                revenue_buckets[d.month] += float(order.accounting_revenue)
                cost_buckets[d.month] += self._order_costs(order)

        return [
            {
                "label": self.MONTH_NAMES[m - 1],
                "month": m,
                "value": round(revenue_buckets[m], 2),
                "costs": round(cost_buckets[m], 2),
                "utility": round(revenue_buckets[m] - cost_buckets[m], 2),
            }
            for m in range(1, 13)
        ]

    def _build_top_products(self, year_orders: list):
        from .inventory_analytics import InventoryAnalyticsResolver
        from .models import catalog_key
        resolver = InventoryAnalyticsResolver(load_colors=False)
        qty_map, rev_map = defaultdict(int), defaultdict(float)
        name_votes = defaultdict(lambda: defaultdict(int))
        notes = defaultdict(set)
        products = {}
        for order in year_orders:
            for item in order.quotation.equipment_items.all():
                raw = (item.equipment or "").strip()
                product, _ = resolver.resolve(item)
                if not raw and not product:
                    continue
                key = f"product:{product.pk}" if product else f"text:{catalog_key(raw)}"
                if product:
                    products[key] = product
                    raw = product.name
                qty_map[key] += item.quantity or 0
                rev_map[key] += float(item.total or 0)
                name_votes[key][raw] += 1
                notes[key].add(order.quotation.pk)
        top_keys = sorted(qty_map, key=qty_map.get, reverse=True)[:30]
        return [{"name":max(name_votes[key], key=name_votes[key].__getitem__),
                 "productId":products[key].pk if key in products else None,
                 "totalQty":qty_map[key], "totalRevenue":round(rev_map[key], 2),
                 "noteCount":len(notes[key])} for key in top_keys]

    def _build_top_clients(self, year_orders: list):
        from .models import normalize_text

        # Agrupamos por nombre normalizado (no por Client.id): la base tiene
        # clientes duplicados (mismo nombre, distinto registro) por el reset
        # de notas del 16-jun, y agrupar por FK partia sus notas entre varios
        # renglones.
        order_counts: dict[str, int] = defaultdict(int)
        revenue_map: dict[str, float] = defaultdict(float)
        display_name: dict[str, str] = {}
        client_votes: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))
        client_codes: dict[int, str] = {}

        for order in year_orders:
            quotation = order.quotation
            client = quotation.client
            raw_name = (client.client_name if client else quotation.client_name) or "Cliente sin nombre"
            key = normalize_text(raw_name)

            order_counts[key] += 1
            revenue_map[key] += float(order.accounting_revenue)
            display_name.setdefault(key, raw_name)

            if client:
                client_votes[key][client.id] += 1
                client_codes[client.id] = client.code

        # Top 20 por numero de notas, para que el frontend pueda re-ordenar por
        # ventas sin perder clientes frecuentes de baja facturacion.
        top_keys = sorted(order_counts, key=lambda k: order_counts[k], reverse=True)[:20]
        result = []
        for key in top_keys:
            votes = client_votes.get(key)
            # Enlazamos al registro de Client mas usado dentro del grupo (puede
            # haber varios duplicados con el mismo nombre).
            representative_id = max(votes, key=votes.__getitem__) if votes else None
            result.append({
                "clientId": representative_id,
                "code": client_codes.get(representative_id) if representative_id else None,
                "name": display_name[key],
                "orderCount": order_counts[key],
                "totalSales": round(revenue_map[key], 2),
            })
        return result

    # ── Color extraction helpers ──────────────────────────────────────────────

    # Abbreviation replacements applied before color matching (order matters)
    _COLOR_ABBREVS: list[tuple[str, str]] = [
        (r'\bbco[sa]?\b', 'blanco'),
        (r'\bbca[s]?\b',  'blanco'),
        (r'\bturqueza\b', 'turquesa'),
        (r'\bturquesa[s]?\b', 'turquesa'),
        (r'\bfucsia\b',   'fucsia'),
        (r'\bguinda\b',   'guinda'),
    ]

    # Compound colors checked before their components (longest-match principle)
    _COMPOUND_COLORS: list[str] = [
        'azul rey', 'azul turquesa', 'azul cielo', 'azul marino', 'azul noche',
        'rosa pastel', 'rosa mexicano', 'rosa palo', 'rosa fucsia',
        'verde menta', 'verde olivo', 'verde esmeralda', 'verde militar',
        'rojo vino',
    ]

    _SIMPLE_COLORS: list[str] = [
        'blanco', 'negro', 'azul', 'rojo', 'rosa', 'morado', 'lila',
        'verde', 'amarillo', 'naranja', 'gris', 'dorado', 'plateado',
        'plata', 'beige', 'cafe', 'chocolate', 'champagne', 'coral',
        'salmon', 'terracota', 'turquesa', 'menta', 'marfil', 'crema',
        'vino', 'nude', 'fucsia', 'guinda', 'lavanda',
    ]

    # Canonical display names (normalize variants after matching)
    _COLOR_CANONICAL: dict[str, str] = {
        'plata': 'plateado',
        'cafe': 'café',
        'salmon': 'salmón',
    }

    _COLOR_PATTERNS: list[tuple] | None = None  # compiled lazily

    @classmethod
    def _compile_color_patterns(cls):
        if cls._COLOR_PATTERNS is not None:
            return cls._COLOR_PATTERNS
        patterns = []
        for color in cls._COMPOUND_COLORS + cls._SIMPLE_COLORS:
            patterns.append((re.compile(r'\b' + re.escape(color) + r'\b'), color))
        cls._COLOR_PATTERNS = patterns
        return patterns

    @classmethod
    def _extract_colors(cls, text: str) -> list[str]:
        normalized = text.lower()
        for pattern, replacement in cls._COLOR_ABBREVS:
            normalized = re.sub(pattern, replacement, normalized)

        found: list[str] = []
        remaining = normalized
        for pattern, color in cls._compile_color_patterns():
            if pattern.search(remaining):
                canonical = cls._COLOR_CANONICAL.get(color, color)
                found.append(canonical)
                # remove matched portion so compound colors don't double-count
                remaining = pattern.sub('', remaining)

        return found

    # Substrings that identify mantelería items (covers common typos: mantesl, mantle, matel)
    _TEXTILE_SUBSTRINGS = ('mant', 'matel', 'cubre', 'servilleta', 'camino')

    @classmethod
    def _is_manteleria(cls, equipment: str) -> bool:
        text = equipment.lower()
        return any(kw in text for kw in cls._TEXTILE_SUBSTRINGS)

    def _build_top_colors(self, year_orders: list):
        from .inventory_analytics import InventoryAnalyticsResolver
        from .models import catalog_key
        resolver = InventoryAnalyticsResolver()
        color_counts = defaultdict(int)
        color_names = {}
        notes = defaultdict(set)
        for order in year_orders:
            for item in order.quotation.equipment_items.all():
                product, stored_color = resolver.resolve(item)
                if stored_color:
                    colors = [stored_color]
                elif self._is_manteleria(item.equipment or ""):
                    colors = self._extract_colors(item.equipment or "")
                    if len(colors) != 1:
                        continue
                else:
                    continue
                for color in colors:
                    key = catalog_key(color)
                    color_names.setdefault(key, color.capitalize())
                    color_counts[key] += item.quantity or 0
                    notes[key].add(order.quotation.pk)
        sorted_colors = sorted(color_counts, key=color_counts.get, reverse=True)[:12]
        return [{"color":color_names[key], "count":color_counts[key], "noteCount":len(notes[key])} for key in sorted_colors]

    def _build_summary(self, orders, today, selected_year: int):
        prev_year = selected_year - 1

        # Cutoff: start of current month — comparison always uses complete months.
        # e.g. today = May 12 → include Jan–Apr of each year (month < 5)
        def is_ytd(d) -> bool:
            return d.month < today.month

        year_revenue = 0.0
        ytd_revenue = 0.0
        prev_ytd_revenue = 0.0
        month_revenue = 0.0
        year_costs = 0.0
        year_freight = Decimal("0")
        month_freight = Decimal("0")
        total_orders = 0

        for order in orders:
            total_orders += 1
            amount = float(order.accounting_revenue)
            costs = self._order_costs(order)
            d = self._order_date(order)

            if d.year == selected_year:
                if d <= today:
                    year_freight += order.quotation.freight
                    if d.month == today.month:
                        month_freight += order.quotation.freight
                year_revenue += amount
                year_costs += costs
                if d.month == today.month:
                    month_revenue += amount
                if is_ytd(d):
                    ytd_revenue += amount
            elif d.year == prev_year:
                if is_ytd(d):
                    prev_ytd_revenue += amount

        if prev_ytd_revenue > 0:
            yoy_pct = round(((ytd_revenue - prev_ytd_revenue) / prev_ytd_revenue) * 100, 1)
        else:
            yoy_pct = None

        return {
            "yearRevenue": round(year_revenue, 2),
            "ytdRevenue": round(ytd_revenue, 2),
            "prevYtdRevenue": round(prev_ytd_revenue, 2),
            "monthRevenue": round(month_revenue, 2),
            "yearFreight": float(year_freight),
            "monthFreight": float(month_freight),
            "yoyPct": yoy_pct,
            "prevYear": prev_year,
            "totalOrders": total_orders,
            "yearExtraCosts": round(year_costs, 2),
            "yearUtility": round(year_revenue - year_costs, 2),
        }

    def _available_years(self, orders, today) -> list[int]:
        years = {self._order_date(o).year for o in orders}
        years.add(today.year)
        return sorted(years)


class FreightZoneListCreateView(APIView):
    def get_permissions(self):
        if self.request.method == "POST":
            return [IsAdminUser()]
        return super().get_permissions()

    def get(self, request):
        zones = FreightZone.objects.all()
        return Response([self._serialize(z) for z in zones])

    def post(self, request):
        name = str(request.data.get("name", "")).strip()
        price = request.data.get("price", 0)
        notes = str(request.data.get("notes", "")).strip()

        if not name:
            raise ValidationError({"name": "El nombre de la colonia es obligatorio."})

        from .models import normalize_text
        name_key = normalize_text(name)
        if FreightZone.objects.filter(name_key=name_key).exists():
            raise ValidationError({"name": "Ya existe una zona con ese nombre."})

        zone = FreightZone.objects.create(name=name, price=price, notes=notes)
        return Response(self._serialize(zone), status=status.HTTP_201_CREATED)

    @staticmethod
    def _serialize(zone: FreightZone) -> dict:
        return {
            "id": zone.pk,
            "name": zone.name,
            "price": float(zone.price),
            "notes": zone.notes,
        }


class FreightZoneDetailView(APIView):
    permission_classes = [IsAdminUser]

    def put(self, request, zone_id: int):
        zone = get_object_or_404(FreightZone, pk=zone_id)
        name = str(request.data.get("name", "")).strip()
        price = request.data.get("price", zone.price)
        notes = str(request.data.get("notes", "")).strip()

        if not name:
            raise ValidationError({"name": "El nombre de la colonia es obligatorio."})

        from .models import normalize_text
        name_key = normalize_text(name)
        if FreightZone.objects.filter(name_key=name_key).exclude(pk=zone_id).exists():
            raise ValidationError({"name": "Ya existe una zona con ese nombre."})

        zone.name = name
        zone.price = price
        zone.notes = notes
        zone.save()
        return Response(FreightZoneListCreateView._serialize(zone))

    def delete(self, request, zone_id: int):
        zone = get_object_or_404(FreightZone, pk=zone_id)
        zone.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
