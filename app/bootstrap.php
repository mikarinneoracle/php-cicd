<?php

declare(strict_types=1);

require __DIR__ . '/database.php';

$phase = 'admin-connect';
try {
    $host = setting('DB_HOST');
    $port = (int) setting('DB_PORT', '3306');
    $socket = @stream_socket_client("tcp://$host:$port", $errno, $message, 5);
    if (!$socket) {
        throw new RuntimeException('MySQL TCP connection failed', $errno);
    }
    fclose($socket);
    $db = database(false);
    $phase = 'schema';
    $schema = file_get_contents(__DIR__ . '/schema.sql');
    foreach (explode(';', $schema) as $statement) {
        if (trim($statement) !== '') {
            $db->exec($statement);
        }
    }

    $phase = 'application-user';
    $password = $db->quote(setting('DB_APP_PASSWORD'));
    $db->exec("CREATE USER IF NOT EXISTS 'php_cicd'@'10.82.1.0/255.255.255.0' IDENTIFIED BY $password REQUIRE SSL");
    $db->exec("GRANT SELECT, UPDATE ON php_cicd.counters TO 'php_cicd'@'10.82.1.0/255.255.255.0'");
    putenv('DB_USER=php_cicd');
    putenv('DB_PASSWORD=' . setting('DB_APP_PASSWORD'));
    $phase = 'application-connect';
    database()->query('SELECT visits FROM counters WHERE id = 1')->fetchColumn();
    echo "SCHEMA_READY\n";
} catch (Throwable $error) {
    $driverCode = $error instanceof PDOException ? ($error->errorInfo[1] ?? '') : '';
    fwrite(STDERR, "SCHEMA_FAILED $phase " . $error::class . ' ' . $error->getCode() . " $driverCode\n");
    exit(1);
}
