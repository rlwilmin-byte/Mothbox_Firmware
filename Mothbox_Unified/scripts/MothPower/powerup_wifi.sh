#!/bin/bash
/usr/sbin/rfkill unblock wifi
/usr/bin/nmcli radio wifi on 2>/dev/null || true
