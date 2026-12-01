import logging

from django.db import transaction
from rest_framework.exceptions import ValidationError

from addresses.services import get_user_address_or_404
from coupons.services import apply_coupon_discount, get_valid_coupon_or_none, increment_coupon_usage
from payments.services import PaymentError, cancel_payment, create_payment
from products.services import check_product_stock, decrease_product_stock
from .models import Order, OrderItem, OrderStatus

logger = logging.getLogger(__name__)


@transaction.atomic
def create_pending_order(user, cart, delivery_address_id, billing_address_id, coupon_code=None):
    cart_items = list(cart.items.select_related("product"))
    if not cart_items:
        raise ValidationError({'error': 'Your cart is empty'})

    delivery_address = get_user_address_or_404(user, delivery_address_id)
    billing_address = get_user_address_or_404(user, billing_address_id)
    coupon = get_valid_coupon_or_none(coupon_code)

    # Early check so we don't charge the card for something we clearly can't ship.
    # The binding check is the atomic UPDATE in complete_paid_order.
    for item in cart_items:
        check_product_stock(item.product, item.quantity)

    order = Order.objects.create(
        user=user,
        delivery_address=delivery_address,
        billing_address=billing_address,
        coupon=coupon,
        status=OrderStatus.PENDING,
    )
    OrderItem.objects.bulk_create([
        OrderItem(order=order, product=item.product, quantity=item.quantity, price=item.product.price)
        for item in cart_items
    ])

    order.calculate_total()
    if coupon:
        apply_coupon_discount(order, coupon)

    if order.total_price <= 0:
        raise ValidationError({'error': 'Order total must be greater than zero.'})

    return order


@transaction.atomic
def complete_paid_order(order, cart, payment_id):
    for item in order.order_items.select_related("product"):
        if item.product is None:
            raise ValidationError({'error': 'A product in this order is no longer available.'})
        decrease_product_stock(item.product, item.quantity)

    if order.coupon_id:
        increment_coupon_usage(order.coupon)

    order.status = OrderStatus.PAID
    order.payment_id = payment_id or ''
    order.save(update_fields=['status', 'payment_id', 'updated_at'])

    # The cart is only cleared once the payment has succeeded and the order is committed.
    cart.items.all().delete()


def mark_order_failed(order):
    order.status = OrderStatus.FAILED
    order.save(update_fields=['status', 'updated_at'])


def create_order_from_cart(user, cart, delivery_address_id, billing_address_id, card_data, client_ip, coupon_code=None):
    """Create an order from the user's cart and charge it.

    1. Save the order as `pending` and commit.
    2. Call the payment provider outside any transaction, so a later DB
       error can never roll back an order whose money has been taken.
    3. In a new transaction, mark the order paid, decrease stock, count the
       coupon usage and clear the cart (or mark it failed).
    """
    order = create_pending_order(user, cart, delivery_address_id, billing_address_id, coupon_code)

    try:
        payment_result = create_payment(user, order, card_data, client_ip)
    except PaymentError:
        mark_order_failed(order)
        raise
    # Any other exception (timeout, connection error) leaves the order `pending`:
    # we don't know whether the card was charged, so it must be reconciled, not failed.

    payment_id = payment_result.get('paymentId')
    try:
        complete_paid_order(order, cart, payment_id)
    except ValidationError:
        # Card was charged but stock/coupon ran out in the meantime: void the payment.
        if cancel_payment(order, payment_id, client_ip):
            mark_order_failed(order)
        else:
            logger.critical(
                "Order %s was charged (payment %s) but could not be completed or cancelled; "
                "left pending for manual reconciliation.", order.id, payment_id,
            )
        raise

    return order, payment_result
