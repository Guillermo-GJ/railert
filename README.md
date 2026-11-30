<div align="center">

# 🚆 railert

**Vigila trenes completos de Renfe (con Avlo) y Ouigo y avisa en cuanto queda libre una plaza.**

[![CI](https://github.com/Guillermo-GJ/railert/actions/workflows/ci.yml/badge.svg)](https://github.com/Guillermo-GJ/railert/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14-blue)
[![Licencia: MIT](https://img.shields.io/badge/licencia-MIT-green)](LICENSE)

_[English summary below](#-english)_

</div>

---

¿El tren que necesitas sale como **"Completo"**? Cuando alguien cancela, la plaza vuelve a estar a
la venta… durante unos minutos. Este repositorio es el **motor** que lo detecta: consulta las webs
públicas de Renfe y Ouigo, compara con lo que cada usuario busca y genera el aviso en cuanto hay
sitio.

Es la parte pública de **[Railert](https://railert.com)**, una app web que manda esos avisos al
móvil como notificaciones.

> 🤖 **¿Buscas el bot de Telegram?** Está en la rama
> [`telegram-bot`](https://github.com/Guillermo-GJ/railert/tree/telegram-bot) (Renfe y Ouigo) y en
> [`solo-renfe`](https://github.com/Guillermo-GJ/railert/tree/solo-renfe) (solo Renfe). Desde
> `master` ya no se mantiene.

## ✨ Qué hace

- 🚄 **Renfe (con Avlo) y Ouigo**: lee los trenes y si quedan plazas en las dos compañías. Para
  Iryo genera un enlace a su búsqueda ya rellenada (Iryo bloquea las consultas automáticas).
- 🎯 **Un tren concreto o cualquier tren** desde una hora, con ida y vuelta, precio máximo y
  duración máxima.
- ⚡ **Una consulta para todos**: si varias personas vigilan el mismo trayecto y día, se consulta
  una sola vez.
- 🗓️ **Espacia las comprobaciones**: cada minuto si el viaje es hoy o mañana, cada 5 minutos si
  falta menos de un mes y cada 15 si falta más. Menos peticiones a las webs.
- 🔔 **Canales intercambiables**: el motor no sabe de Telegram ni de la web; llama a un `Notifier`
  y cada canal implementa el suyo. `OutboxNotifier` deja el aviso en la base de datos para que otro
  proceso lo entregue.
- 💾 **Base de datos SQLite** (modo WAL): las alertas sobreviven a reinicios y la pueden usar dos
  procesos a la vez.
- 🌐 **Aguanta los cortes**: si no hay internet o una web falla, reintenta y avisa si lleva un
  rato sin poder consultar. Las alertas pueden caducar solas.
- 🔤 **Estaciones y fechas como las escribe la gente**: `cordoba` → Córdoba, sugerencias si hay
  erratas, y fechas como `14 de marzo a las 09:30`.

## 🚀 Cómo usarlo

Necesitas **Python 3.12 o superior**.

```bash
git clone https://github.com/Guillermo-GJ/railert.git
cd railert
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install --with-deps chromium   # navegador para leer Ouigo (pide sudo)
```

Si `playwright install` no funciona en tu sistema, vale con tener **Google Chrome** instalado. Sin
ninguno de los dos, se sigue vigilando Renfe y simplemente se salta Ouigo.

### Desde la terminal

```bash
PYTHONPATH=src .venv/bin/python src/cli.py -o Madrid -d Barcelona --departure_date 21/06/2027
```

Muestra una tabla con los trenes con plazas (los completos no salen). Añade `--direct` para ver
solo trenes directos.

### Desde tu código

```python
import asyncio
from db import Database
from engine import AlertEngine, OutboxNotifier

db = Database("railert.sqlite3")
# Cuando una alerta del canal "web" encuentra plaza, el aviso queda en la tabla notifications
engine = AlertEngine(db, {"web": OutboxNotifier(db, "web")})
asyncio.run(engine.run())
```

Las alertas se crean con `db.create_alert(user_id, ctx, channel="web")`. Para avisar por otro
canal, implementa los métodos de `Notifier` (`found`, `failing`, `expired`…) en
[`src/engine.py`](src/engine.py).

## 🛠️ Desarrollo

```bash
PYTHONPATH=src .venv/bin/python -m pytest tests --ignore=tests/integration
```

| Archivo | Qué hay |
|---|---|
| `src/engine.py` | Motor de alertas: consultas compartidas, espaciado, avisos por canal |
| `src/db.py` | Usuarios, alertas y avisos en SQLite |
| `src/scraper.py` | Consulta de trenes a Renfe |
| `src/ouigo.py` | Consulta de trenes a Ouigo (navegador sin pantalla) |
| `src/trains.py` | Búsqueda conjunta por compañía, filtros y enlaces de compra |
| `src/validators.py`, `src/storage.py` | Estaciones (con sugerencias) y fechas |
| `src/models.py` | Trenes y filtros (incluido el de hora exacta) |
| `src/cli.py` | Búsqueda rápida desde la terminal |

¿Ideas o fallos? Abre una [issue](https://github.com/Guillermo-GJ/railert/issues) o manda un pull
request.

## ⚠️ Aviso

Proyecto personal, **sin relación con Renfe, Ouigo ni Iryo**. Usa sus webs públicas para consultar
disponibilidad y **no compra ni reserva nada**: solo avisa. Para Ouigo abre su página pública de
búsqueda en un navegador sin pantalla, igual que la abrirías tú; si Ouigo muestra una verificación
antibots, se para y no intenta saltársela. Úsalo con cabeza: si las webs cambian, puede dejar de
funcionar hasta que se actualice.

## 🙏 Créditos

Basado en [**renfe-bot** de emartinez-dev](https://github.com/emartinez-dev/renfe-bot), que hizo
el trabajo duro de entender cómo consulta Renfe sus trenes. Este proyecto parte de su código y añade
Ouigo, la vigilancia de un tren exacto, las sugerencias de estaciones, la base de datos, el motor
de alertas compartido y el bot ampliado que vive en la rama `telegram-bot`.

La forma de leer los trenes de Ouigo y el enlace de Iryo se basan en
[**ouigo-iryo** de zheng2026](https://github.com/zheng2026/ouigo-iryo) (MIT).

Licencia [MIT](LICENSE).

---

## 🇬🇧 English

**railert** watches sold-out trains of **Renfe** (Spain's railway operator, incl. Avlo) and
**Ouigo**, and raises an alert as soon as a seat frees up. It is the open-source engine behind
[Railert](https://railert.com), a web app that sends those alerts as phone notifications.

- Exact train or any train from a given time, return trips, price and duration limits.
- One shared query per route and day, however many people watch it; far-away trips are checked
  less often (every 5 or 15 minutes).
- Pluggable notification channels, SQLite storage that survives restarts, retries on network
  errors, expiring alerts, fuzzy station names and natural-language dates.

The **Telegram bot** lives in the
[`telegram-bot`](https://github.com/Guillermo-GJ/railert/tree/telegram-bot) branch. Based on
[emartinez-dev/renfe-bot](https://github.com/emartinez-dev/renfe-bot) · MIT license.
