# Test image for the Laravel benchmark (bench/laravel_bench.py). Developer-built: the worker never
# builds or pulls images.  docker build -t lw-php:8.4 bench/laravel
FROM php:8.4-cli-alpine
RUN apk add --no-cache libpq-dev unzip \
 && docker-php-ext-install pdo_pgsql
COPY --from=composer:2 /usr/bin/composer /usr/bin/composer
