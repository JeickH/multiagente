# gloma-db — el Postgres propio que reemplazó a RDS

Desde el **2026-12-09** la base de producción no es RDS: es Postgres 15 en una EC2
`t4g.micro` (`gloma-db`) dentro de la VPC por defecto de `sa-east-1`. Se hizo para bajar
la factura mientras Gloma no tiene clientes: RDS costaba US$ 32/mes y la base pesa 31 MB.
Esto cuesta ~US$ 11/mes. El contexto completo está en la BITACORA («Ahorro de costos sin
clientes», 8 y 9-dic-2026).

El CEO descartó Supabase gratis porque exigía exponer la base a internet y sumar un
encargado nuevo de datos de terceros (Ley 1581). Esta base **no sale de la red privada**.

## Qué hay

| Pieza | Valor |
|---|---|
| Instancia | `gloma-db`, t4g.micro, Amazon Linux 2023 arm64, IP privada fija `172.31.15.200` (subnet sa-east-1a), **sin IP pública**, IMDSv2 obligatorio, protección contra terminación, créditos `standard` |
| Disco | 8 GB gp3 cifrado, `DeleteOnTermination=false` (sobrevive si se borra la instancia) |
| Postgres | 15.x de los repos de AL2023, hora UTC, `max_connections=80`, TLS obligatorio (certificado autofirmado) |
| Acceso | SG `gloma-db-ec2-sg`: entra **solo** el SG del backend (`sg-0499ec72831ef7da9`) al 5432; sale **solo** a S3 por 443 |
| Rol de la app | `multiagente_user` (sin superusuario), dueño de `multiagente_db`. Contraseña en SSM `/multiagente/prod/POSTGRES_PASSWORD_EC2` |
| Superusuario | `postgres`, solo por socket local (peer). No tiene contraseña: no se puede entrar por red |
| Internet | No tiene. Paquetes y respaldos van por el gateway endpoint de S3 `vpce-018620942aad5694d` (gratis) |
| Respaldo | `gloma-respaldo.timer`, diario 08:00 UTC (03:00 Colombia): `pg_dump -Fc` → `s3://gloma-respaldos-bd-747456040509/diario/` |
| Parches | `gloma-parches.timer`, domingos 09:00 UTC: `dnf upgrade --releasever=latest --security` (sin reinicio) |
| Backend | task-def `multiagente-backend:122+`: `POSTGRES_HOST=172.31.15.200`, `PGSSLMODE=require` |

`user_data.sh` es el arranque completo. Está versionado sin secretos: al lanzar, el
marcador `__VERIFICADOR__` se reemplaza por el **verificador SCRAM-SHA-256** de la
contraseña (no sirve para entrar). La contraseña en claro solo vive en SSM.

## El bucket de respaldos

`gloma-respaldos-bd-747456040509`: bloqueo de acceso público, cifrado SSE-S3, versionado,
política que niega todo lo que no sea TLS, y los objetos de `diario/` expiran a los
**35 días**. El rol de la instancia (`gloma-db-ec2-role`) solo puede **escribir** en
`diario/`: si alguien tomara la instancia, no podría leer ni borrar los respaldos.

**Ningún respaldo pasa por CloudWatch.** El volcado del 8-dic sí pasó (stdout de una
task) y dejó una copia de la base en `/ecs/multiagente-backend`; el CEO decidió
conservarla. No repetir ese patrón.

## Probar que el último respaldo se restaura

Dentro de la VPC, nunca en el Mac (FileVault estaba apagado al 2026-12-09). La task
`gloma-verificar-respaldo` baja el respaldo más reciente de `diario/`, comprueba su
sha256 contra el metadato, lo restaura en un Postgres efímero dentro del mismo
contenedor y compara los conteos por tabla con la base viva. En los logs solo quedan
conteos. Su rol (`gloma-verificar-respaldo-role`) solo puede listar y leer `diario/`.

```bash
aws ecs run-task --region sa-east-1 --cluster multiagente-cluster \
  --task-definition gloma-verificar-respaldo --launch-type FARGATE \
  --network-configuration "awsvpcConfiguration={subnets=[subnet-07829afbd13c5bb8f,subnet-00f56d6ce74d72a2e],securityGroups=[sg-0499ec72831ef7da9],assignPublicIp=ENABLED}"
# después: filter-log-events en /ecs/multiagente-backend, stream verificar/verificar/<task>, líneas VERIF
```

Las tablas que se escriben solas (`bot_pending_actions`, `bot_llm_decisions`…) pueden
diferir por lo que entró después de la hora del respaldo; las demás deben coincidir.

Además del dump diario, DLM saca un snapshot del disco cada día a las 07:30 UTC y
guarda 7 (política `policy-05d60381675b77111`).

## Si la instancia se daña

1. Lanzar una instancia nueva con el mismo `user_data.sh` (verificador recalculado
   desde la contraseña de SSM), la misma IP `172.31.15.200`, el mismo SG y el mismo rol.
   La IP fija es lo que permite no tocar la task-def del backend.
2. Restaurar el último respaldo de S3 con una task efímera en la VPC (imagen
   `postgres:15`, SG del backend), **en streaming, nunca por stdout**.
3. El disco viejo no se borra solo (`DeleteOnTermination=false`): revisarlo antes de
   decidir qué hacer con él.

## RDS ya no existe (borrada el 2026-12-09 06:58 UTC, orden del CEO)

Quedó congelada desde el corte (06:28 UTC) sin una sola conexión y se borró con snapshot
final. Lo que conserva su estado:

| Snapshot | Cifrado | Qué es |
|---|---|---|
| `multiagente-db-final-2026-12-09-cifrado` | sí (KMS `aws/rds`) | estado final, idéntico al que se migró |
| `multiagente-db-final-2026-12-09` | no | el mismo, tal como lo dejó AWS |
| `respaldo-pausa-2026-12-08` (+ `-cifrado`) | no / sí | el del día anterior |
| `pre-borrado-demos-2026-11-12` | no | antes de borrar las demos viejas |
| respaldos automáticos `retained` | — | 2 al 8-dic; AWS los borra solos al vencer los 7 días |

Los sin cifrar se pueden borrar cuando exista su copia cifrada, **solo con orden del CEO**.

Para volver a RDS: `restore-db-instance-from-db-snapshot` con el identificador
`multiagente-db` (da el mismo endpoint de antes), subnet group `multiagente-db-subnet`
y SG `sg-056f67098a4f41cf6`, que se dejaron. Entra con la contraseña de SSM
`/multiagente/prod/POSTGRES_PASSWORD` (la de RDS, que por eso **no se borra**); la
task-def `multiagente-backend:121` ya apunta a ese endpoint. Lo escrito en `gloma-db`
después del corte habría que copiarlo de vuelta con una task de `pg_dump | pg_restore`
en streaming, con origen y destino invertidos respecto a `multiagente-migrar-bd`.

## Reglas

- Nada de `psql` directo desde el Mac ni desde agentes: la base no es alcanzable desde
  fuera de la VPC, y así debe seguir. Consultas: `backend/scripts/rds_query.sh` y
  `rds_exec.sh`, que usan la task-def viva y ya apuntan aquí.
- Nunca se le asigna IP pública ni se abre el SG a `0.0.0.0/0`.
- Una migración de esquema se aplica aquí igual que antes se aplicaba en RDS (regla de
  paridad local ↔ producción de CLAUDE.md).
