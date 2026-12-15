<?php

declare(strict_types=1);

require __DIR__ . '/database.php';

try {
    $db = database(false);
    $schema = file_get_contents(__DIR__ . '/schema.sql');
    foreach (explode(';', $schema) as $statement) {
        if (trim($statement) !== '') {
            $db->exec($statement);
        }
    }

    $password = $db->quote(setting('DB_APP_PASSWORD'));
    $db->exec("CREATE USER IF NOT EXISTS 'php_cicd'@'10.82.1.0/255.255.255.0' IDENTIFIED BY $password REQUIRE SSL");
    $db->exec("GRANT SELECT, UPDATE ON php_cicd.counters TO 'php_cicd'@'10.82.1.0/255.255.255.0'");
    putenv('DB_USER=php_cicd');
    putenv('DB_PASSWORD=' . setting('DB_APP_PASSWORD'));
    database()->query('SELECT visits FROM counters WHERE id = 1')->fetchColumn();
    echo "SCHEMA_READY\n";
} catch (Throwable $error) {
    fwrite(STDERR, 'SCHEMA_FAILED ' . $error::class . ' ' . $error->getCode() . "\n");
    exit(1);
}
