# Trend Rider con dinero: primero en prueba, después real

Este bot (`trend_real`, servicio `ingresosbot-real`) usa **las mismas reglas que Trend Rider**, pero manda las
órdenes a Binance Spot. Primero corre en el **modo de prueba de Binance (testnet)**, con dinero falso. Solo
cuando ahí haya funcionado bien unos días se cambia a dinero real.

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

## E. Pasar a dinero real (solo después de probar)

1. En **binance.com** → icono del perfil → **Gestión de API** → **Crear API** → **Generada por el sistema** →
   nombre `Ingresosbot-real` → códigos de seguridad.
2. Copia API Key y Secret Key al Bloc de notas.
3. **Editar restricciones**:
   - **Restringir el acceso solo a IPs de confianza** → escribe la IP del VPS de Francia → **Confirmar**.
   - ✅ **Enable Spot & Margin Trading** (aparece después de poner la IP).
   - ⬜ **Enable Withdrawals**: SIN marcar.
   - ⬜ Futuros, Margin, Opciones, transferencias universales: SIN marcar.
   - **Guardar** y confirmar con tus códigos.
4. Pasa los **200 USDT** a tu billetera **Spot** de Binance.
5. En el VPS, apaga el bot de prueba y guarda aparte su base (las operaciones de prueba no deben mezclarse
   con las reales):
   ```
   sudo systemctl stop ingresosbot-real
   sudo mv /opt/Ingresosbot/data/trend_real_state.db /opt/Ingresosbot/data/trend_testnet_state.db
   ```
6. `nano /opt/Ingresosbot/.env` y cambia esas líneas por:
   ```
   LIVE_TRADING=real
   LIVE_CONFIRM=SI_ES_DINERO_REAL
   LIVE_API_KEY=pega_aquí_la_API_Key_real
   LIVE_API_SECRET=pega_aquí_la_Secret_Key_real
   LIVE_MAX_USD=200
   ```
7. Comprueba (punto C): debe decir `LISTO para el modo real` y
   `ok: operar Spot, sin retiros ni transferencias, limitada por IP`.
8. Enciende: `sudo systemctl start ingresosbot-real`.

## Apagar

```
sudo systemctl stop ingresosbot-real
```

Las posiciones abiertas se quedan en Binance **con su stop de respaldo puesto**. Para vender todo, véndelo
desde la app de Binance (cancela primero la orden stop de esa moneda); al volver a encender, el bot verá que
la moneda ya no está y se pondrá en pausa hasta que lo revisemos.
