def get_error_message(e):
    if hasattr(e, 'detail'):
        if isinstance(e.detail, list):
            return str(e.detail[0])    
        elif isinstance(e.detail, dict):
            # values() içindeki ilk elemanı al ama karakterine bölme!
            first_value = next(iter(e.detail.values()))
            # Eğer değer bir liste ise (Django hata mesajları genelde listedir) ilk elemanını al
            if isinstance(first_value, list):
                return str(first_value[0])
            return str(first_value)
        else:
            return str(e.detail)
        
    return str(e)

def get_client_ip(request):
    """Client IP for the payment provider.

    X-Forwarded-For is only meaningful behind a reverse proxy that sets it;
    otherwise REMOTE_ADDR is the real peer address.
    """
    forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    if forwarded_for:
        return forwarded_for.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR', '')
