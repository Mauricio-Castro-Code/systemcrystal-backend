"""Explicit, reversible-by-history catalog organization; historical note lines stay intact."""
from django.core import signing
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response
from rest_framework.views import APIView

from .inventory_excel import fingerprint, numeric
from .models import InventoryProduct, InventoryProductColor, QuotationItem, canonical_family, catalog_key
from .serializers import InventoryItemSerializer

SALT = 'inventory-grouping-v1'
MAX_AGE = 900
MAX_QUANTITY = 2147483647


def color_state(product):
    return [[color.pk, color.name, color.quantity, color.updated_at.isoformat()] for color in sorted(product.colors.all(), key=lambda color:color.pk)]


def product_state(product):
    return fingerprint(product) + [product.is_active, product.canonical_product_id, product.canonical_color_id]


class ColorSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=80)
    quantity = serializers.IntegerField(min_value=0, max_value=MAX_QUANTITY)

    def validate_name(self, value):
        if not catalog_key(value):
            raise serializers.ValidationError('El nombre del color es requerido.')
        return value.strip()


class InventoryColorView(APIView):
    permission_classes = [IsAdminUser]

    def save_color(self, request, product_id, color_id=None):
        serializer = ColorSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                product = get_object_or_404(InventoryProduct.objects.select_for_update(), pk=product_id, is_active=True)
                if not product.requires_color:
                    raise ValidationError({'errors': ['Este producto no admite colores.']})
                color = get_object_or_404(InventoryProductColor, pk=color_id, product=product) if color_id else None
                name = serializer.validated_data['name']
                existing = product.colors.filter(name_key=catalog_key(name))
                if color: existing = existing.exclude(pk=color.pk)
                if existing.exists():
                    raise ValidationError({'name': ['Ya existe este color en el producto.']})
                total = sum(product.colors.exclude(pk=color.pk if color else None).values_list('quantity', flat=True)) + serializer.validated_data['quantity']
                if total > MAX_QUANTITY:
                    raise ValidationError({'quantity': ['La suma de existencias supera el límite permitido.']})
                color = color or InventoryProductColor(product=product)
                color.name = name
                color.quantity = serializer.validated_data['quantity']
                color.save()
                product.sync_color_quantity()
        except IntegrityError as exc:
            raise ValidationError({'errors': ['El inventario cambió. Recarga e intenta nuevamente.']}) from exc
        return Response(InventoryItemSerializer(product).data, status=status.HTTP_200_OK if color_id else status.HTTP_201_CREATED)

    def post(self, request, product_id):
        return self.save_color(request, product_id)

    def put(self, request, product_id, color_id):
        return self.save_color(request, product_id, color_id)


def grouping_preview(data, user_id):
    errors, warnings = [], []
    target_name = canonical_family(data.get('targetName'))
    if not target_name:
        errors.append('Selecciona una de las seis familias de mantelería admitidas.')
    prices = {key: numeric(data.get(key), label, errors, nullable=key == 'highSeasonPrice') for key, label in [('unitPrice','Precio normal'),('highSeasonPrice','Precio temporada alta'),('replacementCost','Costo de reposición')]}
    mappings = data.get('sourceMappings')
    if not isinstance(mappings, list) or not 1 <= len(mappings) <= 5000:
        errors.append('Selecciona entre 1 y 5000 productos de origen.')
        mappings = []
    products = list(InventoryProduct.objects.prefetch_related('colors'))
    matches = [product for product in products if target_name and catalog_key(product.name) == catalog_key(target_name)]
    target = matches[0] if len(matches) == 1 else None
    if len(matches) > 1 or (target and (not target.is_active or target.canonical_product_id)):
        errors.append('El nombre de destino está ocupado o es ambiguo. Revisa el inventario.')
    by_id = {product.pk: product for product in products}
    colors = {color.name_key: {'name': color.name, 'quantity': color.quantity} for color in target.colors.all()} if target else {}
    if target and target.quantity != sum(color['quantity'] for color in colors.values()):
        errors.append('El destino tiene existencias sin distribuir por color. Registra y verifica todos sus colores y cantidades antes de agrupar.')
    source_items, seen = [], set()
    history_ids, history_names = [], []
    for mapping in mappings:
        if not isinstance(mapping, dict):
            errors.append('Cada origen debe indicar sourceId y color.')
            continue
        source_id = mapping.get('sourceId')
        if not isinstance(source_id, int) or isinstance(source_id, bool):
            errors.append('El ID de origen no es válido.')
            continue
        source = by_id.get(source_id)
        name = str(mapping.get('color') or '').strip()
        key = catalog_key(name)
        if not key or len(name) > 80:
            errors.append('Cada origen necesita un color de hasta 80 caracteres.')
        if source_id in seen:
            errors.append('No se puede seleccionar el mismo origen más de una vez.')
        seen.add(source_id)
        if not source or not source.is_active or source.canonical_product_id or source.requires_color or (target and target.pk == source_id):
            errors.append(f'El producto de origen {source_id} no está disponible para agrupar.')
            continue
        entry = colors.setdefault(key, {'name': name, 'quantity': 0})
        entry['quantity'] += source.quantity
        source_items.append({'id': source.pk, 'state': product_state(source), 'color': entry['name']})
        history_ids.append(source.pk)
        history_names.append(source.name_key)
        if any(str(getattr(source, model_field)) != str(prices[payload_field]) for model_field,payload_field in [('unit_price','unitPrice'),('high_season_price','highSeasonPrice'),('replacement_cost','replacementCost')]):
            warnings.append(f'{source.name}: se usarán los precios compartidos de la familia; las notas históricas conservan sus precios.')
    if sum(color['quantity'] for color in colors.values()) > MAX_QUANTITY:
        errors.append('La suma de existencias supera el límite permitido.')
    if source_items:
        warnings.insert(0, 'Se sumarán las existencias de los productos seleccionados a los colores del destino. Verifica que no representen el mismo stock físico.')
    # Exact normalized aliases only. No note line is changed by grouping.
    history_links = QuotationItem.objects.filter(inventory_product_id__in=history_ids).count()
    aliases = set(history_names)
    history_links += sum(1 for text in QuotationItem.objects.filter(inventory_product__isnull=True).values_list('equipment', flat=True) if text.strip().lower() in aliases)
    payload = {'user': user_id, 'targetName': target_name, 'prices': prices, 'targetId': target.pk if target else None,
               'targetState': product_state(target) if target else None, 'colorState': color_state(target) if target else None,
               'sources': source_items, 'colors': list(colors.values())}
    return {'targetName':target_name or str(data.get('targetName') or ''), 'sourceCount':len(source_items), 'colorCount':len(colors),
            'historyLinks':history_links, 'colors':list(colors.values()), 'warnings':warnings, 'errors':errors,
            'canConfirm':not errors, 'token':signing.dumps(payload, salt=SALT, compress=True) if not errors else None}


class InventoryGroupingPreviewView(APIView):
    permission_classes = [IsAdminUser]
    def post(self, request):
        return Response(grouping_preview(request.data, request.user.pk))


class InventoryGroupingConfirmView(APIView):
    permission_classes = [IsAdminUser]
    def post(self, request):
        try:
            payload = signing.loads(request.data.get('token', ''), salt=SALT, max_age=MAX_AGE)
            if payload['user'] != request.user.pk: raise ValueError
        except (signing.BadSignature, ValueError, TypeError, KeyError):
            raise ValidationError({'errors': ['La vista previa venció o no es válida. Genera una nueva.']})
        try:
            with transaction.atomic():
                products = list(InventoryProduct.objects.select_for_update().prefetch_related("colors").all())
                by_id = {product.pk: product for product in products}
                target = by_id.get(payload['targetId'])
                collision = [product for product in products if catalog_key(product.name) == catalog_key(payload['targetName'])]
                stale = (not target and bool(collision)) or (payload['targetId'] and (not target or product_state(target) != payload['targetState'] or color_state(target) != payload['colorState']))
                for item in payload['sources']:
                    source = by_id.get(item['id'])
                    stale = stale or not source or product_state(source) != item['state']
                if stale:
                    raise ValidationError({'errors': ['El inventario cambió desde la vista previa. Genera una nueva.']})
                target = target or InventoryProduct(name=payload['targetName'], category=InventoryProduct.Category.MANTELERIA)
                target.unit_price = payload['prices']['unitPrice']
                target.high_season_price = payload['prices']['highSeasonPrice']
                target.replacement_cost = payload['prices']['replacementCost']
                target.save()
                color_by_key = {}
                for entry in payload['colors']:
                    color, _ = InventoryProductColor.objects.get_or_create(product=target, name_key=catalog_key(entry['name']), defaults={'name':entry['name']})
                    color.quantity = entry['quantity']
                    color.save()
                    color_by_key[color.name_key] = color
                target.sync_color_quantity()
                for item in payload['sources']:
                    source = by_id[item['id']]
                    source.is_active = False
                    source.canonical_product = target
                    source.canonical_color = color_by_key[catalog_key(item['color'])]
                    source.save(update_fields=['is_active','canonical_product','canonical_color','updated_at'])
        except IntegrityError as exc:
            raise ValidationError({'errors': ['El inventario cambió. Genera una nueva vista previa.']}) from exc
        return Response({'targetProductId':target.pk, 'grouped':len(payload['sources'])})
