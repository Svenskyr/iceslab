#!/bin/bash
# One-time package setup for a station, run by `iceslab.py install`.
# Stops on the first real error so install reports it and reruns this script
# next time (the "done" marker is only written when this exits 0). Steps that
# may legitimately fail, or that fail when rerun, are guarded explicitly.
set -euo pipefail

if [ "$EUID" -ne 0 ]; then
    echo "Please run as root"
    exit 1
fi

# Set max parallel downloads for DNF
tee /etc/dnf/dnf.conf > /dev/null <<EOF
[main]
fastestmirror=True
max_parallel_downloads=10
EOF

# Third-party repositories: RPM Fusion (codecs, drivers) and VS Code
dnf install -y https://mirrors.rpmfusion.org/free/fedora/rpmfusion-free-release-$(rpm -E %fedora).noarch.rpm
dnf install -y https://mirrors.rpmfusion.org/nonfree/fedora/rpmfusion-nonfree-release-$(rpm -E %fedora).noarch.rpm

rpm --import https://packages.microsoft.com/keys/microsoft.asc
tee /etc/yum.repos.d/vscode.repo > /dev/null <<EOF
[code]
name=Visual Studio Code
baseurl=https://packages.microsoft.com/yumrepos/vscode
enabled=1
autorefresh=1
type=rpm-md
gpgcheck=1
gpgkey=https://packages.microsoft.com/keys/microsoft.asc
EOF

# Set flatpak remote repositories (the fedora remote is already gone on rerun)
flatpak remote-delete fedora || true
flatpak remote-add --if-not-exists flathub https://flathub.org/repo/flathub.flatpakrepo

# Install basic software
dnf install -y fish curl rsync git firefox chromium code

# Updates
dnf group upgrade core -y
dnf upgrade -y

# Update firmware. Not critical, and fwupdmgr exits non-zero when there is
# simply nothing to update, so failures here don't stop the install.
fwupdmgr refresh --force || true
fwupdmgr update -y --no-reboot-check || true

# Basic drivers and Vulkan support
dnf install -y mesa-dri-drivers mesa-vulkan-drivers vulkan-loader mesa-libGLU
dnf install -y intel-media-driver

# Swap to full ffmpeg (already swapped on rerun)
if rpm -q ffmpeg-free > /dev/null; then
    dnf swap -y ffmpeg-free ffmpeg --allowerasing
fi

# Install all the GStreamer plugins
dnf install -y gstreamer1-plugins-{bad-\*,good-\*,base} \
  gstreamer1-plugin-openh264 gstreamer1-plugin-libav lame\* \
  --exclude=gstreamer1-plugins-bad-free-devel

# Install multimedia groups
dnf group install -y multimedia
dnf group install -y sound-and-video

# Install VA-API stuff
dnf install -y ffmpeg-libs libva libva-utils

# Install the Cisco codec (it's free but weird licensing)
dnf install -y openh264 gstreamer1-plugin-openh264 mozilla-openh264

# Install Microsoft fonts
dnf install -y cabextract xorg-x11-font-utils fontconfig
if ! rpm -q msttcore-fonts-installer > /dev/null; then
    rpm -i --nodigest --nosignature https://downloads.sourceforge.net/project/mscorefonts2/rpms/msttcore-fonts-installer-2.6-1.noarch.rpm
fi
fc-cache -f
