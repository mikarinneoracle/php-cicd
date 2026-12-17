<?php

declare(strict_types=1);

function logRequest(string $file, string $route): void
{
    try {
        $status = http_response_code() ?: 200;
        if ($route !== '/' && $status < 400) {
            return;
        }
        $entry = json_encode([
            'timestamp' => gmdate(DATE_ATOM),
            'event' => 'http_request',
            'route' => in_array($route, ['/', '/ready', '/live'], true) ? $route : 'other',
            'status' => $status,
            'release' => setting('RELEASE_ID', 'local'),
        ], JSON_THROW_ON_ERROR);
        file_put_contents($file, $entry . "\n", FILE_APPEND | LOCK_EX);
    } catch (Throwable) {
        error_log('Could not write PHP demo log entry');
    }
}
