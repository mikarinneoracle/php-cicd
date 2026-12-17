#!/bin/sh
set -eu

source_file=${PHP_CICD_VAULT_CONFIG_FILE:-/secrets/connection.txt}
export PHP_CICD_CONNECTION_FILE=/run/php-cicd/connections.json
export PHP_CICD_APP_LOG=${PHP_CICD_APP_LOG:-/var/log/php-cicd/app.log}

install -d -m 0750 -o root -g www-data /run/php-cicd
touch "$PHP_CICD_APP_LOG"
chown www-data:www-data "$PHP_CICD_APP_LOG"
chmod 0640 "$PHP_CICD_APP_LOG"

for attempt in $(seq 1 60); do
    if [ -s "$source_file" ]; then
        install -m 0640 -o root -g www-data "$source_file" "$PHP_CICD_CONNECTION_FILE"
        if php -r 'require "/opt/php-cicd/sidecar-config.php"; connectionFileSettings($argv[1]);' \
            "$PHP_CICD_CONNECTION_FILE" >/dev/null 2>&1; then
            exec docker-php-entrypoint "$@"
        fi
        rm -f "$PHP_CICD_CONNECTION_FILE"
    fi
    sleep 2
done

printf '%s\n' 'VaultReader did not supply valid connection settings within 120 seconds.' >&2
exit 1
