import os
from celery import Celery
from celery.schedules import crontab

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'core.settings')

app = Celery('core')
app.config_from_object('django.conf:settings', namespace='CELERY')
app.autodiscover_tasks()


app.conf.beat_schedule = {
    'flush-expired-tokens-daily': {
        'task': 'survey.tasks.cleanup_expired_tokens',
        'schedule': crontab(hour=3, minute=0),  # 3am UTC daily
    },
    'ask-about-quiet-displays-daily': {
        'task': 'survey.tasks.check_quiet_displays',
        'schedule': crontab(hour=15, minute=0),  # mid-morning US Eastern
    },
}
app.conf.timezone = 'UTC'