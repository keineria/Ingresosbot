# Laboratorio de rebotes a la EMA (15m / 1h)

Idea de Keiner (2026-12-04): aprovechar rebotes cortos con EMAs, RSI y bandas.

Lo que ya se descartó y NO se repite: rebotes dentro de lateral (`range_lab.py`, 312 variantes, 0 positivas) y
compra de caídas con comisión de Spot (`intraday_lab.py`, 0/80). Este laboratorio cambia solo dos cosas:

1. **Costo:** entrada y toma de ganancia con orden límite en Futuros 1x (≈0,02% por lado); stop y salida por tiempo
   con orden de mercado (0,05% + deslizamiento) y funding. Se compara con costos de estrés y con Spot.
2. **Dirección:** se opera a favor de la tendencia de 4 h en los dos sentidos (compra del retroceso y venta en corto
   del rebote). Los cortos son solo papel.

Pasa solo si gana en entrenamiento, validación y completo, en ≥ 15 de 20 grupos de monedas, con caída < 20%,
≥ 40 operaciones y también con costos de estrés. Si nada pasa, la idea se archiva.

## Cómo correrlo en el VPS (Francia)

```bash
cd /opt/Ingresosbot
sudo -u ingresosbot mkdir -p data/rebotes
sudo -u ingresosbot git show origin/claude/project-thread-kxznie:pullback_lab.py > /tmp/pullback_lab.py
sudo cp /tmp/pullback_lab.py data/rebotes/ && sudo chown ingresosbot: data/rebotes/pullback_lab.py
# poner al día las velas de 15 min (incremental)
sudo -u ingresosbot env PYTHONPATH=/opt/Ingresosbot .venv/bin/python hunter_lab.py download --csv-dir data/cazador/velas
# correr (un solo núcleo: workers 1 y nice)
sudo -u ingresosbot env PYTHONPATH=/opt/Ingresosbot nice .venv/bin/python data/rebotes/pullback_lab.py run \
  --csv-dir data/cazador/velas --out-dir data/rebotes/informes --workers 1
cat data/rebotes/informes/informe_rebotes.md
```

Solo compras en Spot: añadir `--costos spot --lados largo --out-dir data/rebotes/informes_spot`.
