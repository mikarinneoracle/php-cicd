<?php

declare(strict_types=1);

require __DIR__ . '/database.php';

try {
    $cookie = '';
    $lastVisit = 0;
    $lastTotal = 0;
    $old = [];
    $new = [];
    $started = time();
    $baseline = setting('BASELINE_RELEASE');
    $target = setting('TARGET_RELEASE');

    while (time() - $started < 1200) {
        $context = stream_context_create(['http' => [
            'header' => $cookie === '' ? '' : "Cookie: $cookie\r\n",
            'timeout' => 5,
        ]]);
        $body = file_get_contents(setting('PROBE_URL'), false, $context);
        $response = json_decode($body, true, 512, JSON_THROW_ON_ERROR);
        if ($cookie === '') {
            foreach (http_get_last_response_headers() ?: [] as $header) {
                if (preg_match('/^Set-Cookie: (PHPCICD=[^;]+)/i', $header, $match)) {
                    $cookie = $match[1];
                }
            }
        }
        if ($cookie === '' || $response['session_visits'] !== $lastVisit + 1 || $response['database_visits'] <= $lastTotal) {
            throw new RuntimeException('Counter continuity failed');
        }
        $lastVisit = $response['session_visits'];
        $lastTotal = $response['database_visits'];
        if ($response['release'] === $baseline) {
            $before = count($old);
            $old[$response['instance']] = true;
            if ($before === 1 && count($old) === 2) {
                echo "PROBE_BASELINE_OK\n";
            }
        } elseif ($response['release'] === $target) {
            $new[$response['instance']] = true;
        } else {
            throw new RuntimeException('Unexpected release');
        }

        if (count($old) === 2 && count($new) === 2) {
            echo "PROBE_PASSED requests=$lastVisit baseline=2 replacement=2\n";
            exit(0);
        }
        sleep(1);
    }
    throw new RuntimeException('Timed out waiting for replacement');
} catch (Throwable $error) {
    fwrite(STDERR, 'PROBE_FAILED ' . $error::class . "\n");
    exit(1);
}
