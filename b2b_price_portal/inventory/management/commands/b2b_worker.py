"""Single worker with database-backed daily schedules, timezone Europe/Minsk."""
import time
from datetime import datetime, time as wall_time
from zoneinfo import ZoneInfo
from django.core.management.base import BaseCommand
from django.db import close_old_connections, transaction
from django.db.models import Exists, OuterRef, Q, Subquery
from django.utils import timezone
from inventory.delivery import deliver, queue_delivery
from inventory.import_service import StaleSnapshotError, apply_snapshot, can_auto_apply, check_url
from inventory.incoming_mail import poll_mailbox
from inventory.models import Delivery, Mailbox, MailJob, MailRecipient, MaintenanceJob, PriceProfile, Publication, PublicationJob, Source, SourceJob
from inventory.sales import publish_profile
from inventory.retention import prune_history

MINSK = ZoneInfo('Europe/Minsk')


def recover_interrupted():
    SourceJob.objects.filter(status='running').update(status='pending')
    MailJob.objects.filter(status='running').update(status='pending')
    PublicationJob.objects.filter(status='running').update(status='review', error='Проверьте выпуск после перезапуска')
    Delivery.objects.filter(status='sending').update(status='review', error='Отправка прервана; проверьте результат')
    MaintenanceJob.objects.filter(status='running').update(status='pending')


def tick(now=None):
    now = now or timezone.now()
    local = now.astimezone(MINSK)
    maintenance_time = datetime.combine(local.date(), wall_time(3, 0), MINSK)
    if local >= maintenance_time:
        MaintenanceJob.objects.get_or_create(scheduled_for=maintenance_time)
    for source in Source.objects.filter(active=True).exclude(url='').filter(
            Q(poll_interval_minutes__isnull=False) | Q(scheduled_time__isnull=False)):
        if source.poll_interval_minutes is not None:
            interval = source.poll_interval_minutes
            if not 5 <= interval <= 1440:
                continue
            seconds = interval * 60
            target = datetime.fromtimestamp((int(now.timestamp()) // seconds) * seconds, ZoneInfo('UTC'))
            SourceJob.objects.get_or_create(source=source, scheduled_for=target)
        else:
            target = datetime.combine(local.date(), source.scheduled_time, MINSK)
            if local >= target:
                SourceJob.objects.get_or_create(source=source, scheduled_for=target)
    for mailbox in Mailbox.objects.filter(active=True).filter(
            Q(poll_interval_minutes__isnull=False) | Q(scheduled_time__isnull=False)):
        if mailbox.poll_interval_minutes is not None:
            # One current slot only: a restart does not enqueue a backlog.
            interval = mailbox.poll_interval_minutes
            if not 5 <= interval <= 1440:
                continue
            seconds = interval * 60
            target = datetime.fromtimestamp((int(now.timestamp()) // seconds) * seconds, ZoneInfo('UTC'))
            MailJob.objects.get_or_create(mailbox=mailbox, scheduled_for=target)
        else:
            target = datetime.combine(local.date(), mailbox.scheduled_time, MINSK)
            if local >= target:
                MailJob.objects.get_or_create(mailbox=mailbox, scheduled_for=target)
    for profile in PriceProfile.objects.filter(auto_publish=True, scheduled_time__isnull=False):
        target = datetime.combine(local.date(), profile.scheduled_time, MINSK)
        if local >= target and profile.publications.filter(status='published').exists():
            PublicationJob.objects.get_or_create(profile=profile, scheduled_for=target)
    with transaction.atomic():
        job = SourceJob.objects.select_for_update().filter(status='pending', scheduled_for__lte=now).order_by('scheduled_for', 'id').first()
        if job:
            job.status = 'running'
            job.attempts += 1
            job.save(update_fields=['status', 'attempts', 'updated_at'])
    if job and not job.source.active:
        SourceJob.objects.filter(pk=job.pk).update(status='skipped', error='Источник отключён')
    elif job:
        try:
            run, created = check_url(job.source)
            if run.status == 'review':
                if not can_auto_apply(run):
                    raise ValueError('Для автоприменения проверьте и активируйте шаблон')
                apply_snapshot(run.pk)
            if run.status == 'error':
                raise ValueError('Импорт требует проверки')
        except StaleSnapshotError:
            SourceJob.objects.filter(pk=job.pk).update(status='failed', error='Источник вернул старую версию прайса; нужна проверка')
        except Exception:
            SourceJob.objects.filter(pk=job.pk).update(status='pending' if job.attempts < 3 else 'failed',
                                                       error='Загрузка требует проверки')
        else:
            SourceJob.objects.filter(pk=job.pk).update(status='done', error='')
    with transaction.atomic():
        mail_job = MailJob.objects.select_for_update().filter(status='pending', scheduled_for__lte=now).order_by('scheduled_for', 'id').first()
        if mail_job:
            mail_job.status = 'running'
            mail_job.attempts += 1
            mail_job.save(update_fields=['status', 'attempts', 'updated_at'])
    if mail_job and not mail_job.mailbox.active:
        MailJob.objects.filter(pk=mail_job.pk).update(status='skipped', error='Почтовый ящик отключён')
    elif mail_job:
        try:
            count = poll_mailbox(mail_job.mailbox)
        except Exception:
            MailJob.objects.filter(pk=mail_job.pk).update(status='pending' if mail_job.attempts < 3 else 'failed',
                                                         error='Проверить подключение IMAP')
        else:
            MailJob.objects.filter(pk=mail_job.pk).update(status='pending' if count >= 200 else 'done', error='', attempts=0)
    with transaction.atomic():
        publish_job = PublicationJob.objects.select_for_update().filter(status='pending', scheduled_for__lte=now).order_by('scheduled_for', 'id').first()
        if publish_job:
            publish_job.status = 'running'
            publish_job.save(update_fields=['status', 'updated_at'])
    if publish_job and not publish_job.profile.auto_publish:
        PublicationJob.objects.filter(pk=publish_job.pk).update(status='skipped', error='Автопубликация отключена')
    elif publish_job:
        try:
            publish_profile(publish_job.profile_id)
        except Exception:
            PublicationJob.objects.filter(pk=publish_job.pk).update(status='failed', error='Ошибка формирования выпуска')
        else:
            PublicationJob.objects.filter(pk=publish_job.pk).update(status='done', error='')
    for recipient in MailRecipient.objects.select_related('organisation__profile').filter(active=True, organisation__active=True, scheduled_time__isnull=False):
        target = datetime.combine(local.date(), recipient.scheduled_time, MINSK)
        profile = recipient.organisation.profile
        if local < target or Delivery.objects.filter(recipient=recipient, scheduled_for=target).exists():
            continue
        if PublicationJob.objects.filter(profile=profile, scheduled_for__lte=now, status__in=['pending', 'running']).exists():
            continue
        latest = profile.publications.filter(status='published').order_by('-published_at', '-id').first()
        if latest:
            # Do not silently send an older release after a failed or interrupted
            # rebuild. A newer successful publication (including a manual one)
            # clears the block without modifying the audit history.
            if latest.published_at is None or PublicationJob.objects.filter(profile=profile, status__in=['failed', 'review'],
                                             updated_at__gte=latest.published_at,
                                             scheduled_for__lte=now).exists():
                continue
            job, _ = queue_delivery(recipient, latest, target)
            if job is None:
                Delivery.objects.get_or_create(recipient=recipient, publication=latest, scheduled_for=target,
                                               defaults={'status': 'skipped'})
    # A queued retry may predate a subsequent import. Hold it while its profile
    # is rebuilding or needs attention, without blocking deliveries for others.
    latest_published = Publication.objects.filter(profile_id=OuterRef('publication__profile_id'), status='published',
                                                  published_at__isnull=False).order_by('-published_at', '-id')
    blocking_jobs = PublicationJob.objects.filter(
        profile_id=OuterRef('publication__profile_id'), scheduled_for__lte=now
    ).filter(Q(status__in=['pending', 'running']) |
             Q(status__in=['failed', 'review'], updated_at__gte=OuterRef('latest_published_at')))
    delivery = (Delivery.objects.select_related('recipient__organisation__profile', 'publication')
                .filter(status='pending', scheduled_for__lte=now, publication__published_at__isnull=False)
                .annotate(latest_published_at=Subquery(latest_published.values('published_at')[:1]))
                .annotate(rebuild_blocked=Exists(blocking_jobs)).filter(rebuild_blocked=False)
                .order_by('scheduled_for', 'id').first())
    if delivery:
        latest = (delivery.recipient.organisation.profile.publications.filter(status='published')
                  .order_by('-published_at', '-id').first())
        if (delivery.recipient.active and delivery.recipient.organisation.active and latest and
                latest.pk != delivery.publication_id):
            # Keep the original delivery in the audit trail and enqueue the
            # current release for the same recipient and scheduled slot.
            with transaction.atomic():
                queue_delivery(delivery.recipient, latest, delivery.scheduled_for)
                Delivery.objects.filter(pk=delivery.pk, status='pending').update(
                    status='skipped', error='Заменён более новым выпуском')
        else:
            deliver(delivery.pk)
    with transaction.atomic():
        maintenance = MaintenanceJob.objects.select_for_update().filter(status='pending', scheduled_for__lte=now).order_by('scheduled_for', 'id').first()
        if maintenance:
            maintenance.status = 'running'
            maintenance.save(update_fields=['status', 'updated_at'])
    if maintenance:
        try:
            prune_history(now)
        except Exception:
            MaintenanceJob.objects.filter(pk=maintenance.pk).update(status='failed', error='Ошибка очистки истории')
        else:
            MaintenanceJob.objects.filter(pk=maintenance.pk).update(status='done', error='')


class Command(BaseCommand):
    help = 'Обрабатывает очередь прайсов и рассылок одним процессом.'

    def handle(self, *args, **options):
        import fcntl
        import os
        lock_path = os.environ.get('B2B_WORKER_LOCK', '/data/worker.lock')
        lock = open(lock_path, 'w')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Другой обработчик уже запущен')
        # URL imports are idempotent; an interrupted SMTP send has an uncertain result.
        # URL and IMAP operations are idempotent; sending or publishing can be ambiguous.
        recover_interrupted()
        while True:
            try:
                tick()
            except Exception:
                self.stderr.write('Ошибка обработки очереди; повтор через минуту')
            finally:
                close_old_connections()
            time.sleep(60)
