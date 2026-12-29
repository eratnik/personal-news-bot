"""Private XLSX links and conservative SMTP delivery for a published snapshot."""
import hashlib
import json
import os
import secrets
import socket
import smtplib
import ssl
from datetime import timedelta
from email.message import EmailMessage
from urllib.parse import urlsplit
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from export import PublishedRow, customer_xlsx
from .models import AuditEvent, Delivery, DownloadToken


def smtp_preparation_error(exc):
    # Never include server responses, account names, passwords or message data.
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return 'SMTP отклонил авторизацию; проверьте настройки ящика'
    if isinstance(exc, ssl.SSLError):
        return 'Ошибка защищённого соединения SMTP; проверьте SSL/TLS и сертификат'
    if isinstance(exc, socket.gaierror):
        return 'Не удалось определить адрес SMTP-сервера; проверьте DNS и имя сервера'
    if isinstance(exc, TimeoutError):
        return 'SMTP-сервер не ответил вовремя; проверьте сеть и порт'
    if isinstance(exc, ConnectionRefusedError):
        return 'SMTP-сервер отклонил соединение; проверьте сервер и порт'
    if isinstance(exc, KeyError):
        return 'Не заполнены обязательные настройки SMTP'
    return 'Ошибка подготовки или соединения SMTP'


def issue_token(organisation, expires_at=None):
    value = secrets.token_urlsafe(32)
    DownloadToken.objects.create(organisation=organisation, digest=hashlib.sha256(value.encode()).hexdigest(),
                                 expires_at=expires_at)
    AuditEvent.objects.create(event='link.issued', reference=str(organisation.pk))
    return value


def resolve_token(value):
    if not value or len(value) > 128:
        return None
    digest = hashlib.sha256(value.encode()).hexdigest()
    item = DownloadToken.objects.select_related('organisation', 'organisation__profile').filter(digest=digest,
              revoked_at__isnull=True, organisation__active=True).first()
    if not item or (item.expires_at and item.expires_at <= timezone.now()):
        return None
    return item.organisation


def safe_publication_lines(publication):
    """Hide a price affected by a later quarantine, including old releases after resolution."""
    return publication.lines.exclude(
        Q(offer__quarantine__pending=True) | Q(offer__quarantine__updated_at__gte=publication.created_at) |
        Q(dependencies__offer__quarantine__pending=True) |
        Q(dependencies__offer__quarantine__updated_at__gte=publication.created_at)
    ).distinct()


def publication_xlsx(publication):
    safe_lines = safe_publication_lines(publication)
    if not safe_lines.exists():
        raise ValueError('Нет доступных позиций: проверьте карантин цен и сформируйте новый прайс')
    rows = (PublishedRow(x.sku, x.category, x.name, x.price, x.quantity, x.expected_date, x.requires_confirmation, x.on_order)
            for x in safe_lines.iterator(chunk_size=1000))
    return customer_xlsx(rows, sale_vat=publication.sale_vat)


def customer_content_hash(publication):
    """Hash the visible workbook values, independently of XLSX archive metadata."""
    safe_lines = safe_publication_lines(publication)
    has_exclusions = safe_lines.count() != publication.lines.count()
    if publication.customer_content_hash and not has_exclusions:
        return publication.customer_content_hash
    digest = hashlib.sha256()
    digest.update(json.dumps(['b2b-xlsx-v1', str(publication.sale_vat)], ensure_ascii=False).encode('utf-8'))
    fields = ('sku', 'category', 'name', 'price', 'quantity', 'expected_date', 'requires_confirmation', 'on_order')
    for sku, category, name, price, quantity, expected, confirmation, on_order in safe_lines.order_by('sku', 'product_id').values_list(*fields).iterator(chunk_size=1000):
        row = [sku, category, name, str(price), str(quantity) if quantity is not None else None,
               expected.isoformat() if expected else None, bool(confirmation) if quantity is None else False]
        if on_order:
            row.append('on_order')
        digest.update(b'\n')
        digest.update(json.dumps(row, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
    value = digest.hexdigest()
    if not has_exclusions:
        type(publication).objects.filter(pk=publication.pk, customer_content_hash='').update(customer_content_hash=value)
        publication.customer_content_hash = value
    return value


def queue_delivery(recipient, publication, scheduled_for):
    if (not recipient.active or not recipient.organisation.active or publication.status != 'published' or
            publication.profile_id != recipient.organisation.profile_id):
        raise ValueError('Получатель не имеет доступа к выпуску')
    if recipient.skip_identical:
        previous = (Delivery.objects.filter(recipient=recipient, status='sent').select_related('publication')
                    .order_by('-updated_at', '-id').first())
        if previous:
            # A historical workbook can lose lines after it was sent when an
            # offer enters quarantine. Its current filtered hash then no longer
            # describes the file the recipient actually received. Send again
            # conservatively rather than incorrectly declaring it identical.
            prior_lines = previous.publication.lines
            previous_changed_by_quarantine = (safe_publication_lines(previous.publication).count() != prior_lines.count())
            if not previous_changed_by_quarantine and (previous.publication_id == publication.pk or
                    customer_content_hash(previous.publication) == customer_content_hash(publication)):
                return None, False
    return Delivery.objects.get_or_create(recipient=recipient, publication=publication, scheduled_for=scheduled_for)


def deliver(delivery_id):
    # Claim and persist before SMTP; a crash while sending is ambiguous.
    with transaction.atomic():
        delivery = Delivery.objects.select_for_update().select_related('recipient__organisation__profile', 'publication').get(pk=delivery_id)
        if delivery.status != 'pending':
            raise ValueError('Доставка не ожидает отправки')
        delivery.status = 'sending'
        delivery.attempts += 1
        delivery.save(update_fields=['status', 'attempts', 'updated_at'])
    recipient = delivery.recipient
    org = recipient.organisation
    now = timezone.now()
    if (not recipient.active or not org.active or delivery.publication.status != 'published' or
            delivery.publication.profile_id != org.profile_id or
            delivery.publication.published_at < now - timedelta(hours=org.profile.maximum_age_hours)):
        Delivery.objects.filter(pk=delivery_id).update(status='failed', error='Получатель или выпуск недоступен')
        return
    if not safe_publication_lines(delivery.publication).exists():
        Delivery.objects.filter(pk=delivery_id).update(status='failed', error='Нет доступных позиций: проверьте карантин цен')
        return
    try:
        host, port = os.environ['B2B_SMTP_HOST'], int(os.environ.get('B2B_SMTP_PORT', '587'))
        sender = os.environ['B2B_SMTP_FROM']
        message = EmailMessage()
        message['From'], message['To'], message['Subject'] = sender, recipient.email, 'Оптовый прайс'
        def link_body():
            base = os.environ['B2B_PUBLIC_URL'].rstrip('/')
            if urlsplit(base).scheme != 'https' or not urlsplit(base).hostname:
                raise ValueError('Публичный адрес должен использовать HTTPS')
            token = issue_token(org, expires_at=now + timedelta(days=org.link_ttl_days))
            message.set_content(f'Актуальный прайс: {base}/price/{token}/')
        if recipient.mode == 'attachment':
            content = publication_xlsx(delivery.publication)
            limit = int(os.environ.get('B2B_MAX_ATTACHMENT_BYTES', '10000000'))
            if len(content) > limit:
                if recipient.oversize_policy != 'link':
                    raise ValueError('Вложение превышает настроенный лимит')
                link_body()
            else:
                message.set_content('Во вложении опубликованный прайс.')
                message.add_attachment(content, maintype='application',
                                       subtype='vnd.openxmlformats-officedocument.spreadsheetml.sheet', filename='price.xlsx')
        elif recipient.mode == 'link':
            link_body()
        else:
            raise ValueError('Неизвестный режим доставки')
        security = os.environ.get('B2B_SMTP_SECURITY', 'starttls')
        if security == 'ssl':
            smtp = smtplib.SMTP_SSL(host, port, timeout=20, context=ssl.create_default_context())
        elif security == 'starttls':
            smtp = smtplib.SMTP(host, port, timeout=20)
        else:
            raise ValueError('Неизвестный тип защиты SMTP')
        try:
            smtp.ehlo()
            if security == 'starttls':
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
            if os.environ.get('B2B_SMTP_USER'):
                smtp.login(os.environ['B2B_SMTP_USER'], os.environ['B2B_SMTP_PASSWORD'])
        except Exception:
            smtp.close()
            raise
    except Exception as exc:
        state = 'pending' if delivery.attempts < 3 else 'failed'
        Delivery.objects.filter(pk=delivery_id).update(status=state, error=smtp_preparation_error(exc))
        return
    try:
        refused = smtp.send_message(message)
        status = 'review' if refused else 'sent'
        Delivery.objects.filter(pk=delivery_id).update(status=status, error='Проверить доставку' if refused else '')
    except Exception:
        Delivery.objects.filter(pk=delivery_id).update(status='review', error='Результат SMTP неизвестен')
    finally:
        smtp.close()
