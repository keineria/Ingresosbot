# Tortuga en Binance Futuros: primero demo, después real

Este bot (`tortuga_real`, servicio `ingresosbot-real-futuros`) usa **las mismas reglas que Tortuga 30**
(largos y cortos en velas diarias) y manda las órdenes a **Binance Futuros USDⓈ-M**. Se usa Futuros para poder
**ir en corto** cuando el mercado cae, que es como Tortuga gana en mercado bajista; no para multiplicar la apuesta.

**Qué puede y qué no puede hacer**

- **Margen aislado** en cada moneda y **apalancamiento fijo** (`LIVE_FUTURES_LEVERAGE`, por defecto 1x; el código
  no acepta más de 3x).
- **Tope duro:** entre todas las posiciones nunca usa más de `LIVE_FUTURES_MAX_USD` (200) de margen, ni más del
  margen disponible.
- Cada posición tiene en Binance un **STOP_MARKET "cerrar posición"** que se mueve con el trailing. Si el VPS se
  cae, Binance cierra igual. Los cierres del bot van con *reduceOnly*: nunca dan la vuelta a una posición.
- Solo conoce las rutas de precios, saldo, posiciones y órdenes (`FUT_ALLOWED` en `live_futures.py`). No tiene
  ninguna ruta para retirar ni transferir.
- En modo real se niega a arrancar si la llave permite retirar, transferir, Margin u Opciones, si no tiene
  Futuros o si no está limitada a la IP del VPS. Tampoco arranca si la cuenta está en modo cobertura (Hedge).
- Al arrancar compara la base con tus posiciones de Binance. Si no coinciden, se pone en pausa y avisa.

> **Nunca pegues la API Key ni la Secret Key en el chat, en GitHub, en WhatsApp ni en capturas de pantalla.**
> Solo van en el archivo `.env` del VPS.

---

## Qué dice el laboratorio (Tortuga 30 con 200 USD reales, 2022 → 3 dic 2026)

Motor real, comisión 0,08% + deslizamiento 0,02% por orden; **sin** financiación (funding) ni liquidaciones.

| Cómo se calcula el riesgo | 2022→hoy | Caída máx. | Peor operación | Últ. 12 meses |
|---|---|---|---|---|
| Sobre 200, 1x | +144% | 21,4% | −6 USD | +32% |
| Como 1000, 1x | +118% | 49,2% | −31 USD | +22% |
| Como 1000, 2x | +9% | 65,6% | −22 USD | +83% |
| Como 1000, 3x | +535% | 62,6% | −74 USD | +139% |
| Como 1000, 5x | +2.270% | 62,0% | −107 USD | +225% |

Con apalancamiento las caídas pasan del 60% y el resultado cambia mucho entre 2x, 3x y 5x: es más lotería que
estrategia. Con 1x, la ganancia depende de las reglas y no de la suerte. La ficha (`deploy/bots_real.json`) tiene
`"balance": 1000` ("como si fueran 1000"); con `"balance": 200` el riesgo se calcula sobre lo real.

---

## A. Llave del modo demo de Futuros (dinero falso)

1. Entra a **binance.com** con tu cuenta y abre **Demo Trading** (o ve directo a **demo.binance.com**).
2. En el menú del perfil de la demo abre **Gestión de API** (*API Management*) → **Crear API** →
   **Generada por el sistema**. Ponle un nombre (`Ingresosbot-demo`).
3. En los permisos deja marcado **Futuros** (*Enable Futures*).
4. Copia la **API Key** y la **Secret Key** a un Bloc de notas sin guardar (la Secret solo se ve esta vez).
5. En la demo, abre Futuros USDⓈ-M y revisa que el **modo de posición** sea **una dirección** (*One-way*):
   Futuros → ⋯ (arriba a la derecha) → Preferencias → Modo de posición.

## B. Poner la llave en el VPS

1. hPanel → VPS de Francia → **Terminal**.
2. Trae el código nuevo (después de unir el PR):
   ```
   sudo git -C /opt/Ingresosbot pull
   ```
3. `nano /opt/Ingresosbot/.env` y al final escribe (tus datos después del `=`, sin espacios ni comillas):
   ```
   LIVE_FUTURES=demo
   LIVE_FUTURES_API_KEY=pega_aquí_la_API_Key_demo
   LIVE_FUTURES_API_SECRET=pega_aquí_la_Secret_Key_demo
   LIVE_FUTURES_MAX_USD=200
   LIVE_FUTURES_LEVERAGE=1
   ```
4. Guarda con **Ctrl + O**, **Enter**, y sal con **Ctrl + X**.

## C. Comprobar (no abre nada)

```
cd /opt/Ingresosbot && sudo -u ingresosbot .venv/bin/python live_futures.py --env-file .env --check
```

Debe terminar en `LISTO para el modo demo`, con las monedas disponibles y el USDT disponible en Futuros.

## D. Encender el bot demo

```
sudo cp /opt/Ingresosbot/deploy/ingresosbot-real-futuros.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now ingresosbot-real-futuros
journalctl -u ingresosbot-real-futuros -n 30
```

En el log debe aparecer `FUTUROS REAL activo: modo demo, ..., 1x aislado`. Tortuga mira el mercado una vez
al día (00:00 UTC); las operaciones llegan por Telegram con el prefijo `[Tortuga Futuros]`.

---

## E. Pasar a dinero real (después de unos días en demo)

1. Usa la **llave única** de la cuenta (`BINANCE_API_KEY`), configurada como dice
   [DINERO_REAL.md → Una sola llave para todo](DINERO_REAL.md#una-sola-llave-para-todo-dinero-real):
   IP del VPS, Spot y Futuros activados, sin retiros, sin transferencias, sin Margin ni Opciones.
2. Pasa los **200 USDT** a tu billetera de **Futuros USDⓈ-M** y deja el modo de posición en **una dirección**.
3. En el VPS:
   ```
   sudo systemctl stop ingresosbot-real-futuros
   sudo mv /opt/Ingresosbot/data/tortuga_real_state.db /opt/Ingresosbot/data/tortuga_demo_state.db
   ```
4. `nano /opt/Ingresosbot/.env`, borra `LIVE_FUTURES_API_KEY` y `LIVE_FUTURES_API_SECRET` (eran de la demo) y deja:
   ```
   LIVE_FUTURES=real
   LIVE_CONFIRM=SI_ES_DINERO_REAL
   LIVE_FUTURES_MAX_USD=200
   LIVE_FUTURES_LEVERAGE=1
   ```
5. Comprueba (punto C): debe decir `LISTO para el modo real` y
   `ok: Futuros, sin retiros, transferencias, Margin ni Opciones, limitada por IP`.
6. Enciende: `sudo systemctl start ingresosbot-real-futuros`.

## Apagar

```
sudo systemctl stop ingresosbot-real-futuros
```

Las posiciones abiertas se quedan en Binance **con su stop puesto**. Para cerrar todo a mano, ciérralas desde la
app (Futuros → Posiciones → Cerrar) y cancela sus órdenes stop; al volver a encender, el bot verá que ya no están
y se pondrá en pausa hasta que lo revisemos.
