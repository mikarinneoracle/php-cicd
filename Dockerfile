FROM php:8.4-apache@sha256:95c1a1dfaaffef4bcfee563838c50620457a3c00196c4bf5ddb66934d707fea2 AS common

RUN docker-php-ext-install pdo_mysql \
    && pecl install redis-6.2.0 \
    && docker-php-ext-enable redis \
    && a2enmod rewrite

COPY app/apache.conf /etc/apache2/conf-enabled/php-cicd.conf
COPY app/index.php /var/www/html/index.php
COPY app/database.php app/bootstrap.php app/probe.php app/sidecar-config.php app/app-log.php db/schema.sql /opt/php-cicd/

FROM common AS sidecars
COPY --chmod=755 app/sidecar-entrypoint.sh /usr/local/bin/php-cicd-sidecars
ENTRYPOINT ["/usr/local/bin/php-cicd-sidecars"]
CMD ["apache2-foreground"]

FROM common AS classic
