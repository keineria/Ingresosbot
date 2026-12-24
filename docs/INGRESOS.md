# Ingreso mes a mes de los bots (evaluación dic-2026)

Herramienta: `portfolio_lab.py` (corre cada bot de `deploy/bots.json` con su regla real y los junta en una sola cuenta).
Velas spot de Binance hasta el 22-dic-2026, 500 USD, comisión 0,08% + deslizamiento 0,02% por orden.

```bash
python portfolio_lab.py --csv-dir data/lab4/velas --bots oficial,trend,tortuga --out-md data/ingresos.md
python portfolio_lab.py --csv-dir data/lab4/velas --bots trend,tortuga --earn-apy 3 --contrib 50 --since 2026-01-01
```

## Resultados (2022-01 → 2026-12)

| Cuenta | % al año | Caída máx. | Meses que ganan | Mes mediano | Peor mes |
|---|---|---|---|---|---|
| Nathalia (oficial) | +21,6 | 20,7% | 20/60 | 0,0% | −10,1% |
| Trend Rider | +23,4 | 19,6% | 27/60 | −0,1% | −6,8% |
| Tortuga 30 (con cortos) | +22,0 | 18,9% | 29/60 | −0,1% | −5,7% |
| Trend + Tortuga, mitad y mitad | +23,2 | 12,7% | 30/60 | +0,2% | −5,6% |
| … + dinero quieto en Earn 3% | +25,8 | 11,6% | 34/60 | +0,4% | −5,4% |

2026 (año bajista): Nathalia −2,2%, Trend +6,5%, Tortuga +45,9% (casi todo por cortos), los tres juntos +15,6% con caída 7,4%.

- **El mes típico es ~0%.** Ninguna regla da ingreso parejo: la ganancia llega en pocos meses buenos.
- **Juntar Trend y Tortuga** baja la caída máxima de ~19-20% a 12,7% sin perder retorno. Nathalia se parece demasiado a
  Trend (correlación mensual 0,75-0,86) y no reparte el riesgo.
- **El capital pasa 60-90% del tiempo en dólares**: ponerlo en Simple Earn Flexible suma ~2-3 puntos al año.
- Descartado: subir el riesgo a 2% o 2,5% por operación (no mejora de forma estable y la caída sube a 22-34%);
  Tortuga con 12 o 37 monedas (mejor solo en oct-dic 2026; 2022-26 +31% a +77% contra +168%, caídas 28-37%);
  funding / cash-and-carry (BTC 2026: 3,1% al año sobre lo cubierto, menos que Earn).
- Ojo: las reglas se eligieron mirando 2022-oct 2026. Solo nov-dic 2026 es realmente fuera de muestra: Tortuga en papel
  +16,0% contra +15,8% del backtest de esas fechas, y Trend 0 operaciones en ambos.
