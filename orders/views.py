from rest_framework import permissions, status, generics
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError
from drf_spectacular.utils import OpenApiResponse, extend_schema
from carts.services import get_cart_or_create
from payments.services import PaymentError
from .services import create_order_from_cart
from .serializers import OrderSerializer, OrderStatusUpdateSerializer, OrderCreateRequestSerializer, OrderCreateResponseSerializer
from core.utils import get_error_message, get_client_ip
from .models import Order

@extend_schema(
    summary="Sipariş Oluştur",
    description="Kullanıcının sepetinden bir sipariş oluşturur. Teslimat ve fatura adresleri, kart bilgileri ve (isteğe bağlı) kupon kodu gereklidir.",
    request=OrderCreateRequestSerializer,
    responses={
        201: OrderCreateResponseSerializer,
        400: OpenApiResponse(description="Invalid request, empty cart, insufficient stock, invalid coupon or a payment already in progress."),
        402: OpenApiResponse(description="Payment declined by the provider."),
    },
    tags=["Orders"]
)
class OrderCreateView(generics.CreateAPIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = OrderCreateRequestSerializer

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return Response({'error': serializer.errors}, status=status.HTTP_400_BAD_REQUEST)
        data = serializer.validated_data

        cart = get_cart_or_create(request.user)

        try:
            order, _payment_result = create_order_from_cart(
                user=request.user,
                cart=cart,
                delivery_address_id=data['delivery_address_id'],
                billing_address_id=data['billing_address_id'],
                card_data=data['card_data'],
                client_ip=get_client_ip(request),
                coupon_code=data.get('coupon_code'),
            )
        except PaymentError as e:
            return Response({'error': get_error_message(e)}, status=status.HTTP_402_PAYMENT_REQUIRED)
        except ValidationError as e:
            return Response({'error': get_error_message(e)}, status=status.HTTP_400_BAD_REQUEST)

        # Never forward the raw iyzico response: it contains the card BIN, last
        # four digits, fraud status and internal basket details.
        return Response(OrderCreateResponseSerializer(order).data, status=status.HTTP_201_CREATED)

@extend_schema(
    summary="Kullanıcı Siparişlerini Listele",
    description="Giriş yapmış kullanıcının geçmiş siparişlerini listeler.",
    tags=["Orders"],
    responses=OrderSerializer(many=True),
)
class OrderListView(generics.ListAPIView):
    serializer_class = OrderSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return Order.objects.filter(user = self.request.user).order_by('-created_at')

@extend_schema(
    summary="Sipariş Detayı",
    description="Giriş yapmış kullanıcının belirli bir siparişinin detaylarını getirir.",
    tags=["Orders"],
    responses=OrderSerializer,
)
class OrderDetailsView(generics.RetrieveAPIView):
    serializer_class = OrderSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return Order.objects.filter(user = self.request.user)


@extend_schema(
    summary="Tüm Siparişleri Listele (Admin)",
    description="Tüm kullanıcıların siparişlerini sıralı şekilde listeler. userId parametresi varsa sadece o kullanıcıya ait siparişler listelenir. Sadece admin erişimine açıktır.",
    tags=["Orders"],
    responses=OrderSerializer(many=True),
)
class AdminOrderListView(generics.ListAPIView):
    serializer_class = OrderSerializer
    permission_classes = [permissions.IsAdminUser]

    def get_queryset(self):
        queryset = Order.objects.order_by('-created_at')
        user_id = self.request.query_params.get('userId', None)
        if user_id:
            queryset = queryset.filter(user__id=user_id)
        return queryset

    
@extend_schema(
    summary="Sipariş Detayı (Admin)",
    description="Belirli bir siparişin detay bilgilerini getirir. Sadece admin kullanıcılar erişebilir.",
    tags=["Orders"],
    responses=OrderSerializer,
)
class AdminOrderDetailsView(generics.RetrieveAPIView):
    queryset = Order.objects.all()
    serializer_class = OrderSerializer
    permission_classes = [permissions.IsAdminUser]

@extend_schema(
    summary="Sipariş Durumu Güncelle (Admin)",
    description="Belirli bir siparişin durumunu günceller. Sadece admin kullanıcılar erişebilir.",
    tags=["Orders"],
    request=OrderStatusUpdateSerializer,
    responses=OrderStatusUpdateSerializer,
)
class AdminOrderStatusUpdateView(generics.UpdateAPIView):
    queryset = Order.objects.all()
    serializer_class = OrderStatusUpdateSerializer
    permission_classes = [permissions.IsAdminUser]