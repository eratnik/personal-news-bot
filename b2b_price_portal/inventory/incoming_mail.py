"""Read IMAP over TLS without changing or deleting messages."""
import email
import imaplib
import os
import re
import ssl
from email import policy
from email.utils import parseaddr
from .import_service import MAX_BYTES, apply_snapshot, can_auto_apply, stage_configured, stage_xls
from .models import MailMessage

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


def process_message(mailbox, uidvalidity, uid, raw):
    if MailMessage.objects.filter(mailbox=mailbox, uidvalidity=uidvalidity, uid=uid).exists():
        return
    message = email.message_from_bytes(raw, policy=policy.default)
    matches = matching_attachments(message, mailbox.filters.filter(active=True, source__active=True).select_related('source', 'template'))
    if not matches:
        MailMessage.objects.create(mailbox=mailbox, uidvalidity=uidvalidity, uid=uid, status='ignored')
        return
    if len(matches) != 1:
        MailMessage.objects.create(mailbox=mailbox, uidvalidity=uidvalidity, uid=uid,
                                   status='review', detail='Неоднозначный источник или вложение')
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
        if run.status == 'review' and can_auto_apply(run):
            try:
                apply_snapshot(run.pk)
                run.refresh_from_db()
            except ValueError:
                pass
        MailMessage.objects.create(mailbox=mailbox, uidvalidity=uidvalidity, uid=uid,
                                   status=run.status, import_run=run)
    except Exception:
        MailMessage.objects.create(mailbox=mailbox, uidvalidity=uidvalidity, uid=uid,
                                   status='review', detail='Ошибка проверки вложения')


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
        status, values = client.uid('search', None, 'ALL')
        if status != 'OK':
            raise ValueError('Не удалось получить список писем')
        processed = set(MailMessage.objects.filter(mailbox=mailbox, uidvalidity=validity).values_list('uid', flat=True))
        pending = [value for value in values[0].split() if value.decode('ascii') not in processed][:MAX_PER_POLL]
        for uid_bytes in pending:
            uid = uid_bytes.decode('ascii')
            status, details = client.uid('fetch', uid, '(RFC822.SIZE)')
            size_match = re.search(rb'RFC822.SIZE\s+(\d+)', b' '.join(x for x in details if isinstance(x, bytes)))
            if status != 'OK' or not size_match or int(size_match.group(1)) > MAX_MESSAGE_BYTES:
                MailMessage.objects.create(mailbox=mailbox, uidvalidity=validity, uid=uid,
                                           status='review', detail='Письмо превышает лимит или размер неизвестен')
                continue
            status, parts = client.uid('fetch', uid, '(BODY.PEEK[])')
            payload = next((p[1] for p in parts if isinstance(p, tuple) and len(p) > 1), None)
            if status != 'OK' or payload is None or len(payload) > MAX_MESSAGE_BYTES:
                raise ValueError('Не удалось безопасно прочитать письмо')
            process_message(mailbox, validity, uid, payload)
        return len(pending)
    finally:
        try:
            client.logout()
        except Exception:
            pass
