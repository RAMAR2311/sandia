#!/bin/bash
# Respaldo diario completo de VetCare (Sandía) vía cron.
# Genera un paquete .zip con la base de datos PostgreSQL + carpeta static/uploads/
# y elimina copias con más de 30 días de antigüedad (ver commands.py).
# Si RCLONE_DESTINO está definido en .env (ej: gdrive:Backups-Sandia/clinica-1),
# sube el archivo generado automáticamente a la nube del proveedor.
#
# Instalar en crontab de www-data, por ejemplo a las 3:00 a.m. hora Bogotá:
#   0 3 * * * /var/www/vetcare/deploy/backup.sh >> /var/www/vetcare/logs/backup.log 2>&1

set -euo pipefail

DIR_APP="/var/www/vetcare"
DIR_BACKUPS="$DIR_APP/backups"

cd "$DIR_APP"
source venv/bin/activate
export FLASK_APP=app.py

flask backup completo --directorio "$DIR_BACKUPS" --dias-rotacion 30 --incluir-env

# Cargar RCLONE_DESTINO desde .env si existe y aún no está en el entorno
if [ -z "${RCLONE_DESTINO:-}" ] && [ -f "$DIR_APP/.env" ]; then
  RCLONE_DESTINO="$(grep -E '^RCLONE_DESTINO=' "$DIR_APP/.env" | tail -n 1 | cut -d'=' -f2- | tr -d '"' | tr -d "'" | xargs || true)"
fi

if [ -n "${RCLONE_DESTINO:-}" ]; then
  if command -v rclone >/dev/null 2>&1; then
    ULTIMO_ZIP="$(ls -1t "$DIR_BACKUPS"/sandia_backup_completo_*.zip 2>/dev/null | head -n 1 || true)"
    if [ -n "$ULTIMO_ZIP" ]; then
      echo "Subiendo $ULTIMO_ZIP a la nube ($RCLONE_DESTINO)..."
      rclone copy "$ULTIMO_ZIP" "$RCLONE_DESTINO"
      echo "Subida a nube completada."
    fi
  else
    echo "AVISO: RCLONE_DESTINO está configurado pero 'rclone' no está instalado en el VPS."
  fi
fi
