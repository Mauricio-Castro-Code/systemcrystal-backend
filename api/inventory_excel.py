"""Inventory workbook exchange with a signed, optimistic-concurrency preview."""
from decimal import Decimal, InvalidOperation
from io import BytesIO
from zipfile import ZipFile

from django.core import signing
from django.db import IntegrityError, transaction
from django.http import HttpResponse
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import InventoryProduct, InventoryProductColor, normalize_text, catalog_key, canonical_family

HEADERS = ['ID', 'Equipo', 'Categoría', 'Cantidad', 'Precio normal de renta', 'Precio temporada alta', 'Costo de reposición']
MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 5000
TOKEN_SALT = 'inventory-excel-v1'
TOKEN_AGE = 15 * 60
COLOR_HEADERS = ["ID equipo", "Color", "Cantidad"]


def fingerprint(product):
    return [product.name, product.category, product.quantity, str(product.unit_price),
            str(product.high_season_price), str(product.replacement_cost), product.updated_at.isoformat(),
            product.is_active, product.canonical_product_id, product.canonical_color_id,
            [[color.pk, color.name, color.quantity, color.updated_at.isoformat()] for color in sorted(product.colors.all(), key=lambda color:color.pk)]]



class InventoryExcelExportView(APIView):
    def get(self, request):
        products = list(InventoryProduct.objects.filter(is_active=True).prefetch_related("colors")[:MAX_ROWS + 1])
        if len(products) > MAX_ROWS:
            raise ValidationError({'errors': [f'El inventario supera los {MAX_ROWS} productos permitidos para el intercambio Excel.']})
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = 'Inventario'
        sheet.append(HEADERS)
        for product in products:
            sheet.append([product.pk, product.name, product.get_category_display(), product.quantity,
                          product.unit_price, product.high_season_price, product.replacement_cost])
            sheet.cell(sheet.max_row, 2).data_type = "s"
        for _ in range(min(50, MAX_ROWS - len(products))):
            sheet.append([None, None, None, None, None, None, None])
        for cell in sheet[1]:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='173F4F')
        for column, width in zip('ABCDEFG', [12, 40, 22, 15, 27, 25, 25]):
            sheet.column_dimensions[column].width = width
        for row in sheet.iter_rows(min_row=2):
            for cell in row[4:]: cell.number_format = '#,##0.00'
        sheet.freeze_panes = 'B2'
        sheet.auto_filter.ref = sheet.dimensions
        validation = DataValidation(type='list', formula1='"Vajilla,Mobiliario,Mantelería,Carpas,Otros"')
        sheet.add_data_validation(validation)
        validation.add(f'C2:C{MAX_ROWS + 1}')
        colors_sheet = workbook.create_sheet('Colores')
        colors_sheet.append(COLOR_HEADERS)
        color_count = 0
        for product in products:
            for color in product.colors.all():
                color_count += 1
                if color_count > MAX_ROWS:
                    raise ValidationError({'errors': ['El inventario supera los 5000 colores permitidos para el intercambio Excel.']})
                colors_sheet.append([product.pk, color.name, color.quantity])
                colors_sheet.cell(colors_sheet.max_row, 2).data_type = 's'
        for _ in range(min(50, MAX_ROWS - color_count)):
            colors_sheet.append([None, None, None])
        colors_sheet.freeze_panes = 'A2'
        for column, width in zip('ABC', [18, 35, 18]):
            colors_sheet.column_dimensions[column].width = width
        for cell in colors_sheet[1]:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='173F4F')
        instructions = workbook.create_sheet('Instrucciones')
        for text in [
            'Completa Inventario y conserva los encabezados. No uses fórmulas.',
            'Conserva el ID de productos existentes. Deja ID vacío para buscar por nombre o crear un producto.',
            'Categorías: Vajilla, Mobiliario, Mantelería, Carpas, Otros (también se aceptan códigos).',
            'Cantidad: entero no negativo. Precios: no negativos con máximo dos decimales.',
            'Temporada alta: del 15 de noviembre al 1 de enero, ambos inclusive.',
            'Precio temporada alta vacío usa el precio normal; cero es un precio válido.',
            'Las filas completamente vacías se ignoran. No se elimina ningún producto.',
            'Colores es opcional: ID equipo identifica una familia existente. Cada color tiene su propia cantidad.',
            'Las seis familias suman sus existencias de Colores; la Cantidad de Inventario no modifica ese total.',
            'Para colores de una familia nueva, crea primero la familia y vuelve a exportar para obtener su ID.',
            'Omitir un color conserva su cantidad; para agotarlo captura cero. No se reactivan productos agrupados.',
            'Excel agrega o actualiza colores por nombre; no los renombra ni elimina.',
            'Para corregir el nombre de un color conservando su ID e historial, usa el editor Colores del sistema.',
            'Revisa la vista previa antes de confirmar. La confirmación vence en 15 minutos.',
        ]: instructions.append([text])
        instructions.column_dimensions['A'].width = 120
        stream = BytesIO(); workbook.save(stream)
        response = HttpResponse(stream.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = 'attachment; filename="inventario.xlsx"'
        return response


def numeric(value, label, errors, *, nullable=False, integer=False):
    if value in (None, '') and nullable: return None
    try:
        if isinstance(value, bool): raise ValueError
        number = Decimal(str(value))
        if not number.is_finite() or number < 0: raise ValueError
        if integer:
            if number != number.to_integral_value() or number > 2147483647: raise ValueError
            return int(number)
        if number > Decimal('9999999999.99') or number != number.quantize(Decimal('.01')): raise ValueError
        return str(number.quantize(Decimal('.01')))
    except (InvalidOperation, ValueError, TypeError):
        errors.append(f'{label}: introduce un número no negativo' + (' entero.' if integer else ' con máximo dos decimales.'))
        return None


def preview_workbook(upload, user_id):
    if not upload or not upload.name.lower().endswith('.xlsx'):
        raise ValidationError({'errors': ['Selecciona un archivo .xlsx.']})
    if upload.size > MAX_BYTES:
        raise ValidationError({'errors': ['El archivo supera el límite de 5 MB.']})
    try:
        data = upload.read()
        with ZipFile(BytesIO(data)) as archive:
            if sum(entry.file_size for entry in archive.infolist()) > 30 * 1024 * 1024:
                raise ValueError
        workbook = load_workbook(BytesIO(data), read_only=True, data_only=False)
        sheet = workbook['Inventario'] if 'Inventario' in workbook.sheetnames else workbook.active
        if sheet.max_row > MAX_ROWS + 1 or sheet.max_column > 7:
            raise ValidationError({'errors': ['El archivo admite hasta 5000 filas y siete columnas.']})
        source = sheet.iter_rows()
        if [cell.value for cell in next(source, [])] != HEADERS:
            raise ValidationError({'errors': ['Los encabezados no coinciden con la plantilla de inventario.']})
        records = list(InventoryProduct.objects.prefetch_related("colors").all())
        by_id = {item.pk: item for item in records}
        by_name = {item.name_key: item for item in records}
        categories = {normalize_text(value): code for code, label in InventoryProduct.Category.choices for value in (code, label)}
        rows, validated, seen_names, seen_ids = [], [], set(), set()
        for row_number, source_cells in enumerate(source, 2):
            has_formula = any(cell.data_type == "f" for cell in source_cells)
            cells = [cell.value for cell in source_cells] + [None] * (7 - len(source_cells))
            if all(value in (None, '') for value in cells): continue
            errors = []
            raw_id, name, category, quantity, normal, high, replacement = cells
            name = canonical_family(name) or str(name or '').strip()
            key = normalize_text(name)
            if not name or len(name) > 120: errors.append('Equipo: el nombre es requerido y admite hasta 120 caracteres.')
            if has_formula: errors.append('No se permiten fórmulas.')
            product = None
            if raw_id not in (None, ''):
                identity = numeric(raw_id, 'ID', errors, integer=True)
                product = by_id.get(identity)
                if product is None: errors.append('El ID no corresponde a un producto existente.')
            else:
                product = by_name.get(key)
                if canonical_family(name):
                    matches = [record for record in records if catalog_key(record.name) == catalog_key(name)]
                    if len(matches) > 1:
                        errors.append('El nombre de familia es ambiguo. Revisa el inventario.')
                    elif matches:
                        product = matches[0]
            if product and not product.is_active:
                errors.append('Este producto está inactivo; no se puede modificar ni reactivar mediante Excel.')
            if product and product.requires_color and not canonical_family(name) and product.colors.exists():
                errors.append('Un producto con colores debe conservar su familia.')
            if key in seen_names or (product and product.pk in seen_ids): errors.append('Producto duplicado en el archivo.')
            seen_names.add(key)
            if product: seen_ids.add(product.pk)
            conflict = by_name.get(key)
            if conflict and product and conflict.pk != product.pk: errors.append('El nombre pertenece a otro ID.')
            category_code = categories.get(normalize_text(str(category or '')))
            if not category_code: errors.append('Categoría inválida.')
            row = dict(rowNumber=row_number, action='update' if product else 'create', name=name,
                       category=category_code or str(category or ''), quantity=numeric(quantity, 'Cantidad', errors, integer=True),
                       unitPrice=numeric(normal, 'Precio normal', errors), highSeasonPrice=numeric(high, 'Precio temporada alta', errors, nullable=True),
                       replacementCost=numeric(replacement, 'Costo de reposición', errors), errors=errors)
            rows.append(row)
            validated.append({'id': product.pk if product else None, 'before': fingerprint(product) if product else None, 'row': row})
        if not rows: raise ValidationError({'errors': ['El archivo no contiene productos.']})
        color_rows, color_updates, color_errors = preview_colors(workbook, by_id)
        for item in validated:
            if canonical_family(item['row']['name']):
                product = by_id.get(item['id'])
                quantities = {color.name_key:color.quantity for color in product.colors.all()} if product else {}
                for update in color_updates:
                    if update['productId'] == item['id']:
                        quantities[catalog_key(update['name'])] = update['quantity']
                derived_quantity = sum(quantities.values())
                if product and product.quantity != sum(color.quantity for color in product.colors.all()):
                    distribution = [update for update in color_updates if update['productId'] == product.pk]
                    if not distribution or derived_quantity != product.quantity:
                        item['row']['errors'].append(f'Hay {product.quantity} existencias sin distribuir. Completa Colores con esa distribución o configúrala en el inventario antes de importar.')
                if product and not product.requires_color and product.quantity > 0:
                    item['row']['errors'].append('Usa la reorganización para convertir este producto en una familia con colores.')
                if not product and item['row']['quantity']:
                    item['row']['errors'].append('Crea primero la familia con cantidad cero; después registra sus colores y existencias.')
                item['row']['quantity'] = derived_quantity
        valid = not color_errors and not any(row['errors'] for row in rows) and not any(row['errors'] for row in color_rows)
        return dict(rows=rows, colors=color_rows, errors=color_errors, createCount=sum(row['action'] == 'create' for row in rows),
                    updateCount=sum(row['action'] == 'update' for row in rows), canImport=valid,
                    token=signing.dumps({'user': user_id, 'items': validated, 'colors': color_updates}, salt=TOKEN_SALT, compress=True) if valid else None)
    except ValidationError: raise
    except Exception as exc:
        raise ValidationError({'errors': ['No se pudo leer el archivo .xlsx. Verifica que sea válido.']}) from exc
    finally:
        if 'workbook' in locals(): workbook.close()


def preview_colors(workbook, by_id):
    if 'Colores' not in workbook.sheetnames:
        return [], [], []
    sheet = workbook['Colores']
    if sheet.max_row > MAX_ROWS + 1 or sheet.max_column > 3:
        return [], [], ['Colores admite hasta 5000 filas y tres columnas.']
    source = sheet.iter_rows()
    if [cell.value for cell in next(source, [])] != COLOR_HEADERS:
        return [], [], ['Los encabezados de Colores no coinciden con la plantilla.']
    rows, updates, seen = [], [], set()
    quantities = {}
    for row_number, cells in enumerate(source, 2):
        values = [cell.value for cell in cells] + [None] * (3 - len(cells))
        if all(value in (None, '') for value in values):
            continue
        errors = []
        raw_id, name, quantity = values
        product_id = numeric(raw_id, 'ID equipo', errors, integer=True)
        product = by_id.get(product_id)
        name = str(name or '').strip()
        key = catalog_key(name)
        if any(cell.data_type == 'f' for cell in cells):
            errors.append('No se permiten fórmulas en Colores.')
        if not key or len(name) > 80:
            errors.append('El color es requerido y admite hasta 80 caracteres.')
        if not product or not product.is_active or not product.requires_color:
            errors.append('ID equipo debe identificar una familia activa existente.')
        if (product_id, key) in seen:
            errors.append('Color duplicado para el mismo equipo.')
        seen.add((product_id, key))
        quantity = numeric(quantity, 'Cantidad de color', errors, integer=True)
        if product:
            pending = quantities.setdefault(product_id, {color.name_key:color.quantity for color in product.colors.all()})
            pending[key] = quantity or 0
            if sum(pending.values()) > 2147483647:
                errors.append('La suma de existencias supera el límite permitido.')
        existing = next((color for color in product.colors.all() if color.name_key == key), None) if product else None
        row = {'rowNumber':row_number, 'productId':product_id, 'name':name, 'quantity':quantity,
               'action':'update' if existing else 'create', 'errors':errors}
        rows.append(row)
        if not errors:
            updates.append({'productId':product_id, 'name':name, 'quantity':quantity, 'before':fingerprint(product)})
    return rows, updates, []


class InventoryImportPreviewView(APIView):
    permission_classes = [IsAdminUser]
    def post(self, request):
        return Response(preview_workbook(request.FILES.get('file'), request.user.pk))


class InventoryImportConfirmView(APIView):
    permission_classes = [IsAdminUser]
    def post(self, request):
        try:
            payload = signing.loads(request.data.get('token', ''), salt=TOKEN_SALT, max_age=TOKEN_AGE)
            if payload['user'] != request.user.pk: raise ValueError
        except (signing.BadSignature, ValueError, TypeError, KeyError):
            raise ValidationError({'errors': ['La vista previa venció o no es válida. Genera una nueva.']})
        try:
            with transaction.atomic():
                current = list(InventoryProduct.objects.select_for_update().prefetch_related("colors").all())
                by_id = {item.pk: item for item in current}
                by_name = {item.name_key: item for item in current}
                for item in payload['items']:
                    product = by_id.get(item['id'])
                    conflict = by_name.get(normalize_text(item['row']['name']))
                    if (item['id'] and (not product or fingerprint(product) != item['before'])) or (conflict and conflict.pk != item['id']):
                        raise ValidationError({'errors': ['El inventario cambió desde la vista previa. Genera una nueva.']})
                for update in payload.get('colors', []):
                    product = by_id.get(update['productId'])
                    if not product or not product.is_active or fingerprint(product) != update['before']:
                        raise ValidationError({'errors': ['Los colores cambiaron desde la vista previa. Genera una nueva.']})
                created = updated = 0
                for item in payload['items']:
                    row = item['row']
                    product = by_id[item['id']] if item['id'] else InventoryProduct()
                    product.name = row['name']; product.category = row['category']; product.quantity = row['quantity']
                    product.unit_price = row['unitPrice']; product.high_season_price = row['highSeasonPrice']; product.replacement_cost = row['replacementCost']
                    product.save()
                    if item['id']: updated += 1
                    else: created += 1
                affected = set()
                for update in payload.get('colors', []):
                    product = by_id[update['productId']]
                    color, _ = InventoryProductColor.objects.get_or_create(product=product, name_key=catalog_key(update['name']), defaults={'name':update['name']})
                    color.name = update['name']
                    color.quantity = update['quantity']
                    color.save()
                    affected.add(product.pk)
                for product_id in affected:
                    by_id[product_id].sync_color_quantity()
        except IntegrityError as exc:
            raise ValidationError({'errors': ['El inventario cambió. Genera una nueva vista previa.']}) from exc
        return Response({'created': created, 'updated': updated})
