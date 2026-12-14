"""Comandos CLI y utilidades de respaldo y restauración para VetCare (Sandía).

Soporta tanto respaldo completo en ZIP (base de datos SQLite o PostgreSQL +
archivos subidos en ``static/uploads`` + manifiesto) como respaldo SQL directo
para PostgreSQL mediante ``pg_dump``/``psql``.

Por seguridad, ``pg_dump``/``psql`` se invocan siempre con argumentos en lista
(nunca ``shell=True``) y la contraseña se pasa por la variable de entorno
``PGPASSWORD``.
"""

import gzip
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

import click
from flask import current_app
from flask.cli import AppGroup
from sqlalchemy.engine import make_url

from utils import ZONA_BOGOTA, obtener_hora_bogota

backup_cli = AppGroup("backup", help="Comandos de resguardo y restauración de la base de datos y archivos.")

DIAS_ROTACION_PREDETERMINADOS = 30
PREFIJO_ARCHIVO = "vetcare_backup_"
PREFIJO_BACKUP_COMPLETO = "sandia_backup_completo_"


def _directorio_backups(directorio: str | Path | None = None) -> Path:
    """Resuelve el directorio de copias de seguridad respecto a la raíz de la app."""
    raiz = Path(current_app.root_path)
    if directorio is None:
        return raiz / "backups"
    ruta = Path(directorio)
    return ruta if ruta.is_absolute() else (raiz / ruta)


def _buscar_binario_postgres(nombre: str) -> str | None:
    """Busca ``pg_dump`` o ``psql`` en PATH o rutas habituales de Windows."""
    encontrado = shutil.which(nombre)
    if encontrado:
        return encontrado

    if os.name == "nt":
        exe = f"{nombre}.exe"
        candidatos: list[Path] = []
        for raiz_pg in (Path("C:/Program Files/PostgreSQL"), Path("C:/Program Files (x86)/PostgreSQL")):
            if raiz_pg.exists():
                candidatos.extend(sorted(raiz_pg.glob(f"*/bin/{exe}"), reverse=True))
        for usr_pg in Path("C:/Users").glob(f"*/pgsql/bin/{exe}"):
            candidatos.append(usr_pg)
        for cand in candidatos:
            if cand.is_file():
                return str(cand)
    return None


def _es_sqlite(url_cruda: str | None = None) -> bool:
    url = url_cruda if url_cruda is not None else current_app.config.get("SQLALCHEMY_DATABASE_URI", "")
    return bool(url) and url.startswith("sqlite:")


def _ruta_sqlite(url_cruda: str | None = None) -> Path:
    url = url_cruda if url_cruda is not None else current_app.config.get("SQLALCHEMY_DATABASE_URI", "")
    parsed = make_url(url)
    db_path = parsed.database
    if not db_path or db_path == ":memory:":
        raise RuntimeError("La base SQLite en memoria no se puede respaldar en disco.")
    ruta = Path(db_path)
    if not ruta.is_absolute():
        ruta = Path(current_app.root_path) / ruta
    return ruta


def _datos_conexion(url_cruda: str | None = None) -> dict:
    """Extrae host/puerto/usuario/clave/nombre de la BD PostgreSQL."""
    url_val = url_cruda if url_cruda is not None else current_app.config.get("SQLALCHEMY_DATABASE_URI", "")
    if not url_val or "postgresql" not in url_val:
        raise click.ClickException("La base de datos configurada no es PostgreSQL o la URL es inválida.")
    url = make_url(url_val)
    return {
        "host": url.host or "localhost",
        "port": str(url.port or 5432),
        "usuario": url.username or "postgres",
        "clave": url.password or "",
        "base": url.database,
    }


def _herramienta_disponible(nombre: str) -> bool:
    return _buscar_binario_postgres(nombre) is not None


def _rotar_backups(directorio: Path, dias: int) -> int:
    """Borra copias de más de ``dias`` días. Devuelve cuántas se eliminaron."""
    if dias <= 0:
        return 0
    limite = obtener_hora_bogota().timestamp() - dias * 86400
    eliminados = 0
    patrones = (f"{PREFIJO_ARCHIVO}*.sql.gz", f"{PREFIJO_BACKUP_COMPLETO}*.zip")
    for patron in patrones:
        for archivo in directorio.glob(patron):
            try:
                if archivo.stat().st_mtime < limite:
                    archivo.unlink()
                    eliminados += 1
            except OSError:
                pass
    return eliminados


def _respaldar_sqlite_en_archivo(origen: Path, destino: Path) -> None:
    """Realiza un snapshot consistente de SQLite aunque la app esté en uso."""
    if not origen.exists():
        raise RuntimeError(f"No se encontró la base de datos SQLite en {origen}")
    destino.parent.mkdir(parents=True, exist_ok=True)
    conn_origen = sqlite3.connect(str(origen))
    conn_destino = sqlite3.connect(str(destino))
    try:
        conn_origen.backup(conn_destino)
    finally:
        conn_destino.close()
        conn_origen.close()


def _respaldar_postgres_en_archivo(conexion: dict, destino_sql: Path) -> None:
    """Ejecuta ``pg_dump`` escribiendo directamente a un archivo SQL sin riesgo de deadlock."""
    pg_dump = _buscar_binario_postgres("pg_dump")
    if not pg_dump:
        raise RuntimeError(
            "No se encontró 'pg_dump' en el sistema. Instala 'postgresql-client' o agrega la carpeta bin de PostgreSQL al PATH."
        )

    destino_sql.parent.mkdir(parents=True, exist_ok=True)
    comando = [
        pg_dump,
        "-h", conexion["host"],
        "-p", conexion["port"],
        "-U", conexion["usuario"],
        "-d", conexion["base"],
        "--no-password",
    ]
    entorno = {**os.environ, "PGPASSWORD": conexion["clave"]}

    with tempfile.TemporaryFile() as stderr_tmp, open(destino_sql, "wb") as salida_sql:
        resultado = subprocess.run(
            comando,
            stdout=salida_sql,
            stderr=stderr_tmp,
            env=entorno,
            check=False,
        )
        if resultado.returncode != 0:
            stderr_tmp.seek(0)
            detalle = stderr_tmp.read().decode("utf-8", errors="replace").strip()
            destino_sql.unlink(missing_ok=True)
            raise RuntimeError(f"pg_dump terminó con error ({resultado.returncode}): {detalle or 'sin detalle'}")


def _restaurar_postgres_desde_stream(conexion: dict, stream_sql) -> None:
    psql = _buscar_binario_postgres("psql")
    if not psql:
        raise RuntimeError("No se encontró 'psql' en el sistema.")

    comando = [
        psql,
        "-h", conexion["host"],
        "-p", conexion["port"],
        "-U", conexion["usuario"],
        "-d", conexion["base"],
        "--no-password",
        "-v", "ON_ERROR_STOP=1",
    ]
    entorno = {**os.environ, "PGPASSWORD": conexion["clave"]}

    proceso = subprocess.Popen(comando, stdin=subprocess.PIPE, stdout=None, stderr=None, env=entorno)
    try:
        shutil.copyfileobj(stream_sql, proceso.stdin)
    except BrokenPipeError:
        pass
    finally:
        if proceso.stdin:
            proceso.stdin.close()

    proceso.wait()
    if proceso.returncode != 0:
        raise RuntimeError("Error al restaurar la base de datos PostgreSQL con psql.")


def generar_respaldo_completo(
    directorio: str | Path | None = None,
    dias_rotacion: int = DIAS_ROTACION_PREDETERMINADOS,
    creado_por: str = "sistema",
    incluir_env: bool = False,
) -> dict:
    """Genera un archivo ZIP con la base de datos actual, ``static/uploads`` y manifiesto."""
    ruta_dir = _directorio_backups(directorio)
    ruta_dir.mkdir(parents=True, exist_ok=True)

    ahora = obtener_hora_bogota()
    timestamp = ahora.strftime("%Y%m%d_%H%M%S")
    nombre_zip = f"{PREFIJO_BACKUP_COMPLETO}{timestamp}.zip"
    archivo_final = ruta_dir / nombre_zip
    archivo_tmp = ruta_dir / f".{nombre_zip}.tmp"

    url_bd = current_app.config.get("SQLALCHEMY_DATABASE_URI", "")
    upload_folder = Path(current_app.config.get("UPLOAD_FOLDER", Path(current_app.root_path) / "static/uploads"))
    raiz_app = Path(current_app.root_path)

    with tempfile.TemporaryDirectory() as tmp_str:
        tmp_path = Path(tmp_str)
        db_dir = tmp_path / "database"
        db_dir.mkdir(parents=True, exist_ok=True)

        if _es_sqlite(url_bd):
            motor_bd = "sqlite"
            ruta_sqlite = _ruta_sqlite(url_bd)
            bd_relativa = "database/vetcare_local.db"
            _respaldar_sqlite_en_archivo(ruta_sqlite, tmp_path / bd_relativa)
        else:
            motor_bd = "postgresql"
            conexion = _datos_conexion(url_bd)
            bd_relativa = "database/vetcare_db.sql"
            _respaldar_postgres_en_archivo(conexion, tmp_path / bd_relativa)

        tamano_bd = (tmp_path / bd_relativa).stat().st_size

        archivos_uploads = 0
        bytes_uploads = 0
        try:
            with zipfile.ZipFile(archivo_tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                zf.write(tmp_path / bd_relativa, arcname=bd_relativa)

                if upload_folder.exists():
                    for raiz_sub, _, archivos in os.walk(upload_folder):
                        for nombre_arch in archivos:
                            if nombre_arch == ".gitkeep":
                                continue
                            ruta_arch = Path(raiz_sub) / nombre_arch
                            if ruta_arch.is_file():
                                rel = ruta_arch.relative_to(upload_folder).as_posix()
                                zf.write(ruta_arch, arcname=f"uploads/{rel}")
                                archivos_uploads += 1
                                bytes_uploads += ruta_arch.stat().st_size

                incluyo_env = False
                if incluir_env and (raiz_app / ".env").is_file():
                    zf.write(raiz_app / ".env", arcname="config/.env")
                    incluyo_env = True

                manifest = {
                    "sistema": "Sandia VetCare",
                    "fecha_bogota": ahora.isoformat(),
                    "motor_bd": motor_bd,
                    "archivo_bd": bd_relativa,
                    "tamano_bd_bytes": tamano_bd,
                    "uploads_archivos": archivos_uploads,
                    "uploads_bytes": bytes_uploads,
                    "incluye_env": incluyo_env,
                    "creado_por": creado_por,
                }
                zf.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))

            archivo_tmp.replace(archivo_final)
        except Exception:
            archivo_tmp.unlink(missing_ok=True)
            raise

    rotados = _rotar_backups(ruta_dir, dias_rotacion)
    return {
        "archivo": archivo_final,
        "nombre": nombre_zip,
        "tamano_bytes": archivo_final.stat().st_size,
        "motor_bd": motor_bd,
        "uploads_archivos": archivos_uploads,
        "uploads_bytes": bytes_uploads,
        "rotados": rotados,
    }


def listar_respaldos(directorio: str | Path | None = None) -> list[dict]:
    """Devuelve la lista de copias (.zip y .sql.gz) ordenadas de la más reciente a la más antigua."""
    ruta_dir = _directorio_backups(directorio)
    if not ruta_dir.exists():
        return []

    archivos: list[Path] = []
    archivos.extend(ruta_dir.glob(f"{PREFIJO_BACKUP_COMPLETO}*.zip"))
    archivos.extend(ruta_dir.glob(f"{PREFIJO_ARCHIVO}*.sql.gz"))
    archivos.sort(key=lambda p: p.stat().st_mtime, reverse=True)

    resultado = []
    for p in archivos:
        stat = p.stat()
        fecha_dt = datetime.fromtimestamp(stat.st_mtime, tz=ZONA_BOGOTA)
        tipo = "completo_zip" if p.suffix == ".zip" else "postgres_sql"
        meta = {
            "motor_bd": "postgresql" if tipo == "postgres_sql" else "desconocido",
            "uploads_archivos": None,
            "creado_por": None,
        }
        if tipo == "completo_zip":
            try:
                with zipfile.ZipFile(p, "r") as zf:
                    if "manifest.json" in zf.namelist():
                        data = json.loads(zf.read("manifest.json").decode("utf-8"))
                        meta["motor_bd"] = data.get("motor_bd", meta["motor_bd"])
                        meta["uploads_archivos"] = data.get("uploads_archivos")
                        meta["creado_por"] = data.get("creado_por")
            except Exception:
                pass

        resultado.append({
            "nombre": p.name,
            "ruta": p,
            "tipo": tipo,
            "tamano_bytes": stat.st_size,
            "fecha": fecha_dt,
            "motor_bd": meta["motor_bd"],
            "uploads_archivos": meta["uploads_archivos"],
            "creado_por": meta["creado_por"],
        })
    return resultado


def obtener_estadisticas_respaldo(directorio: str | Path | None = None) -> dict:
    """Resumen del estado de la base de datos, archivos subidos y copias guardadas."""
    url_bd = current_app.config.get("SQLALCHEMY_DATABASE_URI", "")
    es_sqlite = _es_sqlite(url_bd)

    if es_sqlite:
        ruta_db = _ruta_sqlite(url_bd)
        motor = "SQLite (Local)"
        origen_bd = ruta_db.name
        tamano_bd = ruta_db.stat().st_size if ruta_db.exists() else 0
        herramienta_ok = True
    else:
        parsed = make_url(url_bd)
        motor = "PostgreSQL"
        origen_bd = f"{parsed.database}@{parsed.host or 'localhost'}:{parsed.port or 5432}"
        tamano_bd = None
        herramienta_ok = _herramienta_disponible("pg_dump")

    upload_folder = Path(current_app.config.get("UPLOAD_FOLDER", Path(current_app.root_path) / "static/uploads"))
    uploads_archivos = 0
    uploads_bytes = 0
    if upload_folder.exists():
        for raiz_sub, _, archivos in os.walk(upload_folder):
            for nombre_arch in archivos:
                if nombre_arch == ".gitkeep":
                    continue
                ruta_arch = Path(raiz_sub) / nombre_arch
                if ruta_arch.is_file():
                    uploads_archivos += 1
                    uploads_bytes += ruta_arch.stat().st_size

    respaldos = listar_respaldos(directorio)
    total_backups_bytes = sum(r["tamano_bytes"] for r in respaldos)
    ruta_backups = _directorio_backups(directorio)

    return {
        "es_sqlite": es_sqlite,
        "motor_etiqueta": motor,
        "origen_bd": origen_bd,
        "tamano_bd_bytes": tamano_bd,
        "herramienta_ok": herramienta_ok,
        "uploads_archivos": uploads_archivos,
        "uploads_bytes": uploads_bytes,
        "upload_folder": str(upload_folder),
        "backups_dir": str(ruta_backups),
        "backups_cantidad": len(respaldos),
        "backups_bytes": total_backups_bytes,
        "ultimo_backup": respaldos[0] if respaldos else None,
    }


def restaurar_respaldo_completo(archivo_zip: str | Path, restaurar_uploads: bool = True) -> dict:
    """Restaura base de datos y archivos subidos desde un paquete ZIP generado por ``generar_respaldo_completo``."""
    from models import db

    ruta_zip = Path(archivo_zip).resolve()
    if not ruta_zip.is_file() or ruta_zip.suffix.lower() != ".zip":
        raise RuntimeError("El archivo de respaldo debe tener extensión .zip")

    url_bd = current_app.config.get("SQLALCHEMY_DATABASE_URI", "")
    upload_folder = Path(current_app.config.get("UPLOAD_FOLDER", Path(current_app.root_path) / "static/uploads"))
    archivos_restaurados = 0

    with tempfile.TemporaryDirectory() as tmp_str:
        tmp_path = Path(tmp_str).resolve()
        with zipfile.ZipFile(ruta_zip, "r") as zf:
            # Validación estricta contra Zip Slip (path traversal)
            for info in zf.infolist():
                destino = (tmp_path / info.filename).resolve()
                if not str(destino).startswith(str(tmp_path) + os.sep) and destino != tmp_path:
                    raise RuntimeError(f"Entrada inválida detectada en el archivo ZIP: {info.filename}")
            zf.extractall(tmp_path)

        ruta_sql = tmp_path / "database" / "vetcare_db.sql"
        ruta_sqlite_bak = tmp_path / "database" / "vetcare_local.db"

        if _es_sqlite(url_bd):
            if not ruta_sqlite_bak.is_file():
                raise RuntimeError(
                    "Este respaldo contiene una base PostgreSQL (.sql), pero el entorno actual usa SQLite."
                )
            ruta_destino = _ruta_sqlite(url_bd)
            db.session.remove()
            db.engine.dispose()
            _respaldar_sqlite_en_archivo(ruta_sqlite_bak, ruta_destino)
            motor_restaurado = "sqlite"
        else:
            if not ruta_sql.is_file():
                raise RuntimeError(
                    "Este respaldo contiene una base SQLite (.db), pero el entorno actual usa PostgreSQL."
                )
            conexion = _datos_conexion(url_bd)
            with open(ruta_sql, "rb") as stream:
                _restaurar_postgres_desde_stream(conexion, stream)
            motor_restaurado = "postgresql"

        carpeta_uploads_bak = tmp_path / "uploads"
        if restaurar_uploads and carpeta_uploads_bak.exists():
            upload_folder.mkdir(parents=True, exist_ok=True)
            for raiz_sub, _, archivos in os.walk(carpeta_uploads_bak):
                for nombre_arch in archivos:
                    origen_arch = Path(raiz_sub) / nombre_arch
                    rel = origen_arch.relative_to(carpeta_uploads_bak)
                    destino_arch = (upload_folder / rel).resolve()
                    if str(destino_arch).startswith(str(upload_folder.resolve()) + os.sep):
                        destino_arch.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(origen_arch, destino_arch)
                        archivos_restaurados += 1

    return {
        "motor_restaurado": motor_restaurado,
        "uploads_restaurados": archivos_restaurados,
    }


@backup_cli.command("completo")
@click.option("--directorio", default=None, help="Directorio donde guardar el paquete .zip (por defecto 'backups').")
@click.option(
    "--dias-rotacion",
    default=DIAS_ROTACION_PREDETERMINADOS,
    show_default=True,
    help="Copias más antiguas que este número de días se eliminan tras el respaldo.",
)
@click.option("--incluir-env", is_flag=True, help="Incluye el archivo .env dentro del paquete ZIP.")
def backup_completo(directorio, dias_rotacion, incluir_env):
    """Genera un respaldo completo (.zip): base de datos (SQLite o PostgreSQL) + static/uploads."""
    try:
        resultado = generar_respaldo_completo(
            directorio=directorio,
            dias_rotacion=dias_rotacion,
            creado_por="cli",
            incluir_env=incluir_env,
        )
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    tamano_kb = resultado["tamano_bytes"] / 1024
    click.echo(
        f"¡Respaldo completo creado! {resultado['archivo']} "
        f"({tamano_kb:.1f} KB | BD: {resultado['motor_bd']} | Archivos: {resultado['uploads_archivos']})"
    )
    if resultado["rotados"]:
        click.echo(f"Rotación: se eliminaron {resultado['rotados']} copia(s) de más de {dias_rotacion} días.")


@backup_cli.command("restaurar-completo")
@click.argument("archivo", type=click.Path(exists=True, dir_okay=False))
@click.option("--si", is_flag=True, help="Omite la confirmación interactiva.")
@click.option("--sin-uploads", is_flag=True, help="Restaura únicamente la base de datos sin sobrescribir archivos.")
def backup_restaurar_completo(archivo, si, sin_uploads):
    """Restaura un paquete .zip generado por 'flask backup completo'."""
    ruta = Path(archivo).resolve()
    if not si:
        click.confirm(
            f"Esto SOBRESCRIBIRÁ la base de datos actual"
            f"{'' if sin_uploads else ' y archivos en uploads'} con {ruta.name}. ¿Continuar?",
            abort=True,
        )
    try:
        res = restaurar_respaldo_completo(ruta, restaurar_uploads=not sin_uploads)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(
        f"¡Restauración completa exitosa! Motor: {res['motor_restaurado']} | "
        f"Archivos restaurados: {res['uploads_restaurados']}"
    )


@backup_cli.command("dump")
@click.option("--directorio", default="backups", help="Directorio donde guardar la copia.")
@click.option(
    "--dias-rotacion",
    default=DIAS_ROTACION_PREDETERMINADOS,
    show_default=True,
    help="Copias más antiguas que este número de días se eliminan tras el respaldo.",
)
def backup_dump(directorio, dias_rotacion):
    """Crea una copia de seguridad comprimida (.sql.gz) de la base de datos PostgreSQL."""
    if not _herramienta_disponible("pg_dump"):
        raise click.ClickException("No se encontró 'pg_dump' en el PATH del sistema.")

    conexion = _datos_conexion()
    ruta_dir = _directorio_backups(directorio)
    ruta_dir.mkdir(parents=True, exist_ok=True)

    timestamp = obtener_hora_bogota().strftime("%Y%m%d_%H%M%S")
    archivo_salida = ruta_dir / f"{PREFIJO_ARCHIVO}{timestamp}.sql.gz"
    archivo_sql_tmp = ruta_dir / f".{PREFIJO_ARCHIVO}{timestamp}.sql.tmp"

    click.echo(f"Generando respaldo comprimido en {archivo_salida}...")
    try:
        _respaldar_postgres_en_archivo(conexion, archivo_sql_tmp)
        with open(archivo_sql_tmp, "rb") as origen, gzip.open(archivo_salida, "wb") as destino:
            shutil.copyfileobj(origen, destino)
    except Exception as exc:
        archivo_salida.unlink(missing_ok=True)
        raise click.ClickException(str(exc)) from exc
    finally:
        archivo_sql_tmp.unlink(missing_ok=True)

    tamano_kb = archivo_salida.stat().st_size / 1024
    click.echo(f"¡Respaldo completado! {archivo_salida} ({tamano_kb:.1f} KB)")

    eliminados = _rotar_backups(ruta_dir, dias_rotacion)
    if eliminados:
        click.echo(f"Rotación: se eliminaron {eliminados} copia(s) de más de {dias_rotacion} días.")


@backup_cli.command("restore")
@click.argument("archivo", type=click.Path(exists=True, dir_okay=False))
@click.option("--si", is_flag=True, help="Omite la confirmación interactiva (úsalo solo en scripts controlados).")
def backup_restore(archivo, si):
    """Restaura la base de datos PostgreSQL a partir de un archivo .sql o .sql.gz de respaldo."""
    if not _herramienta_disponible("psql"):
        raise click.ClickException("No se encontró 'psql' en el PATH del sistema.")

    ruta_archivo = Path(archivo).resolve()
    if ruta_archivo.suffix not in (".sql", ".gz") or (
        ruta_archivo.suffix == ".gz" and ruta_archivo.stem[-4:] != ".sql"
    ):
        raise click.ClickException("El archivo debe tener extensión .sql o .sql.gz")

    conexion = _datos_conexion()
    if not si:
        click.confirm(
            f"Esto SOBRESCRIBE la base '{conexion['base']}' en {conexion['host']} con el contenido de "
            f"{ruta_archivo.name}. ¿Continuar?",
            abort=True,
        )

    click.echo(f"Restaurando base de datos desde {ruta_archivo}...")
    abridor = gzip.open if ruta_archivo.suffix == ".gz" else open
    try:
        with abridor(ruta_archivo, "rb") as origen:
            _restaurar_postgres_desde_stream(conexion, origen)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo("¡Restauración completada exitosamente!")
