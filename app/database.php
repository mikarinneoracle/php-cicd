<?php

declare(strict_types=1);

function setting(string $name, ?string $default = null): string
{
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
    $schema = $selectSchema ? ';dbname=php_cicd' : '';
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
