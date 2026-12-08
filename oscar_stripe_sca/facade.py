from dataclasses import dataclass
from datetime import datetime as dt, timezone as tz
from decimal import Decimal, ROUND_HALF_UP
import json
import logging

from django.apps import apps
from django.urls import reverse_lazy
from django.utils import timezone

import stripe

from . import settings
from .constants import (
    CAPTURE_METHOD_AUTOMATIC,
    CAPTURE_METHOD_MANUAL,
    INVOICE_NUMBERING_AUTOMATIC,
    INVOICE_SENDING_AUTOMATIC,
    OSCAR,
    SESSION_MODE_PAYMENT,
    STRIPE,
    SHOPPING_CART_SYSTEM,
    ZERO_DECIMAL_CURRENCIES,
)
from .exceptions import PaymentCaptureError


Basket = apps.get_model("basket", "Basket")
Order = apps.get_model("order", "Order")
PaymentSource = apps.get_model("payment", "Source")


@dataclass
class PaymentItem:
    title: str
    quantity: int
    currency: str
    price: Decimal
    is_tax_included: bool
    tax_code: str = None
    recurrence: dict = None


class Facade:
    stripe_client = None

    def __init__(self, api_key=None, api_version=None):
        api_key = api_key or settings.STRIPE_SECRET_KEY
        api_version = api_version or settings.STRIPE_API_VERSION
        self.stripe_client = stripe.StripeClient(
            api_key=api_key,
            stripe_version=api_version,
        )
        self.logger = logging.getLogger(settings.STRIPE_LOGGER_NAME)

    def _get_extra_session_params(self, session_params, session_line_items):
        return {}

    def _get_invoice_account_tax_ids(self, session_params, session_line_items):
        return None

    def _get_invoice_custom_fields(self, session_params, session_line_items):
        return None

    def _get_invoice_description(self, session_params, session_line_items):
        return settings.STRIPE_INVOICE_DESCRIPTION

    def _get_invoice_footer(self, session_params, session_line_items):
        return settings.STRIPE_INVOICE_FOOTER

    def _get_invoice_issuer(self, session_params, session_line_items):
        return None

    def _get_invoice_metadata(self, session_params, session_line_items):
        return {
            "numbering": settings.STRIPE_INVOICE_NUMBERING
        }

    def _get_invoice_rendering_options(self, session_params, session_line_items):
        display_tax_amounts = settings.STRIPE_INVOICE_DISPLAY_TAX_AMOUNTS
        amount_tax_display = (
            "include_inclusive_tax" if display_tax_amounts else "exclude_tax"
        )
        return {"amount_tax_display": amount_tax_display}

    def _get_invoice_data(self, session_params, session_line_items):
        return {
            "account_tax_ids": self._get_invoice_account_tax_ids(
                session_params, session_line_items
            ),
            "custom_fields": self._get_invoice_custom_fields(
                session_params, session_line_items
            ),
            "description": self._get_invoice_description(
                session_params, session_line_items
            ),
            "footer": self._get_invoice_footer(session_params, session_line_items),
            "issuer": self._get_invoice_issuer(session_params, session_line_items),
            "metadata": self._get_invoice_metadata(session_params, session_line_items),
            "rendering_options": self._get_invoice_rendering_options(
                session_params, session_line_items
            ),
        }

    def _get_invoice_session_params(self, session_params, session_line_items):
        invoice_data = self._get_invoice_data(session_params, session_line_items)

        # Fully-automatic invoice creation may only be enabled
        # if Stripe is in charge of numbering.
        enabled = invoice_data["metadata"]["numbering"] == INVOICE_NUMBERING_AUTOMATIC

        invoice_session_params = {
            "invoice_creation": {
                "enabled": enabled,
                "invoice_data": invoice_data,
            }
        }
        return invoice_session_params

    def _get_tax_session_params(self, session_params, session_line_items):
        tax_session_params = {
            "automatic_tax": {
                "enabled": True,
            },
        }
        return tax_session_params

    def _get_checkout_step_url(self, base_url, step_name, **reverse_kwargs):
        step_url = base_url or (
            "{0}{1}".format(
                settings.STRIPE_RETURN_URL_BASE,
                reverse_lazy(
                    f"checkout:{step_name}",
                    kwargs=reverse_kwargs,
                ),
            )
        )
        return step_url

    def _should_generate_invoice(self, basket):
        return settings.STRIPE_ENABLE_INVOICE_GENERATION

    def _is_tax_known_before_checkout(self, basket):
        return basket.is_tax_known

    def _is_pending_tax_exemption(self, basket):
        return False

    def _should_compute_tax(self, basket):
        return (
            settings.STRIPE_ENABLE_TAX_COMPUTATION
            and not self._is_tax_known_before_checkout(basket)
        )

    def _should_send_receipt(self, basket, session_mode):
        return settings.STRIPE_ENABLE_RECEIPT_EXPEDITION

    def _get_cancel_url(self, basket):
        return self._get_checkout_step_url(
            settings.STRIPE_CANCEL_URL,
            "cancel",
            basket_id=basket.id,
        )

    def _get_order_confirmation_url(self):
        return self._get_checkout_step_url(
            settings.STRIPE_ORDER_CONFIRMATION_URL,
            "thank-you",
        )

    def _get_payment_status_url(self):
        return self._get_checkout_step_url(
            settings.STRIPE_PAYMENT_STATUS_URL,
            "payment-status",
        )

    def _get_waiting_for_payment_url(self):
        return self._get_checkout_step_url(
            settings.STRIPE_WAITING_FOR_PAYMENT_URL,
            "waiting",
        )

    def _get_order_preview_url(self, basket):
        return self._get_checkout_step_url(
            settings.STRIPE_ORDER_PREVIEW_URL,
            "preview",
            basket_id=basket.id,
        )

    def _get_success_url(self, basket):
        if not settings.STRIPE_BYPASS_ORDER_PREVIEW:
            return self._get_order_preview_url(basket)
        if settings.STRIPE_WAIT_FOR_PAYMENT_CONFIRMATION:
            return self._get_waiting_for_payment_url()

        return self._get_order_confirmation_url()

    def _get_payment_method_configuration_id(self, basket):
        return settings.STRIPE_PAYMENT_METHOD_CONFIGURATION_ID

    def _get_payment_method(self, basket, capture_method):
        payment_method = {}

        payment_method_configuration_id = self._get_payment_method_configuration_id(
            basket
        )
        if payment_method_configuration_id:
            payment_method.update({
                "payment_method_configuration": payment_method_configuration_id,
            })

        if capture_method == CAPTURE_METHOD_MANUAL:
            payment_method.update({
                "payment_method_options": {
                    "card": {
                        "request_multicapture": "if_available"
                    }
                }
            })

        return payment_method

    def _get_capture_method(self, basket):
        if self._is_pending_tax_exemption(basket):
            return CAPTURE_METHOD_MANUAL
        elif settings.STRIPE_BYPASS_ORDER_PREVIEW:
            return CAPTURE_METHOD_AUTOMATIC
        else:
            return CAPTURE_METHOD_MANUAL

    def _get_session_mode(self, basket):
        return SESSION_MODE_PAYMENT

    def build_session_params(
        self, basket, customer_email, session_line_items, session_metadata
    ):

        session_mode = self._get_session_mode(basket)
        capture_method = self._get_capture_method(basket)
        payment_method = self._get_payment_method(basket, capture_method)
        success_url = self._get_success_url(basket)
        cancel_url = self._get_cancel_url(basket)

        session_params = {
            "mode": session_mode,
            "customer_email": customer_email,
            "line_items": session_line_items,
            "metadata": session_metadata,
            "success_url": success_url,
            "cancel_url": cancel_url,
        }
        session_params.update(payment_method)

        if session_mode == SESSION_MODE_PAYMENT:
            session_params.update(
                {"customer_creation": "always"}
            )
            payment_intent_data = {
                "metadata": session_metadata,
                "capture_method": capture_method,
            }
            if self._should_generate_invoice(basket):
                payment_intent_data["receipt_email"] = customer_email
            session_params["payment_intent_data"] = payment_intent_data


        if self._should_compute_tax(basket):
            tax_session_params = self._get_tax_session_params(
                session_params, session_line_items
            )
            session_params.update(tax_session_params)

        if self._should_send_receipt(basket, session_mode):
            invoice_session_params = self._get_invoice_session_params(
                session_params, session_line_items
            )
            session_params.update(invoice_session_params)

        extra_session_params = self._get_extra_session_params(
            session_params, session_line_items
        )
        session_params.update(extra_session_params)

        return session_params

    def _get_extra_session_metadata(self, session_metadata, session_line_items):
        return {}

    def _get_tax_name(self, basket):
        return settings.STRIPE_DEFAULT_TAX_TITLE

    def _get_tax_rate(self, basket):
        return basket._tax_ratio

    def _get_tax_amount(self, basket):
        return int(basket.total_tax * 100)  # expected in cents

    def _get_tax_metadata(self, basket):
        tax_metadata = {"tax_computer": STRIPE}
        if self._is_tax_known_before_checkout(basket):
            tax_metadata.update({
                "tax_computer": OSCAR,
                "tax_name": self._get_tax_name(basket),
                "tax_rate": self._get_tax_rate(basket),
                "tax_amount": self._get_tax_amount(basket),
            })
        return tax_metadata

    def _get_discount_metadata(self, basket):
        discounts = []

        # TODO: add site-wide offers data

        for voucher in basket.grouped_voucher_discounts:
            voucher_name = voucher["voucher"].name
            voucher_discount = voucher["discount"]
            discounts.append(f"{voucher_name}:{voucher_discount}")

        return ",".join(discounts)

    def build_session_metadata(self, basket, shipping_method, session_line_items):
        session_metadata = {
            SHOPPING_CART_SYSTEM: OSCAR,
            "basket_id": basket.id,
            "shipping_method": shipping_method.code,
        }

        capture_method = self._get_capture_method(basket)
        session_metadata.update(
            {
                "capture_method": capture_method,
                "total_excl_tax": int(basket.total_excl_tax * 100)  # in cents
            }
        )

        discount_metadata = self._get_discount_metadata(basket)
        session_metadata.update(
            {
                "discounts": discount_metadata,
            }
        )

        tax_metadata = self._get_tax_metadata(basket)
        session_metadata.update(tax_metadata)

        extra_session_metadata = self._get_extra_session_metadata(
            session_metadata, session_line_items
        )
        session_metadata.update(extra_session_metadata)

        return session_metadata

    def _prepare_line_item(
        self,
        title,
        tax_code,
        quantity,
        currency,
        amount,
        recurrence,
    ):
        prepared_line_item = {}

        product_data = {"name": title}
        if settings.STRIPE_ENABLE_TAX_COMPUTATION:
            product_data.update({"tax_code": tax_code})

        prepared_line_item = {
            "price_data": {
                "product_data": product_data,
                "unit_amount": amount,
                "currency": currency,
            },
            "quantity": quantity,
        }
        if recurrence:
            prepared_line_item["price_data"]["recurring"] = recurrence

        return prepared_line_item

    def _get_default_product_tax_code(self):
        return settings.STRIPE_DEFAULT_PRODUCT_TAX_CODE

    def _convert_to_cents(self, price, currency):
        """
        Convert price to cents with proper rounding, handling zero-decimal currencies.

        """
        if currency.upper() in ZERO_DECIMAL_CURRENCIES:
            return int(Decimal(str(price)).quantize(
                Decimal("1"), ROUND_HALF_UP
            ))
        else:
            return int(Decimal(str(price)).quantize(
                Decimal("0.01"), ROUND_HALF_UP
            ) * 100)

    def prepare_line_items(self, raw_line_items, order_total):
        prepared_line_items = []

        for raw_line_item in raw_line_items:
            prepared_line_item = self._prepare_line_item(
                raw_line_item.title,
                raw_line_item.tax_code,
                raw_line_item.quantity,
                raw_line_item.currency,
                self._convert_to_cents(
                    raw_line_item.price,
                    raw_line_item.currency,
                ),
                raw_line_item.recurrence,
            )
            prepared_line_items.append(prepared_line_item)

        return prepared_line_items

    def _get_tax_title(self, basket):
        return settings.STRIPE_DEFAULT_TAX_TITLE

    def _get_shipping_tax_code(self):
        return settings.STRIPE_DEFAULT_SHIPPING_TAX_CODE

    def _get_product_tax_code(self, product):
        return settings.STRIPE_DEFAULT_PRODUCT_TAX_CODE

    def _get_product_recurrence(self, product) -> dict | None:
        return None

    def _build_raw_line_item(self, basket_line, currency):
        product = basket_line.product
        for prices in basket_line.get_price_breakdown():  # apply discounts!!!
            _, price_excl_tax, quantity = prices

            payment_item_data = {
                "title": product.get_title(),
                "quantity": quantity,
                "currency": currency,
                "price": price_excl_tax,
                "is_tax_included": False,
                "tax_code": self._get_product_tax_code(product),
                "recurrence": self._get_product_recurrence(product),
            }
            raw_line_item = PaymentItem(**payment_item_data)

        return raw_line_item

    def get_raw_line_items(self, basket, shipping_method):
        raw_line_items = []

        currency = basket.currency

        for line in basket.all_lines():
            raw_line_item = self._build_raw_line_item(line, currency)
            raw_line_items.append(raw_line_item)

        if basket.is_shipping_required() and shipping_method:
            shipping_price = shipping_method.calculate(basket)
            raw_line_items.append(
                PaymentItem(
                    title=self.shipping_method.name,
                    quantity=1,
                    currency=currency,
                    price=shipping_price.excl_tax,
                    is_tax_included=False,
                    tax_code=self._get_shipping_tax_code(),
                )
            )

        if self._is_tax_known_before_checkout(basket):
            raw_line_items.append(
                PaymentItem(
                    title=self._get_tax_title(basket),
                    quantity=1,
                    currency=currency,
                    price=basket.total_tax,
                    is_tax_included=True,
                    tax_code=None,
                )
            )

        return raw_line_items

    def create_checkout_session(
        self, basket, order_total, shipping_method, customer_email
    ):
        self.logger.info(
            "*** Creating Stripe checkout session for "
            f"basket: {basket.id}, "
            f"order_total: {order_total}, "
            f"shipping_method: {shipping_method}, and "
            f"customer_email: {customer_email} ..."
        )

        raw_line_items = self.get_raw_line_items(basket, shipping_method)
        session_line_items = self.prepare_line_items(raw_line_items, order_total)
        session_metadata = self.build_session_metadata(
            basket, shipping_method, session_line_items
        )
        session_params = self.build_session_params(
            basket, customer_email, session_line_items, session_metadata
        )
        self.logger.info(
            "*** Stripe session parameters:\n%s",
            json.dumps(session_params, indent=2, default=str),
        )

        basket.freeze()

        session = self.stripe_client.checkout.sessions.create(params=session_params)
        self.logger.info(f"*** Stripe session: {session}")

        return session

    def before_checkout_start(self, request, **kwargs):
        pass

    def get_extra_order_kwargs(self, basket, **kwargs):
        """Return extra kwargs to pass when placing the Oscar Order.

        Host projects can override this to persist extra Order fields
        derived from the basket at placement time.

        """
        return {}

    def retrieve_checkout_session(self, checkout_session_id):
        return self.stripe_client.checkout.sessions.retrieve(checkout_session_id)
    
    def retrieve_checkout_session_by_payment_intent_id(self, payment_intent_id, params={}):
        params.update({"payment_intent": payment_intent_id})
        return self.stripe_client.checkout.sessions.list(params=params).data[0]

    def retrieve_checkout_session_lines(self, checkout_session):
        return self.stripe_client.checkout.sessions.line_items.list(checkout_session.id)
    
    def retrieve_invoice_by_invoice_id(self, invoice_id, params={}):
        return self.stripe_client.invoices.retrieve(invoice_id, params=params)
    
    def extract_payments_from_invoice(self, invoice):
        return (invoice.get("payments") or {}).get("data") or []
    
    def retrieve_payment_intent_from_invoice(self, invoice_id):
        invoice = self.retrieve_invoice_by_invoice_id(invoice_id, params={"expand": ["payments"]})
        for invoice_payment in self.extract_payments_from_invoice(invoice):
            payment = invoice_payment.get("payment") or {}
            if payment.get("type") == "payment_intent":
                return payment.get("payment_intent")
        return None

    def retrieve_payment_intent_id(self, checkout_session_id):
        checkout_session = self.retrieve_checkout_session(checkout_session_id)
        payment_intent_id = checkout_session.get("payment_intent")
        if payment_intent_id:
            return payment_intent_id

        # subscription mode leaves payment_intent empty;
        # payment_intent_id is stored on the invoice payment object.
        invoice_id = checkout_session.get("invoice")
        if invoice_id:
            return self.retrieve_payment_intent_from_invoice(invoice_id)

        return None

    def retrieve_payment_intent(self, payment_intent_id=None, checkout_session_id=None):
        if not payment_intent_id:
            if not checkout_session_id:
                raise ValueError()

            payment_intent_id = self.retrieve_payment_intent_id(checkout_session_id)

        return self.stripe_client.payment_intents.retrieve(payment_intent_id)

    def capture_payment_intent(
        self,
        payment_intent_id=None,
        checkout_session_id=None,
        amount_to_capture=None,
        final_capture=True,
    ):
        payment_intent = self.retrieve_payment_intent(
            payment_intent_id, checkout_session_id
        )

        capture_params = {"final_capture": final_capture}
        if amount_to_capture:
            capture_params.update({"amount_to_capture": amount_to_capture})

        payment_intent.capture(**capture_params)

    def retrieve_charge(self, charge_id):
        return self.stripe_client.charges.retrieve(charge_id)

    def retrieve_balance_transaction(self, balance_transaction_id):
        return self.stripe_client.balance_transactions.retrieve(balance_transaction_id)

    def retrieve_refund(self, refund_id):
        return self.stripe_client.refunds.retrieve(refund_id)

    def list_refunds_for_charge(self, charge_id):
        return self.stripe_client.refunds.list(params={"charge": charge_id})

    def _raise_order_payment_capture_error(self, error_reason, original_exception=None):
        error_message = f"Payment capture failed: {error_reason}"
        self.logger.exception(error_message)

        new_exception = PaymentCaptureError(error_message)
        if original_exception:
            raise new_exception from original_exception
        else:
            raise new_exception

    def capture_order_payment(self, order_number, **kwargs):
        self.logger.info(
            f"*** Initiating Stripe payment capture for order #{order_number}"
        )

        # Fetch the Order and its Payment Source
        try:
            order = Order.objects.get(number=order_number)
            payment_source = PaymentSource.objects.get(order=order)

        except Order.DoesNotExist as ex:
            reason = f"Order #{order_number} does not exist"
            self._raise_order_payment_capture_error(reason, ex)

        except PaymentSource.DoesNotExist as ex:
            reason = f"No Payment Source for Order #{order_number}"
            self._raise_order_payment_capture_error(reason, ex)

        # Fetch the Payment Intent
        payment_intent_id = payment_source.reference
        payment_intent = self.retrieve_payment_intent(
            payment_intent_id=payment_intent_id
        )

        # Capture the Payment Intent
        payment_intent.modify(
            params={"receipt_email": order.user.email},
        )
        payment_intent.capture()

        # Update the Payment Source
        payment_source.date_captured = timezone.now()
        payment_source.save()

        self.logger.info(
            f"Payment for Order #{order.number} (ID: {order.id}) "
            f"was captured via Stripe (ref: {payment_intent_id})"
        )

    def is_manual_invoicing_required(self):
        return (
            settings.STRIPE_ENABLE_INVOICE_GENERATION
            and settings.STRIPE_INVOICE_NUMBERING == INVOICE_NUMBERING_MANUAL
        )

    def _get_next_invoice_number(self):
        raise NotImplementedError  # Implement before calling!

    def _get_invoice_product_type(self, product):
        return product.get_product_class().name

    def _get_invoice_product_title(self, product):
        return product.get_title()

    def _finalize_invoice(self, invoice_id, payment_intent_id):
        return self.stripe_client.invoices.finalize_invoice(invoice=invoice_id)

    def _attach_payment_to_invoice(self, invoice_id, payment_intent_id):
        return self.stripe_client.invoices.attach_payment(
            invoice_id,
            params={"payment_intent": payment_intent_id},
        )

    def create_invoice(self, payment_intent_id, invoice_number=None):
        invoicer = self.stripe_client.invoices

        # TODO: Refactor and test this!

        self.logger.info("*** Fetching Stripe data...")
        payment_intent = self.retrieve_payment_intent(
            payment_intent_id=payment_intent_id
        )
        self.logger.debug(f"*** payment_intent_id: {payment_intent_id}")

        # We retrieve the checkout session and payment metadata.
        checkout_session = self.retrieve_checkout_session_by_payment_intent_id(
            payment_intent_id=payment_intent_id
        )
        checkout_session_id = checkout_session.id
        self.logger.debug(f"*** checkout_session_id: {checkout_session_id}")

        self.logger.info(
            f"*** Extracting and computing adjacent data..."
        )
        currency = payment_intent.currency
        payment_metadata = payment_intent.metadata

        # From that metadata, we retrieve the basket and the order.
        basket_id = int(payment_metadata.basket_id)
        self.logger.debug(f"*** basket_id: {basket_id}")

        basket = Basket.objects.get(pk=basket_id)
        order = basket.order_set.first()
        order_id = order.id
        order_number = order.number
        self.logger.debug(f"*** order_id: {order_id}")
        self.logger.debug(f"*** order_number: {order_number}")

        # We can then retrieve the discounts that were applied...
        # (see: `_get_discount_metadata` method above)
        coupons = []
        raw_discount_data = payment_metadata.discounts
        self.logger.debug(f"*** raw_discount_data: {raw_discount_data}")

        discounts = raw_discount_data.split(",")
        for discount in discounts:
            try:
                discount_name, discount_amount = discount.split(":")
            except ValueError:
                continue
            else:
                # ... and create ad-hoc Stripe coupons for them.
                amount_off = int(Decimal(discount_amount) * 100)
                coupon = self.stripe_client.coupons.create({
                    "name": discount_name,
                    "amount_off": amount_off,
                    "currency": currency,
                    "metadata": {
                        "checkout_session_id": checkout_session_id,
                        "payment_intent_id": payment_intent_id,
                        "basket_id": basket_id,
                        "order_id": order_id,
                        "order_number": order_number,
                    }
                })
                coupons.append(coupon)

        # We also check how the tax was computed.
        tax_computer = payment_metadata.tax_computer
        is_automatic_tax_enabled = (
            settings.STRIPE_ENABLE_TAX_COMPUTATION
            and tax_computer == STRIPE
        )

        # And we finally create the invoice.
        self.logger.info(
            f"*** Creating invoice for checkout session: {checkout_session.id}"
        )
        today = round(dt.now(tz.utc).timestamp())
        number = invoice_number or self._get_next_invoice_number()
        customer = checkout_session.customer
        params = {
            "number": number,
            "customer": customer,
            "collection_method": "send_invoice",
            "due_date": today,
            "automatic_tax": {
                "enabled": is_automatic_tax_enabled,
            },
        }
        # If we created coupons in the previous step,
        # we now apply them to the invoice.
        if coupons:
            params.update(
                {"discounts": [
                    {"coupon": coupon.id} for coupon in coupons
                ]}
            )
        invoice = invoicer.create(params=params)

        invoice_id = invoice.id
        invoice_number = invoice.number
        self.logger.debug(f"*** invoice_id: {invoice_id}")
        self.logger.debug(f"*** invoice_number: {invoice_number}")

        # We now prepare line items to be bulk added to the invoice...
        invoice_info = f"{invoice_id} (number: {invoice.number})"
        self.logger.info(f"*** Adding line items to invoice: {invoice_info}")
        line_items = []

        # ... by iterating over the order lines...
        order_lines = order.lines.all()
        for order_line in order_lines:

            # ... computing each one's description, quantity and amount...
            product = order_line.product
            product_type = self._get_invoice_product_type(product)
            product_title = self._get_invoice_product_title(product)
            description = f"[{product_type}] {product_title}"
            unit_price_excl_tax = int(order_line.unit_price_excl_tax * 100)
            quantity = order_line.quantity

            # ... building the adequate Stripe data structure...
            # (see: https://docs.stripe.com/api/invoice-line-item/bulk)
            line_item = {
                "description": description,
                "price_data": {
                    "currency": currency,
                    "product_data": {
                        "name": description,
                    },
                    "tax_behavior": "exclusive",
                    "unit_amount": unit_price_excl_tax,
                },
                "quantity": quantity,
            }

            # ... and adding the proper tax-related information.
            if settings.STRIPE_ENABLE_TAX_COMPUTATION:
                self.logger.info(f"*** Adding tax -- computed by {tax_computer}")

                if tax_computer == STRIPE:
                    tax_code = self._get_product_tax_code(product)
                    line_item["price_data"]["product_data"]["tax_code"] = tax_code
                    self.logger.info(f"*** tax_code: {tax_code}")

                elif tax_computer == OSCAR:
                    unit_price_tax = int(order_line.unit_price_tax * 100)
                    tax_amount = {
                        "amount": unit_price_tax,
                        "taxable_amount": unit_price_excl_tax,
                        "tax_rate_data": {
                            "tax_type": "vat",
                            "display_name": payment_metadata.tax_name,
                            "percentage": payment_metadata.tax_rate,
                            "inclusive": False,
                        }
                    }
                    line_item["tax_amounts"] = [tax_amount]
                    self.logger.info(f"*** tax_amount: {tax_amount}")

            line_items.append(line_item)

        self.logger.debug(f"*** line_items: {line_items}")
        params={"lines": line_items}
        invoicer.add_lines(invoice=invoice_id, params=params)

        # The invoice may now be finalized...
        self.logger.info(f"*** Finalizing invoice: {invoice_info}")
        self._finalize_invoice(invoice_id, payment_intent_id)

        # ... linked to its payment...
        self.logger.info(f"*** Attaching payment to invoice: {invoice_info}")
        self._attach_payment_to_invoice(invoice_id, payment_intent_id)

        # ... and sent, *if* that should be done through Stripe.
        if settings.STRIPE_INVOICE_SENDING == INVOICE_SENDING_AUTOMATIC:
            self.logger.info(f"*** Sending invoice: {invoice_info}")
            invoicer.send_invoice(invoice_id)

        return invoice_id

    def retrieve_invoice(self, invoice_id):
        return self.stripe_client.invoices.retrieve(invoice_id)
    
    def retrieve_invoice_by_invoice_number(self, invoice_number):
        results = self.stripe_client.invoices.search({'query': f'number:"{invoice_number}"'})
        try:
            invoice_id = results["data"][0]["id"]
        except IndexError:
            return None
        else:
            return self.retrieve_invoice(invoice_id)

    def record_invoice(self, invoice_id, payment_intent_id):
        raise NotImplementedError  # Implement before calling!

    def retrieve_subscription(self, subscription_id):
        return self.stripe_client.subscriptions.retrieve(subscription_id)

    def construct_event(self, payload, sig_header):
        params = {
            "payload": payload,
            "sig_header": sig_header,
        }
        secret = settings.STRIPE_OSCAR_WEBHOOK_SECRET
        if secret:
            params.update({"secret": secret})

        return self.stripe_client.construct_event(**params)

    def record_subscription_change(self, subscription):
        raise NotImplementedError  # Implement before calling!
    
    def build_billing_portal_url(self, subscription_id, return_url) -> str:
        subscription = self.retrieve_subscription(subscription_id)
        customer = subscription.get("customer")
        if not isinstance(customer, str):
            customer = customer.get("id")
        session = self.stripe_client.billing_portal.sessions.create(
            params={"customer": customer, "return_url": return_url}
        )
        return session.get("url")

    def build_subscription_cancel_portal_url(self, subscription_id, return_url) -> str:
        subscription = self.retrieve_subscription(subscription_id)
        customer = subscription.get("customer")
        if not isinstance(customer, str):
            customer = customer.get("id")
        session = self.stripe_client.billing_portal.sessions.create(
            params={
                "customer": customer,
                "return_url": return_url,
                "flow_data": {
                    "type": "subscription_cancel",
                    "subscription_cancel": {"subscription": subscription_id},
                },
            }
        )
        return session.get("url")

    def is_oscar_metadata(self, metadata: dict) -> bool:
        if not metadata:
            is_oscar = False
        else:
            is_oscar = metadata.get(SHOPPING_CART_SYSTEM) == OSCAR

        self.logger.info(f"*** is_oscar_metadata: {is_oscar}")
        return is_oscar

    def get_checkout_metadata(self, event) -> dict:
        """Return checkout metadata from a webhook payload."""
        self.logger.info("*** Extracting Stripe checkout metadata...")

        # First we try to extract the checkout metadata directly.
        event_data = event.data.object
        checkout_metadata = event_data.get("metadata") or {}
        if checkout_metadata != {}:
            self.logger.info(f"*** checkout_metadata: {checkout_metadata}")
            return checkout_metadata

        # If it wasn't there, we need to retrieve the checkout session.
        # If our current object is a payment intent, that's easy.
        object_type = event_data.get("object")
        if object_type == "payment_intent":
            payment_intent_id = event_data.get("id")
            self.logger.info(f"*** payment_intent_id: {payment_intent_id}")
            checkout_session = self.retrieve_checkout_session_by_payment_intent_id(
                payment_intent_id
            )
            if checkout_session is not None:
                checkout_session_id = checkout_session.get("id")
                self.logger.info(f"*** checkout_session_id: {checkout_session_id}")
                checkout_metadata = checkout_session.get("metadata")
                self.logger.info(f"*** checkout_metadata: {checkout_metadata}")
                return checkout_metadata

        # Otherwise, that's not going to work.
        self.logger.info("*** No checkout metadata found :(")
        return {}

    def is_event_relevant(self, event) -> bool:
        """Ensure the received event is relevant before processing it.

        Oscar checkout metadata may live on the PaymentIntent or, for a
        subscription invoice payment, on the Checkout Session.

        """
        checkout_metadata = self.get_checkout_metadata(event)
        return self.is_oscar_metadata(checkout_metadata)
