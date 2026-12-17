<?php

declare(strict_types=1);

require_once __DIR__ . '/sidecar-config.php';

function setting(string $name, ?string $default = null): string
{
    static $fileSettings;
    $path = getenv('PHP_CICD_CONNECTION_FILE');
    if ($path && (str_starts_with($name, 'DB_') || str_starts_with($name, 'CACHE_'))) {
        $fileSettings ??= connectionFileSettings($path);
        if (array_key_exists($name, $fileSettings)) {
            return $fileSettings[$name];
        }
    }

    $value = getenv($name);
    if ($value !== false && $value !== '') {
        return $value;
    }
    return $default ?? throw new RuntimeException("Missing setting: $name");
}

function database(bool $selectSchema = true): PDO
{
    $options = [PDO::ATTR_TIMEOUT => 3];
    $tls = setting('DB_TLS_MODE', setting('DB_TLS', 'true') === 'true' ? 'verify' : 'off');
    switch ($tls) {
        case 'verify':
            $ca = setting('DB_CA_FILE');
            if (!is_readable($ca)) {
                throw new RuntimeException('MySQL CA file is unreadable');
            }
            $options[PDO::MYSQL_ATTR_SSL_CA] = $ca;
            $options[PDO::MYSQL_ATTR_SSL_VERIFY_SERVER_CERT] = true;
            break;
        case 'required':
            $options[PDO::MYSQL_ATTR_SSL_CIPHER] = 'DEFAULT';
            $options[PDO::MYSQL_ATTR_SSL_VERIFY_SERVER_CERT] = false;
            break;
        case 'off':
            break;
        default:
            throw new RuntimeException('Unknown MySQL TLS mode');
    }

    $host = setting('DB_HOST');
    $port = (int) setting('DB_PORT', '3306');
    $schema = $selectSchema ? ';dbname=' . setting('DB_NAME', 'php_cicd') : '';
    $pdo = new PDO(
        "mysql:host=$host;port=$port$schema;charset=utf8mb4",
        setting('DB_USER', 'php_cicd'),
        setting('DB_PASSWORD'),
        $options,
    );
    if ($tls !== 'off' && !(string) $pdo->query("SHOW SESSION STATUS LIKE 'Ssl_cipher'")->fetchColumn(1)) {
        throw new RuntimeException('MySQL did not negotiate TLS');
    }

    return $pdo;
}
