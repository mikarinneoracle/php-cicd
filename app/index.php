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

function database(): PDO
{
    $options = [PDO::ATTR_TIMEOUT => 3];
    if (setting('DB_TLS', 'true') === 'true') {
        $ca = setting('DB_CA_FILE');
        if (!is_readable($ca)) {
            throw new RuntimeException('MySQL CA file is unreadable');
        }
        $options[PDO::MYSQL_ATTR_SSL_CA] = $ca;
        $options[PDO::MYSQL_ATTR_SSL_VERIFY_SERVER_CERT] = true;
    }

    $host = setting('DB_HOST');
    $port = (int) setting('DB_PORT', '3306');

    return new PDO(
        "mysql:host=$host;port=$port;dbname=php_cicd;charset=utf8mb4",
        setting('DB_USER', 'php_cicd'),
        setting('DB_PASSWORD'),
        $options,
    );
}

function cacheEndpoint(): string
{
    $scheme = setting('CACHE_TLS', 'true') === 'true' ? 'tls' : 'tcp';
    $host = setting('CACHE_HOST');
    $port = (int) setting('CACHE_PORT', '6379');

    return "$scheme://$host:$port";
}

function checkCache(): void
{
    $cache = new Redis();
    $host = setting('CACHE_HOST');
    if (setting('CACHE_TLS', 'true') === 'true') {
        $host = 'tls://' . $host;
    }
    $cache->connect($host, (int) setting('CACHE_PORT', '6379'), 2.0, null, 0, 2.0);
    if (!$cache->auth(setting('CACHE_PASSWORD')) || !$cache->ping()) {
        throw new RuntimeException('Cache check failed');
    }
}

function sessionVisits(): int
{
    ini_set('session.save_handler', 'redis');
    ini_set('session.save_path', cacheEndpoint() . '?' . http_build_query([
        'auth' => setting('CACHE_PASSWORD'),
        'prefix' => 'php-cicd:session:',
        'timeout' => 2,
        'read_timeout' => 2,
    ], '', '&', PHP_QUERY_RFC3986));
    ini_set('redis.session.locking_enabled', '1');
    ini_set('redis.session.lock_retries', '20');
    ini_set('redis.session.lock_wait_time', '10000');
    ini_set('session.gc_maxlifetime', '1800');
    ini_set('session.use_strict_mode', '1');
    ini_set('session.use_only_cookies', '1');

    session_name('PHPCICD');
    session_set_cookie_params([
        'path' => '/',
        'secure' => setting('COOKIE_SECURE', 'true') === 'true',
        'httponly' => true,
        'samesite' => 'Lax',
    ]);

    if (!session_start()) {
        throw new RuntimeException('Could not open session');
    }
    $visits = ($_SESSION['visits'] ?? 0) + 1;
    $_SESSION['visits'] = $visits;
    if (!session_write_close()) {
        throw new RuntimeException('Could not close session');
    }

    return $visits;
}

header('Content-Type: application/json; charset=utf-8');
header('Cache-Control: no-store');
ini_set('display_errors', '0');

// Driver warnings can include connection details. Report a generic failure instead.
set_error_handler(static function (int $severity): never {
    throw new RuntimeException('PHP driver warning', $severity);
});

$path = parse_url($_SERVER['REQUEST_URI'], PHP_URL_PATH);

try {
    switch ($path) {
        case '/live':
            echo json_encode(['status' => 'ok'], JSON_THROW_ON_ERROR);
            break;
        case '/ready':
            if (database()->query('SELECT visits FROM counters WHERE id = 1')->fetchColumn() === false) {
                throw new RuntimeException('MySQL counter is missing');
            }
            checkCache();
            echo json_encode(['status' => 'ready'], JSON_THROW_ON_ERROR);
            break;
        case '/':
            $db = database();
            $sessionVisits = sessionVisits();
            $db->exec('UPDATE counters SET visits = LAST_INSERT_ID(visits + 1) WHERE id = 1');
            $total = (int) $db->query('SELECT LAST_INSERT_ID()')->fetchColumn();
            echo json_encode([
                'instance' => gethostname(),
                'session_visits' => $sessionVisits,
                'database_visits' => $total,
            ], JSON_THROW_ON_ERROR);
            break;
        default:
            http_response_code(404);
            echo '{"status":"not found"}';
    }
} catch (Throwable $error) {
    error_log('Request failed in PHP demo (' . $error::class . ')');
    http_response_code(503);
    echo '{"status":"unavailable"}';
}
