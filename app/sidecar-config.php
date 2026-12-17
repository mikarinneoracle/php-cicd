<?php

declare(strict_types=1);

function connectionFileSettings(string $path): array
{
    $contents = file_get_contents($path, false, null, 0, 16385);
    if ($contents === false || strlen($contents) > 16384) {
        throw new RuntimeException('Vault connection file is unreadable or oversized');
    }

    $config = json_decode($contents, true, 16, JSON_THROW_ON_ERROR);
    $mysql = connectionUri($config['mysql'] ?? null, 'mysql', 3306);
    $cache = connectionUri($config['cache'] ?? null, 'rediss', 6379);
    $database = substr($mysql['path'] ?? '', 1);
    $user = rawurldecode($mysql['user'] ?? '');

    if (!preg_match('/\A[A-Za-z0-9_]+\z/', $database) || $user === ''
        || !in_array($cache['user'] ?? '', ['', 'default'], true)
        || !in_array($cache['path'] ?? '', ['', '/', '/0'], true)) {
        throw new RuntimeException('Invalid MySQL database or Valkey session URI');
    }

    return [
        'DB_HOST' => $mysql['host'],
        'DB_PORT' => (string) $mysql['port'],
        'DB_NAME' => $database,
        'DB_USER' => $user,
        'DB_PASSWORD' => rawurldecode($mysql['pass']),
        'CACHE_HOST' => $cache['host'],
        'CACHE_PORT' => (string) $cache['port'],
        'CACHE_PASSWORD' => rawurldecode($cache['pass']),
        'CACHE_TLS' => 'true',
    ];
}

function connectionUri(mixed $value, string $scheme, int $defaultPort): array
{
    $uri = is_string($value) ? parse_url($value) : false;
    if (!$uri || ($uri['scheme'] ?? null) !== $scheme
        || !preg_match('/\A[A-Za-z0-9][A-Za-z0-9.-]*\z/', $uri['host'] ?? '')
        || empty($uri['pass']) || isset($uri['query']) || isset($uri['fragment'])) {
        throw new RuntimeException('Invalid Vault connection URI');
    }

    $uri['port'] ??= $defaultPort;
    if ($uri['port'] < 1 || $uri['port'] > 65535) {
        throw new RuntimeException('Invalid Vault connection port');
    }
    return $uri;
}
