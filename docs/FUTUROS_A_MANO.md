# Futuros a mano

Pestaña **Futuros a mano** del panel (bot.commonbird.com): abres y cierras tú mismo operaciones de Binance Futuros
USDⓈ-M, largas o cortas, sin pasar por los bots.

![Panel](img/futuros_a_mano_pc.png)

## Cómo se usa

1. Elige la **moneda**, **Largo** (ganas si sube) o **Corto** (ganas si baja), el **monto** (el margen que pones) y
   el **apalancamiento** (1x o 2x).
2. Pon el **stop** (obligatorio). Los botones 1% · 2% · 3% · 5% lo calculan desde el precio actual.
3. Si quieres, pon la **toma de ganancia** (1,5 · 2 · 3 veces lo que arriesgas, o Sin TP).
4. El panel muestra en rojo **cuánto pierdes si toca el stop**, comisiones incluidas, y todo lo que no cumple las
   reglas. El botón **Abrir operación…** solo se activa si todo está bien.
5. Una ventana te repite la pérdida antes de mandar la orden. Al aceptar, el stop (y el TP) quedan **puestos en
   Binance**: si el VPS se apaga, Binance cierra igual.
6. En **Abiertas** ves el resultado al precio de ahora y el botón **Cerrar** (vende a mercado).
7. Cuando Binance cierra por stop o TP, el panel lo apunta en **Historial**, cancela la otra orden y avisa por
   Telegram (lo revisa cada 20 s).

## Reglas que el panel no deja saltar

| Regla | Valor por defecto | Dónde se cambia |
|---|---|---|
| Pérdida máxima por operación (si toca el stop, con comisiones) | 10 USD | `MANUAL_FUTURES_MAX_LOSS_USD` |
| Margen total de todas tus operaciones manuales | 100 USD | `MANUAL_FUTURES_MAX_USD` |
| Apalancamiento | hasta 2x (el código nunca pasa de 3x) | `MANUAL_FUTURES_MAX_LEVERAGE` |
| Stop | obligatorio, a más de 0,2% y bastante antes de la liquidación | — |
| Margen | siempre AISLADO (si sale mal, solo pierdes el margen de esa operación) | — |

## Separada de los bots

- Guarda sus operaciones en su propia base `data/manual_futures.db` y **solo cierra lo que ella abrió**.
- No abre en una moneda que **Tortuga Futuros** tiene abierta, ni en una moneda donde Binance ya tiene una posición
  que no es suya (por ejemplo, una que abriste desde la app). Binance junta todo lo de una moneda en una sola
  posición, así que mezclarlas haría que cerrar una cerrara la otra.
- Si tienes una operación manual en una moneda, el bot tampoco abre ahí (ya lo hacía: ve una posición que no es suya).
- El bot vuelve a fijar su apalancamiento antes de cada apertura, por si la mesa lo cambió en esa moneda.

## Instalar en el VPS (modo demo)

Necesitas la llave **demo** de Futuros que ya pusiste en el `.env` para Tortuga
(`LIVE_FUTURES_API_KEY` y `LIVE_FUTURES_API_SECRET`, ver [FUTUROS_REAL.md](FUTUROS_REAL.md)). La mesa usa esa misma.

1. **hPanel → VPS de Francia → Terminal.**
2. Trae el código (después de unir el PR):
   ```
   sudo git -C /opt/Ingresosbot pull
   ```
3. Abre el `.env`:
   ```
   sudo nano /opt/Ingresosbot/.env
   ```
   y al final pega:
   ```
   MANUAL_FUTURES=demo
   MANUAL_FUTURES_MAX_USD=100
   MANUAL_FUTURES_MAX_LOSS_USD=10
   MANUAL_FUTURES_MAX_LEVERAGE=2
   ```
   Guarda con **Ctrl + O**, **Enter**, y sal con **Ctrl + X**.
4. Comprueba (no abre nada):
   ```
   cd /opt/Ingresosbot && sudo -u ingresosbot .venv/bin/python manual_futures.py --env-file .env
   ```
   Debe terminar en `LISTA en modo demo`.
5. Reinicia el panel y el bot de Futuros (el bot trae un cambio pequeño):
   ```
   sudo systemctl restart ingresosbot-web ingresosbot-real-futuros
   ```
6. Abre bot.commonbird.com → pestaña **Futuros a mano**. Debe decir **Demo · dinero de práctica**.

## Pasar a dinero real (más adelante)

Solo cuando Tortuga Futuros ya esté en real con la llave única (FUTUROS_REAL.md, punto E). En el `.env` cambia
`MANUAL_FUTURES=demo` por `MANUAL_FUTURES=real` (y debe estar `LIVE_CONFIRM=SI_ES_DINERO_REAL`), guarda y
`sudo systemctl restart ingresosbot-web`. La etiqueta pasa a **DINERO REAL** en rojo. Las operaciones de demo
y las reales se guardan aparte.

## Apagar

`MANUAL_FUTURES=off` en el `.env` y `sudo systemctl restart ingresosbot-web`. Las posiciones abiertas siguen en
Binance con su stop; ciérralas antes desde el panel o desde la app.
