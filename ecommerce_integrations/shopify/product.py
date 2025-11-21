import json
from typing import Optional

import frappe
from frappe import _, msgprint
from frappe.utils import cint, cstr
from frappe.utils.nestedset import get_root_of
from shopify.resources import Product, Variant
from shopify import GraphQL

from ecommerce_integrations.ecommerce_integrations.doctype.ecommerce_item import (
    ecommerce_item,
)
from ecommerce_integrations.shopify.connection import temp_shopify_session
from ecommerce_integrations.shopify.constants import (
    ITEM_SELLING_RATE_FIELD,
    MODULE_NAME,
    SETTING_DOCTYPE,
    SHOPIFY_VARIANTS_ATTR_LIST,
    SUPPLIER_ID_FIELD,
    WEIGHT_TO_ERPNEXT_UOM_MAP,
)
from ecommerce_integrations.shopify.utils import create_shopify_log


class ShopifyProduct:
    def __init__(
        self,
        product_id: str,
        variant_id: str | None = None,
        sku: str | None = None,
        has_variants: int | None = 0,
    ):
        self.product_id = str(product_id)
        self.variant_id = str(variant_id) if variant_id else None
        self.sku = str(sku) if sku else None
        self.has_variants = has_variants
        self.setting = frappe.get_doc(SETTING_DOCTYPE)

        if not self.setting.is_enabled():
            frappe.throw(
                _("Can not create Shopify product when integration is disabled.")
            )

    def is_synced(self) -> bool:
        return ecommerce_item.is_synced(
            MODULE_NAME,
            integration_item_code=self.product_id,
            variant_id=self.variant_id,
            sku=self.sku,
        )

    def get_erpnext_item(self):
        return ecommerce_item.get_erpnext_item(
            MODULE_NAME,
            integration_item_code=self.product_id,
            variant_id=self.variant_id,
            sku=self.sku,
            has_variants=self.has_variants,
        )

    def sync_product(self):
        if not self.is_synced():
            product_dict = self.fetch_shopify_product(self.product_id)

            self._make_item(product_dict)

    def _make_item(self, product_dict):
        _add_weight_details(product_dict)

        warehouse = self.setting.warehouse

        if _has_variants(product_dict):
            self.has_variants = 1
            attributes = self._create_attribute(product_dict)
            self._create_item(product_dict, warehouse, 1, attributes)
            self._create_item_variants(product_dict, warehouse, attributes)

        else:
            product_dict["variant_id"] = product_dict["variants"][0]["id"]
            self._create_item(product_dict, warehouse)

    def _create_attribute(self, product_dict):
        attribute = []
        for attr in product_dict.get("options"):
            if not frappe.db.get_value("Item Attribute", attr.get("name"), "name"):
                frappe.get_doc(
                    {
                        "doctype": "Item Attribute",
                        "attribute_name": attr.get("name"),
                        "item_attribute_values": [
                            {"attribute_value": attr_value, "abbr": attr_value}
                            for attr_value in attr.get("values")
                        ],
                    }
                ).insert()
                attribute.append({"attribute": attr.get("name")})

            else:
                # check for attribute values
                item_attr = frappe.get_doc("Item Attribute", attr.get("name"))
                if not item_attr.numeric_values:
                    self._set_new_attribute_values(item_attr, attr.get("values"))
                    item_attr.save()
                    attribute.append({"attribute": attr.get("name")})

                else:
                    attribute.append(
                        {
                            "attribute": attr.get("name"),
                            "from_range": item_attr.get("from_range"),
                            "to_range": item_attr.get("to_range"),
                            "increment": item_attr.get("increment"),
                            "numeric_values": item_attr.get("numeric_values"),
                        }
                    )

        return attribute

    def _set_new_attribute_values(self, item_attr, values):
        for attr_value in values:
            if not any(
                (
                    d.abbr.lower() == attr_value.lower()
                    or d.attribute_value.lower() == attr_value.lower()
                )
                for d in item_attr.item_attribute_values
            ):
                item_attr.append(
                    "item_attribute_values",
                    {"attribute_value": attr_value, "abbr": attr_value},
                )

    def _create_item(
        self, product_dict, warehouse, has_variant=0, attributes=None, variant_of=None
    ):
        item_code = cstr(product_dict.get("item_code")) or cstr(product_dict.get("id"))
        existing_item = frappe.db.exists("Item", item_code)

        if existing_item:
            return frappe.get_doc("Item", existing_item)

        # for testing purpose
        hsn_code = str(product_dict.get("metafield") or "").strip()
        if not hsn_code.isdigit() or len(hsn_code) not in (6, 8):
            hsn_code = "999713"

        item_dict = {
            "variant_of": variant_of,
            "is_stock_item": 1,
            "item_code": item_code,
            "item_name": (product_dict.get("title") or "").strip(),
            "description": product_dict.get("body_html") or product_dict.get("title"),
            "item_group": self._get_item_group(product_dict.get("product_type")),
            "has_variants": has_variant,
            "attributes": attributes or [],
            "stock_uom": product_dict.get("uom") or _("Nos"),
            "sku": product_dict.get("sku") or _get_sku(product_dict),
            "default_warehouse": warehouse,
            "image": _get_item_image(product_dict),
            "weight_uom": WEIGHT_TO_ERPNEXT_UOM_MAP.get(
                product_dict.get("weight_unit")
            ),
            "weight_per_unit": product_dict.get("weight"),
            "default_supplier": self._get_supplier(product_dict),
            "gst_hsn_code": hsn_code,
        }

        cleaned = []
        for attr in attributes or []:
            if attr.get("attribute", "").lower() in ("default", "default title"):
                continue
            cleaned.append(attr)

        attributes = cleaned
        normalized_attributes = []
        for attr in attributes or []:
            if not attr.get("attribute"):
                continue

            fallback = attr.get("attribute_value") or "Standard"
            attr["attribute_value"] = fallback

            normalized_attributes.append(
                {
                    "attribute": attr["attribute"],
                    "attribute_value": attr["attribute_value"],
                    "doctype": "Item Variant Attribute",
                }
            )

        attributes = normalized_attributes
        item_dict["attributes"] = attributes

        if variant_of and not attributes:

            item_dict["has_variants"] = 0
            item_dict["variant_of"] = None

        integration_item_code = product_dict["id"]
        variant_id = product_dict.get("variant_id", "")
        sku = item_dict["sku"]

        if not _match_sku_and_link_item(
            item_dict,
            integration_item_code,
            variant_id,
            variant_of=variant_of,
            has_variant=has_variant,
        ):
            ecommerce_item.create_ecommerce_item(
                MODULE_NAME,
                integration_item_code,
                item_dict,
                variant_id=variant_id,
                sku=sku,
                variant_of=variant_of,
                has_variants=has_variant,
            )

    def _create_item_variants(self, product_dict, warehouse, attributes):

        template_item = ecommerce_item.get_erpnext_item(
            MODULE_NAME, integration_item_code=product_dict.get("id"), has_variants=1
        )

        if not template_item:
            return

        for variant in product_dict.get("variants"):
            option_attributes = []
            for i, option in enumerate(product_dict.get("options", []), start=1):
                option_name = option.get("name")
                option_value = variant.get(f"option{i}")

                if option_name and option_value:
                    option_attributes.append(
                        {
                            "attribute": option_name,
                            "attribute_value": option_value,
                        }
                    )

            if not option_attributes:
                variant_attributes = []
            else:
                variant_attributes = option_attributes

            shopify_item_variant = {
                "id": product_dict.get("id"),
                "variant_id": variant.get("id"),
                "item_code": variant.get("id"),
                "title": variant.get("title") or product_dict.get("title"),
                "product_type": product_dict.get("product_type"),
                "sku": variant.get("sku"),
                "uom": template_item.stock_uom or _("Nos"),
                "item_price": variant.get("price"),
                "weight_unit": variant.get("weight_unit"),
                "weight": variant.get("weight"),
                "body_html": product_dict.get("body_html"),
            }

            self._create_item(
                shopify_item_variant,
                warehouse,
                has_variant=0,
                attributes=variant_attributes,
                variant_of=template_item.name,
            )

    def _get_attribute_value(self, variant_attr_val, attribute):
        attribute_value = frappe.db.sql(
            """select attribute_value from `tabItem Attribute Value`
			where parent = %s and (abbr = %s or attribute_value = %s)""",
            (attribute["attribute"], variant_attr_val, variant_attr_val),
            as_list=1,
        )
        return (
            attribute_value[0][0]
            if len(attribute_value) > 0
            else cint(variant_attr_val)
        )

    def _get_item_group(self, product_type=None):
        parent_item_group = get_root_of("Item Group")

        if not product_type:
            return parent_item_group

        if frappe.db.get_value("Item Group", product_type, "name"):
            return product_type
        item_group = frappe.get_doc(
            {
                "doctype": "Item Group",
                "item_group_name": product_type,
                "parent_item_group": parent_item_group,
                "is_group": "No",
            }
        ).insert()
        return item_group.name

    def _get_supplier(self, product_dict):
        if not product_dict.get("vendor"):
            return ""

        vendor_name = product_dict.get("vendor")
        vendor_id = vendor_name.lower()

        existing_supplier = frappe.db.sql(
            """
			SELECT name FROM `tabSupplier`
			WHERE name = %s OR {field} = %s
			""".format(
                field=SUPPLIER_ID_FIELD
            ),
            (vendor_name, vendor_id),
            as_dict=True,
        )

        if existing_supplier:
            return existing_supplier[0]["name"]

        supplier = frappe.get_doc(
            {
                "doctype": "Supplier",
                "supplier_name": vendor_name,
                SUPPLIER_ID_FIELD: vendor_id,
                "supplier_group": self._get_supplier_group(),
            }
        ).insert(ignore_permissions=True)

        return supplier.name

    def _get_supplier_group(self):
        group_name = "Shopify Supplier"

        supplier_group = frappe.db.get_value(
            "Supplier Group", {"name": group_name}, "name"
        )

        if not supplier_group:
            supplier_group = (
                frappe.get_doc(
                    {"doctype": "Supplier Group", "supplier_group_name": group_name}
                )
                .insert(ignore_permissions=True)
                .name
            )

        return supplier_group

    @temp_shopify_session
    def fetch_shopify_product(self, product_id: str) -> dict:
        """Fetch shopify product using GraphQL API to get all details including variants and options."""
        if "/" in product_id:
            product_id = product_id.split("/")[-1]
        if not product_id.startswith("gid://"):
            product_id = f"gid://shopify/Product/{product_id}"
        query = """
					query ($id: ID!) {
					product(id: $id) {
						id
						title
						descriptionHtml
						productType
						vendor
						featuredMedia {
						... on MediaImage {
							id
							image {
							url
							}
						}
						}
						options(first: 10) {
						name
						values
						}
						metafield(namespace: "custom", key: "hsn_code") {
						value
						}
						variants(first: 50) {
						edges {
							node {
							id
							title
							sku
							price
							inventoryItem {
								measurement {
								weight {
									value
									unit
								}
								}
							}
							}
						}
						}
					}
					}
					"""
        variables = {"id": product_id}
        response = GraphQL().execute(query, variables)

        if isinstance(response, str):
            data = json.loads(response)
        else:
            data = response

        if "errors" in data:
            frappe.log_error(
                json.dumps(data["errors"], indent=2),
                "Shopify GraphQL Product Fetch Error",
            )
            frappe.throw("Failed to fetch product details from Shopify GraphQL")

        product = data.get("data", {}).get("product", {})

        if not product:
            frappe.throw("No product data found in Shopify GraphQL response , Product may be deleted")

        normalized = {
            "id": product.get("id").split("/")[-1],
            "title": product.get("title"),
            "body_html": product.get("descriptionHtml"),
            "product_type": product.get("productType"),
            "vendor": product.get("vendor"),
            "image": {
                "src": (
                    product.get("featuredMedia", {}).get("image", {}).get("url")
                    if product.get("featuredMedia")
                    else None
                )
            },
            "options": [
                {"name": opt.get("name"), "values": opt.get("values", [])}
                for opt in product.get("options", [])
            ],
            "metafield": (
                product.get("metafield", {}).get("value")
                if product.get("metafield")
                else None
            ),
            "variants": [],
        }
        for edge in product.get("variants", {}).get("edges", []):
            node = edge.get("node", {})
            normalized["variants"].append(
                {
                    "id": node.get("id").split("/")[-1],
                    "title": node.get("title"),
                    "sku": node.get("sku"),
                    "price": node.get("price"),
                    "weight": node.get("inventoryItem", {})
                    .get("measurement", {})
                    .get("weight", {})
                    .get("value"),
                    "weight_unit": node.get("inventoryItem", {})
                    .get("measurement", {})
                    .get("weight", {})
                    .get("unit"),
                }
            )
        print(normalized)

        return normalized


def _add_weight_details(product_dict):
    variants = product_dict.get("variants")
    if variants:
        product_dict["weight"] = variants[0]["weight"]
        product_dict["weight_unit"] = variants[0]["weight_unit"]


def _has_variants(product_dict) -> bool:
    options = product_dict.get("options")
    return bool(options and "Default Title" not in options[0]["values"])


def _get_sku(product_dict):
    if product_dict.get("variants"):
        return product_dict.get("variants")[0].get("sku")
    return ""


def _get_item_image(product_dict):
    if product_dict.get("image"):
        return product_dict.get("image").get("src")
    return None


def _match_sku_and_link_item(
    item_dict, product_id, variant_id, variant_of=None, has_variant=False
) -> bool:
    """Tries to match new item with existing item using Shopify SKU == item_code.

    Returns true if matched and linked.
    """
    sku = item_dict["sku"]
    if not sku or variant_of or has_variant:
        return False

    item_name = frappe.db.get_value("Item", {"item_code": sku})
    if item_name:
        try:
            ecommerce_item = frappe.get_doc(
                {
                    "doctype": "Ecommerce Item",
                    "integration": MODULE_NAME,
                    "erpnext_item_code": item_name,
                    "integration_item_code": product_id,
                    "has_variants": 0,
                    "variant_id": cstr(variant_id),
                    "sku": sku,
                }
            )

            ecommerce_item.insert()
            return True
        except Exception:
            return False


def create_items_if_not_exist(order):
    """Using shopify order, sync all items that are not already synced."""
    for item in order.get("line_items", []):
        product_id = item["product_id"]
        variant_id = item.get("variant_id")
        sku = item.get("sku")
        product = ShopifyProduct(product_id, variant_id=variant_id, sku=sku)
        print("inside create_items_if_not_exist in items {prdocuct}", product)

        if not product.is_synced():
            product.sync_product()
            print(
                "inside create_items_if_not_exist in items not synced  {prdocuct}",
                product,
            )


def get_item_code(shopify_item):
    """Get item code using shopify_item dict.

    Item should contain both product_id and variant_id."""

    item = ecommerce_item.get_erpnext_item(
        integration=MODULE_NAME,
        integration_item_code=shopify_item.get("product_id"),
        variant_id=shopify_item.get("variant_id"),
        sku=shopify_item.get("sku"),
    )
    if item:
        return item.item_code


def delete_from_shopify(
    product_id: str | None = None, variant_id: str | None = None
) -> dict | None:
    """
    Delete a Shopify product using GraphQL.
    Note:This doesn't support deleting individual variants, only full products.
    """
    if not product_id and not variant_id:
        return None

    def ensure_gid(value: str) -> str:
        if not value:
            return None
        if value.startswith("gid://"):
            return value
        return f"gid://shopify/Product/{value}"

    gid = ensure_gid(product_id or variant_id)

    mutation = """
	mutation productDelete($input: ProductDeleteInput!) {
		productDelete(input: $input) {
			deletedProductId
			userErrors {
				field
				message
			}
		}
	}
	"""

    variables = {"input": {"id": gid}}

    try:
        raw = GraphQL().execute(mutation, variables)
        print(raw)
    except Exception:
        frappe.log_error(
            f"Shopify GraphQL execution failed:\n{frappe.get_traceback()}",
            "Shopify GraphQL Error",
        )
        print("Error Occured in Shopify GraphQL execution")
        raise

    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except Exception:
            frappe.log_error(
                f"Invalid JSON response from Shopify: {raw}", "Shopify GraphQL Error"
            )
            raise
    else:
        data = raw

    if "errors" in data:
        frappe.log_error(json.dumps(data["errors"], indent=2), "Shopify GraphQL Errors")
        raise Exception(f"Shopify GraphQL errors: {data['errors']}")

    result = data.get("data", {}).get("productDelete")
    print(result)
    if not result:
        frappe.log_error(
            json.dumps(data, indent=2), "Shopify Delete Unexpected Response"
        )
        raise Exception("Unexpected response from Shopify during delete.")
        print("Unexpected response from Shopify during delete.")

    user_errors = result.get("userErrors") or []
    if user_errors:
        msgs = ", ".join([ue.get("message", str(ue)) for ue in user_errors])
        frappe.log_error(
            json.dumps(user_errors, indent=2), "Shopify Delete User Errors"
        )
        raise Exception(f"Shopify Delete Error: {msgs}")
        print(f"Shopify Delete Error: {msgs}")

    frappe.logger().info(f"Shopify Delete Success: {json.dumps(result, indent=2)}")
    return result


@temp_shopify_session
def shopify_graphql_product_mutation(action: str, product_data: dict) -> dict:
    """
    Create or update Shopify product using new GraphQL `productSet` mutation.
    Handles both single and multi-variant products.
    """

    import json
    from shopify import GraphQL

    # --- Key fixes for productSet mutation ---
    # 1. For single variant products (default variant), use productOptions with "Title"
    # 2. For variant optionValues, use "optionName" and "name" (not "value")
    # 3. Don't include "options" field in productSet input - use "productOptions" instead

    if "variants" in product_data and product_data["variants"]:
        # For single variant products with default "Title" option
        if len(product_data["variants"]) == 1:
            variant = product_data["variants"][0]

            # Set up productOptions for single variant
            if "productOptions" not in product_data:
                product_data["productOptions"] = [
                    {
                        "name": "Title",
                        "position": 1,
                        "values": [{"name": "Default Title"}],
                    }
                ]

            if "optionValues" not in variant or not variant["optionValues"]:
                variant["optionValues"] = [
                    {"optionName": "Title", "name": "Default Title"}
                ]
            else:
                for opt_val in variant["optionValues"]:
                    if "value" in opt_val:
                        opt_val["name"] = opt_val.pop("value")
                    if "name" in opt_val and "optionName" not in opt_val:
                        opt_val["optionName"] = opt_val.pop("name")
                        opt_val["name"] = opt_val.get("name", "Default Title")

    if "options" in product_data:
        del product_data["options"]

    # --- productSet mutation for both create and update ---
    mutation = """
        mutation ProductSet($productSet: ProductSetInput!, $synchronous: Boolean!) {
            productSet(synchronous: $synchronous, input: $productSet) {
                product {
                    id
                    title
                    descriptionHtml
                    productType
                    status
                    vendor
                    metafields(first: 10, namespace: "custom") {
                        edges {
                            node {
                                key
                                value
                            }
                        }
                    }
                    variants(first: 50) {
                        nodes {
                            id
                            title
                            sku
                            price
                            inventoryItem {
                                id
                                tracked
                                inventoryLevels(first: 5) {
                                    nodes {
                                        quantities(names: ["available"]) {
                                            name
                                            quantity
                                        }
                                        location {
                                            id
                                            name
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
                userErrors {
                    field
                    message
                    code
                }
            }
        }
    """

    # --- Variables ---
    variables = {"synchronous": True, "productSet": product_data}

    # --- Execute GraphQL mutation ---
    response = GraphQL().execute(mutation, variables)

    if isinstance(response, str):
        data = json.loads(response)
    else:
        data = response

    # --- Handle top-level GraphQL errors ---
    if "errors" in data:
        frappe.log_error(
            json.dumps(data["errors"], indent=2),
            f"Shopify GraphQL Product {action.title()} Error",
        )
        frappe.throw(f"Failed to {action} product in Shopify GraphQL")

    result = data.get("data", {}).get("productSet", {})
    user_errors = result.get("userErrors")

    if user_errors:
        print("Shopify GraphQL User Errors:")
        print(json.dumps(user_errors, indent=2))
        frappe.log_error(
            json.dumps(data, indent=2), f"Shopify GraphQL {action.title()} Raw Response"
        )
        frappe.throw(f"Shopify {action.title()} Error: {user_errors}")

    product = result.get("product", {})
    if not product:
        frappe.throw(f"No product returned from Shopify after {action}")

    normalized = {
        "id": product.get("id").split("/")[-1] if product.get("id") else None,
        "title": product.get("title"),
        "body_html": product.get("descriptionHtml"),
        "product_type": product.get("productType"),
        "status": product.get("status"),
        "vendor": product.get("vendor"),
        "metafields": {},
        "variants": [],
    }

    for edge in product.get("metafields", {}).get("edges", []):
        node = edge.get("node", {})
        normalized["metafields"][node.get("key")] = node.get("value")

    for node in product.get("variants", {}).get("nodes", []):
        inventory = node.get("inventoryItem", {})
        tracked = inventory.get("tracked")
        inventory_levels = []

        for inv_node in inventory.get("inventoryLevels", {}).get("nodes", []):
            inventory_levels.append(
                {
                    "location_id": inv_node.get("location", {}).get("id"),
                    "location_name": inv_node.get("location", {}).get("name"),
                    "available": next(
                        (
                            q.get("quantity")
                            for q in inv_node.get("quantities", [])
                            if q.get("name") == "available"
                        ),
                        None,
                    ),
                }
            )

        normalized["variants"].append(
            {
                "id": node.get("id").split("/")[-1] if node.get("id") else None,
                "title": node.get("title"),
                "sku": node.get("sku"),
                "price": node.get("price"),
                "inventory_item_id": inventory.get("id"),
                "tracked": tracked,
                "inventory_levels": inventory_levels,
            }
        )
    print("Normalized Product Data:", json.dumps(normalized, indent=2))
    return normalized


def upload_erpnext_item(doc, method=None):
    """This hook is called when inserting new or updating existing `Item`.

    New items are pushed to shopify and changes to existing items are
    updated depending on what is configured in "Shopify Setting" doctype.
    """

    template_item = item = doc  # alias for readability

    if item.flags.from_integration:
        return

    setting = frappe.get_doc(SETTING_DOCTYPE)

    if not setting.is_enabled() or not setting.upload_erpnext_items:
        return

    if frappe.flags.in_import:
        return

    if len(item.attributes) > 3:
        msgprint(
            _(
                "Template items/Items with 4 or more attributes can not be uploaded to Shopify."
            )
        )
        return

    if doc.variant_of and not setting.upload_variants_as_items:
        msgprint(_("Enable variant sync in setting to upload item to Shopify."))
        return

    if item.variant_of:
        template_item = frappe.get_doc("Item", item.variant_of)

    product_id = frappe.db.get_value(
        "Ecommerce Item",
        {"erpnext_item_code": template_item.name, "integration": MODULE_NAME},
        "integration_item_code",
    )
    print(product_id)
    is_new_product = not bool(product_id)
    print(is_new_product)

    if is_new_product:

        product = map_erpnext_item_to_shopify(erpnext_item=template_item)
        print(product)
        product = shopify_graphql_product_mutation("create", product)
        is_successful = product
        print(product)

        if is_successful:
            update_default_variant_properties(
                product,
                sku=template_item.item_code,
                price=template_item.get(ITEM_SELLING_RATE_FIELD),
                is_stock_item=template_item.is_stock_item,
            )
            if item.variant_of:
                product.options = []
                product.variants = []
                variant_attributes = {
                    "title": template_item.item_name,
                    "sku": item.item_code,
                    "price": item.get(ITEM_SELLING_RATE_FIELD),
                }
                max_index_range = min(3, len(template_item.attributes))
                for i in range(0, max_index_range):
                    attr = template_item.attributes[i]
                    product.options.append(
                        {
                            "name": attr.attribute,
                            "values": frappe.db.get_all(
                                "Item Attribute Value",
                                {"parent": attr.attribute},
                                pluck="attribute_value",
                            ),
                        }
                    )
                    try:
                        variant_attributes[f"option{i+1}"] = item.attributes[
                            i
                        ].attribute_value
                    except IndexError:
                        frappe.throw(
                            _("Shopify Error: Missing value for attribute {}").format(
                                attr.attribute
                            )
                        )
                product.variants.append(Variant(variant_attributes))

            # push variant

            ecom_items = list(set([item, template_item]))
            for d in ecom_items:
                ecom_item = frappe.get_doc(
                    {
                        "doctype": "Ecommerce Item",
                        "erpnext_item_code": d.name,
                        "integration": MODULE_NAME,
                        "integration_item_code": str(product.get("id")),
                        "variant_id": (
                            ""
                            if d.has_variants
                            else str(product.get("variants")[0].get("id"))
                        ),
                        "sku": (
                            ""
                            if d.has_variants
                            else str(product.get("variants")[0].get("sku"))
                        ),
                        "has_variants": d.has_variants,
                        "variant_of": d.variant_of,
                    }
                )
                ecom_item.insert()

        write_upload_log(status=is_successful, product=product, item=item)

    elif setting.update_shopify_item_on_update:

        product_data = map_erpnext_item_to_shopify(erpnext_item=template_item)
        product_data["id"] = f"gid://shopify/Product/{product_id}"
        product = shopify_graphql_product_mutation("update", product_data)
        if product:
            map_erpnext_item_to_shopify(
                shopify_product=product, erpnext_item=template_item
            )
            if not item.variant_of:
                update_default_variant_properties(
                    product,
                    is_stock_item=template_item.is_stock_item,
                    price=item.get(ITEM_SELLING_RATE_FIELD),
                )
            else:
                variant_attributes = {
                    "sku": item.item_code,
                    "price": item.get(ITEM_SELLING_RATE_FIELD),
                }
                product.options = []
                max_index_range = min(3, len(template_item.attributes))
                for i in range(0, max_index_range):
                    attr = template_item.attributes[i]
                    product.options.append(
                        {
                            "name": attr.attribute,
                            "values": frappe.db.get_all(
                                "Item Attribute Value",
                                {"parent": attr.attribute},
                                pluck="attribute_value",
                            ),
                        }
                    )
                    try:
                        variant_attributes[f"option{i+1}"] = item.attributes[
                            i
                        ].attribute_value
                    except IndexError:
                        frappe.throw(
                            _("Shopify Error: Missing value for attribute {}").format(
                                attr.attribute
                            )
                        )
                product.variants.append(Variant(variant_attributes))

            is_successful = bool(product)
            if is_successful and item.variant_of:
                map_erpnext_variant_to_shopify_variant(
                    product, item, variant_attributes
                )

            write_upload_log(
                status=is_successful, product=product, item=item, action="Updated"
            )


def map_erpnext_variant_to_shopify_variant(
    shopify_product: Product, erpnext_item, variant_attributes
):
    variant_product_id = frappe.db.get_value(
        "Ecommerce Item",
        {"erpnext_item_code": erpnext_item.name, "integration": MODULE_NAME},
        "integration_item_code",
    )
    if not variant_product_id:
        for variant in shopify_product.variants:
            if (
                variant.option1 == variant_attributes.get("option1")
                and variant.option2 == variant_attributes.get("option2")
                and variant.option3 == variant_attributes.get("option3")
            ):
                variant_product_id = str(variant.id)
                if not frappe.flags.in_test:
                    frappe.get_doc(
                        {
                            "doctype": "Ecommerce Item",
                            "erpnext_item_code": erpnext_item.name,
                            "integration": MODULE_NAME,
                            "integration_item_code": str(shopify_product.id),
                            "variant_id": variant_product_id,
                            "sku": str(variant.sku),
                            "variant_of": erpnext_item.variant_of,
                        }
                    ).insert()
                break
        if not variant_product_id:
            msgprint(_("Shopify: Couldn't sync item variant."))
    return variant_product_id


def map_erpnext_item_to_shopify(erpnext_item, shopify_product=None):
    """Map ERPNext Item fields to Shopify GraphQL `productSet` mutation input structure."""

    # ---- Base Product Info ----
    product_data = {
        "title": erpnext_item.item_name,
        "descriptionHtml": f"<p>{erpnext_item.description or erpnext_item.item_name}</p>",
        "productType": erpnext_item.item_group or "All Item Groups",
        "vendor": erpnext_item.brand or "Default Vendor",
        "status": "DRAFT" if erpnext_item.disabled else "ACTIVE",
        "metafields": [
            {
                "namespace": "custom",
                "key": "hsn_code",
                "value": str(erpnext_item.gst_hsn_code or ""),
                "type": "number_integer",
            }
        ],
    }

    # ---- Detect Variant Attributes ----
    attributes = getattr(erpnext_item, "attributes", [])
    has_variants = bool(erpnext_item.has_variants)

    product_options = []
    attribute_values_map = {}

    if has_variants:
        for idx, attr in enumerate(attributes, start=1):
            # Ensure attribute behaves like an object
            attribute_name = getattr(attr, "attribute", None) or attr.get("attribute")
            attribute_value = getattr(attr, "attribute_value", None) or attr.get(
                "attribute_value"
            )

            # Use the value from the attribute itself if present, fallback to DB
            if attribute_value:
                values = [attribute_value]
            else:
                values = frappe.db.get_all(
                    "Item Attribute Value",
                    filters={"parent": attribute_name},
                    pluck="attribute_value",
                )

            if values:
                product_options.append(
                    {
                        "name": attribute_name,
                        "position": idx,
                        "values": [{"name": v} for v in values],
                    }
                )
                attribute_values_map[attribute_name] = values
    else:
        product_options = [
            {
                "name": "Title",
                "position": 1,
                "values": [{"name": "Default Title"}],
            }
        ]

    product_data["productOptions"] = product_options

    # ---- Generate Variants ----
    variants = []

    if has_variants and attribute_values_map:
        import itertools

        attribute_names = list(attribute_values_map.keys())
        attribute_value_lists = [attribute_values_map[name] for name in attribute_names]

        for combination in itertools.product(*attribute_value_lists):
            variant = {
                "sku": f"{erpnext_item.item_code}-{'-'.join(combination)}",
                "price": str(erpnext_item.get(ITEM_SELLING_RATE_FIELD) or "0"),
                "optionValues": [],
            }

            for attr_name, attr_value in zip(attribute_names, combination):
                variant["optionValues"].append(
                    {
                        "optionName": attr_name,
                        "name": attr_value,
                    }
                )

            if erpnext_item.weight_per_unit:
                uom = get_shopify_weight_uom(erpnext_item.weight_uom)
                variant["weight"] = erpnext_item.weight_per_unit
                variant["weightUnit"] = uom

            default_warehouse = frappe.db.get_single_value(
                "Shopify Setting", "warehouse"
            )
            shopify_location_id = get_shopify_location_id(default_warehouse)
            if shopify_location_id and cint(erpnext_item.opening_stock or 0) > 0:
                variant["inventoryQuantities"] = [
                    {
                        "locationId": f"gid://shopify/Location/{shopify_location_id}",
                        "name": "available",
                        "quantity": cint(erpnext_item.opening_stock or 0),
                    }
                ]

            variants.append(variant)
    else:

        base_variant = {
            "sku": erpnext_item.item_code,
            "price": str(erpnext_item.get(ITEM_SELLING_RATE_FIELD) or "0"),
            "optionValues": [
                {
                    "optionName": "Title",
                    "name": "Default Title",
                }
            ],
        }

        if erpnext_item.weight_per_unit:
            uom = get_shopify_weight_uom(erpnext_item.weight_uom)
            base_variant["weight"] = erpnext_item.weight_per_unit
            base_variant["weightUnit"] = uom

        default_warehouse = frappe.db.get_single_value("Shopify Setting", "warehouse")
        shopify_location_id = get_shopify_location_id(default_warehouse)
        if shopify_location_id and cint(erpnext_item.opening_stock or 0) > 0:
            base_variant["inventoryQuantities"] = [
                {
                    "locationId": f"gid://shopify/Location/{shopify_location_id}",
                    "name": "available",
                    "quantity": cint(erpnext_item.opening_stock or 0),
                }
            ]

        variants.append(base_variant)

    product_data["variants"] = variants

    # ---- Update Case ----
    if shopify_product:
        product_data["id"] = (
            shopify_product.get("id")
            if isinstance(shopify_product, dict)
            else getattr(shopify_product, "id", None)
        )

    return product_data


def get_shopify_location_id(erpnext_warehouse: str | None = None) -> str | None:
    """
    Fetch the Shopify Location ID from the Shopify Setting doctype.
    If `erpnext_warehouse` is provided, map it using the child table.
    Otherwise, return the first available location.
    """
    try:
        shopify_setting = frappe.get_single("Shopify Setting")
        mappings = shopify_setting.get("shopify_warehouse_mapping") or []

        if erpnext_warehouse:
            for mapping in mappings:
                if mapping.erpnext_warehouse == erpnext_warehouse:
                    return mapping.shopify_location_id

        # Fallback to first location if available
        if mappings:
            return mappings[0].shopify_location_id

        frappe.log_error(
            "⚠️ No Shopify Location ID found in Shopify Setting",
            "get_shopify_location_id",
        )
        return None

    except Exception:
        frappe.log_error(f"Error in get_shopify_location_id: {frappe.get_traceback()} ")
        return None


def get_shopify_weight_uom(erpnext_weight_uom: str) -> str:
    """Return Shopify weight unit name (e.g. 'KILOGRAMS') for a given ERPNext UOM.
    Handles both map shapes (SHOPIFY->ERPNext or ERPNext->SHOPIFY), is case-insensitive,
    and falls back to sensible defaults/synonyms.
    """
    if not erpnext_weight_uom:
        return "GRAMS"

    key = cstr(erpnext_weight_uom).strip().lower()

    # If constants are SHOPIFY -> ERPNext, build reverse map: erpnext_lower -> shopify_name
    reverse_map = {
        erpnext_uom.lower(): shopify_uom
        for shopify_uom, erpnext_uom in WEIGHT_TO_ERPNEXT_UOM_MAP.items()
    }
    if key in reverse_map:
        return reverse_map[key]

    # If constants are ERPNext -> SHOPIFY, check direct mapping
    direct_map = {k.lower(): v for k, v in WEIGHT_TO_ERPNEXT_UOM_MAP.items()}
    if key in direct_map:
        return direct_map[key]

    # fallbacks (erpnext uom -> shopify name)
    synonyms = {
        "kg": "KILOGRAMS",
        "kilogram": "KILOGRAMS",
        "kilograms": "KILOGRAMS",
        "g": "GRAMS",
        "gram": "GRAMS",
        "grams": "GRAMS",
        "oz": "OUNCES",
        "ounce": "OUNCES",
        "ounces": "OUNCES",
        "lb": "POUNDS",
        "lbs": "POUNDS",
        "pound": "POUNDS",
        "pounds": "POUNDS",
    }

    return synonyms.get(key, "GRAMS")


def update_default_variant_properties(
    shopify_product: dict,
    is_stock_item: bool,
    sku: str | None = None,
    price: float | None = None,
):
    """Update default variant properties for Shopify products (GraphQL + REST compatible).

    Handles both:
     - REST API format: product["variants"] -> [ { ...variant... } ]
     - GraphQL format: product["variants"]["edges"] -> [ { "node": {...variant...} } ]
    """

    # Determine variant source
    variants = shopify_product.get("variants")
    default_variant = {}

    # ---- GraphQL Format ----
    if isinstance(variants, dict) and "edges" in variants:
        edges = variants.get("edges", [])
        if edges and isinstance(edges[0], dict):
            default_variant = edges[0].get("node", {}) or {}

    # ---- REST Format ----
    elif isinstance(variants, list) and len(variants) > 0:
        default_variant = variants[0]

    if not default_variant:
        frappe.log_error(
            f"No default variant found for Shopify product: {shopify_product}",
            "update_default_variant_properties",
        )
        return

    # ---- Apply Updates ----
    if sku:
        default_variant["sku"] = sku

    if price is not None:
        # In GraphQL structure, this is often nested under node or variant input
        default_variant["price"] = float(price)

    if is_stock_item:
        # REST uses "inventory_management" = "shopify"
        # GraphQL uses "tracked" = true
        if "inventory_management" in default_variant:
            default_variant["inventory_management"] = "shopify"
        else:
            default_variant["tracked"] = True
    else:
        # If not stock item, untrack in GraphQL context
        default_variant["tracked"] = False

    return default_variant


def write_upload_log(status: bool, product, item, action="Created") -> None:
    """Log upload results for Shopify product sync."""
    # Extract product data safely
    if hasattr(product, "to_dict"):
        product_data = product.to_dict()
    elif isinstance(product, dict):
        product_data = product
    else:
        product_data = {"raw": str(product)}

    # Build message
    if not status:
        error_messages = ""
        if hasattr(product, "errors"):
            error_messages = ", ".join(product.errors.full_messages())
        elif isinstance(product, dict) and "errors" in product:
            error_messages = json.dumps(product["errors"], indent=2)

        msg = _("Failed to upload item to Shopify") + "<br>"
        if error_messages:
            msg += _("Shopify reported errors:") + " " + error_messages

        frappe.msgprint(msg, title="Note", indicator="orange")

        create_shopify_log(
            status="Error",
            request_data=product_data,
            message=msg,
            method="upload_erpnext_item",
        )
    else:
        product_id = getattr(product, "id", None) or product_data.get("id") or "Unknown"

        create_shopify_log(
            status="Success",
            request_data=product_data,
            message=f"{action} Item: {item.name}, shopify product: {product_id}",
            method="upload_erpnext_item",
        )
