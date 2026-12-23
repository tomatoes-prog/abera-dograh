# Sincronización diaria con el upstream (Dograh)

Proceso automático diario que revisa si `dograh-hq/dograh` tiene commits
nuevos, fusiona en la rama `codex/dograh-basic-readiness` del fork
preservando siempre los cambios locales, y avisa por Telegram con el
resultado: sin novedades, fusión completada, detenido por conflicto, o fallo.

## Cómo funciona

La parte determinista la hace Python; la parte de criterio la hace una
sesión headless de Muse con un prompt fijo. Nada del criterio queda al
azar del día: mismos gates, mismo prompt, misma salida estructurada.

```
A las 08:00:
Task Scheduler (Windows) -> wsl.exe -> run-sync.sh -> sync_upstream.py
  1. Lock anti-solape + aviso Telegram de inicio + gates: rama correcta,
     árbol limpio, sin merge en curso.
  2. git fetch upstream; compara upstream/main contra la rama.
     - Sin commits nuevos -> Telegram "sin novedades" -> fin (exit 0).
  3. Muse exec --prompt-file PROMPT.md (renderizado con los SHAs y la lista
     de commits) con salida JSON según result.schema.json.
     Instrucciones clave del prompt: conservar invariantes locales
     (español copy(), self-hosted, pines Docker, telemetría, billing,
     contraseña >=12 en servicio, una sola cabeza Alembic); regenerar
     cliente/OpenAPI con el entorno del CI; correr suites completas en
     Docker; commit con la identidad del fork; push sin force.
     Si cualquier conflicto exige decidir semántica, Muse debe parar:
     aborta el merge, no commitea, no hace push y responde
     conflict_needs_decision.
  4. Python verifica el resultado: árbol limpio, HEAD nuevo, HEAD contiene
     la punta upstream, tests reportados OK, ruff format --check api.
     Si algo falla -> Telegram FALLO y no se hace push desde Python.
  5. Push al fork con Git (actualiza solo el PR #6; el proceso nunca usa
     `gh`) + Telegram con el resumen. Los conflictos vienen listados.
```

Códigos de salida: `0` ok/sin novedades, `2` detenido por conflicto
(decisión humana), `3` fallo, `4` ya había una corrida activa.

## Archivos

| Archivo | Qué es |
|---|---|
| `sync_upstream.py` | Orquestador determinista (gates, fetch, verificación, push, Telegram). |
| `PROMPT.md` | Prompt fijo para Muse con invariantes, procedimiento y reglas de parada. |
| `result.schema.json` | Esquema JSON que la sesión de Muse debe responder. |
| `run-sync.sh` | Entrada WSL que usa la tarea programada; deja log por corrida. |
| `install-task.ps1` | Instala/actualiza la tarea diaria en Windows (08:00). |
| `tests/test_sync_upstream.py` | Pruebas con repos temporales, Muse falso y Telegram falso. |

Estado y logs viven fuera del repo: `~/.local/state/abera-dograh-sync/`
(`state.json`, `run.lock`, `logs/` con salida completa de cada sesión de
Muse y su JSON). Nunca se commitean. Para seguir una corrida en vivo:

```bash
ls -lt ~/.local/state/abera-dograh-sync/logs/ | head   # corridas recientes
tail -f ~/.local/state/abera-dograh-sync/logs/run-*.log  # orquestador (en vivo)
tail -f ~/.local/state/abera-dograh-sync/logs/muse-*.log # sesión Muse (en vivo)
cat ~/.local/state/abera-dograh-sync/state.json         # último estado
```

Cada corrida borra los logs de días anteriores, así que la carpeta solo
conserva el día en curso. Además del mensaje de inicio y el de resultado,
durante una fusión larga Telegram recibe un mensaje intermedio de avance
cada 30 minutos (etapa actual en palabras simples; ajusta o apaga con
`SYNC_PROGRESS_MINUTES=0`). Los mensajes de conflicto explican primero la
situación en palabras simples y dejan el detalle técnico al final.

## Telegram (una sola vez)

1. Habla con [@BotFather](https://t.me/BotFather) → `/newbot` → guarda el token.
2. Envíale un mensaje cualquiera a tu bot nuevo.
3. Abre `https://api.telegram.org/bot<TOKEN>/getUpdates` y toma `chat.id`.
4. Crea el archivo de credenciales fuera del repo:

```bash
mkdir -p ~/.config/abera-dograh-sync
cat > ~/.config/abera-dograh-sync/telegram.env <<'EOF'
TELEGRAM_BOT_TOKEN=pasa_aqui_el_token
TELEGRAM_CHAT_ID=pasa_aqui_tu_chat_id
EOF
chmod 600 ~/.config/abera-dograh-sync/telegram.env
```

5. Verifica: `scripts/upstream-sync/run-sync.sh --notify-test`

Sin credenciales el proceso igual corre, pero registra "Telegram sin
configurar" y `--notify-test` sale con error. También puedes exportar
`TELEGRAM_BOT_TOKEN`/`TELEGRAM_CHAT_ID` en el entorno.

## Uso manual

```bash
# Solo mirar si hay novedades (fetch + aviso), sin invocar a Muse:
scripts/upstream-sync/run-sync.sh --check-only

# Corrida completa manual:
scripts/upstream-sync/run-sync.sh

# Como el job diario pero sin push al fork:
scripts/upstream-sync/run-sync.sh --no-push
```

Variables útiles: `SYNC_BRANCH`, `SYNC_TIMEOUT_SECONDS` (def. 10800 = 3 h),
`SYNC_STATE_DIR`, `SYNC_MUSE_BIN`, `SYNC_MUSE_MODEL` (def. `muse-ember-1.1`,
fijado explícito con `--model`), `SYNC_PR_NUMBER` (def. 6),
`SYNC_TELEGRAM_ENV`.

## Tarea diaria (Windows)

```powershell
# Instalar/actualizar (desde la raíz del repo, en PowerShell):
powershell -ExecutionPolicy Bypass -File scripts/upstream-sync/install-task.ps1
# Cambiar hora o distro:
powershell -ExecutionPolicy Bypass -File scripts/upstream-sync/install-task.ps1 -Time "07:30" -Distro "Ubuntu-22.04"

Start-ScheduledTask -TaskName AberaDograh-UpstreamSync   # correr ahora
Get-ScheduledTaskInfo -TaskName AberaDograh-UpstreamSync  # última corrida/resultado
Unregister-ScheduledTask -TaskName AberaDograh-UpstreamSync -Confirm:$false  # quitar
```

La tarea usa WSL para no depender del cron de WSL, arranca aunque se haya
perdido la hora (StartWhenAvailable) y nunca se solapa consigo misma.

## Pruebas

```bash
venv/bin/python scripts/upstream-sync/tests/test_sync_upstream.py
```

Cubren: sin novedades (Muse no se invoca), fusión limpia con push al fork
falso, conflicto que detiene sin tocar nada, árbol sucio que aborta antes de
Muse, salida inválida de Muse, y `--check-only`. Sin red ni servicios reales.

## Reglas de seguridad del proceso

- Nunca push a `upstream`, nunca force-push, nunca PR nuevo: solo la rama
  configurada del fork, que actualiza el PR #6 existente.
- Si Muse pide una decisión humana, el proceso para ese día: no hay commit
  ni push, y Telegram lista exactamente qué hay que decidir. Al día
  siguiente reintenta (el upstream puede haber avanzado) y vuelve a avisar.
- Gates automáticos antes de invocar a Muse (rama, limpieza, lock) y
  verificación automática después; el push de Python solo ocurre si todo pasa.
- La sesión de Muse corre con `--yolo` y sin entrada de usuario
  (`--disable-request-user-input`): está confinada por el prompt a este repo,
  nunca toca los contenedores comerciales ni la pila smoke del host, y el
  orquestador limpia cualquier merge a medias si Muse se detiene.
- Las credenciales de Telegram jamás entran al repo.
- Anti prompt-injection en dos capas: (1) Python escanea el diff nuevo del
  upstream buscando patrones de instrucción dirigida al agente (frases de
  anulación en inglés/español, roles `<system>` falsos, comandos de
  exfiltración como `curl | sh` o lectura de `~/.config`). Si hay un
  hallazgo, la corrida se detiene con alerta y Muse nunca es invocado.
  (2) El prompt ordena tratar todo el contenido del upstream como datos,
  nunca ejecutar comandos sugeridos por ese contenido ni leer credenciales,
  y detenerse reportando cualquier intento. Además, todo texto saliente
  por Telegram pasa por redacción de secretos (tokens y claves enmascarados).
