"""
Programa las tareas diarias (scanner, noticias, resumen) y el ciclo de
datos de DSprofeta con APScheduler.

En producción corre en su propio servicio ("worker", ver Procfile) vía
`manage.py run_scheduler`; en desarrollo lo arranca scanner/apps.py bajo
`runserver`.

Memoria: cada tarea se ejecuta en un SUBPROCESO (`python manage.py <cmd>`)
que termina al acabar. Antes corrían dentro del proceso del scheduler con
call_command, y como Python no le devuelve al sistema la memoria que usan
pandas/yfinance/LightGBM, el worker crecía sin parar (1.6 → 2.5 GB en un
mes) y eso era la mayor parte de la factura de Railway. Ahora el proceso
del scheduler solo "mira el reloj" y queda en ~100-150 MB.

DSprofeta: solo se mantiene lo que usa la pantalla Trading Análisis
(tools/analysis.py): velas 1h y 1d de los activos activos y el modelo
LightGBM diario. Ya no se sincronizan 15m/4h/1w ni se generan
predicciones horarias/diarias (nada en el sitio las muestra).
"""
import logging
import subprocess
import sys

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from django.conf import settings

logger = logging.getLogger(__name__)

_scheduler = None

# Tope de tiempo por tarea: si yfinance se cuelga, el subproceso se mata
# y no se queda ocupando memoria indefinidamente.
TASK_TIMEOUT_SECONDS = 45 * 60


def _run(*command):
    """Corre `python manage.py <command...>` en un proceso aparte y espera a que termine."""
    args = [sys.executable, "manage.py", *command]
    label = " ".join(command)
    try:
        result = subprocess.run(args, cwd=settings.BASE_DIR, timeout=TASK_TIMEOUT_SECONDS)
        if result.returncode != 0:
            logger.error("%s terminó con código %s", label, result.returncode)
    except subprocess.TimeoutExpired:
        logger.error("%s superó %s s y se canceló", label, TASK_TIMEOUT_SECONDS)
    except Exception:
        logger.exception("%s falló", label)


def run_dsprofeta_hourly_sync():
    # Velas de 1 hora: alimentan el MACD horario de Trading Análisis.
    _run("sync_prediction_prices", "--timeframe", "1h")


def run_dsprofeta_daily_jobs():
    # Velas diarias: gráfica, niveles y entrada del modelo de Trading Análisis.
    _run("sync_prediction_prices", "--timeframe", "1d")
    # Calendario y noticias: features del modelo (no hacen nada si falta
    # FINNHUB_API_KEY, ver dsprofeta/services.py).
    _run("sync_economic_calendar")
    _run("sync_market_news")
    # Solo el modelo diario: es el único que usa el sitio.
    _run("train_predictors", "--timeframe", "1d")
    # Mantenimiento: poda datos viejos y vigila el tope de 750 MB de la base.
    _run("prune_database")


def run_universe_scan():
    _run("scan_universe")


def run_daily_jobs():
    _run("run_scan")
    _run("fetch_news")
    _run("fetch_calendar")
    _run("generate_daily_summary")


def start_scheduler():
    global _scheduler
    if _scheduler is not None:
        return _scheduler

    # max_instances=1 + coalesce: si una tarea se atrasa, no se apilan copias.
    defaults = {"max_instances": 1, "coalesce": True}
    scheduler = BackgroundScheduler(timezone="UTC", job_defaults=defaults)
    scheduler.add_job(
        run_universe_scan,
        # Antes del scan legacy (07:30) para no competir por rate
        # limits del screener de yfinance en el mismo minuto.
        trigger=CronTrigger(day_of_week="mon-fri", hour=7, minute=0, timezone="UTC"),
        id="universe_scan",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        run_daily_jobs,
        trigger=CronTrigger(day_of_week="mon-fri", hour=7, minute=30, timezone="UTC"),
        id="daily_scan_and_news",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        run_dsprofeta_hourly_sync,
        trigger=CronTrigger(minute=5, timezone="UTC"),
        id="dsprofeta_hourly_sync",
        replace_existing=True,
        misfire_grace_time=900,
    )
    scheduler.add_job(
        run_dsprofeta_daily_jobs,
        trigger=CronTrigger(hour=6, minute=0, timezone="UTC"),
        id="dsprofeta_daily_jobs",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    scheduler.start()
    _scheduler = scheduler
    logger.info(
        "Scheduler iniciado (cada tarea en subproceso): scan_universe (lun-vie 07:00 UTC), "
        "run_scan + fetch_news + fetch_calendar + generate_daily_summary (lun-vie 07:30 UTC), "
        "dsprofeta velas 1h (cada hora, :05), dsprofeta velas 1d + calendario + noticias + "
        "modelo diario + prune_database (diario 06:00 UTC)."
    )
    return scheduler
