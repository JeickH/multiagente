#!/bin/bash
# Arranque de `gloma-db`: el Postgres propio que reemplazó a RDS (2026-12-09).
#
# Por qué existe: Gloma se quedó sin clientes y RDS (US$ 32/mes) era la mitad de
# la factura. La base pesa 31 MB; una t4g.micro con Postgres 15 la sirve por
# ~US$ 11/mes sin sacarla de la red privada (el CEO descartó Supabase porque
# exigía exponerla a internet y un encargado nuevo de datos de terceros).
#
# Cómo corre: EC2 SIN IP pública. No tiene salida a internet; solo alcanza S3
# por el gateway endpoint (`vpce-…`, gratis), que es por donde bajan los paquetes
# de Amazon Linux 2023 y suben los respaldos. Entra únicamente el backend (SG
# del servicio ECS) al 5432, y solo por TLS.
#
# Secretos: este archivo está en un repo PÚBLICO. La contraseña del rol vive en
# SSM `/multiagente/prod/POSTGRES_PASSWORD_EC2`; aquí solo se reemplaza
# `__VERIFICADOR__` al lanzar, con el verificador SCRAM-SHA-256 (no sirve para
# entrar, solo para que el servidor compruebe la contraseña). Ver
# `infra/gloma_db/README.md`.
#
# Lo que imprime va a la consola de la instancia
# (`aws ec2 get-console-output`), nunca a CloudWatch: el script no toca datos.
set -euo pipefail
exec > >(tee -a /var/log/gloma-bootstrap.log > /dev/console) 2>&1
trap 'echo "GLOMA_BOOTSTRAP_FALLO linea $LINENO"' ERR

BUCKET="gloma-respaldos-bd-747456040509"
VERIFICADOR='__VERIFICADOR__'
RED_VPC="172.31.0.0/16"
PGDATA=/var/lib/pgsql/data

echo "GLOMA_BOOTSTRAP inicio $(date -u +%FT%TZ)"

# 1 GB de RAM: un swap pequeño evita que un pico mate a Postgres por OOM.
if [ ! -f /swapfile ]; then
  dd if=/dev/zero of=/swapfile bs=1M count=1024 status=none
  chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  echo '/swapfile none swap defaults 0 0' >> /etc/fstab
fi

dnf install -y -q postgresql15-server postgresql15 openssl

if [ ! -f "$PGDATA/PG_VERSION" ]; then
  postgresql-setup --initdb
fi

# Certificado autofirmado: el backend se conecta con `sslmode=require`
# (cifrado dentro de la VPC). pg_hba rechaza cualquier conexión sin TLS.
if [ ! -f "$PGDATA/server.key" ]; then
  openssl req -new -x509 -days 3650 -nodes -subj "/CN=gloma-db" \
    -keyout "$PGDATA/server.key" -out "$PGDATA/server.crt" 2>/dev/null
  chown postgres:postgres "$PGDATA/server.key" "$PGDATA/server.crt"
  chmod 600 "$PGDATA/server.key"
fi

# Parámetros equivalentes a los de RDS db.t3.micro (1 GB): ~80 conexiones y
# hora del servidor en UTC (el backend guarda UTC sin marcar).
cat > "$PGDATA/conf.d.gloma.conf" <<'CONF'
listen_addresses = '*'
max_connections = 80
shared_buffers = 128MB
effective_cache_size = 512MB
work_mem = 4MB
timezone = 'UTC'
log_timezone = 'UTC'
password_encryption = 'scram-sha-256'
ssl = on
ssl_cert_file = 'server.crt'
ssl_key_file = 'server.key'
ssl_min_protocol_version = 'TLSv1.2'
log_connections = on
log_disconnections = on
CONF
chown postgres:postgres "$PGDATA/conf.d.gloma.conf"
grep -q "conf.d.gloma.conf" "$PGDATA/postgresql.conf" \
  || echo "include = 'conf.d.gloma.conf'" >> "$PGDATA/postgresql.conf"

# Solo el rol de la app, solo a su base, solo con TLS, solo desde la VPC.
# `postgres` entra únicamente por socket local (peer): no tiene contraseña.
cat > "$PGDATA/pg_hba.conf" <<HBA
local   all             postgres                                peer
hostssl multiagente_db  multiagente_user  ${RED_VPC}            scram-sha-256
host    all             all               0.0.0.0/0             reject
host    all             all               ::/0                  reject
HBA
chown postgres:postgres "$PGDATA/pg_hba.conf"

systemctl enable --now postgresql
systemctl restart postgresql

runuser -u postgres -- psql -v ON_ERROR_STOP=1 -q <<SQL
DO \$\$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'multiagente_user') THEN
    CREATE ROLE multiagente_user LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE CONNECTION LIMIT 70;
  END IF;
END \$\$;
ALTER ROLE multiagente_user PASSWORD '${VERIFICADOR}';
SQL
runuser -u postgres -- psql -tAc "SELECT 1 FROM pg_database WHERE datname='multiagente_db'" | grep -q 1 \
  || runuser -u postgres -- createdb -O multiagente_user multiagente_db
runuser -u postgres -- psql -q -d multiagente_db -c "REVOKE ALL ON DATABASE multiagente_db FROM PUBLIC; GRANT CONNECT ON DATABASE multiagente_db TO multiagente_user;"

# Respaldo diario a S3 (03:00 hora de Colombia). El rol de la instancia solo
# puede ESCRIBIR en `diario/`: no lee ni borra. El bucket expira a los 35 días.
cat > /usr/local/bin/gloma-respaldo.sh <<'RESP'
#!/bin/bash
set -euo pipefail
archivo="multiagente_db_$(date -u +%Y-%m-%dT%H%MZ).dump"
tmp="/var/tmp/$archivo"
trap 'rm -f "$tmp"' EXIT
runuser -u postgres -- pg_dump -Fc --no-owner --no-privileges multiagente_db > "$tmp"
sha=$(sha256sum "$tmp" | cut -d' ' -f1)
aws s3 cp "$tmp" "s3://gloma-respaldos-bd-747456040509/diario/$archivo" \
  --region sa-east-1 --only-show-errors --metadata "sha256=$sha"
echo "respaldo ok $archivo $(stat -c %s "$tmp") bytes sha256=$sha"
RESP
chmod 700 /usr/local/bin/gloma-respaldo.sh

cat > /etc/systemd/system/gloma-respaldo.service <<'UNIT'
[Unit]
Description=Respaldo diario de multiagente_db a S3
After=postgresql.service
[Service]
Type=oneshot
ExecStart=/usr/local/bin/gloma-respaldo.sh
UNIT
cat > /etc/systemd/system/gloma-respaldo.timer <<'UNIT'
[Unit]
Description=Respaldo diario de multiagente_db (08:00 UTC = 03:00 Colombia)
[Timer]
OnCalendar=*-*-* 08:00:00 UTC
Persistent=true
[Install]
WantedBy=timers.target
UNIT

# Parches de seguridad semanales. AL2023 fija el repositorio a la versión de la
# AMI: sin `--releasever=latest` no llegaría ninguna actualización.
cat > /etc/systemd/system/gloma-parches.service <<'UNIT'
[Unit]
Description=Parches de seguridad de Amazon Linux 2023
[Service]
Type=oneshot
ExecStart=/usr/bin/dnf -y -q upgrade --releasever=latest --security
UNIT
cat > /etc/systemd/system/gloma-parches.timer <<'UNIT'
[Unit]
Description=Parches de seguridad semanales (domingo 09:00 UTC)
[Timer]
OnCalendar=Sun *-*-* 09:00:00 UTC
Persistent=true
[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now gloma-respaldo.timer gloma-parches.timer

echo "GLOMA_BOOTSTRAP_OK $(runuser -u postgres -- psql -tAc 'SHOW server_version') $(date -u +%FT%TZ)"
