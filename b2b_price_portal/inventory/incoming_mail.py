"""Read IMAP over TLS without changing or deleting messages."""
import email
import imaplib
import os
import re
import ssl
import time
from datetime import datetime, timedelta, timezone as datetime_timezone
from email import policy
from email.utils import parseaddr
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from .import_service import MAX_BYTES, apply_snapshot, can_auto_apply, queue_profile_updates, stage_configured, stage_xls
from .models import ImportRun, MailMessage, Source, SourceTemplate

MAX_MESSAGE_BYTES = 16 * 1024 * 1024
MAX_PER_POLL = 200


def matching_attachments(message, filters):
    sender = parseaddr(message.get('From', ''))[1].casefold()
    subject = str(message.get('Subject', '')).casefold()
    matches = []
    for rule in filters:
        if rule.sender and sender != rule.sender.casefold():
            continue
        if rule.subject_contains and rule.subject_contains.casefold() not in subject:
            continue
        for part in message.walk():
            name = part.get_filename()
            if not name or (rule.filename_contains and rule.filename_contains.casefold() not in name.casefold()):
                continue
            if not name.lower().endswith(('.xls', '.xlsx', '.csv')):
                continue
            matches.append((rule, part))
    return matches


def confirm_repeated_mail_snapshot(run, received_at):
    """Confirm only the latest full snapshot, using the IMAP server's date."""
    if run.status != 'applied' or run.is_delta or not run.applied_at:
        return False
    with transaction.atomic():
        source = Source.objects.select_for_update().get(pk=run.source_id)
        if not source.active:
            return False
        if ImportRun.objects.filter(source_id=run.source_id, status='applied').filter(
                Q(applied_at__gt=run.applied_at) | Q(applied_at=run.applied_at, pk__gt=run.pk)).exists():
            return True
        if (received_at and timezone.is_aware(received_at) and
                run.applied_at < received_at <= timezone.now()):
            changed = Source.objects.filter(pk=run.source_id).filter(
                Q(last_successful_url_check__isnull=True) | Q(last_successful_url_check__lt=received_at)
            ).update(last_successful_url_check=received_at)
            if changed:
                queue_profile_updates(run.source_id, only_if_stale=True)
    return False


def auto_apply_recent_mail(run, received_at):
    """Never automatically replace a newer snapshot with old mailbox history."""
    with transaction.atomic():
        source = Source.objects.select_for_update().get(pk=run.source_id)
        if not source.active:
            return 'Источник отключён; требуется проверка'
        current = ImportRun.objects.select_related('template').get(pk=run.pk)
        if current.template_id:
            current.template = SourceTemplate.objects.select_for_update().get(pk=current.template_id)
        if not can_auto_apply(current):
            return 'Шаблон изменён или не активирован; требуется проверка'
        latest = (ImportRun.objects.filter(source_id=run.source_id, status='applied', applied_at__isnull=False)
                  .order_by('-applied_at', '-pk').first())
        if not received_at or timezone.is_naive(received_at) or received_at > timezone.now():
            return 'Не удалось подтвердить дату получения письма; требуется проверка'
        if not latest or received_at <= latest.applied_at:
            return 'Письмо получено не позже последнего применённого прайса; требуется проверка'
        try:
            apply_snapshot(current.pk)
        except ValueError as exc:
            # Only known local validation messages may be shown; never expose network errors or secrets.
            detail = str(exc)
            known = ('Число строк изменилось сверх порога', 'Нет подтверждённых соответствий:',
                     'Конфликт производителя, строка ', 'Конфликт каталожного артикула, строка ',
                     'Конфликт GTIN, строка ', 'Конфликт GTIN с другой карточкой, строка ',
                     'Неоднозначные производитель и артикул, строка ', 'Предыдущая цена несовместима',
                     'Роль основного каталога изменилась', 'Код карточки не совпадает с основным каталогом',
                     'Код основного каталога занят или слишком длинный', 'Обнаружены повторяющиеся коды',
                     'Загрузка не готова к применению', 'Существует более новый применённый снимок')
            if any(detail.startswith(prefix) for prefix in known):
                return ('Автоприменение: ' + detail)[:250]
            return 'Автоприменение требует проверки'
        return ''


def process_message(mailbox, uidvalidity, uid, raw, *, received_at=None):
    if MailMessage.objects.filter(mailbox=mailbox, uidvalidity=uidvalidity, uid=uid).exists():
        return
    message = email.message_from_bytes(raw, policy=policy.default)
    info = {'received_at': received_at,
            'sender': str(message.get('From', ''))[:320],
            'subject': str(message.get('Subject', ''))[:500],
            'attachment_names': ', '.join(str(part.get_filename()) for part in message.walk() if part.get_filename())[:4000]}
    matches = matching_attachments(message, mailbox.filters.filter(active=True, source__active=True).select_related('source', 'template'))
    if not matches:
        MailMessage.objects.create(mailbox=mailbox, uidvalidity=uidvalidity, uid=uid, status='ignored', **info)
        return
    if len(matches) != 1:
        MailMessage.objects.create(mailbox=mailbox, uidvalidity=uidvalidity, uid=uid,
                                   status='review', detail='Неоднозначный источник или вложение', **info)
        return
    rule, part = matches[0]
    try:
        content = part.get_payload(decode=True)
        if not content or len(content) > MAX_BYTES:
            raise ValueError('Некорректный размер вложения')
        if rule.template_id:
            run, _ = stage_configured(rule.source, rule.template, content)
        else:
            run, _ = stage_xls(rule.source, content)
        if confirm_repeated_mail_snapshot(run, received_at):
            MailMessage.objects.create(mailbox=mailbox, uidvalidity=uidvalidity, uid=uid,
                                       status='review', detail='Получен ранее заменённый прайс', import_run=run, **info)
            return
        detail = ''
        if run.status == 'review' and can_auto_apply(run):
            detail = auto_apply_recent_mail(run, received_at)
            run.refresh_from_db()
        MailMessage.objects.create(mailbox=mailbox, uidvalidity=uidvalidity, uid=uid,
                                   status='review' if detail else run.status, import_run=run, detail=detail, **info)
    except Exception:
        MailMessage.objects.create(mailbox=mailbox, uidvalidity=uidvalidity, uid=uid,
                                   status='review', detail='Ошибка проверки вложения', **info)


def poll_mailbox(mailbox):
    if not mailbox.active:
        raise ValueError('Ящик отключён')
    if not mailbox.filters.filter(active=True, source__active=True).exists():
        raise ValueError('Не настроены активные правила ящика')
    if not re.fullmatch(r'B2B_IMAP_[A-Z0-9_]{1,32}', mailbox.password_env):
        raise ValueError('Имя секрета должно начинаться с B2B_IMAP_')
    password = os.environ.get(mailbox.password_env)
    if not password:
        raise ValueError('Не настроен пароль ящика')
    client = imaplib.IMAP4_SSL(mailbox.host, mailbox.port, ssl_context=ssl.create_default_context(), timeout=20)
    try:
        client.login(mailbox.username, password)
        status, _ = client.select(mailbox.folder, readonly=True)
        if status != 'OK':
            raise ValueError('Не удалось открыть папку')
        _, values = client.response('UIDVALIDITY')
        if not values or not values[0]:
            raise ValueError('Сервер не сообщил UIDVALIDITY')
        validity = values[0].decode('ascii')
        # IMAP SINCE compares calendar dates in the message's zone. Include
        # one preceding day and apply the precise server timestamp below.
        since = mailbox.import_since.astimezone(datetime_timezone.utc) - timedelta(days=1)
        month = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')[since.month - 1]
        status, values = client.uid('search', None, 'SINCE', f'{since.day:02d}-{month}-{since.year}')
        if status != 'OK':
            raise ValueError('Не удалось получить список писем')
        processed = set(MailMessage.objects.filter(mailbox=mailbox, uidvalidity=validity).values_list('uid', flat=True))
        # Newest UIDs first: an established mailbox may contain years of old
        # mail, but today's price should not wait behind the entire history.
        pending = sorted((value for value in values[0].split()
                          if value.decode('ascii') not in processed),
                         key=int, reverse=True)[:MAX_PER_POLL]
        for uid_bytes in pending:
            uid = uid_bytes.decode('ascii')
            status, details = client.uid('fetch', uid, '(RFC822.SIZE INTERNALDATE)')
            metadata = b' '.join(x for x in details if isinstance(x, bytes))
            try:
                date_tuple = imaplib.Internaldate2tuple(metadata)
                received_at = datetime.fromtimestamp(time.mktime(date_tuple), tz=datetime_timezone.utc) if date_tuple else None
            except (KeyError, TypeError, ValueError, OverflowError, OSError):
                received_at = None
            if received_at is None:
                MailMessage.objects.create(mailbox=mailbox, uidvalidity=validity, uid=uid,
                                           status='review', detail='Не удалось подтвердить дату получения')
                continue
            if received_at < mailbox.import_since.replace(microsecond=0):
                # Remember only the UID to avoid re-fetching old same-day mail;
                # no headers or body are read or shown in the mail journals.
                MailMessage.objects.create(mailbox=mailbox, uidvalidity=validity, uid=uid,
                                           status='before_start')
                continue
            size_match = re.search(rb'RFC822.SIZE\s+(\d+)', metadata)
            if status != 'OK' or not size_match or int(size_match.group(1)) > MAX_MESSAGE_BYTES:
                MailMessage.objects.create(mailbox=mailbox, uidvalidity=validity, uid=uid,
                                           status='review', detail='Письмо превышает лимит или размер неизвестен')
                continue
            status, parts = client.uid('fetch', uid, '(BODY.PEEK[])')
            payload = next((p[1] for p in parts if isinstance(p, tuple) and len(p) > 1), None)
            if status != 'OK' or payload is None or len(payload) > MAX_MESSAGE_BYTES:
                raise ValueError('Не удалось безопасно прочитать письмо')
            process_message(mailbox, validity, uid, payload, received_at=received_at)
        return len(pending)
    finally:
        try:
            client.logout()
        except Exception:
            pass
