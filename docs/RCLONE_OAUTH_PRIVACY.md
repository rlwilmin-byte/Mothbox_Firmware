# Privacy Policy — Self-Hosted `rclone` Google Drive Backup (`Mothbox_Firmware`)

> **Note for GitHub Visitors:** This document exists solely to satisfy Google Cloud Platform's OAuth Consent Screen **Branding** requirements for Mothbox operators running their own private Google Cloud Project and `rclone` client ID to upload field photos to their own Google Drive. The `Mothbox_Firmware` software runs entirely locally on your Raspberry Pi, has no central servers, and never collects, transmits, or has access to your data.

**Last updated:** 2026-11-29  
**Application / Software:** `Mothbox_Firmware` (`Mothbox_Unified/CloudSync.py` via `rclone`)  
**Repository:** https://github.com/rlwilmin-byte/Mothbox_Firmware

---

## 1. Purpose & Scope
This policy describes how an operator-configured `rclone` OAuth 2.0 client interacts with Google Drive when used with `Mothbox_Firmware` (`CloudSync.py`) to back up automated insect monitoring photos, device logs, and daily health reports from an unattended Raspberry Pi to the operator's own Google Drive account.

## 2. Google User Data Accessed
When authorized by the device owner, `rclone` requests Google Drive access (`drive` scope) strictly to:
- Upload local photo folders, log files, and daily health summaries (`health_YYYY-MM-DD.json`/`.txt`) from the operator's Mothbox Raspberry Pi into the operator's configured Google Drive destination (e.g., `gdrive:Mothbox`).
- List files, verify file sizes, and compare MD5 checksums (`rclone check --one-way`) so local storage is only pruned after remote verification succeeds.

## 3. Data Storage, Processing, and Sharing
- **Local-only credentials:** OAuth client credentials and refresh tokens are stored exclusively on the operator's own hardware (e.g., `/home/pi/.config/rclone/rclone.conf` with owner-only `0600` permissions).
- **No third-party servers:** All transfers go directly from the operator's device to Google Drive APIs over HTTPS. Neither the `Mothbox_Firmware` authors nor any third party operate an intermediary server, analytics pipeline, or database.
- **No sharing or sale:** Google user data is never sold, shared, or transferred to third parties, and is not used for advertising or model training.

## 4. Data Retention & Revocation
- Uploaded photos, logs, and reports remain in the operator's own Google Drive account under the operator's control and retention rules.
- You may revoke the OAuth client's access at any time from your Google Account permissions page (https://myaccount.google.com/permissions) and delete the local `rclone.conf` file on the device.

## 5. Contact
For questions about `Mothbox_Firmware` or this documentation, please open an issue on the project repository:
- https://github.com/rlwilmin-byte/Mothbox_Firmware/issues
