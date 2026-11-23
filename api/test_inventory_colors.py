from decimal import Decimal
from types import SimpleNamespace
from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase
from .models import InventoryProduct, Quotation, QuotationItem
from .tests import build_quotation_payload

class InventoryColorTests(APITestCase):
    def setUp(self):
        self.client.force_authenticate(get_user_model().objects.create_user(username='colors', is_staff=True))

    def product(self, name='Mantel para tablón', quantity=0):
        return InventoryProduct.objects.create(name=name, quantity=quantity, unit_price=10)

    def test_six_families_recognized_and_other_products_unchanged(self):
        product = self.product('MANTEL PARA TABLON')
        response = self.client.get('/api/inventory/')
        item = response.data[0]
        self.assertTrue(item['requiresColor'])
        self.assertEqual(item['colors'], [])
        self.assertEqual(item['name'], 'Mantel para tablón')
        self.assertFalse(self.product('Mantel blanco').requires_color)

    def test_registered_color_stock_and_normalized_uniqueness(self):
        product = self.product()
        url = f'/api/inventory/{product.pk}/colors/'
        response = self.client.post(url, {'name':'Azúl', 'quantity':5}, format='json')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.client.post(url, {'name':' azul ', 'quantity':1}, format='json').status_code, 400)
        product.refresh_from_db(); self.assertEqual(product.quantity, 5)
        color_id = response.data['colors'][0]['id']
        response = self.client.put(f'{url}{color_id}/', {'name':'Azul', 'quantity':8}, format='json')
        self.assertEqual(response.status_code, 200)
        product.refresh_from_db(); self.assertEqual(product.quantity, 8)
        self.client.put(f'/api/inventory/{product.pk}/', {'name':product.name,'quantity':999,'unitPrice':'11'}, format='json')
        product.refresh_from_db(); self.assertEqual(product.quantity, 8)

    def test_delete_soft_deactivates_and_hides(self):
        product = self.product('Silla')
        self.assertEqual(self.client.delete(f'/api/inventory/{product.pk}/').status_code, 204)
        product.refresh_from_db(); self.assertFalse(product.is_active)
        self.assertEqual(self.client.get('/api/inventory/').data, [])

    def preview(self, sources, target='Mantel para tablón'):
        return self.client.post('/api/inventory/grouping/preview/', {
            'targetName':target, 'unitPrice':'25', 'highSeasonPrice':None, 'replacementCost':'100',
            'sourceMappings':[{'sourceId':p.pk,'color':c} for p,c in sources]}, format='json')

    def test_grouping_preview_readonly_and_confirm_preserves_history(self):
        source = self.product('Mantel tablón azul', 5)
        quotation = Quotation.objects.create(client_name='Cliente')
        item = QuotationItem.objects.create(quotation=quotation, inventory_product=source, equipment=source.name, quantity=2, unit_price=11, total=22)
        preview = self.preview([(source,'Azul')])
        self.assertEqual(preview.status_code, 200)
        self.assertTrue(preview.data['canConfirm'])
        self.assertEqual(preview.data['historyLinks'], 1)
        self.assertEqual(InventoryProduct.objects.count(), 1)
        response = self.client.post('/api/inventory/grouping/confirm/', {'token':preview.data['token']}, format='json')
        self.assertEqual(response.status_code, 200)
        target = InventoryProduct.objects.get(pk=response.data['targetProductId'])
        self.assertEqual(target.quantity, 5)
        self.assertEqual(target.colors.get().name, 'Azul')
        source.refresh_from_db(); self.assertFalse(source.is_active)
        self.assertEqual(source.canonical_product_id, target.pk)
        item.refresh_from_db(); self.assertEqual(item.equipment, 'Mantel tablón azul')
        self.assertEqual(item.unit_price, Decimal('11'))
        self.assertEqual(item.inventory_product_id, source.pk)
        self.assertEqual(self.client.post('/api/inventory/grouping/confirm/', {'token':preview.data['token']}, format='json').status_code, 400)

    def test_grouping_sums_existing_colors_and_detects_stale_stock(self):
        target = self.product()
        self.client.post(f'/api/inventory/{target.pk}/colors/', {'name':'Azul', 'quantity':3}, format='json')
        source = self.product('Variante azul', 5)
        preview = self.preview([(source,'AZUL')])
        self.assertEqual(preview.data['colors'][0]['quantity'], 8)
        self.client.put(f'/api/inventory/{target.pk}/colors/{target.colors.get().pk}/', {'name':'Azul','quantity':4}, format='json')
        response = self.client.post('/api/inventory/grouping/confirm/', {'token':preview.data['token']}, format='json')
        self.assertEqual(response.status_code, 400)
        source.refresh_from_db(); self.assertTrue(source.is_active)

    def test_grouping_rejects_duplicates_and_invalid_family(self):
        source = self.product('Variante', 5)
        self.assertFalse(self.preview([(source,'Azul'),(source,'Rojo')]).data['canConfirm'])
        self.assertFalse(self.preview([(source,'Azul')], 'Sillas').data['canConfirm'])

    def test_new_quotation_requires_registered_color_and_stores_snapshot(self):
        product = self.product()
        response = self.client.post(f'/api/inventory/{product.pk}/colors/', {'name':'Azul','quantity':3}, format='json')
        self.assertEqual(response.status_code, 201)
        payload = build_quotation_payload()
        payload['equipmentItems'][0].update(productId=product.pk, equipment=product.name)
        self.assertEqual(self.client.post('/api/quotations/', payload, format='json').status_code, 400)
        payload['equipmentItems'][0].update(colorId=response.data['colors'][0]['id'], color='Texto no confiable')
        response = self.client.post('/api/quotations/', payload, format='json')
        self.assertEqual(response.status_code, 201)
        item = QuotationItem.objects.get()
        self.assertEqual(item.color, 'Azul')
        self.assertEqual(item.inventory_color_id, payload['equipmentItems'][0]['colorId'])

    def test_legacy_no_color_item_edit_allowed_only_in_original_note(self):
        from .serializers import QuotationNoteSerializer
        product = self.product()
        quotation = Quotation.objects.create(client_name='Cliente')
        QuotationItem.objects.create(quotation=quotation, inventory_product=product, equipment=product.name, quantity=2, unit_price=10, total=20)
        payload = build_quotation_payload()
        payload['equipmentItems'][0].update(productId=product.pk, equipment=product.name)
        existing = QuotationNoteSerializer(data=payload, context={'quotation':quotation})
        self.assertTrue(existing.is_valid(), existing.errors)
        new = QuotationNoteSerializer(data=payload)
        self.assertFalse(new.is_valid())

    def test_analytics_use_ids_and_grouped_exact_alias_colors(self):
        from .views import AccountingOverviewView
        source = self.product('Mantel tablón azul', 5)
        preview = self.preview([(source,'Azul')])
        response = self.client.post('/api/inventory/grouping/confirm/', {'token':preview.data['token']}, format='json')
        target = InventoryProduct.objects.get(pk=response.data['targetProductId'])
        distinct = self.product('Mantel redondo', 0)
        quotation = Quotation.objects.create(client_name='Cliente')
        QuotationItem.objects.create(quotation=quotation, inventory_product=source, equipment=source.name, quantity=2, total=20)
        QuotationItem.objects.create(quotation=quotation, equipment=source.name.upper(), quantity=3, total=30)
        QuotationItem.objects.create(quotation=quotation, inventory_product=distinct, equipment=distinct.name, quantity=4, total=40)
        orders = [SimpleNamespace(quotation=quotation)]
        view = AccountingOverviewView()
        products = view._build_top_products(orders)
        canonical = next(row for row in products if row.get('productId') == target.pk)
        self.assertEqual(canonical['totalQty'], 5)
        self.assertEqual(canonical['noteCount'], 1)
        self.assertEqual(len(products), 2)
        self.assertEqual(view._build_top_colors(orders)[0]['count'], 5)

    def test_excel_colors_round_trip_and_derived_quantity(self):
        from io import BytesIO
        from openpyxl import load_workbook
        from django.core.files.uploadedfile import SimpleUploadedFile
        product = self.product()
        self.client.post(f'/api/inventory/{product.pk}/colors/', {'name':'Azul','quantity':3}, format='json')
        response = self.client.get('/api/inventory/export/excel/')
        workbook = load_workbook(BytesIO(response.content))
        self.assertIn('Colores', workbook.sheetnames)
        workbook['Colores'].cell(2,3).value = 8
        workbook['Inventario'].cell(2,4).value = 999
        stream = BytesIO(); workbook.save(stream)
        preview = self.client.post('/api/inventory/import/preview/', {'file':SimpleUploadedFile('inventario.xlsx',stream.getvalue())}, format='multipart')
        self.assertTrue(preview.data['canImport'])
        self.assertEqual(preview.data['rows'][0]['quantity'], 8)
        response = self.client.post('/api/inventory/import/confirm/', {'token':preview.data['token']}, format='json')
        self.assertEqual(response.status_code, 200)
        product.refresh_from_db(); self.assertEqual(product.quantity, 8)

    def test_excel_does_not_reactivate_grouped_source(self):
        from io import BytesIO
        from openpyxl import Workbook
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .inventory_excel import HEADERS
        source = self.product('Variante azul', 5)
        preview = self.preview([(source,'Azul')])
        self.client.post('/api/inventory/grouping/confirm/', {'token':preview.data['token']}, format='json')
        workbook = Workbook(); workbook.active.append(HEADERS)
        workbook.active.append([source.pk,source.name,'Otros',999,10,None,0])
        stream = BytesIO(); workbook.save(stream)
        response = self.client.post('/api/inventory/import/preview/', {'file':SimpleUploadedFile('inventario.xlsx',stream.getvalue())}, format='multipart')
        self.assertFalse(response.data['canImport'])

    def test_grouped_presenter_keeps_original_and_supplies_explicit_alias(self):
        from .presenters import build_quotation_note
        source = self.product('Variante azul', 5)
        quotation = Quotation.objects.create(client_name='Cliente')
        QuotationItem.objects.create(quotation=quotation, inventory_product=source, equipment=source.name, quantity=2, total=20)
        preview = self.preview([(source,'Azul')])
        grouped = self.client.post('/api/inventory/grouping/confirm/', {'token':preview.data['token']}, format='json')
        item = build_quotation_note(quotation)['equipmentItems'][0]
        self.assertEqual(item['productId'], source.pk)
        self.assertEqual(item['equipment'], source.name)
        self.assertEqual(item['canonicalProductId'], grouped.data['targetProductId'])
        self.assertEqual(item['canonicalColor'], 'Azul')
        self.assertEqual(item['canonicalEquipment'], 'Mantel para tablón')
        self.assertIsNotNone(item['canonicalColorId'])

    def test_grouping_blocks_unassigned_target_stock(self):
        self.product(quantity=10)
        source = self.product('Variante azul', 5)
        preview = self.preview([(source,'Azul')])
        self.assertFalse(preview.data['canConfirm'])
        self.assertTrue(preview.data['errors'])

    def test_snapshot_and_inactive_registered_line_remain_editable(self):
        from .serializers import QuotationNoteSerializer
        product = self.product()
        self.client.post(f'/api/inventory/{product.pk}/colors/', {'name':'Azul','quantity':3}, format='json')
        color = product.colors.get()
        quotation = Quotation.objects.create(client_name='Cliente')
        QuotationItem.objects.create(quotation=quotation, inventory_product=product, inventory_color=color, color='Azul', equipment=product.name, quantity=2, total=20)
        color.name = 'Azul marino'; color.save()
        product.is_active = False; product.save()
        payload = build_quotation_payload()
        payload['equipmentItems'][0].update(productId=product.pk, colorId=color.pk, color='Azul', equipment=product.name)
        serializer = QuotationNoteSerializer(data=payload, context={'quotation':quotation})
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data['equipmentItems'][0]['color'], 'Azul')
        self.assertFalse(QuotationNoteSerializer(data=payload).is_valid())

    def test_grouped_alias_cannot_be_renamed_from_stale_editor(self):
        source = self.product('Variante azul', 5)
        preview = self.preview([(source,'Azul')])
        self.client.post('/api/inventory/grouping/confirm/', {'token':preview.data['token']}, format='json')
        response = self.client.put(f'/api/inventory/{source.pk}/', {'name':'Renombrado','quantity':2,'unitPrice':'10'}, format='json')
        self.assertEqual(response.status_code, 400)
        source.refresh_from_db(); self.assertEqual(source.name, 'Variante azul')

    def test_family_creation_rejects_existing_accent_variant_without_data_migration(self):
        product = self.product()
        InventoryProduct.objects.filter(pk=product.pk).update(name='Mantel para tablon', name_key='mantel para tablon')
        response = self.client.post('/api/inventory/', {'name':'Mantel para tablón', 'quantity':0, 'unitPrice':'10'}, format='json')
        self.assertEqual(response.status_code, 400)

    def test_color_snapshot_display_does_not_double_color(self):
        item = QuotationItem(equipment='Servilletas', color='Azul')
        self.assertEqual(item.display_equipment, 'Servilletas — Azul')
        item.equipment = 'Servilletas — Azul'
        self.assertEqual(item.display_equipment, 'Servilletas — Azul')

    def test_excel_colors_stale_change_blocks_parent_prices(self):
        from io import BytesIO
        from openpyxl import load_workbook
        from django.core.files.uploadedfile import SimpleUploadedFile
        product = self.product()
        response = self.client.post(f'/api/inventory/{product.pk}/colors/', {'name':'Azul','quantity':3}, format='json')
        color_id = response.data['colors'][0]['id']
        response = self.client.get('/api/inventory/export/excel/')
        workbook = load_workbook(BytesIO(response.content)); workbook['Inventario'].cell(2,5).value = 999
        stream = BytesIO(); workbook.save(stream)
        preview = self.client.post('/api/inventory/import/preview/', {'file':SimpleUploadedFile('inventario.xlsx',stream.getvalue())}, format='multipart')
        self.client.put(f'/api/inventory/{product.pk}/colors/{color_id}/', {'name':'Azul','quantity':4}, format='json')
        response = self.client.post('/api/inventory/import/confirm/', {'token':preview.data['token']}, format='json')
        self.assertEqual(response.status_code, 400)
        product.refresh_from_db(); self.assertEqual(product.unit_price, Decimal('10'))

    def test_legacy_unassigned_stock_not_lost_on_price_edit_or_excel_roundtrip(self):
        from io import BytesIO
        from django.core.files.uploadedfile import SimpleUploadedFile
        product = self.product(quantity=50)
        response = self.client.put(f'/api/inventory/{product.pk}/', {'name':product.name,'quantity':50,'unitPrice':'20'}, format='json')
        self.assertEqual(response.status_code, 200)
        product.refresh_from_db(); self.assertEqual(product.quantity, 50)
        response = self.client.get('/api/inventory/export/excel/')
        preview = self.client.post('/api/inventory/import/preview/', {'file':SimpleUploadedFile('inventario.xlsx',response.content)}, format='multipart')
        self.assertFalse(preview.data['canImport'])
        product.refresh_from_db(); self.assertEqual(product.quantity, 50)

    def test_manual_rename_into_family_with_stock_requires_grouping(self):
        product = self.product('Variante azul', 8)
        response = self.client.put(f'/api/inventory/{product.pk}/', {'name':'Bandas','quantity':8,'unitPrice':'20'}, format='json')
        self.assertEqual(response.status_code, 400)
        product.refresh_from_db(); self.assertEqual(product.quantity, 8)

    def test_null_id_historical_alias_supplies_confirmed_metadata_without_rewriting(self):
        from .presenters import build_quotation_note
        source = self.product('Variante azul', 5)
        quotation = Quotation.objects.create(client_name='Cliente')
        line = QuotationItem.objects.create(quotation=quotation, equipment=source.name.upper(), quantity=2, total=20)
        preview = self.preview([(source,'Azul')])
        grouped = self.client.post('/api/inventory/grouping/confirm/', {'token':preview.data['token']}, format='json')
        item = build_quotation_note(quotation)['equipmentItems'][0]
        self.assertIsNone(item['productId'])
        self.assertEqual(item['equipment'], 'VARIANTE AZUL')
        self.assertEqual(item['canonicalProductId'], grouped.data['targetProductId'])
        self.assertEqual(item['canonicalColor'], 'Azul')
        line.refresh_from_db(); self.assertIsNone(line.inventory_product_id)

    def test_unknown_sizes_are_not_fuzzy_merged(self):
        from .views import AccountingOverviewView
        quotation = Quotation.objects.create(client_name='Cliente')
        for size in (180, 280):
            QuotationItem.objects.create(quotation=quotation, equipment=f'Mantel redondo {size}', quantity=2, total=20)
        rows = AccountingOverviewView()._build_top_products([SimpleNamespace(quotation=quotation)])
        self.assertEqual(len(rows), 2)

    def test_renamed_registered_color_aggregates_current_name_preserving_snapshot(self):
        from .views import AccountingOverviewView
        product = self.product()
        self.client.post(f'/api/inventory/{product.pk}/colors/', {'name':'Azul','quantity':3}, format='json')
        color = product.colors.get()
        quotation = Quotation.objects.create(client_name='Cliente')
        old = QuotationItem.objects.create(quotation=quotation, inventory_product=product, inventory_color=color, color='Azul', equipment=product.name, quantity=2, total=20)
        self.client.put(f'/api/inventory/{product.pk}/colors/{color.pk}/', {'name':'Azul marino','quantity':3}, format='json')
        QuotationItem.objects.create(quotation=quotation, inventory_product=product, inventory_color=color, color='Azul marino', equipment=product.name, quantity=3, total=30)
        rows = AccountingOverviewView()._build_top_colors([SimpleNamespace(quotation=quotation)])
        self.assertEqual(rows, [{'color':'Azul marino','count':5,'noteCount':1}])
        old.refresh_from_db(); self.assertEqual(old.color, 'Azul')

    def test_ambiguous_unknown_colors_are_not_counted_twice(self):
        from .views import AccountingOverviewView
        quotation = Quotation.objects.create(client_name='Cliente')
        QuotationItem.objects.create(quotation=quotation, equipment='Mantel blanco negro', quantity=3, total=30)
        self.assertEqual(AccountingOverviewView()._build_top_colors([SimpleNamespace(quotation=quotation)]), [])

    def test_excel_new_family_stock_requires_color_setup(self):
        from io import BytesIO
        from openpyxl import Workbook
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .inventory_excel import HEADERS
        workbook = Workbook(); workbook.active.append(HEADERS)
        workbook.active.append([None,'Bandas','Mantelería',50,10,None,0])
        stream = BytesIO(); workbook.save(stream)
        response = self.client.post('/api/inventory/import/preview/', {'file':SimpleUploadedFile('inventario.xlsx',stream.getvalue())}, format='multipart')
        self.assertFalse(response.data['canImport'])
        self.assertIsNone(response.data['token'])
        self.assertEqual(InventoryProduct.objects.count(), 0)

    def test_excel_without_id_resolves_legacy_family_and_detects_duplicate_identity(self):
        from io import BytesIO
        from openpyxl import Workbook
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .inventory_excel import HEADERS
        product = self.product()
        InventoryProduct.objects.filter(pk=product.pk).update(name='Mantel  para  tablon', name_key='mantel  para  tablon')
        def preview(rows):
            workbook = Workbook(); workbook.active.append(HEADERS)
            for row in rows: workbook.active.append(row)
            stream = BytesIO(); workbook.save(stream)
            return self.client.post('/api/inventory/import/preview/', {'file':SimpleUploadedFile('inventario.xlsx',stream.getvalue())}, format='multipart')
        row = [None,'MANTEL PARA TABLÓN','Mantelería',0,10,None,0]
        response = preview([row])
        self.assertTrue(response.data['canImport'])
        self.assertEqual(response.data['updateCount'], 1)
        explicit = [product.pk,'Mantel para tablón','Mantelería',0,10,None,0]
        self.assertFalse(preview([row,explicit]).data['canImport'])

    def test_list_catalog_queries_are_bounded_per_request(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from .models import Order
        for index in range(3):
            for order_status in (Order.OperationalStatus.PROGRAMADA, Order.OperationalStatus.RECOGIDO):
                quotation = Quotation.objects.create(client_name=f'Cliente {index}')
                Order.objects.create(quotation=quotation, operational_status=order_status)
        for endpoint in ['/api/quotations/', '/api/orders/', '/api/orders/archive/']:
            with self.subTest(endpoint=endpoint):
                with CaptureQueriesContext(connection) as queries:
                    response = self.client.get(endpoint)
                self.assertEqual(response.status_code, 200)
                catalog_queries = [query['sql'] for query in queries if 'FROM "api_inventoryproduct"' in query['sql']]
                self.assertLessEqual(len(catalog_queries), 1)

    def test_prefetched_inventory_fingerprints_do_not_query_per_product(self):
        from .inventory_excel import fingerprint
        from .inventory_grouping import color_state
        first = self.product()
        second = self.product('Bandas')
        self.client.post(f'/api/inventory/{first.pk}/colors/', {'name':'Azul','quantity':3}, format='json')
        self.client.post(f'/api/inventory/{second.pk}/colors/', {'name':'Rojo','quantity':4}, format='json')
        products = list(InventoryProduct.objects.prefetch_related('colors'))
        with self.assertNumQueries(0):
            for product in products:
                self.assertTrue(fingerprint(product))
                self.assertTrue(color_state(product))
