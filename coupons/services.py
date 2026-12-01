from decimal import Decimal

from django.db.models import F, Q
from rest_framework.exceptions import ValidationError

from .models import Coupon


def get_valid_coupon_or_none(code):
    if not code:
        return None

    try:
        coupon = Coupon.objects.get(code=code)
    except Coupon.DoesNotExist:
        raise ValidationError('Kupon bulunamadı.')

    if not coupon.is_valid():
        raise ValidationError('Kupon geçerli değil.')

    return coupon


def apply_coupon_discount(order, coupon):
    if coupon.discount_percent:
        discount = order.total_price * (Decimal(coupon.discount_percent) / Decimal(100))
    elif coupon.discount_amount:
        discount = Decimal(coupon.discount_amount)
    else:
        discount = Decimal(0)

    discount = discount.quantize(Decimal('0.01'))
    order.total_price = max(order.total_price - discount, Decimal('0.00'))
    order.save(update_fields=['total_price'])

    return discount


def increment_coupon_usage(coupon):
    """Atomically increment usage; the limit check is part of the same UPDATE,
    so concurrent orders cannot push usage_count past usage_limit."""
    updated = (
        Coupon.objects
        .filter(pk=coupon.pk)
        .filter(Q(usage_limit__isnull=True) | Q(usage_count__lt=F('usage_limit')))
        .update(usage_count=F('usage_count') + 1)
    )
    if updated == 0:
        raise ValidationError('Kupon kullanım limiti dolmuş.')
