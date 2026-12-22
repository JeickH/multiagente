#!/usr/bin/env bash
# Programa en AWS los dos crons nuevos (diciembre de 2026):
#
#   multiagente-meta-ads-tick    todos los días a las 2:00 a. m. (hora Colombia)
#                                → POST /internal/meta-ads/tick: guarda el día
#                                anterior de TODAS las cuentas publicitarias
#                                conectadas. Si no hay anuncios, termina 200 y
#                                lo dice en el log ("sin anuncios por actualizar").
#   multiagente-reportes-tick    cada hora, al minuto 15
#                                → POST /internal/reportes-semanales/tick: los
#                                lunes encola la semana cerrada y genera la cola.
#
# Reutiliza el código de `infra/bot_tick/lambda_function.py` (es genérico: solo
# cambia TICK_URL) y los roles del tick de bots. El secreto se lee de SSM en
# ejecución; aquí solo va el NOMBRE del parámetro.
#
# ANTES de correrlo: desplegar el backend que trae esos endpoints y correr
# `backend/scripts/migrate_reportes_y_meta_ads.py` en producción. Si el
# endpoint no existe, el cron responde 404 cada vez.
#
# Idempotente: si la función o el schedule ya existen, los actualiza.
set -euo pipefail

REGION="sa-east-1"
CUENTA="747456040509"
API="${API:-https://api.glomacx.com}"
ROL_LAMBDA="arn:aws:iam::${CUENTA}:role/multiagente-bot-tick-lambda-role"
ROL_SCHEDULER="arn:aws:iam::${CUENTA}:role/multiagente-scheduler-role"
SECRETO="/multiagente/prod/INTERNAL_API_KEY"
RAIZ="$(cd "$(dirname "$0")/../.." && pwd)"

ZIP="$(mktemp -d)/tick.zip"
(cd "$RAIZ/infra/bot_tick" && zip -q "$ZIP" lambda_function.py)

crear_lambda() {  # nombre url timeout_http timeout_lambda
  local nombre="$1" url="$2" http="$3" lt="$4"
  local env="Variables={TICK_URL=${url},SECRET_PARAM=${SECRETO},HTTP_TIMEOUT=${http}}"
  if aws lambda get-function --function-name "$nombre" --region "$REGION" >/dev/null 2>&1; then
    aws lambda update-function-code --function-name "$nombre" --zip-file "fileb://$ZIP" --region "$REGION" >/dev/null
    aws lambda wait function-updated --function-name "$nombre" --region "$REGION"
    aws lambda update-function-configuration --function-name "$nombre" --timeout "$lt" \
      --environment "$env" --region "$REGION" >/dev/null
  else
    aws lambda create-function --function-name "$nombre" --runtime python3.12 \
      --handler lambda_function.lambda_handler --role "$ROL_LAMBDA" --timeout "$lt" \
      --zip-file "fileb://$ZIP" --environment "$env" --region "$REGION" >/dev/null
  fi
  echo "lambda $nombre → $url"
}

crear_schedule() {  # nombre expresion lambda
  local nombre="$1" expr="$2" fn="$3"
  local target="Arn=arn:aws:lambda:${REGION}:${CUENTA}:function:${fn},RoleArn=${ROL_SCHEDULER},RetryPolicy={MaximumRetryAttempts=2}"
  local accion=create-schedule
  aws scheduler get-schedule --name "$nombre" --region "$REGION" >/dev/null 2>&1 && accion=update-schedule
  aws scheduler "$accion" --name "$nombre" --schedule-expression "$expr" \
    --schedule-expression-timezone "America/Bogota" --flexible-time-window Mode=OFF \
    --target "$target" --state ENABLED --region "$REGION" >/dev/null
  echo "schedule $nombre: $expr (America/Bogota)"
}

crear_lambda multiagente-meta-ads-tick  "$API/internal/meta-ads/tick"            25 30
crear_lambda multiagente-reportes-tick  "$API/internal/reportes-semanales/tick"  25 30

# El rol del scheduler solo podía invocar el tick de bots.
aws iam put-role-policy --role-name multiagente-scheduler-role --policy-name invocar-ticks-reportes \
  --policy-document "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":\"lambda:InvokeFunction\",\"Resource\":[\"arn:aws:lambda:${REGION}:${CUENTA}:function:multiagente-meta-ads-tick\",\"arn:aws:lambda:${REGION}:${CUENTA}:function:multiagente-reportes-tick\"]}]}"

crear_schedule multiagente-meta-ads-tick "cron(0 2 * * ? *)"  multiagente-meta-ads-tick
crear_schedule multiagente-reportes-tick "cron(15 * * * ? *)" multiagente-reportes-tick

echo "Listo. Probar ya sin esperar a las 2 a. m.:"
echo "  aws lambda invoke --function-name multiagente-meta-ads-tick --region $REGION /dev/stdout"
