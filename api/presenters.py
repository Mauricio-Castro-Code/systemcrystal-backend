from __future__ import annotations

from .order_printing import print_status_payload

from datetime import timedelta
from urllib.parse import quote

from django.conf import settings
from django.utils import formats
from django.utils import timezone

from .models import Order, OrderExtraCost, OrderWorkflowEvent, UserProfile, get_user_role


ROLE_LABELS = dict(UserProfile.Role.choices)


# Etiquetas visibles del estado operativo (el valor en BD sigue siendo
# POR_RECOGER; aqui se muestra como "En Ruta" por decision de negocio).
OPERATIONAL_STATUS_LABELS = {
    Order.OperationalStatus.PROGRAMADA: "Programada",
    Order.OperationalStatus.EN_CAMINO: "En camino",
    Order.OperationalStatus.ENTREGADO: "Entregado",
    Order.OperationalStatus.POR_RECOGER: "En Ruta",
    Order.OperationalStatus.CLIENTE_ENTREGA: "Cliente entrega",
    Order.OperationalStatus.RECOGIDO: "Recogido",
}

OPERATIONAL_FOLDER_LABELS = {
    Order.OperationalStatus.PROGRAMADA: "Programadas",
    Order.OperationalStatus.EN_CAMINO: "En camino",
    Order.OperationalStatus.ENTREGADO: "Entregado",
    Order.OperationalStatus.POR_RECOGER: "En Ruta",
    Order.OperationalStatus.CLIENTE_ENTREGA: "Cliente entrega",
    Order.OperationalStatus.RECOGIDO: "Recogido",
}

BILLING_FOLDER_LABELS = {
    Order.BillingStatus.POR_COBRAR: "Por cobrar",
    Order.BillingStatus.COBRADO: "Pagado",
}


def build_user_session(user, token_key: str) -> dict:
    full_name = user.get_full_name().strip()
    role = get_user_role(user)

    return {
        "id": str(user.pk),
        "displayName": full_name or user.username,
        "email": user.email or "",
        "token": token_key,
        "isAdmin": bool(user.is_staff),
        "role": role,
    }


def build_team_member(user) -> dict:
    full_name = user.get_full_name().strip()
    role = get_user_role(user)

    return {
        "id": str(user.pk),
        "displayName": full_name or user.username,
        "email": user.email or "",
        "role": role,
        "roleLabel": ROLE_LABELS.get(role, role),
        "isActive": bool(user.is_active),
        "isAdmin": bool(user.is_staff),
        "createdAt": user.date_joined.isoformat() if user.date_joined else None,
    }


def canonical_item_metadata(item, resolver):
    product = resolver.resolve_source(item)
    if not product or not product.canonical_product_id or not product.canonical_color_id:
        return {}
    return {"canonicalProductId": product.canonical_product_id,
            "canonicalColorId": product.canonical_color_id,
            "canonicalColor": product.canonical_color.name,
            "canonicalEquipment": product.canonical_product.name}


def build_quotation_note(quotation, resolver=None) -> dict:
    balance_due = quotation.total_estimated - quotation.discount - quotation.advance_payment

    from .inventory_analytics import InventoryAnalyticsResolver
    resolver = resolver if resolver is not None else InventoryAnalyticsResolver(load_colors=False)
    equipment_items = [
        {
            "quantity": item.quantity,
            "equipment": item.equipment,
            "unitPrice": item.unit_price,
            "total": item.total,
            "productId": item.inventory_product_id,
            "colorId": item.inventory_color_id,
            "color": item.color,
            **canonical_item_metadata(item, resolver),
        }
        for item in quotation.equipment_items.all()
    ]

    return {
        "clientInfo": {
            "fullName": quotation.client_name,
            "phoneNumber": quotation.phone_number,
            "birthDate": quotation.birth_date.isoformat() if quotation.birth_date else None,
            "address": quotation.address,
            "neighborhood": quotation.neighborhood,
            "reference": quotation.reference,
            "deliveryInstructions": quotation.delivery_instructions,
        },
        "schedule": {
            "deliveryDate": quotation.delivery_date.isoformat() if quotation.delivery_date else None,
            "eventDate": quotation.event_date.isoformat() if quotation.event_date else None,
            "collectionDate": quotation.collection_date.isoformat() if quotation.collection_date else None,
        },
        "logistics": {
            "freight": quotation.freight,
            "securityDeposit": quotation.security_deposit,
            "applyTax": quotation.apply_tax,
        },
        "equipmentItems": equipment_items,
        "summary": {
            "subtotal": quotation.subtotal,
            "freight": quotation.freight,
            "taxAmount": quotation.tax_amount,
            "securityDeposit": quotation.security_deposit,
            "discount": quotation.discount,
            "advancePayment": quotation.advance_payment,
            "totalEstimated": quotation.total_estimated,
            "balanceDue": balance_due,
        },
    }


def build_quotation_record(quotation, resolver=None) -> dict:
    return {
        "quotationId": quotation.quotation_id,
        "clientName": quotation.client_name,
        "date": quotation.created_at.isoformat(),
        "totalEstimated": quotation.total_estimated,
        "quotation": build_quotation_note(quotation, resolver=resolver),
    }


def build_extra_cost(cost: OrderExtraCost) -> dict:
    return {
        "id": cost.pk,
        "concepto": cost.concepto,
        "categoria": cost.categoria,
        "monto": cost.monto,
    }


def build_order_record(order, resolver=None) -> dict:
    quotation = order.quotation

    extra_costs_manager = getattr(order, "extra_costs", None)
    extra_costs = (
        [build_extra_cost(c) for c in extra_costs_manager.all()]
        if extra_costs_manager is not None
        else []
    )
    total_extra_costs = sum(float(c["monto"]) for c in extra_costs)

    payload = {
        "orderId": order.order_id,
        "clientName": quotation.client_name,
        "date": order.confirmed_at.isoformat(),
        "status": order.status,
        "operationalStatus": order.operational_status,
        "operationalStatusLabel": OPERATIONAL_STATUS_LABELS.get(
            order.operational_status, order.get_operational_status_display()
        ),
        "billingStatus": order.billing_status,
        "billingStatusLabel": order.get_billing_status_display(),
        "folderKeys": resolve_order_folder_keys(order),
        "folderLabels": resolve_order_folder_labels(order),
        "totalEstimated": quotation.total_estimated,
        **print_status_payload(order),
        "isCancelled": order.is_cancelled,
        "mapsUrl": order.maps_url or "",
        "officeClosed": order.office_closed,
        "extraCosts": extra_costs,
        "retainedDeposit": order.retained_deposit,
        "accountingRevenue": order.accounting_revenue,
        "totalExtraCosts": round(total_extra_costs, 2),
        "assignedDriver": build_driver_summary(order.assigned_driver),
        "quotation": build_quotation_note(quotation, resolver=resolver),
    }

    workflow_events_manager = getattr(order, "workflow_events", None)

    if workflow_events_manager is not None:
        payload["workflowHistory"] = [
            build_order_workflow_event(event)
            for event in workflow_events_manager.all()
        ]

    return payload


def build_dashboard_overview(orders, quotations, delivery_range: tuple) -> dict:
    generated_at = timezone.localtime()
    today = timezone.localdate()
    tomorrow = today + timedelta(days=1)
    delivery_start, delivery_end = delivery_range

    order_list = list(orders)
    draft_quotations_count = quotations.count()
    today_orders = resolve_orders_for_date(order_list, today)

    return {
        "generatedAt": generated_at.isoformat(),
        "stats": [
            {
                "id": "quotes",
                "title": "Total Cotizaciones",
                "value": str(draft_quotations_count),
                "helperText": "Borradores y oportunidades listas para seguimiento comercial.",
                "icon": "file-text",
            },
            {
                "id": "confirmed-orders",
                "title": "Pedidos Confirmados",
                "value": str(len(order_list)),
                "helperText": "Notas confirmadas con operacion activa dentro del sistema.",
                "icon": "clipboard-list",
            },
            {
                "id": "today-orders",
                "title": "Pedidos para Hoy",
                "value": str(len(today_orders)),
                "helperText": "Carga operativa inmediata para la jornada actual.",
                "icon": "clock",
            },
        ],
        "orderGroups": [
            {
                "id": "today",
                "title": "Pedidos para Hoy",
                "subtitle": "Entregas programadas para la jornada actual.",
                "emptyMessage": "No hay pedidos con fecha de entrega para hoy.",
                "orders": today_orders,
            },
            {
                "id": "tomorrow",
                "title": "Pedidos para Mañana",
                "subtitle": "Entregas programadas para la siguiente jornada.",
                "emptyMessage": "No hay pedidos con fecha de entrega para manana.",
                "orders": resolve_orders_for_date(order_list, tomorrow),
            },
            {
                "id": "weekend",
                "title": "Pedidos para el Fin de Semana",
                "subtitle": "Entregas de sabado y domingo para coordinacion logistica.",
                "emptyMessage": "No hay pedidos con fecha de entrega para el fin de semana.",
                "orders": resolve_weekend_orders(order_list, today, tomorrow),
            },
        ],
        "deliveryRange": {
            "startDate": delivery_start.isoformat(),
            "endDate": delivery_end.isoformat(),
            "group": {
                "id": "delivery-range",
                "title": build_delivery_range_title(delivery_start, delivery_end),
                "subtitle": "Notas con fecha de entrega dentro del rango seleccionado.",
                "emptyMessage": "No hay notas por entregar dentro del rango seleccionado.",
                "orders": resolve_orders_for_delivery_range(
                    order_list,
                    delivery_start,
                    delivery_end,
                ),
            },
        },
    }


def resolve_order_folder_keys(order: Order) -> list[str]:
    operational_folder_key = order.operational_status.lower().replace("_", "-")

    folder_keys = [operational_folder_key]

    if order.billing_status == Order.BillingStatus.POR_COBRAR:
        folder_keys.append("por-cobrar")
    elif order.billing_status == Order.BillingStatus.COBRADO:
        folder_keys.append("pagado")

    return folder_keys


def resolve_order_folder_labels(order: Order) -> list[str]:
    labels = [OPERATIONAL_FOLDER_LABELS[order.operational_status]]

    if order.billing_status in BILLING_FOLDER_LABELS:
        labels.append(BILLING_FOLDER_LABELS[order.billing_status])

    return labels


def build_order_workflow_event(event: OrderWorkflowEvent) -> dict:
    return {
        "id": event.pk,
        "category": event.category,
        "categoryLabel": event.get_category_display(),
        "fromStatus": event.from_status,
        "fromStatusLabel": resolve_workflow_status_label(event.category, event.from_status),
        "toStatus": event.to_status,
        "toStatusLabel": resolve_workflow_status_label(event.category, event.to_status),
        "comment": event.comment,
        "createdAt": event.created_at.isoformat(),
        "changedBy": resolve_workflow_actor_name(event),
    }


def resolve_workflow_status_label(category: str, value: str) -> str:
    if not value:
        return "Sin estado previo"

    if category == OrderWorkflowEvent.Category.OPERATIONAL:
        return Order.OperationalStatus(value).label

    if category == OrderWorkflowEvent.Category.BILLING:
        return Order.BillingStatus(value).label

    return value


def resolve_workflow_actor_name(event: OrderWorkflowEvent) -> str:
    if not event.changed_by:
        return "Sistema"

    full_name = event.changed_by.get_full_name().strip()
    return full_name or event.changed_by.username


def resolve_orders_for_date(order_list, target_date) -> list[dict]:
    return [
        build_dashboard_agenda_order(order)
        for order in sorted(
            (
                order
                for order in order_list
                if order.quotation.delivery_date and order.quotation.delivery_date == target_date
            ),
            key=lambda order: order.order_id,
        )
    ]


def resolve_weekend_orders(order_list, today, tomorrow) -> list[dict]:
    filtered_orders = []

    for order in order_list:
        delivery_date = order.quotation.delivery_date

        if not delivery_date:
            continue

        day_difference = (delivery_date - today).days

        if day_difference < 0 or day_difference > 6:
            continue

        if delivery_date in {today, tomorrow}:
            continue

        if delivery_date.weekday() not in {5, 6}:
            continue

        filtered_orders.append(order)

    return [
        build_dashboard_agenda_order(order)
        for order in sorted(
            filtered_orders,
            key=lambda order: (
                order.quotation.delivery_date or today,
                order.order_id,
            ),
        )
    ]


def resolve_orders_for_delivery_range(order_list, delivery_start, delivery_end) -> list[dict]:
    return [
        build_dashboard_agenda_order(order)
        for order in sorted(
            (
                order
                for order in order_list
                if order.quotation.delivery_date
                and delivery_start <= order.quotation.delivery_date <= delivery_end
            ),
            key=lambda order: (
                order.quotation.delivery_date or delivery_start,
                order.order_id,
            ),
        )
    ]


def build_delivery_range_title(delivery_start, delivery_end) -> str:
    start_label = formats.date_format(delivery_start, "j M")
    end_label = formats.date_format(delivery_end, "j M")

    if delivery_start == delivery_end:
        return f"Entregas del {start_label}"

    return f"Entregas del {start_label} al {end_label}"


def build_dashboard_agenda_order(order) -> dict:
    address_parts = [
        order.quotation.address,
        order.quotation.neighborhood,
    ]
    normalized_address = ", ".join(part for part in address_parts if part) or "Domicilio pendiente"

    return {
        "id": order.order_id,
        "clientName": order.quotation.client_name,
        "address": normalized_address,
        "total": order.quotation.total_estimated,
    }


def build_driver_summary(user) -> dict | None:
    """Resumen mínimo de un chofer para incrustar en una orden."""
    if user is None:
        return None

    full_name = (user.get_full_name() or "").strip()
    return {
        "id": user.id,
        "name": full_name or user.username,
    }


def _build_navigation_url(order) -> str:
    """Link de Maps para la parada del chofer.

    Si administración capturó un link a mano (pin preciso), se respeta tal cual.
    Si no, se genera un link de navegación turn-by-turn a partir de la dirección
    de la nota -- así "Ver en mapa" funciona para todas las paradas, no solo las
    que alguien se acordó de capturar.
    """
    from .route_optimization import is_allowed_maps_url

    if is_allowed_maps_url(order.maps_url):
        return order.maps_url

    quotation = order.quotation
    address_parts = [quotation.address, quotation.neighborhood]
    address = ", ".join(part for part in address_parts if part)
    if not address:
        return ""

    locality = settings.DRIVER_ROUTE_DEFAULT_LOCALITY
    if locality and locality.split(",")[0].strip().lower() not in address.lower():
        address = f"{address}, {locality}"

    return f"https://www.google.com/maps/dir/?api=1&destination={quote(address)}&travelmode=driving"


def build_driver_route_stop(order, run_stop: dict | None = None) -> dict:
    """Una parada de la ruta del chofer. Sin precios: solo qué y a dónde."""
    quotation = order.quotation
    address_parts = [quotation.address, quotation.neighborhood]
    normalized_address = ", ".join(part for part in address_parts if part) or "Domicilio pendiente"

    items = [
        {"quantity": item.quantity, "equipment": item.display_equipment}
        for item in quotation.equipment_items.all()
    ]

    constraint = getattr(order, "route_constraint", None)
    run_stop = run_stop or {}

    return {
        "orderId": order.order_id,
        "clientName": quotation.client_name,
        "address": normalized_address,
        "reference": quotation.reference,
        "phoneNumber": quotation.phone_number,
        "deliveryInstructions": quotation.delivery_instructions,
        "deliveryDate": quotation.delivery_date.isoformat() if quotation.delivery_date else None,
        "eventDate": quotation.event_date.isoformat() if quotation.event_date else None,
        "mapsUrl": _build_navigation_url(order),
        "operationalStatus": order.operational_status,
        "operationalStatusLabel": OPERATIONAL_STATUS_LABELS.get(
            order.operational_status, order.get_operational_status_display()
        ),
        "itemsCount": len(items),
        "items": items,
        "timeWindowStart": constraint.time_window_start.strftime("%H:%M")
        if constraint and constraint.time_window_start
        else None,
        "timeWindowEnd": constraint.time_window_end.strftime("%H:%M")
        if constraint and constraint.time_window_end
        else None,
        "priority": constraint.priority if constraint else "NORMAL",
        "restrictionNote": constraint.raw_note if constraint else "",
        "sequence": run_stop.get("sequence"),
        "eta": run_stop.get("eta"),
        "routeAlert": run_stop.get("alert"),
    }


def build_route_summary(run) -> dict | None:
    """Resumen de la última optimización de ruta calculada para un chofer y fecha."""
    if run is None:
        return None

    return {
        "recommendedDeparture": run.recommended_departure.strftime("%H:%M")
        if run.recommended_departure
        else None,
        "firstStopEta": run.first_stop_eta.strftime("%H:%M") if run.first_stop_eta else None,
        "totalDurationMinutes": run.total_duration_minutes,
        "totalDistanceKm": float(run.total_distance_km),
    }


# Estados que aún cuentan como "pendiente" en la ruta del chofer.
DRIVER_PENDING_STATUSES = (
    Order.OperationalStatus.PROGRAMADA,
    Order.OperationalStatus.EN_CAMINO,
)


def build_driver_route(orders, route_date, run=None) -> dict:
    """Construye la vista 'Mi Ruta' del chofer para una fecha dada."""
    run_stops_by_order_id = {stop["orderId"]: stop for stop in run.stops} if run else {}
    stops = [
        build_driver_route_stop(order, run_stops_by_order_id.get(order.order_id))
        for order in orders
    ]
    total = len(stops)
    completed = sum(
        1
        for order in orders
        if order.operational_status not in DRIVER_PENDING_STATUSES
    )
    pending = total - completed

    return {
        "date": route_date.isoformat(),
        "dateLabel": formats.date_format(route_date, "l j \\d\\e F").capitalize(),
        "totalStops": total,
        "completed": completed,
        "pending": pending,
        "stops": stops,
        "summary": build_route_summary(run),
    }
