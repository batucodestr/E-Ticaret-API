from decimal import Decimal

from django.db import models
from django.conf import settings
from products.models import Product
from addresses.models import Address
from coupons.models import Coupon

User = settings.AUTH_USER_MODEL


class OrderStatus(models.TextChoices):
    PENDING = 'pending', 'Pending'
    PAID = 'paid', 'Paid'
    FAILED = 'failed', 'Failed'
    PROCESSING = 'processing', 'Processing'
    SHIPPED = 'shipped', 'Shipped'
    COMPLETED = 'completed', 'Completed'
    CANCELED = 'canceled', 'Canceled'


class Order(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="orders")
    delivery_address = models.ForeignKey(Address, related_name='delivery_orders', on_delete=models.PROTECT)
    billing_address = models.ForeignKey(Address, related_name='billing_orders', on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    total_price = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    coupon = models.ForeignKey(Coupon, null=True, blank=True, on_delete=models.SET_NULL)
    payment_id = models.CharField(max_length=64, blank=True, default='')
    status = models.CharField(
        max_length=20,
        choices=OrderStatus.choices,
        default=OrderStatus.PENDING,
        error_messages={
            'invalid_choice': 'Invalid status. Valid options are: ' + ', '.join(OrderStatus.values),
        },
    )

    def __str__(self):
        return f"Order #{self.id} by {self.user}"

    def calculate_total(self):
        # Use the price snapshot stored on the order item, not the live product price.
        total = sum((item.price * item.quantity for item in self.order_items.all()), Decimal('0.00'))
        self.total_price = total
        self.save(update_fields=['total_price'])


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="order_items")
    product = models.ForeignKey(Product, on_delete=models.SET_NULL, null=True)
    price = models.DecimalField(max_digits=10, decimal_places=2)
    quantity = models.PositiveIntegerField(default=1)

    def __str__(self):
        return f"{self.product.name} x {self.quantity}"
