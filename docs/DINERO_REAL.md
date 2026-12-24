# Trend Rider con dinero: primero en prueba, después real

Este bot (`trend_real`, servicio `ingresosbot-real`) usa **las mismas reglas que Trend Rider**, pero manda las
órdenes a Binance Spot. Primero corre en el **modo de prueba de Binance (testnet)**, con dinero falso. Solo
cuando ahí haya funcionado bien unos días se cambia a dinero real.

> ¿Buscas el bot de **Futuros** (Tortuga, con cortos)? Está en [FUTUROS_REAL.md](FUTUROS_REAL.md).

**Qué puede y qué no puede hacer**

- Solo compra y vende en **Spot**. Sin cortos, sin apalancamiento, sin Futuros ni Margin.
- El código solo conoce las rutas de precios, saldo y órdenes (`ALLOWED_CALLS` en `live_executor.py`).
  No tiene ninguna ruta para retirar ni transferir dinero.
- En modo real, antes de arrancar revisa la llave y **se niega a trabajar** si la llave permite retirar,
  transferir, Margin o Futuros, o si no está limitada a la IP del VPS.
- **Tope duro:** nunca tiene comprometidos más de `LIVE_MAX_USD` (200) ni más del USDT libre de la cuenta.
- Al comprar deja en Binance un **stop de respaldo**: si el VPS se cae, Binance vende igual en el stop.
- Al arrancar compara la base con tu saldo real. Si falta una moneda (por ejemplo, la vendiste a mano desde
  la app), se pone en pausa y te avisa por Telegram.

> **Nunca pegues la API Key ni la Secret Key en el chat, en GitHub, en WhatsApp ni en capturas de pantalla.**
> Solo van en el archivo `.env` del VPS. Si alguna vez se filtra, bórrala en Binance y crea otra.

---

## "Como si fueran 1000": qué dice el laboratorio

La ficha (`deploy/bots_real.json`) tiene `"balance": 1000`: el bot calcula el riesgo como si la cuenta tuviera
1000 USD (1,5% = 15 USD por operación), pero la compra real nunca pasa de los 200. Las ganancias y pérdidas
que apunta son las reales, así que **balance de la base − 800 = lo que vale tu cuenta real**.

Trend Rider con 200 USD reales, enero 2022 → 3 dic 2026 (backtest con el motor real, comisión 0,08% +
deslizamiento 0,02% por orden; **sin** costos de financiación ni liquidaciones de Futuros):

| Cómo se calcula el riesgo | 2022→hoy | Caída máx. | Peor operación | 2022 (bajista) | Últ. 12 meses |
|---|---|---|---|---|---|
| Sobre 200, sin apalancar | +185% | 19,6% | −9 USD | −7 USD | +7% |
| Como 1000, sin apalancar | +28% | 44,0% | −17 USD | −81 USD | +30% |
| Como 1000, 2x (Futuros) | +126% | 53,4% | −31 USD | −101 USD | +51% |
| Como 1000, 3x (Futuros) | +417% | 60,8% | −75 USD | −53 USD | +33% |
| Como 1000, 5x (Futuros) | +1.733% | 67,9% | −309 USD | −39 USD | +30% |

Cómo leerlo:

- **Sobre 200 gana más y cae la mitad** que "como 1000" sin apalancar. Con 1000 virtuales cada compra quiere
  300 USD, pero solo hay 200: el bot se queda con una sola moneda a la vez y se pierde las demás rupturas.
- Con apalancamiento las cifras grandes vienen con caídas de 54% a 68%. A 5x, una sola operación perdió
  309 USD, **más que los 200 de la cuenta**: en la vida real Binance la habría liquidado antes y la cuenta
  se habría terminado ahí. Además los Futuros cobran financiación cada 8 horas, que este backtest no cuenta.
- Para cambiar a "sobre 200" basta con poner `"balance": 200` en `deploy/bots_real.json` **antes** de la
  primera compra (después hay que empezar una base nueva).

---

## A. Llave del modo de prueba (testnet) — dinero falso

1. Entra a **testnet.binance.vision** desde el navegador del PC.
2. Pulsa **Log In with GitHub** y entra con tu cuenta de GitHub.
3. Pulsa **Generate HMAC_SHA256 Key**, ponle un nombre (`Ingresosbot-prueba`) y confirma.
4. Copia la **API Key** y la **Secret Key** a un Bloc de notas sin guardar. La Secret Key **solo se muestra
   esta vez**; si la pierdes, borras la llave y creas otra.

La cuenta de prueba ya trae saldo falso (USDT, BTC, ETH…). El bot igual respeta el tope de 200 USD.

## B. Poner la llave en el VPS

1. Entra a **hPanel de Hostinger** → **VPS** → el de Francia → botón **Terminal**.
2. Trae el código nuevo (una vez, después de que el PR esté unido en GitHub):
   ```
   sudo git -C /opt/Ingresosbot pull && sudo bash /opt/Ingresosbot/deploy/install_almalinux.sh
   ```
3. Abre la configuración:
   ```
   nano /opt/Ingresosbot/.env
   ```
4. Baja con la flecha ↓ hasta el final y escribe estas líneas con tus datos después del `=` (sin espacios ni
   comillas):
   ```
   LIVE_TRADING=testnet
   LIVE_API_KEY=pega_aquí_la_API_Key_de_prueba
   LIVE_API_SECRET=pega_aquí_la_Secret_Key_de_prueba
   LIVE_MAX_USD=200
   ```
5. Guarda con **Ctrl + O**, **Enter**, y sal con **Ctrl + X**.

## C. Comprobar (no compra nada)

```
cd /opt/Ingresosbot && sudo -u ingresosbot .venv/bin/python live_executor.py --env-file .env --check
```

Debe terminar en `LISTO para el modo testnet`, con la lista de monedas disponibles y el USDT libre.
Si dice `NO LISTO`, el mensaje explica qué falta.

## D. Encender el bot de prueba

```
sudo cp /opt/Ingresosbot/deploy/ingresosbot-real.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now ingresosbot-real
journalctl -u ingresosbot-real -n 30
```

En el log debe aparecer `EJECUCIÓN REAL activa: modo testnet`. Con el mercado bajista puede pasar días o
semanas sin comprar: es lo esperado. Las compras y ventas llegan por Telegram con el prefijo
`[Trend Rider real]`.

---

## Una sola llave para todo (dinero real)

El panel ("Mi Binance"), Trend Rider real y Tortuga Futuros pueden usar **la misma llave**, la de
`BINANCE_API_KEY` / `BINANCE_API_SECRET` en el `.env`. Esa llave debe quedar así en **Gestión de API → Editar
restricciones**:

- **Restringir el acceso solo a IPs de confianza** → la IP del VPS de Francia. **Obligatorio**: sin esto el panel
  y los bots se niegan a usarla.
- ✅ **Enable Reading**, ✅ **Enable Spot & Margin Trading**, ✅ **Enable Futures**.
- ⬜ **Enable Withdrawals**, ⬜ transferencias internas y universales: SIN marcar (con ellas nadie la usa).
- ⬜ **Margin** (préstamos), ⬜ **Opciones**, ⬜ Portfolio Margin: SIN marcar (ningún bot los usa; los bots se
  niegan a arrancar si están activos).

El panel sigue haciendo **solo lecturas** con esa llave; la que puede operar es la parte de los bots. En modo
real, si `LIVE_API_KEY` y `LIVE_FUTURES_API_KEY` están vacías, los bots usan esta llave única.

Los **modos de prueba sí necesitan su propia llave**: Binance no acepta la llave real en testnet ni en la demo
(`LIVE_API_KEY` para Spot testnet, `LIVE_FUTURES_API_KEY` para la demo de Futuros).

---

## E. Pasar a dinero real (solo después de probar)

1. Revisa que la llave única esté como dice la sección de arriba.
2. Pasa los **200 USDT** a tu billetera **Spot** de Binance.
3. En el VPS, apaga el bot de prueba y guarda aparte su base (las operaciones de prueba no deben mezclarse
   con las reales):
   ```
   sudo systemctl stop ingresosbot-real
   sudo mv /opt/Ingresosbot/data/trend_real_state.db /opt/Ingresosbot/data/trend_testnet_state.db
   ```
4. `nano /opt/Ingresosbot/.env` y cambia las líneas de Spot por estas (las de la llave de prueba se borran):
   ```
   LIVE_TRADING=real
   LIVE_CONFIRM=SI_ES_DINERO_REAL
   LIVE_MAX_USD=200
   ```
5. Comprueba (punto C): debe decir `LISTO para el modo real` y
   `ok: operar Spot, sin retiros ni transferencias, limitada por IP`.
6. Enciende: `sudo systemctl start ingresosbot-real`.

## F. Caja que rinde (opcional, solo dinero real)

Trend Rider pasa la mayor parte del tiempo en dólares (en 2022-2026, un 75% del capital estuvo quieto en
promedio). Con la caja encendida, ese USDT espera en **Simple Earn Flexible** de la misma cuenta y cobra su
interés; antes de cada compra el bot rescata lo que falte (el rescate flexible llega a Spot al instante).

- Nunca saca dinero de Binance: solo lo mueve entre Spot y Earn. La llave sigue sin retiros ni transferencias
  (Binance pide para Earn el mismo permiso "Enable Spot & Margin Trading" que ya usa el bot).
- Siempre deja `LIVE_EARN_KEEP_USD` en Spot y guarda el sobrante como mucho cada `LIVE_EARN_EVERY_MIN` minutos.
- Si Earn falla, avisa por Telegram y compra con lo que haya en Spot, como sin caja.
- La testnet no tiene Earn: en modo prueba la caja se ignora.

Para encenderla, añade al `.env` y reinicia `ingresosbot-real`:
```
LIVE_EARN=on
LIVE_EARN_KEEP_USD=5
LIVE_EARN_EVERY_MIN=60
```
Comprueba con el punto C: la salida trae `"earn"` con el USDT que ya está en Earn y el APR del momento.

## Apagar

```
sudo systemctl stop ingresosbot-real
```

Las posiciones abiertas se quedan en Binance **con su stop de respaldo puesto**. Para vender todo, véndelo
desde la app de Binance (cancela primero la orden stop de esa moneda); al volver a encender, el bot verá que
la moneda ya no está y se pondrá en pausa hasta que lo revisemos.
