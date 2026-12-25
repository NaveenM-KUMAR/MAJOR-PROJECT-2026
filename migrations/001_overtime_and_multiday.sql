-- ============================================================================
-- Migration 001: Overtime Parking Fine Management & Multi-Day Bookings
-- Target: MySQL 8+ / MariaDB (Non-destructive — preserves all existing records)
-- Run via: mysql -u root -p community_parking_db < migrations/001_overtime_and_multiday.sql
--   OR use the idempotent Python runner: python migrate_db.py
-- ============================================================================

USE `community_parking_db`;

-- 1. PARENT BOOKINGS TABLE (groups 1..7 daily parking sessions under one parent booking)
CREATE TABLE IF NOT EXISTS `parent_bookings` (
    `id` INT AUTO_INCREMENT PRIMARY KEY,
    `parent_reference` VARCHAR(32) NOT NULL UNIQUE,
    `user_id` INT NOT NULL,
    `parking_space_id` INT NOT NULL,
    `reserved_slot_number` INT DEFAULT NULL,
    `duration_mode` VARCHAR(20) NOT NULL DEFAULT '1_DAY',
    `selected_dates_count` INT NOT NULL DEFAULT 1,
    `vehicle_type` VARCHAR(50) NOT NULL,
    `vehicle_plate` VARCHAR(30) NOT NULL,
    `base_booking_amount` DECIMAL(10, 2) NOT NULL DEFAULT 0.00,
    `total_fine_amount` DECIMAL(10, 2) NOT NULL DEFAULT 0.00,
    `payment_status` VARCHAR(20) NOT NULL DEFAULT 'PENDING',
    `payment_method` VARCHAR(50) NOT NULL DEFAULT 'UPI / Google Pay',
    `payment_transaction_id` VARCHAR(100) DEFAULT NULL UNIQUE,
    `booking_status` VARCHAR(20) NOT NULL DEFAULT 'PENDING',
    `is_emergency` BOOLEAN NOT NULL DEFAULT FALSE,
    `created_at` DATETIME DEFAULT CURRENT_TIMESTAMP,
    `updated_at` DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT `chk_parent_dates_count_range` CHECK (`selected_dates_count` BETWEEN 1 AND 7),
    FOREIGN KEY (`user_id`) REFERENCES `users`(`id`) ON DELETE CASCADE,
    FOREIGN KEY (`parking_space_id`) REFERENCES `parking_spaces`(`id`) ON DELETE CASCADE,
    INDEX `idx_parent_bookings_user_status` (`user_id`, `booking_status`),
    INDEX `idx_parent_bookings_space_status` (`parking_space_id`, `booking_status`),
    INDEX `idx_parent_bookings_payment_status` (`payment_status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 2. OVERTIME FINE CONFIGURATIONS TABLE (global default + optional per-space overrides)
CREATE TABLE IF NOT EXISTS `overtime_fine_configs` (
    `id` INT AUTO_INCREMENT PRIMARY KEY,
    `parking_space_id` INT DEFAULT NULL UNIQUE,
    `grace_period_minutes` INT NOT NULL DEFAULT 0,
    `billing_interval_minutes` INT NOT NULL DEFAULT 30,
    `fine_amount_per_interval` DECIMAL(10, 2) NOT NULL DEFAULT 50.00,
    `rounding_policy` VARCHAR(20) NOT NULL DEFAULT 'CEIL',
    `max_fine_cap` DECIMAL(10, 2) DEFAULT NULL,
    `notification_interval_minutes` INT NOT NULL DEFAULT 30,
    `is_active` BOOLEAN NOT NULL DEFAULT TRUE,
    `updated_by` INT DEFAULT NULL,
    `created_at` DATETIME DEFAULT CURRENT_TIMESTAMP,
    `updated_at` DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    FOREIGN KEY (`parking_space_id`) REFERENCES `parking_spaces`(`id`) ON DELETE CASCADE,
    FOREIGN KEY (`updated_by`) REFERENCES `users`(`id`) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 3. OVERTIME FINES TABLE (one unique fine record per daily booking session)
CREATE TABLE IF NOT EXISTS `overtime_fines` (
    `id` INT AUTO_INCREMENT PRIMARY KEY,
    `booking_id` INT NOT NULL UNIQUE,
    `parent_booking_id` INT DEFAULT NULL,
    `user_id` INT NOT NULL,
    `parking_space_id` INT NOT NULL,
    `scheduled_end_at` DATETIME NOT NULL,
    `actual_exit_at` DATETIME DEFAULT NULL,
    `overtime_minutes` INT NOT NULL DEFAULT 0,
    `billable_intervals` DECIMAL(10, 2) NOT NULL DEFAULT 0.00,
    `applied_grace_minutes` INT NOT NULL DEFAULT 0,
    `applied_interval_minutes` INT NOT NULL DEFAULT 30,
    `applied_rate_per_interval` DECIMAL(10, 2) NOT NULL DEFAULT 50.00,
    `applied_rounding_policy` VARCHAR(20) NOT NULL DEFAULT 'CEIL',
    `applied_max_fine_cap` DECIMAL(10, 2) DEFAULT NULL,
    `fine_amount` DECIMAL(10, 2) NOT NULL DEFAULT 0.00,
    `fine_status` VARCHAR(20) NOT NULL DEFAULT 'ACCRUING',
    `fine_payment_status` VARCHAR(20) NOT NULL DEFAULT 'UNPAID',
    `fine_transaction_id` VARCHAR(100) DEFAULT NULL UNIQUE,
    `paid_at` DATETIME DEFAULT NULL,
    `expiry_notified_at` DATETIME DEFAULT NULL,
    `overtime_notified_at` DATETIME DEFAULT NULL,
    `last_update_notified_at` DATETIME DEFAULT NULL,
    `fine_paid_notified_at` DATETIME DEFAULT NULL,
    `created_at` DATETIME DEFAULT CURRENT_TIMESTAMP,
    `updated_at` DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    FOREIGN KEY (`booking_id`) REFERENCES `bookings`(`id`) ON DELETE CASCADE,
    FOREIGN KEY (`parent_booking_id`) REFERENCES `parent_bookings`(`id`) ON DELETE SET NULL,
    FOREIGN KEY (`user_id`) REFERENCES `users`(`id`) ON DELETE CASCADE,
    FOREIGN KEY (`parking_space_id`) REFERENCES `parking_spaces`(`id`) ON DELETE CASCADE,
    INDEX `idx_overtime_fines_user_status` (`user_id`, `fine_status`),
    INDEX `idx_overtime_fines_space_status` (`parking_space_id`, `fine_status`),
    INDEX `idx_overtime_fines_payment_status` (`fine_payment_status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 4. PAYMENT TRANSACTIONS TABLE (idempotent payment ledger for bookings & overtime fines)
CREATE TABLE IF NOT EXISTS `payment_transactions` (
    `id` INT AUTO_INCREMENT PRIMARY KEY,
    `transaction_reference` VARCHAR(100) NOT NULL UNIQUE,
    `idempotency_key` VARCHAR(100) NOT NULL UNIQUE,
    `user_id` INT NOT NULL,
    `payment_purpose` VARCHAR(20) NOT NULL,
    `parent_booking_id` INT DEFAULT NULL,
    `booking_id` INT DEFAULT NULL,
    `overtime_fine_id` INT DEFAULT NULL,
    `amount` DECIMAL(10, 2) NOT NULL DEFAULT 0.00,
    `currency` VARCHAR(10) NOT NULL DEFAULT 'INR',
    `payment_method` VARCHAR(50) NOT NULL DEFAULT 'UPI / Google Pay',
    `payee_vpa` VARCHAR(100) DEFAULT NULL,
    `external_utr` VARCHAR(100) DEFAULT NULL UNIQUE,
    `status` VARCHAR(20) NOT NULL DEFAULT 'INITIATED',
    `failure_reason` VARCHAR(255) DEFAULT NULL,
    `verified_at` DATETIME DEFAULT NULL,
    `metadata_json` TEXT DEFAULT NULL,
    `created_at` DATETIME DEFAULT CURRENT_TIMESTAMP,
    `updated_at` DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    FOREIGN KEY (`user_id`) REFERENCES `users`(`id`) ON DELETE CASCADE,
    FOREIGN KEY (`parent_booking_id`) REFERENCES `parent_bookings`(`id`) ON DELETE SET NULL,
    FOREIGN KEY (`booking_id`) REFERENCES `bookings`(`id`) ON DELETE SET NULL,
    FOREIGN KEY (`overtime_fine_id`) REFERENCES `overtime_fines`(`id`) ON DELETE SET NULL,
    INDEX `idx_payment_txn_user_purpose` (`user_id`, `payment_purpose`),
    INDEX `idx_payment_txn_fine_status` (`overtime_fine_id`, `status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 5. ALTER EXISTING BOOKINGS TABLE (additive columns only — preserves all existing rows)
-- Ensure status/payment_status accept extended values if created from legacy ENUM schema.sql
ALTER TABLE `bookings`
    MODIFY COLUMN `status` VARCHAR(20) NOT NULL DEFAULT 'PENDING',
    MODIFY COLUMN `payment_status` VARCHAR(20) NOT NULL DEFAULT 'PAID',
    ADD COLUMN `parent_booking_id` INT DEFAULT NULL AFTER `booking_reference`,
    ADD COLUMN `session_index` INT NOT NULL DEFAULT 1 AFTER `parent_booking_id`,
    ADD COLUMN `reserved_slot_number` INT DEFAULT NULL AFTER `session_index`,
    ADD COLUMN `actual_exit_time` DATETIME DEFAULT NULL AFTER `check_out_time`,
    ADD COLUMN `overtime_minutes` INT NOT NULL DEFAULT 0 AFTER `actual_exit_time`,
    ADD COLUMN `fine_amount` DECIMAL(10, 2) NOT NULL DEFAULT 0.00 AFTER `overtime_minutes`,
    ADD COLUMN `fine_payment_status` VARCHAR(20) NOT NULL DEFAULT 'NONE' AFTER `fine_amount`,
    ADD COLUMN `fine_transaction_id` VARCHAR(100) DEFAULT NULL AFTER `fine_payment_status`,
    ADD COLUMN `expiry_notified_at` DATETIME DEFAULT NULL AFTER `fine_transaction_id`,
    ADD COLUMN `overtime_activated_at` DATETIME DEFAULT NULL AFTER `expiry_notified_at`,
    ADD CONSTRAINT `fk_bookings_parent_booking` FOREIGN KEY (`parent_booking_id`) REFERENCES `parent_bookings`(`id`) ON DELETE SET NULL,
    ADD UNIQUE KEY `uq_parent_booking_date` (`parent_booking_id`, `booking_date`),
    ADD INDEX `idx_bookings_parent_booking_id` (`parent_booking_id`),
    ADD INDEX `idx_bookings_fine_payment_status` (`fine_payment_status`),
    ADD INDEX `idx_bookings_fine_transaction_id` (`fine_transaction_id`),
    ADD INDEX `idx_bookings_space_date_status_time` (`parking_space_id`, `booking_date`, `status`, `start_time`, `end_time`);

-- 6. SEED DEFAULT GLOBAL OVERTIME CONFIGURATION (only if none exists)
INSERT INTO `overtime_fine_configs` (
    `parking_space_id`,
    `grace_period_minutes`,
    `billing_interval_minutes`,
    `fine_amount_per_interval`,
    `rounding_policy`,
    `max_fine_cap`,
    `notification_interval_minutes`,
    `is_active`
)
SELECT NULL, 0, 30, 50.00, 'CEIL', NULL, 30, TRUE
WHERE NOT EXISTS (
    SELECT 1 FROM `overtime_fine_configs` WHERE `parking_space_id` IS NULL
);
