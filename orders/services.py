import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from addresses.services import get_user_address_or_404
from carts.models import Cart
from coupons.services import apply_coupon_discount, get_valid_coupon_or_none, increment_coupon_usage
from payments.services import PaymentError, cancel_payment, create_payment
from products.services import check_product_stock, decrease_product_stock
from .models import Order, OrderItem, OrderStatus

logger = logging.getLogger(__name__)

# A pending order younger than this blocks a new checkout for the same user.
# Older ones are assumed to be stuck (e.g. payment timeout) and need reconciliation.
PENDING_ORDER_WINDOW = timedelta(minutes=10)


@transaction.atomic
def create_pending_order(user, cart, delivery_address_id, billing_address_id, coupon_code=None):
    """Create a `pending` order from the cart.

    Returns the order and the IDs of the cart items it was built from, so only
    those items are removed from the cart once the payment succeeds.
    """
    # Lock the cart row: a second checkout request for the same cart (double
    # click) waits here until this transaction commits, then sees the pending
    # order below and is rejected instead of charging the card twice.
    Cart.objects.select_for_update().get(pk=cart.pk)

    has_open_payment = Order.objects.filter(
        user=user,
        status=OrderStatus.PENDING,
        created_at__gte=timezone.now() - PENDING_ORDER_WINDOW,
    ).exists()
    if has_open_payment:
        raise ValidationError({'error': 'You already have a payment in progress.'})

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

    return order, [item.id for item in cart_items]


@transaction.atomic
def complete_paid_order(order, cart, cart_item_ids, payment_id):
    for item in order.order_items.select_related("product"):
        if item.product is None:
            raise ValidationError({'error': 'A product in this order is no longer available.'})
        decrease_product_stock(item.product, item.quantity)

    if order.coupon_id:
        increment_coupon_usage(order.coupon)

    order.status = OrderStatus.PAID
    order.payment_id = payment_id or ''
    order.save(update_fields=['status', 'payment_id', 'updated_at'])

    # Remove only the items that went into this order; anything added to the
    # cart while the payment was in flight stays there.
    cart.items.filter(id__in=cart_item_ids).delete()


def mark_order_failed(order):
    order.status = OrderStatus.FAILED
    order.save(update_fields=['status', 'updated_at'])


def create_order_from_cart(user, cart, delivery_address_id, billing_address_id, card_data, client_ip, coupon_code=None):
    """Create an order from the user's cart and charge it.

    1. Save the order as `pending` and commit.
    2. Call the payment provider outside any transaction, so a later DB
       error can never roll back an order whose money has been taken.
    3. In a new transaction, mark the order paid, decrease stock, count the
       coupon usage and remove the ordered cart items (or mark it failed).
    """
    order, cart_item_ids = create_pending_order(user, cart, delivery_address_id, billing_address_id, coupon_code)

    try:
        payment_result = create_payment(user, order, card_data, client_ip)
    except PaymentError:
        mark_order_failed(order)
        raise
    except Exception:
        # Timeout / connection error: we don't know whether the card was charged,
        # so the order stays `pending` and must be reconciled with iyzico.
        logger.critical("Order %s: payment outcome unknown, left pending for reconciliation", order.id, exc_info=True)
        raise

    payment_id = payment_result.get('paymentId')
    try:
        complete_paid_order(order, cart, cart_item_ids, payment_id)
    except ValidationError:
        # Card was charged but stock/coupon ran out in the meantime: void the payment.
        if cancel_payment(order, payment_id, client_ip):
            mark_order_failed(order)
        else:
            logger.critical(
                "Order %s: payment %s taken but order could not be completed or cancelled; "
                "left pending for manual reconciliation", order.id, payment_id,
            )
        raise
    except Exception:
        logger.critical("Order %s: payment %s taken but completion failed", order.id, payment_id, exc_info=True)
        raise

    return order, payment_result
