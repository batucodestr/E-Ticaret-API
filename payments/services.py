import json
import logging
from decimal import Decimal

import iyzipay
from django.conf import settings
from rest_framework.exceptions import ValidationError

logger = logging.getLogger(__name__)

options = {
    'api_key': settings.IYZICO_API_KEY,
    'secret_key': settings.IYZICO_SECRET_KEY,
    'base_url': settings.IYZICO_BASE_URL,
}

TWO_PLACES = Decimal('0.01')


class PaymentError(ValidationError):
    """The payment provider declined or rejected the payment."""


def _build_basket_items(order):
    """Spread the order total (after any coupon discount) over the items.

    iyzico requires the basket item prices to add up exactly to `price`, so
    the last item absorbs the rounding remainder.
    """
    order_items = list(order.order_items.select_related('product__category'))
    items_total = sum(item.price * item.quantity for item in order_items)
    order_total = order.total_price.quantize(TWO_PLACES)

    basket_items = []
    allocated = Decimal('0.00')
    for index, item in enumerate(order_items):
        line_total = item.price * item.quantity
        if index == len(order_items) - 1:
            item_price = order_total - allocated
        else:
            item_price = (line_total * order_total / items_total).quantize(TWO_PLACES)
        allocated += item_price

        basket_items.append({
            'id': str(item.id),
            'name': item.product.name,
            'category1': item.product.category.name if item.product.category else "",
            'itemType': 'PHYSICAL',
            'price': str(item_price),
        })
    return basket_items


def _address_payload(address):
    return {
        'contactName': address.fullname,
        'city': address.city.name,
        'country': 'Turkey',
        'address': address.address_line,
        'zipCode': address.postal_code,
    }


def create_payment(user, order, card_data, client_ip):
    """Charge the card through iyzico.

    Only reads from the database; it must be called outside any transaction,
    and the caller is responsible for updating the order based on the result.
    Raises PaymentError if the payment is not successful.
    """
    if order.total_price <= 0:
        raise ValidationError({'error': 'Order total must be greater than zero.'})

    payment_card = {
        'cardHolderName': card_data['card_name'],
        'cardNumber': card_data['card_number'],
        'expireMonth': f"{int(card_data['expiry_month']):02d}",
        'expireYear': str(card_data['expiry_year']),
        'cvc': card_data['cvc'],
        'registerCard': '0',
    }

    delivery_address = order.delivery_address
    buyer = {
        'id': str(user.id),
        'name': user.first_name or 'Ad',
        'surname': user.last_name or 'Soyad',
        'gsmNumber': getattr(user, 'phone', ''),
        'email': user.email,
        'identityNumber': settings.IYZICO_BUYER_IDENTITY_NUMBER,
        'registrationAddress': delivery_address.address_line,
        'ip': client_ip,
        'city': delivery_address.city.name,
        'country': 'Turkey',
    }

    request = {
        'locale': 'tr',
        'conversationId': str(order.id),
        'price': str(order.total_price),
        'paidPrice': str(order.total_price),
        'currency': 'TRY',
        'installment': '1',
        'basketId': str(order.id),
        'paymentChannel': 'WEB',
        'paymentGroup': 'PRODUCT',
        'paymentCard': payment_card,
        'buyer': buyer,
        'shippingAddress': _address_payload(delivery_address),
        'billingAddress': _address_payload(order.billing_address),
        'basketItems': _build_basket_items(order),
    }

    payment = iyzipay.Payment().create(request, options)
    payment_result = json.loads(payment.read().decode('utf-8'))

    if payment_result.get('status') != 'success':
        error_code = payment_result.get('errorCode')
        error_message = payment_result.get('errorMessage', 'Payment Failed.')
        raise PaymentError(iyzico_error_messages(error_code, error_message))

    return payment_result


def cancel_payment(order, payment_id, client_ip):
    """Cancel (void) a successful payment. Returns True on success."""
    request = {
        'locale': 'tr',
        'conversationId': str(order.id),
        'paymentId': str(payment_id),
        'ip': client_ip,
    }
    try:
        cancel = iyzipay.Cancel().create(request, options)
        cancel_result = json.loads(cancel.read().decode('utf-8'))
    except Exception:
        logger.exception("iyzico cancel request failed for order %s", order.id)
        return False

    if cancel_result.get('status') != 'success':
        logger.error("iyzico cancel rejected for order %s: %s", order.id, cancel_result.get('errorMessage'))
        return False
    return True


def iyzico_error_messages(error_code, default_message):
    errors = {
        '10101': 'Geçersiz kart numarası. Lütfen kart bilgilerinizi kontrol ediniz.',
        '10102': 'Kartınızın son kullanma tarihi hatalı.',
        '10103': 'Kart CVV kodu hatalı.',
        '10104': 'Bu kart kullanılamıyor, bankanızla iletişime geçiniz.',
        '10105': 'Kartınızda yeterli bakiye bulunmamaktadır.',
        '10106': 'Kartınız internet alışverişine kapalı. Bankanızdan açtırabilirsiniz.',
        '10201': 'İşlem sırasında teknik bir hata oluştu. Lütfen tekrar deneyiniz.',
    }

    return errors.get(error_code, default_message)
