"""Lee los cuadros descargados del boletín y arma una tabla larga por tema (entidad × mes × variable).

Para cada tema de `config/series.csv` usa su lector `src/lector/<tema>.py`, resuelve cada
nombre de entidad con el maestro (`entidades.py`) y escribe:

    data/processed/boletin/<tema>.parquet      columnas: ver `lector/comun.py`
    data/processed/boletin/_control/<tema>_archivos.csv   filas leídas o error por archivo
    data/processed/boletin/_control/<tema>_sin_resolver.csv  nombres que el maestro no reconoce
    data/processed/boletin/_control/<tema>_validacion.csv    suma de entidades ≠ total publicado
                                                             (o la regla propia del lector si
                                                             define `validar_totales(df)`)

Los temas de las entidades estatales (subsistema `entidades-estatales`, temas `estatales-*`, 2026-11-03)
van a `data/processed/boletin_estatales/` con su propio `_control/`: así `consolidar.py`, que lee todo
`data/processed/boletin/`, no los suma a los 5 subsistemas. Un tema no puede mezclar ambos.

Uso:
    python leer_boletin.py                              # todos los temas con lector
    python leer_boletin.py --tema indicadores-financieros
    python leer_boletin.py --tema ratio-capital-global --subsistema cajas-rurales --desde 202401
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib
import sys
import time
from functools import lru_cache
from pathlib import Path

import pandas as pd

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR / "src"))
from lector import comun  # noqa: E402

RAW_DIR = PROJECT_DIR / "data" / "raw" / "boletin"
OUT_DIR = PROJECT_DIR / "data" / "processed" / "boletin"
# Entidades estatales (p=12; BN, COFIDE, Agrobanco, Fondo MiVivienda; 2026-11-03): sus temas van a otra
# carpeta para que `consolidar.py` (que lee todo `OUT_DIR`) y los tableros no los sumen a los 5 subsistemas.
ESTATALES = "entidades-estatales"
OUT_DIR_ESTATALES = PROJECT_DIR / "data" / "processed" / "boletin_estatales"
SERIES_CSV = PROJECT_DIR / "config" / "series.csv"

# Archivos que el lector rechaza A PROPÓSITO por un error de origen de la SBS ya documentado en el README
# («Errores de origen»). Siguen en `_control/<tema>_archivos.csv`, pero no hacen salir con 1: antes salían
# en cada corrida y la tarea programada marcaba `lector=1` siempre, lo que escondía cualquier falla nueva
# (2026-11-22). Se compara (tema, archivo, comienzo del error): un error distinto en el mismo archivo SÍ
# cuenta. Si la SBS corrige el archivo, deja de fallar y esta entrada sobra (no molesta).
RECHAZOS_CONOCIDOS = {
    # Trae la fecha y las cifras de 2023-12: banca 2023-11 no tiene conteo de personal publicado.
    ("personal-categoria-laboral", "B-2305-no2023.XLS"): "ValueError: hoja '8': la fecha del cuadro es 202312",
    # CRAC 2010-11: todos los montos en -999999.99999 y 10 % de participación para todas.
    ("ranking-creditos-depositos-patrimonio", "C-2205-no2010.XLS"): "ValueError: montos con el valor centinela",
}


# Archivos que la SBS reemplazó por un cuadro EQUIVOCADO: mientras el archivo de raw sea exactamente esa
# versión (sha256), se lee la versión anterior que el descargador guardó en `_control/historial/`. Si la SBS
# lo corrige, el sha256 cambia y se vuelve a leer raw. Detalle en el README («Errores de origen»).
HISTORIAL_DIR = PROJECT_DIR / "data" / "_control" / "historial" / "boletin"
SUSTITUTOS_ORIGEN = {
    # 2026-11-27: la SBS republicó C-1259 de ago-2026 con el cuadro «Requerimiento de patrimonio efectivo y
    # ratio de capital por caja municipal» (hoja 9), sin el desglose cambiario/precio/tasa/commodities.
    # El total por riesgo de mercado coincide con la versión del 2026-10-30 (CMAC Arequipa 4,949.37).
    ("requerimiento-patrimonio-riesgo-mercado", "C-1259-ag2026.XLS"): (
        "ba0f4dca34b11255723e3598ac64dabeb0a5906fdcbf9322db8b7549993296fa",
        "cajas-municipales/requerimiento-patrimonio-riesgo-mercado/C-1259-ag2026__20261031.XLS"),
}


def archivo_a_leer(tema: str, ruta: Path) -> tuple[Path, str]:
    """Devuelve la ruta que se lee (raw o la copia del historial) y una nota para el control."""
    sustituto = SUSTITUTOS_ORIGEN.get((tema, ruta.name))
    if sustituto is None:
        return ruta, ""
    sha_malo, relativo = sustituto
    if hashlib.sha256(ruta.read_bytes()).hexdigest() != sha_malo:
        return ruta, ""
    return HISTORIAL_DIR / relativo, f"leído del historial ({relativo.rsplit('/', 1)[-1]}): error de origen"


def es_rechazo_conocido(tema: str, archivo: str, error: str) -> bool:
    inicio = RECHAZOS_CONOCIDOS.get((tema, archivo))
    return inicio is not None and str(error).startswith(inicio)


@lru_cache(maxsize=None)
def resolver(nombre: str, subsistema: str, periodo: int) -> tuple[str | None, bool]:
    return comun.resolver_entidad(nombre, subsistema, periodo)


def modulo_de(tema: str):
    try:
        return importlib.import_module(f"lector.{tema.replace('-', '_')}")
    except ModuleNotFoundError:
        return None


def carpeta_salida(tema: str, series: list[dict]) -> Path:
    """OUT_DIR, u OUT_DIR_ESTATALES si todas las series del tema son de entidades estatales."""
    subs = {s["subsistema"] for s in series if s["tema"] == tema}
    if ESTATALES in subs and subs != {ESTATALES}:
        raise ValueError(f"{tema}: mezcla entidades estatales con otros subsistemas ({sorted(subs)})")
    return OUT_DIR_ESTATALES if subs == {ESTATALES} else OUT_DIR


def leer_tema(tema: str, series: list[dict], desde: int, hasta: int, base: Path = OUT_DIR) -> pd.DataFrame:
    mod = modulo_de(tema)
    control = base / "_control"
    control.mkdir(parents=True, exist_ok=True)
    partes, log = [], []
    for s in series:
        carpeta = RAW_DIR / s["subsistema"] / tema
        for ruta in sorted(carpeta.glob(f"{s['codigo']}-*.XLS")):
            periodo = comun.periodo_de(ruta)
            # El `desde` (y el `hasta`, si lo hay) de series.csv manda: archivos fuera de ese rango
            # (p. ej. historia bajada antes de adaptar el lector a sus formatos, o meses de un
            # cuadro sustituto posteriores a su `hasta`) quedan en raw pero no se leen.
            if not max(desde, int(s["desde"])) <= periodo <= min(hasta, int(s.get("hasta") or 999999)):
                continue
            try:
                origen, nota = archivo_a_leer(tema, ruta)
                if nota:
                    print(f"{tema}: {ruta.name} {nota}")
                filas = [r for r in mod.leer(origen, s["subsistema"], periodo) if r]
                # Cuadros con rezago (p. ej. el RCL trimestral): el lector dice a qué mes
                # corresponden los datos, que no es el del nombre del archivo.
                if hasattr(mod, "periodo_dato"):
                    periodo_dato = mod.periodo_dato(origen, periodo)
                else:
                    periodo_dato = periodo
                log.append((ruta.name, s["subsistema"], periodo_dato, len(filas), ""))
            except Exception as exc:  # un archivo raro no detiene el resto; queda en el control
                log.append((ruta.name, s["subsistema"], periodo, 0, f"{type(exc).__name__}: {exc}"))
                continue
            if filas:
                d = pd.DataFrame(filas, columns=comun.CAMPOS_TEMA)
                d.insert(0, "periodo", periodo_dato)
                d.insert(1, "subsistema", s["subsistema"])
                d.insert(2, "tema", tema)
                d.insert(3, "codigo", s["codigo"])
                partes.append(d)
    with open(control / f"{tema}_archivos.csv", "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["archivo", "subsistema", "periodo", "filas", "error"])
        w.writerows(log)
    if not partes:
        return pd.DataFrame(columns=comun.CAMPOS)
    df = pd.concat(partes, ignore_index=True)
    # El periodo cuenta: un mismo nombre puede ser otra entidad en otro mes (Financiera Confianza
    # original hasta 2013-04, `confianza-original`).
    res = [resolver(n, sub, int(per)) for n, sub, per in
           zip(df["entidad_original"], df["subsistema"], df["periodo"])]
    df["id_entidad"] = [r[0] for r in res]
    df["es_total"] = [r[1] for r in res]
    df = df[comun.CAMPOS]
    sin = (df[df["id_entidad"].isna() & ~df["es_total"]]
           .groupby(["subsistema", "entidad_original"])["periodo"].agg(["min", "max", "count"]))
    sin.to_csv(control / f"{tema}_sin_resolver.csv", encoding="utf-8")
    # Temas cuyo total no es la suma de entidades (p. ej. deudores, que se consolidan) traen
    # su propia regla de validación en el lector.
    validar = getattr(mod, "validar_totales", comun.validar_totales)
    validar(df).to_csv(control / f"{tema}_validacion.csv", index=False, encoding="utf-8")
    return df


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--tema", action="append", help="Tema(s) a leer; por defecto todos los que tienen lector.")
    p.add_argument("--subsistema", action="append")
    p.add_argument("--desde", type=int, default=0, help="AAAAMM")
    p.add_argument("--hasta", type=int, default=999999, help="AAAAMM")
    p.add_argument("--destino", type=Path, default=OUT_DIR,
                   help="Carpeta de salida del parquet (para pruebas, p. ej. una carpeta temporal).")
    args = p.parse_args()

    with open(SERIES_CSV, encoding="utf-8") as fh:
        series = [r for r in csv.DictReader(fh) if r["activo"].strip() in ("1", "si", "sí", "true")]
    if args.subsistema:
        series = [s for s in series if s["subsistema"] in args.subsistema]
    temas = args.tema or sorted({s["tema"] for s in series if modulo_de(s["tema"])})
    args.destino.mkdir(parents=True, exist_ok=True)
    errores = 0
    for tema in temas:
        if not modulo_de(tema):
            print(f"{tema}: sin lector (falta src/lector/{tema.replace('-', '_')}.py)")
            errores += 1
            continue
        t0 = time.time()
        base = carpeta_salida(tema, series)
        destino = args.destino if base == OUT_DIR else (
            OUT_DIR_ESTATALES if args.destino == OUT_DIR else args.destino)
        destino.mkdir(parents=True, exist_ok=True)
        df = leer_tema(tema, [s for s in series if s["tema"] == tema], args.desde, args.hasta, base)
        df.to_parquet(destino / f"{tema}.parquet", index=False)
        archivos = pd.read_csv(base / "_control" / f"{tema}_archivos.csv")
        con_error = archivos[archivos["error"].notna()]
        n_conocidos = sum(es_rechazo_conocido(tema, a, e) for a, e in zip(con_error["archivo"], con_error["error"]))
        n_err = len(con_error) - n_conocidos
        errores += n_err
        sin = int((df["id_entidad"].isna() & ~df["es_total"]).sum()) if len(df) else 0
        extra = f" (+{n_conocidos} rechazo conocido de origen)" if n_conocidos else ""
        print(f"{tema}: {len(archivos)} archivos, {n_err} con error{extra}, {len(df):,} filas, "
              f"{sin} filas sin entidad, {time.time() - t0:.0f} s")
    return 1 if errores else 0


if __name__ == "__main__":
    sys.exit(main())
