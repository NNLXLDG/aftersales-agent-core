CREATE DATABASE IF NOT EXISTS after_sales_test
  CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

GRANT ALL PRIVILEGES ON after_sales_test.* TO 'after_sales'@'%';
FLUSH PRIVILEGES;
