"""Single worker with database-backed daily schedules, timezone Europe/Minsk."""
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from django.core.management.base import BaseCommand
from django.db import close_old_connections, transaction
from django.utils import timezone
from inventory.delivery import deliver, queue_delivery
from inventory.import_service import apply_snapshot, check_url
from inventory.incoming_mail import poll_mailbox
from inventory.models import Delivery, Mailbox, MailJob, MailRecipient, Source, SourceJob

MINSK = ZoneInfo('Europe/Minsk')


def tick(now=None):
    now = now or timezone.now()
    local = now.astimezone(MINSK)
    for source in Source.objects.filter(active=True, scheduled_time__isnull=False).exclude(url=''):
        target = datetime.combine(local.date(), source.scheduled_time, MINSK)
        if local >= target:
            SourceJob.objects.get_or_create(source=source, scheduled_for=target)
    for mailbox in Mailbox.objects.filter(active=True, scheduled_time__isnull=False):
        target = datetime.combine(local.date(), mailbox.scheduled_time, MINSK)
        if local >= target:
            MailJob.objects.get_or_create(mailbox=mailbox, scheduled_for=target)
    for recipient in MailRecipient.objects.select_related('organisation__profile').filter(active=True, scheduled_time__isnull=False):
        target = datetime.combine(local.date(), recipient.scheduled_time, MINSK)
        if local >= target:
            latest = recipient.organisation.profile.publications.order_by('-id').first()
            if latest:
                queue_delivery(recipient, latest, target)
    with transaction.atomic():
        job = SourceJob.objects.select_for_update().filter(status='pending').order_by('scheduled_for', 'id').first()
        if job:
            job.status = 'running'
            job.save(update_fields=['status', 'updated_at'])
    if job:
        try:
            run, created = check_url(job.source)
            if run.status == 'review':
                apply_snapshot(run.pk)
            if run.status == 'error':
                raise ValueError('Импорт требует проверки')
        except Exception:
            SourceJob.objects.filter(pk=job.pk).update(status='failed', error='Загрузка требует проверки')
        else:
            SourceJob.objects.filter(pk=job.pk).update(status='done', error='')
    with transaction.atomic():
        mail_job = MailJob.objects.select_for_update().filter(status='pending').order_by('scheduled_for', 'id').first()
        if mail_job:
            mail_job.status = 'running'
            mail_job.save(update_fields=['status', 'updated_at'])
    if mail_job:
        try:
            count = poll_mailbox(mail_job.mailbox)
        except Exception:
            MailJob.objects.filter(pk=mail_job.pk).update(status='failed', error='Проверить подключение IMAP')
        else:
            MailJob.objects.filter(pk=mail_job.pk).update(status='pending' if count >= 200 else 'done', error='')
    delivery = Delivery.objects.filter(status='pending', scheduled_for__lte=now).order_by('scheduled_for', 'id').first()
    if delivery:
        deliver(delivery.pk)


class Command(BaseCommand):
    help = 'Обрабатывает очередь прайсов и рассылок одним процессом.'

    def handle(self, *args, **options):
        # URL imports are idempotent; an interrupted SMTP send has an uncertain result.
        SourceJob.objects.filter(status='running').update(status='pending')
        MailJob.objects.filter(status='running').update(status='pending')
        Delivery.objects.filter(status='sending').update(status='review', error='Отправка прервана; проверьте результат')
        while True:
            try:
                tick()
            except Exception:
                self.stderr.write('Ошибка обработки очереди; повтор через минуту')
            finally:
                close_old_connections()
            time.sleep(60)
