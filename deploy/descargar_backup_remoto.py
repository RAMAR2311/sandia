"""Script para el proveedor: extrae y guarda backups completos desde instancias Sandía en la nube.

No requiere instalar nada en el PC/tablet del cliente ni acceso SSH.
Solo usa la librería estándar de Python (sin dependencias externas).

Ejemplo de uso (una clínica):
    python deploy/descargar_backup_remoto.py --url https://clinica1.tudominio.com --token TU_TOKEN --destino backups_clientes/clinica1

Ejemplo automatizado con archivo JSON de clientes (clientes_backups.json):
    [
      {"nombre": "clinica_sandia", "url": "https://sandia.tudominio.com", "token": "..."},
      {"nombre": "vet_norte",      "url": "https://norte.tudominio.com",  "token": "..."}
    ]
    python deploy/descargar_backup_remoto.py --archivo clientes_backups.json --destino backups_clientes
"""

import argparse
import json
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path


def _extraer_nombre_archivo(headers, fallback_prefix: str) -> str:
    disp = headers.get("Content-Disposition", "")
    if "filename=" in disp:
        parte = disp.split("filename=", 1)[1].strip().strip('"').strip("'")
        if parte:
            return Path(parte).name
    return f"{fallback_prefix}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"


def descargar_desde_servidor(url_base: str, token: str, carpeta_destino: Path, usar_ultimo: bool = False) -> Path:
    base = url_base.rstrip("/")
    endpoint = f"{base}/servidor/backup/descargar"
    if usar_ultimo:
        endpoint += "?usar_ultimo=1"

    req = urllib.request.Request(
        endpoint,
        method="POST" if not usar_ultimo else "GET",
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": "Sandia-Backup-Cliente/1.0",
        },
        data=b"" if not usar_ultimo else None,
    )

    carpeta_destino.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(req, timeout=300) as resp:
        nombre = _extraer_nombre_archivo(resp.headers, "sandia_backup_completo")
        ruta_final = carpeta_destino / nombre
        ruta_tmp = carpeta_destino / f".{nombre}.part"
        with open(ruta_tmp, "wb") as out:
            while True:
                bloque = resp.read(65536)
                if not bloque:
                    break
                out.write(bloque)
        ruta_tmp.replace(ruta_final)
    return ruta_final


def main() -> int:
    parser = argparse.ArgumentParser(description="Descarga backups completos de Sandía vía API del proveedor.")
    parser.add_argument("--url", help="URL base del sitio (ej. https://clinica.tudominio.com)")
    parser.add_argument("--token", help="Valor de BACKUP_API_TOKEN configurado en el .env del servidor")
    parser.add_argument("--archivo", help="Ruta a JSON con lista de clientes [{nombre, url, token}]")
    parser.add_argument("--destino", default="backups_clientes", help="Carpeta local donde guardar los .zip")
    parser.add_argument("--usar-ultimo", action="store_true", help="Descarga el último .zip ya creado en vez de generar uno nuevo")
    args = parser.parse_args()

    destino_base = Path(args.destino)
    objetivos = []

    if args.archivo:
        with open(args.archivo, "r", encoding="utf-8") as f:
            datos = json.load(f)
        for item in datos:
            objetivos.append((item["nombre"], item["url"], item["token"]))
    elif args.url and args.token:
        objetivos.append(("clinica", args.url, args.token))
    else:
        parser.error("Debes indicar (--url y --token) o (--archivo clientes.json).")

    errores = 0
    for nombre, url, token in objetivos:
        carpeta = destino_base / nombre if args.archivo else destino_base
        print(f"[{nombre}] Solicitando backup a {url}...")
        try:
            archivo = descargar_desde_servidor(url, token, carpeta, usar_ultimo=args.usar_ultimo)
            tamano_mb = archivo.stat().st_size / (1024 * 1024)
            print(f"[{nombre}] OK -> {archivo} ({tamano_mb:.2f} MB)")
        except urllib.error.HTTPError as exc:
            errores += 1
            detalle = exc.read().decode("utf-8", errors="replace")
            print(f"[{nombre}] ERROR HTTP {exc.code}: {detalle}", file=sys.stderr)
        except Exception as exc:
            errores += 1
            print(f"[{nombre}] ERROR: {exc}", file=sys.stderr)

    return 1 if errores else 0


if __name__ == "__main__":
    raise SystemExit(main())
