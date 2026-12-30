# Porabot

Un bot personal de Telegram para programar recordatorios y realizar seguimiento de hábitos. La característica principal: crea una tarea con una sola frase en **ruso, inglés, español o portugués** — sin asistente, sin menú; el bot interpreta cuándo.

<img src="docs/demo.gif" width="440" alt="Un chat con el bot: tareas creadas con una sola frase en inglés y ruso; después llega un recordatorio y se marca como hecho">

*Las respuestas son del propio bot, grabadas por [`scripts/demo`](scripts/demo) con un sustituto del servidor de Telegram; la ventana del chat está dibujada para el README y la espera está recortada.*

También disponible en: [English](README.md) · [Русский](README.ru.md)

---

## Funcionalidades

### Creación de tareas con lenguaje natural

Escribe una frase; el bot extrae la hora y la descripción de la tarea:

| Entrada | Resultado |
|---|---|
| `вечером принять лекарство` | recordatorio a las 19:00 hoy — «принять лекарство» |
| `завтра в 10 утра позвонить маме` | mañana 10:00 — «позвонить маме» |
| `in 15 minutes check the oven` | en 15 minutos — «check the oven» |
| `mañana a las 9 tomar vitaminas` | mañana 09:00 — «tomar vitaminas» |
| `каждый день в 9 тренировка` | recurrencia diaria a las 09:00 — «тренировка» |
| `reunión 12/11 a las 14:30` | 12 de noviembre 14:30 — «reunión» (DD/MM salvo con la interfaz en inglés) |
| `cada lunes a las 9 reunión` | semanal los lunes a las 09:00 — «reunión» |
| `pay rent on the 1st of every month` | mensual el día 1 (pregunta la hora) — «pay rent» |
| `cada 2 semanas a las 10 revisión` | cada 2 semanas a las 10:00 — «revisión» |

Repeticiones reconocidas: cada día / mañana / noche, días laborables, fines de semana, cada semana, días de la semana y listas de ellos, cada N días/semanas/meses, un día de cada mes. Si queda una palabra de repetición que el parser no entiende, el bot pide confirmación en lugar de guardar una tarea única. Una fecha sin hora: el bot pregunta la hora.

### Recordatorios

- **Únicos y recurrentes** — diario, semanal o cualquier patrón expresable con `RRULE`, además de **repetición tras completar** (p. ej. «cada 14 días tras completar» o desde el editor de repetición), calculando la próxima fecha desde el momento en que la marcas hecha
- **Aviso previo** — recordatorio anticipado antes de la hora principal (p. ej. «15 min antes» o en los ajustes de la tarea: 5m / 15m / 30m / 1h / 1d); también se exporta como `VALARM` en el feed `.ics`
- **Adjuntos multimedia y reenvío** — reenvía mensajes (con o sin texto) o envía fotos, documentos, vídeos o audio directamente para adjuntarlos al recordatorio y recibirlos de vuelta al dispararse
- **Temporizador de foco (25 min)** — el botón `🎯 Foco 25m` en la notificación y ficha de la tarea inicia una sesión persistente, pausa el nagging mientras trabajas y al terminar ofrece «Hecho / +25 min / +15 min / Posponer»
- **Modo nagging** — recordatorio cada 5 minutos, limitado por un máximo configurable por tarea (por defecto 3)
- **Posponer** — 15/30 min, 1/2 horas, un día, mañana/tarde/noche o una hora propia; posponer una ocurrencia de una tarea recurrente no cancela la siguiente de la serie y se muestra como «pospuesto hasta …». El resumen matutino muestra la hora aplazada y «Hecho» en la notificación aplazada de un hábito marca su ciclo original. Un ciclo aplazado y la siguiente repetición de un hábito pueden generar avisos al mismo tiempo.
- **Responder desde la notificación** — Telegram no permite que los bots añadan botones a la notificación del teléfono, así que puedes responder al recordatorio con texto (sirve el campo «Responder» de la notificación): `+` / `hecho` / `listo` lo marca como hecho, `+30` (o `15`, `1h`, `2h`, `posponer`) lo pospone. La respuesta se aplica al recordatorio citado o, sin cita, al último enviado en las últimas 3 horas; el bot confirma con un mensaje breve. Cualquier otro texto sigue creando una tarea.
- **Contador de nagging** — cada recordatorio repetido indica su número («2 de 3»)
- **Horas silenciosas** — ventana configurable: los recordatorios normales y el resumen de tareas perdidas se posponen/suprimen, mientras que los resúmenes diarios y los informes de hábitos siguen llegando a su hora, solo que en silencio
- **Recuperación de tareas perdidas** — un resumen diario (por defecto a las 10:00) de tareas vencidas con «completar todo» o «posponer todo»; tras una caída, los recordatorios no entregados se envían automáticamente. «Hoy» muestra vencidas de los últimos 7 días; las más antiguas siguen en Filtro → Vencidas y tras 30 días dejan de contar para el límite

### Hábitos

- **Modo de hora fija** — el hábito se activa a una hora fija según su regla (diaria, o p. ej. «cada lunes a las 9», laborables, semanal); la racha sigue la regla del propio hábito, así que un hábito de lunes a viernes conserva la racha el fin de semana
- **Modo fluido** — el hábito debe completarse en cualquier momento del día local; racha contada por fecha
- **Plantillas** — plantillas de hábitos habituales seleccionables al crearlos
- **Rachas** — `habit_streak_current` / `habit_streak_best` por hábito fijo; `fluid_streak_current` / `fluid_streak_best` para hábitos fluidos
- **Deshacer** — revierte la última compleción y restaura la racha al valor anterior (flag `habit_undo_pending`)
- **«Hoy no»** — registra el ciclo como `not_today` (distinto de un `missed` automático); igual que un ciclo perdido, reinicia la racha actual
- **Sweeper de hábitos** — tarea en segundo plano que cada minuto registra un `missed` por cada ciclo transcurrido de la regla del hábito (ventana de 7 días), se haya enviado o no una notificación
- **Informes semanales y mensuales** — tasas agregadas de completado / hoy-no / perdido por hábito, enviadas en el día y hora configurados por el usuario

### Gestión de tareas

- **Etiquetas y prioridad** — `#etiqueta` y `!prioridad` directamente en el texto de la tarea, se extraen automáticamente
- **Búsqueda y filtros rápidos** — `/find <texto>`, más filtros de un toque: hoy / esta semana / vencidas / recurrentes / por etiqueta
- **Exportación de datos** — exportación en un toque de todas las tareas, hábitos y eventos de hábitos a JSON
- **Feed de calendario de solo lectura** — una URL `.ics` personal y revocable para suscribirse en Google/Apple Calendar
- **Mini App de progreso** — una pequeña Mini App de Telegram con la constancia de tus hábitos y un mapa de calor de cumplimiento; por defecto solo la ve `ADMIN_ID` (`MINI_APP_OWNER_ONLY=false` la abre a todos)
- **Diario de salud del propietario** — comida, agua, sueño, gimnasio y actividad con una frase o un botón, con resúmenes del día y de la semana, botones de comida, gimnasia matutina con un toque (un hábito normal), peso corporal y un recorrido por el programa de gimnasio (plan, último resultado, entrada corta `50 12 12 10`) cuyas listas se editan en el chat; solo existe para `ADMIN_ID`, se analiza con reglas locales y entra en la exportación, en «Borrar todo» y en las copias de seguridad

### General

- **Cuatro idiomas** — i18n completa en ruso, inglés, español y portugués (`bot/lexicon/ru.py`, `en.py`, `es.py`, `pt.py`); el análisis de tiempo en lenguaje natural funciona en los cuatro, incluso en frases mixtas
- **Zonas horarias** — todo almacenado en UTC; mostrado en la zona horaria local del usuario; transiciones DST correctamente gestionadas
- **Resúmenes matutinos y nocturnos** — resumen diario a horas configurables, con títulos abreviados cuando sea necesario para que quepa en un mensaje de Telegram
- **Configuración por usuario** — zona horaria, idioma, horas silenciosas (con ventana separada para fin de semana y excepción para hábitos), límite de nagging, horario de informes

---

## Decisiones de ingeniería destacadas

1. **Todo en UTC, conversión solo al mostrar.** `execution_time` se almacena como UTC naive en SQLite. La conversión a hora local ocurre únicamente al formatear mensajes. `reconcile_jobs_with_db` recalcula la siguiente ocurrencia RRULE en la zona horaria del usuario para que un reinicio durante un cambio DST no desplace la hora de pared de los recordatorios diarios. Cubierto por `test_dst_recurring_reminder.py` y `test_reconcile_dst_next_occurrence.py`.

2. **APScheduler persistente con reconciliación al inicio.** Los trabajos sobreviven a reinicios mediante `SQLAlchemyJobStore`. Al arrancar, `reconcile_jobs_with_db` revisa todos los recordatorios `pending`: si falta el trabajo (perdido por tiempo de inactividad), programa uno de recuperación en «+1 minuto». `last_fired_at` evita reenviar notificaciones ya entregadas.

3. **Registro de eventos de hábitos idempotente.** `HabitEvent` tiene `UNIQUE(reminder_id, cycle_key)`. `cycle_key` es `due:<unix_ts>` para hábitos fijos y `day:<YYYY-MM-DD>` para fluidos. `HabitEventDAO.record()` comprueba primero si existe la fila; en condiciones de carrera usa `SAVEPOINT` (`begin_nested`) en lugar de `session.rollback()` — el rollback completo habría descartado silenciosamente todos los demás cambios pendientes del mismo Unit of Work.

4. **`forbidden_strikes` contra reintentos infinitos.** Cada `TelegramForbiddenError` (usuario bloqueó el bot) incrementa `forbidden_strikes`. Al alcanzar `FORBIDDEN_STRIKES_LIMIT = 3`, el recordatorio queda excluido de la reconciliación y el nagging se detiene.

5. **Sweeper desacoplado de la entrega de notificaciones.** `habit_sweeper.py` detecta ciclos perdidos desde el estado de la BD cada minuto, sin depender del momento del envío. Un ciclo perdido se registra aunque el bot estuviera caído o el usuario lo hubiera bloqueado.

6. **Capa DAO + raíz de composición.** Todo el acceso a la BD pasa por DAOs tipados (`ReminderDAO`, `UserDAO`, `HabitEventDAO`). `bot/__main__.py` es la raíz de composición: monta la infraestructura sin lógica de negocio.

7. **Parser NLP delegado al pool de hilos.** `DatesExtractor` de natasha no es reentrante; todas las llamadas se serializan con `threading.Lock`. El pipeline síncrono de análisis se ejecuta mediante `loop.run_in_executor` para no bloquear el event loop de asyncio.

---

## Cobertura de tests

```
python -m pytest -q
```

La suite completa de regresión corre en cada push y PR (comando exacto en `ci.yml`, tarea `test`). El número exacto de tests no se fija aquí porque cambia con cada PR — ejecuta `python -m pytest --collect-only -q` para ver el actual.

Los tests siguen el estilo de regresión: cada test se escribió para fallar con el bug concreto que protege, y luego se aplicó la corrección. Los archivos de test viven en `tests/`, reflejando la estructura de `bot/`.

CI (`ci.yml`) ejecuta todos los tests en cada push a `main`; el servidor (`deploy/`) solo despliega un commit si toda la suite pasó en él.

---

## Artefactos del proceso

Varias rondas formales de auditoría propia forman parte del historial de este repositorio y se mantienen visibles a propósito — son evidencia del proceso de desarrollo. Las rondas más antiguas (`AUDIT.md`, `REWORK_PLAN.md`, `REWORK_PLAN_2.md`) se eliminaron una vez aplicadas por completo; las dos más recientes siguen en el repositorio:

- [`REWORK_PLAN_5.md`](docs/audits/REWORK_PLAN_5.md) — auditoría completa del código (raíz de composición, scheduler, DAOs, handlers, webserver, parser, infraestructura, tests), fases 1–4
- [`REWORK_PLAN_6.md`](docs/audits/REWORK_PLAN_6.md) — nueva auditoría completa, fases 1–3, 19 hallazgos, cada uno corregido en su propio commit con test de regresión

---

## Instalación y ejecución

### Docker Compose (recomendado)

```bash
cp .env.example .env
# rellenar BOT_TOKEN y ADMIN_ID
docker compose up -d
```

Las bases de datos SQLite se persisten en `./data/`.

### Ejecución local

```bash
python3 -m venv .venv && source .venv/bin/activate

# la cadena natasha → yargy → pymorphy2 → docopt falla con setuptools ≥ 81
pip install "setuptools<81" wheel
pip install -r requirements.txt

python -m bot
```

Para una instalación totalmente reproducible, usar el archivo bloqueado:

```bash
pip install "setuptools<81" wheel
pip install -r requirements.lock
```

### Variables de entorno

| Variable | Requerida | Descripción |
|---|---|---|
| `BOT_TOKEN` | ✅ | Token de la Telegram Bot API |
| `ADMIN_ID` | ✅ | ID de Telegram del propietario |
| `ALLOWED_USERS` | — | Array JSON de IDs de usuarios permitidos |
| `TZ` | — | Zona horaria por defecto (ej. `Europe/Moscow`) |
| `DATABASE_URL` | — | URL de SQLite; por defecto `sqlite+aiosqlite:///porabot.db` |
| `SCHEDULER_DB_URL` | — | URL del jobstore de APScheduler; por defecto `sqlite:///jobs.sqlite` |

---

## Limitaciones conocidas

- **Jobs minutales O(usuarios).** Cuatro tareas cron (resúmenes, recuperación de perdidos, sweeper de hábitos, informes) escanean a todos los usuarios cada minuto. Aceptable para un bot personal; no escala a miles de usuarios sin indexación adicional.
- **Las regiones y los desplazamientos fijos tienen comportamientos distintos.** Elige una región/ciudad IANA para los cambios estacionales automáticos o introduce un desplazamiento UTC fijo como `-3:30` o `+5:45`. La vista previa muestra la hora local actual antes de guardar. Las regiones ya guardadas conservan su comportamiento.
- **La whitelist está implementada pero desactivada por defecto.** `WhitelistMiddleware` existe en `bot/middlewares/whitelist.py`. Activarla en `bot/__main__.py` antes de un despliegue público.

---

## Origen

Desarrollado con asistencia de IA — el propietario (psicólogo clínico) actúa como operador y diseñador de producto; el código se escribe en pareja con agentes de IA bajo la dirección del propietario.

## Licencia

[MIT](LICENSE)
