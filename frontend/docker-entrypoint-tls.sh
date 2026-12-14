#!/bin/sh
# Активирует TLS-конфигурацию Nginx (443 + 301 redirect с 80), если примонтированы сертификаты.
set -eu
if [ -f /etc/nginx/certs/fullchain.pem ] && [ -f /etc/nginx/certs/privkey.pem ]; then
  cp /etc/nginx/templates/berry-tls.conf /etc/nginx/conf.d/default.conf
fi
