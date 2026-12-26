from hashlib import sha256

from django.db import migrations
from django.db.models import Exists, OuterRef
from django.utils import timezone


def confirm_signed_deliveries(apps, schema_editor):
    Order = apps.get_model("api", "Order")
    Event = apps.get_model("api", "OrderWorkflowEvent")
    db = schema_editor.connection.alias
    signed = apps.get_model("api", "SignedOrderNote").objects.filter(order_id=OuterRef("pk"))
    candidates = Order.objects.using(db).select_for_update().select_related("quotation").filter(
        Exists(signed), is_cancelled=False, office_closed=False,
        operational_status__in=["PROGRAMADA", "EN_CAMINO", "POR_RECOGER", "CLIENTE_ENTREGA"],
    )
    for order in candidates.iterator():
        fields = (order.pk, order.order_id, order.confirmed_at.isoformat(),
                  order.quotation_id, order.quotation.updated_at.isoformat())
        revision = sha256(repr(fields).encode()).hexdigest()
        signature = order.signed_notes.using(db).filter(revision=revision).only("signed_at", "driver_id").first()
        if not signature or order.workflow_events.using(db).filter(
            category="OPERATIONAL", created_at__gte=signature.signed_at,
        ).exists():
            continue
        Event.objects.using(db).create(
            order_id=order.pk, category="OPERATIONAL", from_status=order.operational_status,
            to_status="ENTREGADO", changed_by_id=signature.driver_id,
            comment="Entrega confirmada por firma previa del cliente.",
        )
        order.operational_status = "ENTREGADO"
        order.updated_at = timezone.now()
        order.save(using=db, update_fields=["operational_status", "updated_at"])


class Migration(migrations.Migration):
    dependencies = [("api", "0023_signed_order_note")]
    operations = [migrations.RunPython(confirm_signed_deliveries, migrations.RunPython.noop)]
