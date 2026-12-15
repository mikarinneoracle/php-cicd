FROM php:8.4-apache@sha256:95c1a1dfaaffef4bcfee563838c50620457a3c00196c4bf5ddb66934d707fea2

RUN docker-php-ext-install pdo_mysql \
    && pecl install redis-6.2.0 \
    && docker-php-ext-enable redis \
    && a2enmod rewrite

COPY app/apache.conf /etc/apache2/conf-enabled/php-cicd.conf
COPY app/index.php /var/www/html/index.php
COPY app/database.php app/bootstrap.php app/probe.php db/schema.sql /opt/php-cicd/
