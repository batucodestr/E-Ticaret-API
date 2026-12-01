import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase

from addresses.models import Address, City
from carts.models import Cart, CartItem
from categories.models import Category
from coupons.models import Coupon
from coupons.services import increment_coupon_usage
from products.models import Product
from products.services import decrease_product_stock
from .models import Order, OrderStatus


def iyzico_response(payload):
    """Build a mock for iyzipay.Payment / iyzipay.Cancel returning `payload`."""
    def configure(mock_class):
        mock_class.return_value.create.return_value.read.return_value = json.dumps(payload).encode('utf-8')
        return mock_class
    return configure


PAYMENT_SUCCESS = {'status': 'success', 'paymentId': '12345678'}
PAYMENT_FAILURE = {'status': 'failure', 'errorCode': '10105', 'errorMessage': 'Not sufficient funds'}

CARD_DATA = {
    'card_name': 'Test User',
    'card_number': '5528790000000008',
    'expiry_month': 12,
    'expiry_year': 2030,
    'cvc': '123',
}


class OrderTestMixin:
    def create_user(self, email, phone):
        return get_user_model().objects.create_user(email=email, password='testpass123', phone=phone)

    def create_address(self, user):
        return Address.objects.create(
            user=user,
            fullname='Test User',
            phone=user.phone,
            address_line='Test Street 1',
            city=self.city,
            street='Test Street',
            postal_code='34000',
        )


class OrderViewTests(OrderTestMixin, APITestCase):
    def setUp(self):
        self.city = City.objects.create(name='Istanbul')
        self.user = self.create_user('user@example.com', '5551234567')
        self.other_user = self.create_user('other@example.com', '5557654321')

    def test_order_list_requires_authentication(self):
        response = self.client.get(reverse('order_list'))

        self.assertEqual(response.status_code, 401)

    def test_order_list_returns_only_current_users_orders(self):
        address = self.create_address(self.user)
        other_address = self.create_address(self.other_user)
        Order.objects.create(user=self.user, delivery_address=address, billing_address=address, total_price=100)
        Order.objects.create(
            user=self.other_user, delivery_address=other_address, billing_address=other_address, total_price=200,
        )
        self.client.force_authenticate(user=self.user)

        response = self.client.get(reverse('order_list'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['total_price'], '100.00')

    def test_order_detail_of_another_user_returns_404(self):
        other_address = self.create_address(self.other_user)
        other_order = Order.objects.create(
            user=self.other_user, delivery_address=other_address, billing_address=other_address, total_price=200,
        )
        self.client.force_authenticate(user=self.user)

        response = self.client.get(reverse('order_details', args=[other_order.pk]))

        self.assertEqual(response.status_code, 404)


@override_settings(IYZICO_BUYER_IDENTITY_NUMBER='11111111111')
class OrderCreateTests(OrderTestMixin, APITestCase):
    def setUp(self):
        self.city = City.objects.create(name='Istanbul')
        self.user = self.create_user('buyer@example.com', '5551234567')
        self.address = self.create_address(self.user)
        category = Category.objects.create(name='Electronics')
        self.product = Product.objects.create(
            name='Keyboard', price=Decimal('100.00'), stock=5, slug='keyboard', category=category,
        )
        self.cart = Cart.objects.create(user=self.user)
        CartItem.objects.create(cart=self.cart, product=self.product, quantity=2)
        self.client.force_authenticate(user=self.user)

    def post_order(self, **extra):
        payload = {
            'delivery_address_id': self.address.id,
            'billing_address_id': self.address.id,
            'card_data': CARD_DATA,
            **extra,
        }
        return self.client.post(reverse('order_create'), payload, format='json', REMOTE_ADDR='203.0.113.7')

    def create_coupon(self, code, **kwargs):
        now = timezone.now()
        defaults = {
            'discount_percent': 10,
            'start_date': now - timedelta(days=1),
            'end_date': now + timedelta(days=1),
        }
        defaults.update(kwargs)
        return Coupon.objects.create(code=code, **defaults)

    def assert_cart_and_stock_untouched(self):
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 5)
        self.assertEqual(self.cart.items.count(), 1)
        self.assertEqual(self.cart.items.get().quantity, 2)

    # --- happy path -------------------------------------------------------

    @patch('payments.services.iyzipay.Payment')
    def test_successful_order_marks_paid_decreases_stock_and_clears_cart(self, mock_payment):
        iyzico_response(PAYMENT_SUCCESS)(mock_payment)

        response = self.post_order()

        self.assertEqual(response.status_code, 201, response.data)
        # Only our own fields; the raw iyzico response must not leak to the client.
        self.assertEqual(set(response.data), {'order_id', 'status', 'total_price'})
        self.assertEqual(response.data['status'], OrderStatus.PAID)
        self.assertEqual(response.data['total_price'], '200.00')
        order = Order.objects.get(pk=response.data['order_id'])
        self.assertEqual(order.status, OrderStatus.PAID)
        self.assertEqual(order.payment_id, '12345678')
        self.assertEqual(order.total_price, Decimal('200.00'))
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 3)
        self.assertEqual(self.cart.items.count(), 0)

        iyzico_request = mock_payment.return_value.create.call_args.args[0]
        self.assertEqual(iyzico_request['buyer']['ip'], '203.0.113.7')
        self.assertEqual(iyzico_request['buyer']['identityNumber'], '11111111111')
        self.assertEqual(iyzico_request['paymentCard']['cardHolderName'], 'Test User')
        self.assertEqual(iyzico_request['paymentCard']['expireMonth'], '12')

    @patch('payments.services.iyzipay.Payment')
    def test_valid_coupon_discounts_total_and_counts_usage(self, mock_payment):
        iyzico_response(PAYMENT_SUCCESS)(mock_payment)
        coupon = self.create_coupon('SAVE10', usage_limit=5)

        response = self.post_order(coupon_code='SAVE10')

        self.assertEqual(response.status_code, 201, response.data)
        order = Order.objects.get(pk=response.data['order_id'])
        self.assertEqual(order.total_price, Decimal('180.00'))
        coupon.refresh_from_db()
        self.assertEqual(coupon.usage_count, 1)

        iyzico_request = mock_payment.return_value.create.call_args.args[0]
        basket_total = sum(Decimal(item['price']) for item in iyzico_request['basketItems'])
        self.assertEqual(basket_total, Decimal(iyzico_request['price']))
        self.assertEqual(iyzico_request['price'], '180.00')

    # --- failures before payment -----------------------------------------

    @patch('payments.services.iyzipay.Payment')
    def test_insufficient_stock_rejects_order_without_charging(self, mock_payment):
        self.product.stock = 1
        self.product.save()

        response = self.post_order()

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Order.objects.exists())
        mock_payment.assert_not_called()
        self.assertEqual(self.cart.items.count(), 1)

    @patch('payments.services.iyzipay.Payment')
    def test_empty_cart_rejects_order(self, mock_payment):
        self.cart.items.all().delete()

        response = self.post_order()

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Order.objects.exists())
        mock_payment.assert_not_called()

    @patch('payments.services.iyzipay.Payment')
    def test_unknown_coupon_rejects_order(self, mock_payment):
        response = self.post_order(coupon_code='DOES-NOT-EXIST')

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Order.objects.exists())
        mock_payment.assert_not_called()
        self.assert_cart_and_stock_untouched()

    @patch('payments.services.iyzipay.Payment')
    def test_expired_coupon_rejects_order(self, mock_payment):
        now = timezone.now()
        self.create_coupon('OLD', start_date=now - timedelta(days=10), end_date=now - timedelta(days=1))

        response = self.post_order(coupon_code='OLD')

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Order.objects.exists())
        mock_payment.assert_not_called()
        self.assert_cart_and_stock_untouched()

    @patch('payments.services.iyzipay.Payment')
    def test_coupon_over_usage_limit_rejects_order(self, mock_payment):
        self.create_coupon('USEDUP', usage_limit=1, usage_count=1)

        response = self.post_order(coupon_code='USEDUP')

        self.assertEqual(response.status_code, 400)
        mock_payment.assert_not_called()

    # --- failures during / after payment ---------------------------------

    @patch('payments.services.iyzipay.Payment')
    def test_failed_payment_keeps_cart_and_stock(self, mock_payment):
        iyzico_response(PAYMENT_FAILURE)(mock_payment)

        response = self.post_order()

        self.assertEqual(response.status_code, 402)
        order = Order.objects.get()
        self.assertEqual(order.status, OrderStatus.FAILED)
        self.assert_cart_and_stock_untouched()

    @patch('payments.services.iyzipay.Payment')
    def test_payment_timeout_leaves_order_pending_and_logs(self, mock_payment):
        mock_payment.return_value.create.side_effect = TimeoutError('iyzico did not answer')

        with self.assertLogs('orders.services', level='CRITICAL'):
            response = self.post_order()

        self.assertEqual(response.status_code, 500)
        self.assertEqual(Order.objects.get().status, OrderStatus.PENDING)
        self.assert_cart_and_stock_untouched()

    @patch('orders.services.decrease_product_stock', side_effect=RuntimeError('db connection lost'))
    @patch('payments.services.iyzipay.Payment')
    def test_unexpected_error_after_payment_is_logged(self, mock_payment, _mock_decrease):
        iyzico_response(PAYMENT_SUCCESS)(mock_payment)

        with self.assertLogs('orders.services', level='CRITICAL') as logs:
            response = self.post_order()

        self.assertEqual(response.status_code, 500)
        self.assertIn('12345678', logs.output[0])
        self.assertEqual(Order.objects.get().status, OrderStatus.PENDING)
        self.assert_cart_and_stock_untouched()

    # --- double submit / cart changes during payment ----------------------

    @patch('payments.services.iyzipay.Payment')
    def test_open_pending_order_blocks_second_checkout(self, mock_payment):
        """Double click: the second request must not charge the card again."""
        Order.objects.create(
            user=self.user, delivery_address=self.address, billing_address=self.address,
            total_price=200, status=OrderStatus.PENDING,
        )

        response = self.post_order()

        self.assertEqual(response.status_code, 400)
        mock_payment.assert_not_called()
        self.assertEqual(Order.objects.count(), 1)
        self.assert_cart_and_stock_untouched()

    @patch('payments.services.iyzipay.Payment')
    def test_stale_pending_order_does_not_block_checkout(self, mock_payment):
        iyzico_response(PAYMENT_SUCCESS)(mock_payment)
        stale = Order.objects.create(
            user=self.user, delivery_address=self.address, billing_address=self.address,
            total_price=200, status=OrderStatus.PENDING,
        )
        Order.objects.filter(pk=stale.pk).update(created_at=timezone.now() - timedelta(hours=1))

        response = self.post_order()

        self.assertEqual(response.status_code, 201, response.data)

    @patch('payments.services.iyzipay.Payment')
    def test_items_added_during_payment_stay_in_cart(self, mock_payment):
        iyzico_response(PAYMENT_SUCCESS)(mock_payment)
        mouse = Product.objects.create(
            name='Mouse', price=Decimal('50.00'), stock=10, slug='mouse', category=self.product.category,
        )
        successful_response = mock_payment.return_value.create.return_value

        def add_item_then_succeed(request, options):
            CartItem.objects.create(cart=self.cart, product=mouse, quantity=1)
            return successful_response

        mock_payment.return_value.create.side_effect = add_item_then_succeed

        response = self.post_order()

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(list(self.cart.items.values_list('product__name', flat=True)), ['Mouse'])

    @patch('payments.services.iyzipay.Payment')
    def test_failed_payment_does_not_count_coupon_usage(self, mock_payment):
        iyzico_response(PAYMENT_FAILURE)(mock_payment)
        coupon = self.create_coupon('SAVE10')

        self.post_order(coupon_code='SAVE10')

        coupon.refresh_from_db()
        self.assertEqual(coupon.usage_count, 0)

    @patch('payments.services.iyzipay.Cancel')
    @patch('payments.services.iyzipay.Payment')
    def test_stock_sold_out_during_payment_cancels_charge(self, mock_payment, mock_cancel):
        """Another order takes the stock while we wait for iyzico: the charge is voided."""
        iyzico_response(PAYMENT_SUCCESS)(mock_payment)
        iyzico_response({'status': 'success'})(mock_cancel)
        successful_response = mock_payment.return_value.create.return_value

        def sell_out_then_succeed(request, options):
            Product.objects.filter(pk=self.product.pk).update(stock=0)
            return successful_response

        mock_payment.return_value.create.side_effect = sell_out_then_succeed

        response = self.post_order()

        self.assertEqual(response.status_code, 400)
        cancel_request = mock_cancel.return_value.create.call_args.args[0]
        self.assertEqual(cancel_request['paymentId'], '12345678')
        self.assertEqual(Order.objects.get().status, OrderStatus.FAILED)
        self.assertEqual(self.cart.items.count(), 1)


class AtomicUpdateTests(TestCase):
    def setUp(self):
        category = Category.objects.create(name='Books')
        self.product = Product.objects.create(name='Book', price=10, stock=1, slug='book', category=category)

    def test_decrease_stock_refuses_to_oversell_stale_instance(self):
        # Two requests loaded the product while stock was 1.
        first_view = Product.objects.get(pk=self.product.pk)
        second_view = Product.objects.get(pk=self.product.pk)

        decrease_product_stock(first_view, 1)
        with self.assertRaises(ValidationError):
            decrease_product_stock(second_view, 1)

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 0)

    def test_database_rejects_negative_stock(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Product.objects.filter(pk=self.product.pk).update(stock=-1)

    def test_coupon_usage_cannot_exceed_limit(self):
        now = timezone.now()
        coupon = Coupon.objects.create(
            code='ONCE', discount_percent=5, usage_limit=1,
            start_date=now - timedelta(days=1), end_date=now + timedelta(days=1),
        )
        stale_copy = Coupon.objects.get(pk=coupon.pk)

        increment_coupon_usage(coupon)
        with self.assertRaises(ValidationError):
            increment_coupon_usage(stale_copy)

        coupon.refresh_from_db()
        self.assertEqual(coupon.usage_count, 1)
