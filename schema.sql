-- ============================================================================
-- COMMUNITY PARKING SYSTEM — MySQL Database Schema
-- Final-Year CSE Capstone Project
-- ============================================================================

CREATE DATABASE IF NOT EXISTS `community_parking_db` 
CHARACTER SET utf8mb4 
COLLATE utf8mb4_unicode_ci;

USE `community_parking_db`;

-- 1. USERS TABLE (Drivers, Owners, Administrators)
CREATE TABLE IF NOT EXISTS `users` (
    `id` INT AUTO_INCREMENT PRIMARY KEY,
    `name` VARCHAR(100) NOT NULL,
    `email` VARCHAR(120) NOT NULL UNIQUE,
    `phone` VARCHAR(20) NOT NULL UNIQUE,
    `password_hash` VARCHAR(255) NOT NULL,
    `role` ENUM('DRIVER', 'OWNER', 'ADMIN') NOT NULL DEFAULT 'DRIVER',
    `status` ENUM('ACTIVE', 'SUSPENDED') NOT NULL DEFAULT 'ACTIVE',
    `owner_status` ENUM('PENDING', 'APPROVED', 'REJECTED', 'SUSPENDED') DEFAULT NULL,
    `owner_id_proof` VARCHAR(255) DEFAULT NULL,
    `owner_address` VARCHAR(255) DEFAULT NULL,
    `rejection_reason` TEXT DEFAULT NULL,
    `upi_id` VARCHAR(100) DEFAULT NULL,
    `profile_image` VARCHAR(255) DEFAULT 'default_avatar.png',
    `created_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    `updated_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    INDEX `idx_users_role` (`role`),
    INDEX `idx_users_owner_status` (`owner_status`)
) ENGINE=InnoDB;

-- 2. PARKING SPACES TABLE (Listings by Community/Property Owners)
CREATE TABLE IF NOT EXISTS `parking_spaces` (
    `id` INT AUTO_INCREMENT PRIMARY KEY,
    `owner_id` INT NOT NULL,
    `title` VARCHAR(150) NOT NULL,
    `description` TEXT NOT NULL,
    `address` VARCHAR(255) NOT NULL,
    `locality` VARCHAR(100) NOT NULL,
    `city` VARCHAR(100) NOT NULL DEFAULT 'Bangalore',
    `latitude` DECIMAL(10, 8) NOT NULL,
    `longitude` DECIMAL(11, 8) NOT NULL,
    `parking_type` ENUM('Residential', 'Commercial', 'Private Driveway', 'Open Lot', 'Covered Garage', 'Community Shared') NOT NULL DEFAULT 'Private Driveway',
    `vehicle_types` VARCHAR(100) NOT NULL DEFAULT 'Car, Two Wheeler',
    `total_slots` INT NOT NULL DEFAULT 1,
    `price_per_hour` DECIMAL(8, 2) NOT NULL,
    `price_per_day` DECIMAL(8, 2) DEFAULT NULL,
    `operating_start` TIME NOT NULL DEFAULT '06:00:00',
    `operating_end` TIME NOT NULL DEFAULT '22:00:00',
    `available_days` VARCHAR(100) NOT NULL DEFAULT 'Mon,Tue,Wed,Thu,Fri,Sat,Sun',
    `rules` TEXT DEFAULT NULL,
    `amenities` VARCHAR(255) DEFAULT 'CCTV, Security, Well Lit',
    `image_url` VARCHAR(255) DEFAULT 'default_parking.jpg',
    `is_active` BOOLEAN NOT NULL DEFAULT TRUE,
    `approval_status` ENUM('APPROVED', 'PENDING', 'REJECTED') NOT NULL DEFAULT 'APPROVED',
    `upi_id` VARCHAR(100) DEFAULT NULL,
    `upi_qr_image` VARCHAR(255) DEFAULT NULL,
    `created_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    `updated_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    FOREIGN KEY (`owner_id`) REFERENCES `users`(`id`) ON DELETE CASCADE,
    INDEX `idx_parking_location` (`latitude`, `longitude`),
    INDEX `idx_parking_locality` (`locality`, `city`),
    INDEX `idx_parking_status` (`is_active`, `approval_status`)
) ENGINE=InnoDB;

-- 3. PARKING IMAGES TABLE (Multi-image Gallery)
CREATE TABLE IF NOT EXISTS `parking_images` (
    `id` INT AUTO_INCREMENT PRIMARY KEY,
    `parking_space_id` INT NOT NULL,
    `image_url` VARCHAR(255) NOT NULL,
    `caption` VARCHAR(100) DEFAULT NULL,
    `created_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (`parking_space_id`) REFERENCES `parking_spaces`(`id`) ON DELETE CASCADE
) ENGINE=InnoDB;

-- 4. PARENT BOOKINGS TABLE (Multi-day booking groups, max 7 dates)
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
    `created_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    `updated_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT `chk_parent_dates_count_range` CHECK (`selected_dates_count` BETWEEN 1 AND 7),
    FOREIGN KEY (`user_id`) REFERENCES `users`(`id`) ON DELETE CASCADE,
    FOREIGN KEY (`parking_space_id`) REFERENCES `parking_spaces`(`id`) ON DELETE CASCADE,
    INDEX `idx_parent_bookings_user_status` (`user_id`, `booking_status`),
    INDEX `idx_parent_bookings_space_status` (`parking_space_id`, `booking_status`)
) ENGINE=InnoDB;

-- 5. BOOKINGS TABLE (Individual Daily Reservations & Lifecycle)
CREATE TABLE IF NOT EXISTS `bookings` (
    `id` INT AUTO_INCREMENT PRIMARY KEY,
    `booking_reference` VARCHAR(30) NOT NULL UNIQUE,
    `parent_booking_id` INT DEFAULT NULL,
    `session_index` INT NOT NULL DEFAULT 1,
    `reserved_slot_number` INT DEFAULT NULL,
    `user_id` INT NOT NULL,
    `parking_space_id` INT NOT NULL,
    `booking_date` DATE NOT NULL,
    `start_time` TIME NOT NULL,
    `end_time` TIME NOT NULL,
    `duration_hours` DECIMAL(5, 2) NOT NULL,
    `vehicle_type` VARCHAR(50) NOT NULL,
    `vehicle_plate` VARCHAR(30) NOT NULL,
    `total_price` DECIMAL(10, 2) NOT NULL,
    `status` VARCHAR(20) NOT NULL DEFAULT 'PENDING',
    `qr_token` VARCHAR(100) NOT NULL UNIQUE,
    `check_in_time` DATETIME DEFAULT NULL,
    `check_out_time` DATETIME DEFAULT NULL,
    `actual_exit_time` DATETIME DEFAULT NULL,
    `overtime_minutes` INT NOT NULL DEFAULT 0,
    `fine_amount` DECIMAL(10, 2) NOT NULL DEFAULT 0.00,
    `fine_payment_status` VARCHAR(20) NOT NULL DEFAULT 'NONE',
    `fine_transaction_id` VARCHAR(100) DEFAULT NULL,
    `expiry_notified_at` DATETIME DEFAULT NULL,
    `overtime_activated_at` DATETIME DEFAULT NULL,
    `cancellation_reason` TEXT DEFAULT NULL,
    `is_emergency` BOOLEAN NOT NULL DEFAULT FALSE,
    `payment_status` VARCHAR(20) NOT NULL DEFAULT 'PAID',
    `payment_method` VARCHAR(50) NOT NULL DEFAULT 'UPI / Online',
    `payment_transaction_id` VARCHAR(100) DEFAULT NULL,
    `created_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    `updated_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    FOREIGN KEY (`parent_booking_id`) REFERENCES `parent_bookings`(`id`) ON DELETE SET NULL,
    FOREIGN KEY (`user_id`) REFERENCES `users`(`id`) ON DELETE CASCADE,
    FOREIGN KEY (`parking_space_id`) REFERENCES `parking_spaces`(`id`) ON DELETE CASCADE,
    UNIQUE KEY `uq_parent_booking_date` (`parent_booking_id`, `booking_date`),
    INDEX `idx_booking_date_time` (`booking_date`, `start_time`, `end_time`),
    INDEX `idx_bookings_space_date_status_time` (`parking_space_id`, `booking_date`, `status`, `start_time`, `end_time`),
    INDEX `idx_booking_status` (`status`),
    INDEX `idx_booking_payment` (`payment_status`, `payment_transaction_id`),
    INDEX `idx_booking_qr` (`qr_token`)
) ENGINE=InnoDB;

-- 6. OVERTIME FINE CONFIGURATIONS TABLE (Admin-configurable global & per-space policies)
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
    `created_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    `updated_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    FOREIGN KEY (`parking_space_id`) REFERENCES `parking_spaces`(`id`) ON DELETE CASCADE,
    FOREIGN KEY (`updated_by`) REFERENCES `users`(`id`) ON DELETE SET NULL
) ENGINE=InnoDB;

-- 7. OVERTIME FINES TABLE (Unique fine record per daily booking session)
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
    `created_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    `updated_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    FOREIGN KEY (`booking_id`) REFERENCES `bookings`(`id`) ON DELETE CASCADE,
    FOREIGN KEY (`parent_booking_id`) REFERENCES `parent_bookings`(`id`) ON DELETE SET NULL,
    FOREIGN KEY (`user_id`) REFERENCES `users`(`id`) ON DELETE CASCADE,
    FOREIGN KEY (`parking_space_id`) REFERENCES `parking_spaces`(`id`) ON DELETE CASCADE,
    INDEX `idx_overtime_fines_user_status` (`user_id`, `fine_status`),
    INDEX `idx_overtime_fines_space_status` (`parking_space_id`, `fine_status`)
) ENGINE=InnoDB;

-- 8. PAYMENT TRANSACTIONS TABLE (Central idempotent ledger for bookings & overtime fines)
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
    `created_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    `updated_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    FOREIGN KEY (`user_id`) REFERENCES `users`(`id`) ON DELETE CASCADE,
    FOREIGN KEY (`parent_booking_id`) REFERENCES `parent_bookings`(`id`) ON DELETE SET NULL,
    FOREIGN KEY (`booking_id`) REFERENCES `bookings`(`id`) ON DELETE SET NULL,
    FOREIGN KEY (`overtime_fine_id`) REFERENCES `overtime_fines`(`id`) ON DELETE SET NULL,
    INDEX `idx_payment_txn_user_purpose` (`user_id`, `payment_purpose`),
    INDEX `idx_payment_txn_fine_status` (`overtime_fine_id`, `status`)
) ENGINE=InnoDB;

-- 5. REVIEWS & RATINGS TABLE
CREATE TABLE IF NOT EXISTS `reviews` (
    `id` INT AUTO_INCREMENT PRIMARY KEY,
    `booking_id` INT NOT NULL UNIQUE,
    `parking_space_id` INT NOT NULL,
    `user_id` INT NOT NULL,
    `rating` TINYINT NOT NULL CHECK (`rating` BETWEEN 1 AND 5),
    `comment` TEXT NOT NULL,
    `is_moderated` BOOLEAN NOT NULL DEFAULT FALSE,
    `created_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (`booking_id`) REFERENCES `bookings`(`id`) ON DELETE CASCADE,
    FOREIGN KEY (`parking_space_id`) REFERENCES `parking_spaces`(`id`) ON DELETE CASCADE,
    FOREIGN KEY (`user_id`) REFERENCES `users`(`id`) ON DELETE CASCADE,
    INDEX `idx_reviews_parking` (`parking_space_id`)
) ENGINE=InnoDB;

-- 6. NOTIFICATIONS TABLE (User / Owner / Admin alerts)
CREATE TABLE IF NOT EXISTS `notifications` (
    `id` INT AUTO_INCREMENT PRIMARY KEY,
    `user_id` INT NOT NULL,
    `title` VARCHAR(150) NOT NULL,
    `message` TEXT NOT NULL,
    `link` VARCHAR(255) DEFAULT NULL,
    `is_read` BOOLEAN NOT NULL DEFAULT FALSE,
    `created_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (`user_id`) REFERENCES `users`(`id`) ON DELETE CASCADE,
    INDEX `idx_notifs_user` (`user_id`, `is_read`)
) ENGINE=InnoDB;

-- 7. AUDIT LOGS TABLE (System Actions & Traceability)
CREATE TABLE IF NOT EXISTS `audit_logs` (
    `id` INT AUTO_INCREMENT PRIMARY KEY,
    `actor_id` INT DEFAULT NULL,
    `action` VARCHAR(100) NOT NULL,
    `target_entity` VARCHAR(50) NOT NULL,
    `target_id` INT DEFAULT NULL,
    `details` TEXT DEFAULT NULL,
    `ip_address` VARCHAR(45) DEFAULT NULL,
    `created_at` TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (`actor_id`) REFERENCES `users`(`id`) ON DELETE SET NULL,
    INDEX `idx_audit_action` (`action`),
    INDEX `idx_audit_created` (`created_at`)
) ENGINE=InnoDB;
