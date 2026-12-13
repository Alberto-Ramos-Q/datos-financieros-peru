"""Lector de las tasas pasivas por tipo de depósito y entidad (SBS), en moneda nacional.

Lee `data/raw/tasas-pasivas/<subsistema>/X_TIPasivaDepositoEmpresaMN-AAAAMM.xlsx` (X = B, F, C, R; los baja
`descargar_tasas.py --clase pasiva`) y escribe una tabla larga en `data/processed/tasas_pasivas.parquet`:
una fila por entidad × depósito × mes (incluidas las celdas «-»).

Cada hoja «Reporte» trae dos cuadros, con las entidades en filas y la última fila «Promedio»:
1. Por tipo de depósito: ahorro, plazo por tramo (hasta 30, 31-90, 91-180, 181-360, más de 360 días),
   plazo total y CTS.
2. Depósitos a plazo de personas naturales y de personas jurídicas, por los mismos 5 tramos.

El lector no usa posiciones fijas de fila: busca cada celda «Tasa Anual (%)» y comprueba los rótulos de
cada columna contra lo esperado; si la SBS cambia el cuadro, el archivo falla (no se lee a ciegas).

Uso:
    python leer_tasas_pasivas.py
    python leer_tasas_pasivas.py --subsistema cajas-municipales --desde 202401
"""
from __future__ import annotations

import argparse
import calendar
import csv
import datetime as dt
import re
import sys
from pathlib import Path

import pandas as pd

from leer_tasas import MESES, celda, clave, resolver

PROJECT_DIR = Path(__file__).resolve().parents[1]
RAW_DIR = PROJECT_DIR / "data" / "raw" / "tasas-pasivas"
CONFIG = PROJECT_DIR / "config" / "tasas_pasivas.csv"
OUT_FILE = PROJECT_DIR / "data" / "processed" / "tasas_pasivas.parquet"
CONTROL_DIR = PROJECT_DIR / "data" / "processed" / "_control_tasas_pasivas"
FORMULARIOS = {"diario": "diario_30d", "mensual": "mensual"}

TRAMOS = ["hasta_30d", "31_90d", "91_180d", "181_360d", "mas_360d"]
TRAMOS_ROTULO = ["hasta 30 das", "31-90 das", "91-180 das", "181-360 das", "ms de 360 das"]  # clave()
# (deposito, tipo_deposito, cliente, tramo) en el orden de las columnas de cada cuadro
CUADRO1 = ([("ahorro", "ahorro", "todos", "total")]
           + [(f"plazo_{t}", "plazo", "todos", t) for t in TRAMOS]
           + [("plazo_total", "plazo", "todos", "total"), ("cts", "cts", "todos", "total")])
CUADRO2 = ([(f"plazo_pn_{t}", "plazo", "personas_naturales", t) for t in TRAMOS]
           + [(f"plazo_pj_{t}", "plazo", "personas_juridicas", t) for t in TRAMOS])
COLUMNAS = ["periodo", "fecha_corte", "subsistema", "formulario", "entidad_original", "id_entidad",
            "es_promedio", "cuadro", "deposito", "tipo_deposito", "cliente", "tramo", "tasa", "sin_dato",
            "moneda"]
TASA_MAXIMA = 25.0  # % anual: por encima se señala en la validación


def leer_titulo(textos: list[str]) -> tuple[str, dt.date, str]:
    titulo = next((t for t in textos if "tasas pasivas" in clave(t)), None)
    if titulo is None:
        raise ValueError("no se encontró el título «Tasas Pasivas Anuales …»")
    k = clave(titulo)
    moneda = "MN" if "moneda nacional" in k else "ME" if "moneda extranjera" in k else None
    if moneda is None:
        raise ValueError(f"moneda no reconocida: {titulo!r}")
    if re.search(r"ltimos 30 d", k):
        formulario = "diario_30d"
    elif "durante el mes" in k:
        formulario = "mensual"
    else:
        raise ValueError(f"formulario no reconocido: {titulo!r}")
    if m := re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})\s*$", k):
        fecha = dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    elif m := re.search(r"\ba (\w+) del? (\d{4})\s*$", k):
        mes = m.group(1).replace("septiembre", "setiembre")
        if mes not in MESES:
            raise ValueError(f"mes desconocido: {titulo!r}")
        y, mm = int(m.group(2)), MESES.index(mes) + 1
        fecha = dt.date(y, mm, calendar.monthrange(y, mm)[1])
    else:
        raise ValueError(f"fecha no encontrada: {titulo!r}")
    return formulario, fecha, moneda


def comprobar_cabecera(df: pd.DataFrame, fila: int, col: int, cuadro: int) -> None:
    """Exige los rótulos esperados en las dos filas de cabecera del cuadro."""
    arriba = [clave(df.iat[fila, j]) for j in range(col + 1, df.shape[1])]
    abajo = [clave(df.iat[fila + 1, j]) for j in range(col + 1, df.shape[1])]
    if cuadro == 1:
        ok = (arriba[0] == "depsitos de ahorro" and arriba[1] == "depsitos a plazo"
              and arriba[6] == "depsitos a plazo" and arriba[7] == "depsitos cts"
              and abajo[1:6] == TRAMOS_ROTULO)
    else:
        ok = ("personas naturales" in arriba[0] and "personas jurdicas" in arriba[5]
              and abajo[0:5] == TRAMOS_ROTULO and abajo[5:10] == TRAMOS_ROTULO)
    if not ok:
        raise ValueError(f"cabecera del cuadro {cuadro} distinta de la esperada: {arriba[:11]} / {abajo[:11]}")


def leer_archivo(ruta: Path, subsistema: str, periodo: int) -> list[dict]:
    df = pd.read_excel(ruta, header=None, dtype=object)
    cabeceras = [(i, j) for i in range(df.shape[0]) for j in range(df.shape[1])
                 if clave(df.iat[i, j]).startswith("tasa anual")]
    if len(cabeceras) != 2:
        raise ValueError(f"se esperaban 2 cuadros y hay {len(cabeceras)}")
    textos = [df.iat[i, j] for i in range(cabeceras[0][0]) for j in range(df.shape[1])
              if isinstance(df.iat[i, j], str)]
    formulario, fecha, moneda = leer_titulo(textos)
    if fecha.year * 100 + fecha.month != periodo:
        raise ValueError(f"el título es de {fecha} y el archivo de {periodo}")
    filas: list[dict] = []
    for n, ((fi, cj), columnas) in enumerate(zip(cabeceras, [CUADRO1, CUADRO2]), start=1):
        comprobar_cabecera(df, fi, cj, n)
        i, promedio_visto = fi + 2, False
        while i < df.shape[0] and not promedio_visto:
            nombre = df.iat[i, cj]
            if not isinstance(nombre, str) or not nombre.strip():
                i += 1
                continue
            nombre = nombre.strip()
            reparado, id_ent, es_prom = resolver(nombre, subsistema)
            promedio_visto = es_prom
            for k, (dep, tipo, cliente, tramo) in enumerate(columnas):
                tasa, sin_dato = celda(df.iat[i, cj + 1 + k])
                filas.append({"periodo": periodo, "fecha_corte": fecha, "subsistema": subsistema,
                              "formulario": formulario, "entidad_original": reparado, "id_entidad": id_ent,
                              "es_promedio": es_prom, "cuadro": n, "deposito": dep, "tipo_deposito": tipo,
                              "cliente": cliente, "tramo": tramo, "tasa": tasa, "sin_dato": sin_dato,
                              "moneda": moneda})
            i += 1
        if not promedio_visto:
            raise ValueError(f"el cuadro {n} no termina en «Promedio»")
    return filas


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--subsistema", action="append")
    p.add_argument("--desde", type=int, default=0)
    p.add_argument("--hasta", type=int, default=999999)
    args = p.parse_args()
    with open(CONFIG, encoding="utf-8") as fh:
        config = {r["subsistema"]: r for r in csv.DictReader(fh) if r["activo"].strip() == "1"}
    filas, errores = [], []
    for sub, cfg in config.items():
        if args.subsistema and sub not in args.subsistema:
            continue
        for ruta in sorted((RAW_DIR / sub).glob("*_TIPasivaDepositoEmpresaMN-*.xlsx")):
            periodo = int(ruta.stem[-6:])
            if not args.desde <= periodo <= args.hasta:
                continue
            try:
                f = leer_archivo(ruta, sub, periodo)
                if f and f[0]["formulario"] != FORMULARIOS[cfg["formulario"]]:
                    raise ValueError(f"formulario {f[0]['formulario']} y el config dice {cfg['formulario']}")
                filas += f
            except Exception as exc:  # noqa: BLE001
                errores.append((sub, ruta.name, str(exc)))
    df = pd.DataFrame(filas, columns=COLUMNAS)
    CONTROL_DIR.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(errores, columns=["subsistema", "archivo", "error"]).to_csv(
        CONTROL_DIR / "errores.csv", index=False, encoding="utf-8")
    sin_id = (df[~df.es_promedio & df.id_entidad.isna()]
              .groupby(["subsistema", "entidad_original"]).periodo.agg(["min", "max", "count"]).reset_index())
    sin_id.to_csv(CONTROL_DIR / "entidades_sin_resolver.csv", index=False, encoding="utf-8")
    altas = df[df.tasa > TASA_MAXIMA]
    altas.to_csv(CONTROL_DIR / "tasas_altas.csv", index=False, encoding="utf-8")
    dup = df.duplicated(["periodo", "subsistema", "entidad_original", "deposito"]).sum()
    if not args.subsistema and args.desde == 0 and args.hasta == 999999:
        OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(OUT_FILE, index=False)
        print(f"Escrito {OUT_FILE.relative_to(PROJECT_DIR)}")
    archivos = df.groupby("subsistema").periodo.agg(["nunique", "min", "max"])
    print(archivos.to_string())
    print(f"filas={len(df):,}  errores={len(errores)}  sin_resolver={len(sin_id)}  "
          f"tasas>{TASA_MAXIMA:g}%={len(altas)}  duplicados={dup}")
    for e in errores[:10]:
        print("ERROR", *e)
    if len(sin_id):
        print(sin_id.to_string())
    return 1 if errores or len(sin_id) or dup else 0


if __name__ == "__main__":
    sys.exit(main())
