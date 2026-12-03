#!/bin/bash
# (Re)create the passwordless guest account and snapshot its fresh home
# directory as the template that guest-session-management.service restores
# after every session.
set -euo pipefail

GUEST_USER="guest"
GUEST_UID=1001 # guest-session-management.service binds to user@1001.service
GUEST_HOME="/home/$GUEST_USER/"
TEMPLATE_DIR="/var/lib/iceslab/guest-template/"

if [ "$EUID" -ne 0 ]; then
    echo "Please run as root"
    exit 1
fi

# Remove any existing guest user
loginctl terminate-user "$GUEST_USER" 2>/dev/null || true
userdel --remove "$GUEST_USER" 2>/dev/null || true

useradd -m -u "$GUEST_UID" "$GUEST_USER"
passwd -d "$GUEST_USER"

mkdir -p "$TEMPLATE_DIR"
rsync -a --delete "$GUEST_HOME" "$TEMPLATE_DIR"

# The Go version let the guest run iceslab via sudo; that is no longer needed.
rm -f /etc/sudoers.d/iceslab
