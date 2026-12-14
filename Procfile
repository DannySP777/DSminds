web: python manage.py migrate --noinput && python manage.py collectstatic --noinput && gunicorn config.wsgi:application --workers 2 --preload --max-requests 500 --max-requests-jitter 50 --timeout 60
worker: python manage.py run_scheduler
