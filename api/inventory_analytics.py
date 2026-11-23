"""Resolve reviewed catalog identities and exact, unambiguous historical aliases."""
from collections import defaultdict
from .models import InventoryProduct, InventoryProductColor, catalog_key


class InventoryAnalyticsResolver:
    def __init__(self, load_colors=True):
        self.products = {product.pk: product for product in InventoryProduct.objects.select_related('canonical_product', 'canonical_color')}
        self.colors = {color.pk:color for color in InventoryProductColor.objects.all()} if load_colors else {}
        self.aliases = defaultdict(list)
        for product in self.products.values():
            self.aliases[catalog_key(product.name)].append(product)

    def resolve_source(self, item):
        product = self.products.get(item.inventory_product_id)
        if product is None and not item.inventory_product_id:
            matches = self.aliases.get(catalog_key(item.equipment), [])
            product = matches[0] if len(matches) == 1 else None
        return product

    def resolve(self, item):
        product = self.resolve_source(item)
        color = item.color or ''
        if product and product.canonical_product_id:
            if product.canonical_color:
                color = product.canonical_color.name
            product = product.canonical_product
        else:
            registered = self.colors.get(item.inventory_color_id)
            if registered and product and registered.product_id == product.pk:
                color = registered.name
        return product, color
